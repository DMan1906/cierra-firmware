"""Groq LLM chatbot with dynamic free-model discovery, automatic failover, smart-home control, and live general tools."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import re
import time
import unicodedata
from typing import Any

import httpx

import cierra_bridge
import database
import music_service
import timer_service

try:
    from zoneinfo import ZoneInfo
except Exception:
    ZoneInfo = None  # type: ignore[assignment]

GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODELS_URL = "https://api.groq.com/openai/v1/models"
GROQ_TRANSCRIBE_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
WHISPER_MODEL = "whisper-large-v3-turbo"

# Browser-like User-Agent prevents Cloudflare error 1010 on datacenter/VPS IPs (Dokploy)
GROQ_USER_AGENT = "Mozilla/5.0 (compatible; CierraSmartSpeaker/1.0; +https://api.groq.com)"

# Exclude non-chat models (STT, TTS, moderation/guardrails, embeddings, compound non-tool wrappers)
_NON_CHAT_TOKENS = (
    "whisper",
    "tts",
    "orpheus",
    "playai",
    "guard",
    "safeguard",
    "moderation",
    "embed",
    "rerank",
    "transcribe",
    "speech",
    "audio",
    "compound",
    "allam",
)

DEFAULT_GROQ_MODEL = "qwen/qwen3.8-27b"

# Preferred reliable tool-calling models (used to pick best default / failover order)
_PREFERRED_TOOL_MODELS = (
    "qwen/qwen3.8-27b",
    "llama-3.3-70b-versatile",
    "openai/gpt-oss-120b",
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "meta-llama/llama-4-maverick-17b-128e-instruct",
    "openai/gpt-oss-20b",
    "llama-3.1-8b-instant",
    "qwen/qwen3-32b",
)

FALLBACK_MODELS: list[dict[str, Any]] = [
    {
        "id": "qwen/qwen3.8-27b",
        "owned_by": "Alibaba Cloud",
        "created": 1775000000,
        "context_window": 131072,
        "recommended": True,
        "label": "qwen/qwen3.8-27b • Alibaba Cloud • 128k (Recomandat • Gratuit)",
    },
    {
        "id": "openai/gpt-oss-120b",
        "owned_by": "OpenAI",
        "created": 1754352000,
        "context_window": 131072,
        "recommended": True,
        "label": "openai/gpt-oss-120b • OpenAI • 128k (Nou • Gratuit)",
    },
    {
        "id": "openai/gpt-oss-20b",
        "owned_by": "OpenAI",
        "created": 1754351900,
        "context_window": 131072,
        "recommended": True,
        "label": "openai/gpt-oss-20b • OpenAI • 128k (Rapid • Gratuit)",
    },
    {
        "id": "meta-llama/llama-4-scout-17b-16e-instruct",
        "owned_by": "Meta",
        "created": 1743811200,
        "context_window": 131072,
        "recommended": True,
        "label": "meta-llama/llama-4-scout-17b-16e-instruct • Meta • 128k (Nou • Gratuit)",
    },
    {
        "id": "llama-3.3-70b-versatile",
        "owned_by": "Meta",
        "created": 1733447754,
        "context_window": 131072,
        "recommended": True,
        "label": "llama-3.3-70b-versatile • Meta • 128k (Gratuit)",
    },
    {
        "id": "llama-3.1-8b-instant",
        "owned_by": "Meta",
        "created": 1721692800,
        "context_window": 131072,
        "recommended": True,
        "label": "llama-3.1-8b-instant • Meta • 128k (Ultra-rapid • Gratuit)",
    },
    {
        "id": "qwen/qwen3-32b",
        "owned_by": "Alibaba Cloud",
        "created": 1745884800,
        "context_window": 131072,
        "recommended": False,
        "label": "qwen/qwen3-32b • Alibaba Cloud • 128k (Gratuit)",
    },
]

_MODELS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_MODELS_CACHE_TTL = 300.0  # 5 minutes

_WMO_WEATHER_RO: dict[int, str] = {
    0: "cer senin",
    1: "predominant senin",
    2: "parțial noros",
    3: "înnorat",
    45: "ceață",
    48: "ceață cu chiciură",
    51: "burniță slabă",
    53: "burniță moderată",
    55: "burniță densă",
    56: "burniță înghețată",
    57: "burniță înghețată densă",
    61: "ploaie slabă",
    63: "ploaie moderată",
    65: "ploaie abundentă",
    66: "ploaie înghețată",
    67: "ploaie înghețată puternică",
    71: "ninsoare slabă",
    73: "ninsoare moderată",
    75: "ninsoare abundentă",
    77: "fulgi de zăpadă",
    80: "averse slabe de ploaie",
    81: "averse moderate de ploaie",
    82: "averse puternice de ploaie",
    85: "averse slabe de ninsoare",
    86: "averse puternice de ninsoare",
    95: "furtună cu tunete și fulgere",
    96: "furtună cu grindină slabă",
    99: "furtună cu grindină puternică",
}

_RO_WEEKDAYS = ("luni", "marți", "miercuri", "joi", "vineri", "sâmbătă", "duminică")
_RO_MONTHS = (
    "",
    "ianuarie",
    "februarie",
    "martie",
    "aprilie",
    "mai",
    "iunie",
    "iulie",
    "august",
    "septembrie",
    "octombrie",
    "noiembrie",
    "decembrie",
)

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "control_device",
            "description": (
                "Aprinde sau stinge un dispozitiv anexă din casă (lampă, priză, releu XIAO ESP32-C6) "
                "sau toate dispozitivele odată (folosește 'all' pentru toate)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "device_name_or_slug": {
                        "type": "string",
                        "description": "Numele sau slug-ul dispozitivului (ex: 'lampa', 'Lampa Birou') ori 'all' pentru toate.",
                    },
                    "state": {
                        "type": "integer",
                        "enum": [0, 1],
                        "description": "1 pentru aprins/pornit (ON), 0 pentru stins/oprit (OFF).",
                    },
                },
                "required": ["device_name_or_slug", "state"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_devices_status",
            "description": (
                "Returnează lista completă a dispozitivelor smart-home asociate cu starea lor (aprins/stins), "
                "plus starea boxei (volum, dacă redă muzică și titlul piesei curente)."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "play_youtube_music",
            "description": (
                "Caută o melodie, un artist sau un gen muzical pe YouTube Music și o pregătește să pornească "
                "pe boxa Cierra imediat după ce termini de vorbit răspunsul vocal."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Numele melodiei, artistului sau genului muzical (ex: 'Carla's Dreams Sub pielea mea', 'lofi hip hop').",
                    }
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "control_playback",
            "description": (
                "Controlează complet redarea audio și volumul boxei Cierra: pauză, reluare, oprire muzică, "
                "următoarea piesă (next), setare volum exact (0-100), volum mai tare, volum mai încet, mut sau revenire din mut."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["pause", "resume", "stop", "next", "volume", "volume_up", "volume_down", "mute", "unmute"],
                        "description": "Acțiunea de control audio/volum.",
                    },
                    "volume": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 100,
                        "description": "Nivelul de volum (0-100), folosit doar când action='volume'.",
                    },
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_timer_or_schedule",
            "description": (
                "Programează un timer vocal, o alarmă la o oră fixă, un sleep timer pentru muzică sau o comandă amânată "
                "pentru un dispozitiv (ex: 'pune un timer de 5 minute pentru paste', 'trezește-mă la 07:30', "
                "'stinge lampa peste 20 de minute', 'oprește muzica peste 30 de minute')."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": ["timer", "device", "music_stop"],
                        "description": "'timer' pentru timer/alarmă vocală, 'device' pentru aprindere/stingere amânată, 'music_stop' pentru sleep timer muzică.",
                    },
                    "delay_seconds": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 86400,
                        "description": "Peste câte secunde să se declanșeze (ex: 5 minute = 300). Folosește fie delay_seconds, fie at_time.",
                    },
                    "at_time": {
                        "type": "string",
                        "description": "Ora exactă în format HH:MM (ora României, ex: '07:30' sau '22:00').",
                    },
                    "label": {
                        "type": "string",
                        "description": "Descriere scurtă a timerului sau alarmei (ex: 'Paste', 'Alarmă dimineață', 'Sleep timer').",
                    },
                    "device_name_or_slug": {
                        "type": "string",
                        "description": "Doar pentru kind='device': numele/slug-ul dispozitivului sau 'all'.",
                    },
                    "device_state": {
                        "type": "integer",
                        "enum": [0, 1],
                        "description": "Doar pentru kind='device': 1 pentru aprins, 0 pentru stins.",
                    },
                },
                "required": ["kind"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_timers",
            "description": "Listează toate timerele, alarmele și programările active ale utilizatorului cu timpul rămas.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_timer",
            "description": "Anulează un timer/alarmă după ID sau etichetă, ori toate timerele folosind 'all'.",
            "parameters": {
                "type": "object",
                "properties": {
                    "timer_id_or_label": {
                        "type": "string",
                        "description": "ID-ul sau eticheta timerului, sau 'all' pentru a anula toate timerele.",
                    }
                },
                "required": ["timer_id_or_label"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "play_speaker_sound",
            "description": "Redă un ton/sunet intern pe boxa Cierra (test_audio, notify sau alert).",
            "parameters": {
                "type": "object",
                "properties": {
                    "sound": {
                        "type": "string",
                        "enum": ["test_audio", "notify", "alert"],
                    }
                },
                "required": ["sound"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": (
                "Obține vremea actuală în timp real și prognoza pe azi și mâine pentru un oraș "
                "(temperatură, senzație termică, umiditate, vânt, șanse de ploaie)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "city": {
                        "type": "string",
                        "description": "Numele orașului (ex: 'București', 'Cluj-Napoca', 'Timișoara', 'Iași'). Implicit 'București'.",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_current_datetime",
            "description": "Returnează ora exactă, data curentă și ziua săptămânii (fusul orar al României).",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_info",
            "description": (
                "Caută informații enciclopedice sau factuale rapide (Wikipedia / DuckDuckGo) când utilizatorul "
                "pune o întrebare despre o persoană, un loc, un eveniment, știință sau un termen specific."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Subiectul sau termenul de căutat.",
                    }
                },
                "required": ["query"],
            },
        },
    },
]


class GroqApiError(RuntimeError):
    """Structured error carrying an appropriate HTTP status code and user-friendly message."""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def sanitize_api_key(raw: str | None) -> str:
    """Clean accidental spaces, newlines, quotes, or 'Bearer ' prefix from pasted API keys."""
    if not raw:
        return ""
    key = raw.strip().strip('"').strip("'").strip()
    if key.lower().startswith("bearer "):
        key = key[7:].strip().strip('"').strip("'").strip()
    key = re.sub(r"\s+", "", key)
    return key


def _strip_diacritics(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def _groq_headers(api_key: str) -> dict[str, str]:
    clean_key = sanitize_api_key(api_key)
    return {
        "Authorization": f"Bearer {clean_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": GROQ_USER_AGENT,
    }


def _format_ctx(context_window: int | None) -> str:
    if not context_window or context_window <= 0:
        return ""
    if context_window >= 1000:
        return f"{round(context_window / 1024)}k"
    return str(context_window)


def _is_chat_model(item: dict[str, Any]) -> bool:
    model_id = str(item.get("id") or "").strip()
    if not model_id:
        return False
    if item.get("active") is False:
        return False
    lower = model_id.lower()
    for bad in _NON_CHAT_TOKENS:
        if bad in lower:
            return False
    return True


def _format_model_entry(item: dict[str, Any], is_newest: bool = False) -> dict[str, Any]:
    model_id = str(item.get("id", "")).strip()
    owned_by = str(item.get("owned_by") or "Groq").strip()
    created = int(item.get("created") or 0)
    ctx = int(item.get("context_window") or 0)
    ctx_str = _format_ctx(ctx)
    recommended = model_id in _PREFERRED_TOOL_MODELS

    parts = [model_id]
    if owned_by and owned_by.lower() != "groq":
        parts.append(owned_by)
    if ctx_str:
        parts.append(ctx_str)

    tag = "Recomandat • Gratuit" if model_id == DEFAULT_GROQ_MODEL else ("Nou • Gratuit" if is_newest else "Gratuit")
    label = f"{' • '.join(parts)} ({tag})"
    return {
        "id": model_id,
        "owned_by": owned_by,
        "created": created,
        "context_window": ctx,
        "recommended": recommended,
        "label": label,
    }


def pick_best_default_model(models: list[dict[str, Any]], current_model: str = "") -> str:
    ids = [m["id"] for m in models if m.get("id")]
    if current_model and current_model in ids:
        return current_model
    for pref in _PREFERRED_TOOL_MODELS:
        if pref in ids:
            return pref
    return ids[0] if ids else DEFAULT_GROQ_MODEL


def _extract_groq_error(resp: httpx.Response) -> tuple[str, str]:
    """Return (error_code, readable_message) from a Groq HTTP error response."""
    text = (resp.text or "").strip()
    try:
        body = resp.json()
        err = body.get("error")
        if isinstance(err, dict):
            code = str(err.get("code") or err.get("type") or "")
            msg = str(err.get("message") or text[:240])
            return code, msg
    except Exception:
        pass
    if "1010" in text or "cloudflare" in text.lower():
        return "cloudflare_block", "Acces temporar blocat de Cloudflare către api.groq.com."
    return "", text[:240] or f"HTTP {resp.status_code}"


def _strip_thinking(text: str) -> str:
    """Remove <think>...</think> reasoning blocks emitted by Qwen3 / DeepSeek models."""
    if not text:
        return ""
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(r"<think>.*$", "", cleaned, flags=re.IGNORECASE | re.DOTALL)
    return cleaned.strip()


async def fetch_available_models(api_key: str, *, force_refresh: bool = False) -> dict[str, Any]:
    """Fetch the latest active free chat models directly from Groq /openai/v1/models."""
    clean_key = sanitize_api_key(api_key)
    if not clean_key:
        return {
            "models": list(FALLBACK_MODELS),
            "source": "fallback",
            "key_valid": False,
            "error": "Introdu cheia Groq API (gsk_...) pentru a încărca automat lista live de modele gratuite.",
        }

    cache_key = hashlib.sha256(clean_key.encode("utf-8")).hexdigest()[:16]
    now = time.time()
    if not force_refresh and cache_key in _MODELS_CACHE:
        ts, cached = _MODELS_CACHE[cache_key]
        if now - ts < _MODELS_CACHE_TTL:
            return cached

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(GROQ_MODELS_URL, headers=_groq_headers(clean_key))
    except httpx.RequestError as exc:
        return {
            "models": list(FALLBACK_MODELS),
            "source": "fallback",
            "key_valid": True,
            "error": f"Nu am putut contacta api.groq.com pentru lista de modele: {exc}",
        }

    if resp.status_code in (401, 403):
        code, msg = _extract_groq_error(resp)
        if resp.status_code == 401 or code == "invalid_api_key":
            return {
                "models": list(FALLBACK_MODELS),
                "source": "fallback",
                "key_valid": False,
                "error": "Cheia Groq API este invalidă sau revocată. Copiază o cheie nouă din console.groq.com/keys.",
            }
        return {
            "models": list(FALLBACK_MODELS),
            "source": "fallback",
            "key_valid": False,
            "error": f"Groq a respins cererea ({resp.status_code}): {msg}",
        }

    if resp.status_code >= 400:
        _code, msg = _extract_groq_error(resp)
        return {
            "models": list(FALLBACK_MODELS),
            "source": "fallback",
            "key_valid": True,
            "error": f"Nu am putut citi modelele Groq ({resp.status_code}): {msg}",
        }

    try:
        raw_items = resp.json().get("data") or []
    except Exception:
        raw_items = []

    chat_items = [item for item in raw_items if isinstance(item, dict) and _is_chat_model(item)]
    chat_items.sort(key=lambda m: (int(m.get("created") or 0), str(m.get("id") or "")), reverse=True)

    formatted: list[dict[str, Any]] = []
    for idx, item in enumerate(chat_items):
        formatted.append(_format_model_entry(item, is_newest=(idx < 3)))

    if not formatted:
        formatted = list(FALLBACK_MODELS)

    result = {
        "models": formatted,
        "source": "groq_live",
        "key_valid": True,
        "error": "",
    }
    _MODELS_CACHE[cache_key] = (now, result)
    return result


# --- LIVE GENERAL TOOLS (WEATHER, DATETIME, INFO SEARCH) ---
def _now_bucharest() -> dt.datetime:
    if ZoneInfo is not None:
        try:
            return dt.datetime.now(ZoneInfo("Europe/Bucharest"))
        except Exception:
            pass
    # Fallback fără pachetul tzdata pe Windows: folosește fusul local sau UTC+2
    try:
        return dt.datetime.now().astimezone()
    except Exception:
        return dt.datetime.now(dt.timezone(dt.timedelta(hours=2)))


def _get_current_datetime_info() -> dict[str, Any]:
    now = _now_bucharest()
    weekday = _RO_WEEKDAYS[now.weekday()]
    month = _RO_MONTHS[now.month]
    return {
        "ok": True,
        "time": now.strftime("%H:%M"),
        "date": f"{weekday}, {now.day} {month} {now.year}",
        "iso": now.isoformat(timespec="minutes"),
        "timezone": str(now.tzinfo or "Europe/Bucharest"),
    }


async def _fetch_weather(city: str) -> dict[str, Any]:
    clean_city = (city or "").strip() or "București"
    headers = {"User-Agent": GROQ_USER_AGENT, "Accept": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=10.0, headers=headers) as client:
            geo_resp = await client.get(
                "https://geocoding-api.open-meteo.com/v1/search",
                params={"name": clean_city, "count": 1, "language": "ro", "format": "json"},
            )
            results = (geo_resp.json().get("results") or []) if geo_resp.status_code == 200 else []
            if not results:
                ascii_city = _strip_diacritics(clean_city)
                if ascii_city.lower() != clean_city.lower():
                    geo_resp = await client.get(
                        "https://geocoding-api.open-meteo.com/v1/search",
                        params={"name": ascii_city, "count": 1, "language": "ro", "format": "json"},
                    )
                    results = (geo_resp.json().get("results") or []) if geo_resp.status_code == 200 else []

            if not results:
                return {"ok": False, "error": f"Nu am găsit localitatea '{clean_city}'."}

            loc = results[0]
            lat = loc["latitude"]
            lon = loc["longitude"]
            loc_name = loc.get("name") or clean_city
            country = loc.get("country") or ""

            fc_resp = await client.get(
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": lat,
                    "longitude": lon,
                    "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m",
                    "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                    "forecast_days": 2,
                    "timezone": "auto",
                },
            )
            if fc_resp.status_code >= 400:
                return {"ok": False, "error": "Serviciul meteo nu a răspuns momentan."}

            data = fc_resp.json()
            cur = data.get("current") or {}
            daily = data.get("daily") or {}
            cur_code = int(cur.get("weather_code", 0) or 0)

            today_max = (daily.get("temperature_2m_max") or [None])[0]
            today_min = (daily.get("temperature_2m_min") or [None])[0]
            today_rain = (daily.get("precipitation_probability_max") or [None])[0]

            tomorrow = None
            max_list = daily.get("temperature_2m_max") or []
            if len(max_list) > 1:
                tom_code = int((daily.get("weather_code") or [0, 0])[1] or 0)
                tomorrow = {
                    "condition": _WMO_WEATHER_RO.get(tom_code, "variabil"),
                    "min_c": round((daily.get("temperature_2m_min") or [None, None])[1]),
                    "max_c": round(max_list[1]),
                    "rain_chance_pct": (daily.get("precipitation_probability_max") or [None, None])[1],
                }

            return {
                "ok": True,
                "location": f"{loc_name}, {country}".strip(", "),
                "temperature_c": round(float(cur.get("temperature_2m", 0)), 1),
                "feels_like_c": round(float(cur.get("apparent_temperature", 0)), 1),
                "humidity_pct": int(cur.get("relative_humidity_2m", 0) or 0),
                "wind_kmh": round(float(cur.get("wind_speed_10m", 0)), 1),
                "condition": _WMO_WEATHER_RO.get(cur_code, "variabil"),
                "today_min_c": round(today_min) if today_min is not None else None,
                "today_max_c": round(today_max) if today_max is not None else None,
                "today_rain_chance_pct": today_rain,
                "tomorrow": tomorrow,
            }
    except Exception as exc:
        return {"ok": False, "error": f"Nu am putut obține datele meteo: {exc}"}


async def _search_general_info(query: str) -> dict[str, Any]:
    clean_q = (query or "").strip()
    if not clean_q:
        return {"ok": False, "error": "Interogare goală."}

    headers = {"User-Agent": GROQ_USER_AGENT, "Accept": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=8.0, headers=headers) as client:
            # 1. Căutare rapidă pe Wikipedia (RO, apoi fallback EN)
            for lang in ("ro", "en"):
                search_resp = await client.get(
                    f"https://{lang}.wikipedia.org/w/api.php",
                    params={
                        "action": "query",
                        "list": "search",
                        "srsearch": clean_q,
                        "srlimit": 1,
                        "format": "json",
                        "utf8": 1,
                    },
                )
                if search_resp.status_code != 200:
                    continue
                hits = (search_resp.json().get("query") or {}).get("search") or []
                if not hits:
                    continue
                title = hits[0].get("title") or ""
                if not title:
                    continue
                ext_resp = await client.get(
                    f"https://{lang}.wikipedia.org/w/api.php",
                    params={
                        "action": "query",
                        "prop": "extracts",
                        "exintro": 1,
                        "explaintext": 1,
                        "exchars": 700,
                        "titles": title,
                        "format": "json",
                        "utf8": 1,
                    },
                )
                if ext_resp.status_code == 200:
                    pages = (ext_resp.json().get("query") or {}).get("pages") or {}
                    for page in pages.values():
                        extract = str(page.get("extract") or "").strip()
                        if extract:
                            return {
                                "ok": True,
                                "source": f"Wikipedia ({lang.upper()})",
                                "title": title,
                                "summary": extract[:650],
                            }

            # 2. Fallback: DuckDuckGo Instant Answer API
            ddg_resp = await client.get(
                "https://api.duckduckgo.com/",
                params={"q": clean_q, "format": "json", "no_html": 1, "skip_disambig": 1},
            )
            if ddg_resp.status_code == 200:
                ddg = ddg_resp.json()
                abstract = str(ddg.get("AbstractText") or ddg.get("Answer") or "").strip()
                if abstract:
                    return {
                        "ok": True,
                        "source": ddg.get("AbstractSource") or "DuckDuckGo",
                        "title": ddg.get("Heading") or clean_q,
                        "summary": abstract[:650],
                    }
    except Exception as exc:
        return {"ok": False, "error": f"Căutarea nu a putut fi efectuată: {exc}"}

    return {"ok": False, "error": f"Nu am găsit un rezumat direct pentru '{clean_q}'."}


def _match_user_device(user_id: int | str, target_q: str) -> dict[str, Any] | None:
    device = database.find_device_by_slug_or_name(user_id, target_q)
    if device:
        return device
    clean_q = _strip_diacritics(target_q).strip().lower()
    all_devs = database.list_devices(user_id)
    for d in all_devs:
        d_name = _strip_diacritics(str(d.get("name") or "")).lower()
        d_slug = _strip_diacritics(str(d.get("slug") or "")).lower()
        if clean_q and (clean_q == d_slug or clean_q == d_name or clean_q in d_name or d_name in clean_q):
            return d
    if len(all_devs) == 1:
        return all_devs[0]
    return None


def _build_system_prompt(
    speaker: dict[str, Any] | None,
    devices: list[dict[str, Any]],
    active_timers: list[dict[str, Any]] | None = None,
) -> str:
    m_status = cierra_bridge.audio_manager.get_status()
    if speaker:
        online_txt = "ONLINE" if cierra_bridge.speaker_is_reachable(speaker) else "OFFLINE"
        sp_desc = (
            f"Boxa Cierra: '{speaker['name']}' (stare={online_txt}, volum={speaker['volume']}%)."
        )
    else:
        sp_desc = "Utilizatorul nu a conectat încă o boxă Cierra."

    track = m_status.get("track")
    q_len = int(m_status.get("queue_len") or 0)
    if m_status.get("playing") and track:
        music_desc = f"Muzică în redare acum: '{track.get('title', '')}' - {track.get('artist', '')} (în coadă: {q_len} piese)."
    elif m_status.get("paused") and track:
        music_desc = f"Muzică pe pauză: '{track.get('title', '')}' - {track.get('artist', '')}."
    else:
        music_desc = "Nu rulează nicio melodie momentan."

    if devices:
        dev_lines = "\n".join(
            f"- {d['name']} (slug='{d['slug']}', tip='{d['device_type']}', stare={'APRINS' if d['state'] else 'STINS'})"
            for d in devices
        )
    else:
        dev_lines = "(Niciun dispozitiv anexă înregistrat încă.)"

    if active_timers:
        timer_lines = "\n".join(
            f"- [{t['id']}] {t['label']} ({t['kind']}, la {t['fire_at_str']}, rămase {t['remaining_sec']}s)"
            for t in active_timers
        )
    else:
        timer_lines = "(Niciun timer activ.)"

    return (
        "Ești Cierra, asistenta vocală inteligentă a unei boxe smart home, prietenoasă și capabilă atât să controleze "
        "casa inteligentă, muzica și timerele, cât și să răspundă la orice întrebare de cultură generală, vreme, oră sau informații.\n"
        "Răspunde întotdeauna în limba română, natural, clar și concis (1-3 propoziții scurte, potrivite pentru citire TTS).\n"
        "Nu folosi markdown, simboluri speciale, liste cu buline sau emoji în răspunsul final, fiindcă răspunsul este citit cu voce tare pe boxă.\n\n"
        f"{sp_desc}\n"
        f"{music_desc}\n"
        "Dispozitive anexe înregistrate în cont (controlate de boxă prin ESP-NOW):\n"
        f"{dev_lines}\n"
        "Timere / programări active:\n"
        f"{timer_lines}\n\n"
        "Reguli:\n"
        "- Pentru muzică ('pune o piesă de la X', 'redă melodia Y'), apelează play_youtube_music(query) și confirmă scurt "
        "(ex: 'Sigur, pun acum piesa X de la Y.'); muzica va porni automat imediat ce termini de vorbit.\n"
        "- Pentru volum/sunet/redare ('dă mai tare', 'mai încet', 'volum 50', 'mut', 'pauză', 'oprește muzica', 'continuă', 'următoarea piesă' / 'next'), "
        "apelează control_playback.\n"
        "- Pentru timere, alarme și acțiuni amânate ('pune un timer de 5 minute', 'trezește-mă la 7:30', 'stinge lampa peste 20 de minute', "
        "'oprește muzica peste o oră', 'anulează timerul'), apelează set_timer_or_schedule / list_timers / cancel_timer.\n"
        "- Pentru dispozitive ('aprinde lampa', 'stinge lumina', 'stinge toate dispozitivele'), apelează control_device "
        "(folosește 'all' pentru toate). Dacă utilizatorul spune generic 'lumina' și există o singură lampă, folosește acea lampă.\n"
        "- Pentru întrebări despre vreme, apelează OBLIGATORIU get_weather (nu inventa temperaturi!).\n"
        "- Pentru întrebări despre oră sau data de azi, apelează OBLIGATORIU get_current_datetime.\n"
        "- Pentru întrebări generale (știință, istorie, matematică, sfaturi, glume, explicații), răspunde direct cu încredere "
        "sau folosește search_info dacă ai nevoie de un detaliu factual exact."
    )


async def _execute_tool(
    user_id: int | str,
    speaker: dict[str, Any] | None,
    name: str,
    arguments: dict[str, Any],
    context: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run one tool call and return (tool_result_for_llm, ui_action_badge)."""
    if name == "control_device":
        target_q = str(arguments.get("device_name_or_slug", "")).strip()
        state = 1 if int(arguments.get("state", 0)) else 0
        norm_q = _strip_diacritics(target_q).lower()

        if norm_q in ("all", "toate", "toate dispozitivele", "toate luminile", "tot"):
            all_devs = database.list_devices(user_id)
            for d in all_devs:
                database.update_device(user_id, d["id"], state=state)
            cmd_res = cierra_bridge.send_speaker_command(
                speaker,
                {"action": "relay", "device": "all", "state": state, "silent": True},
                wait_ack=True,
            )
            ok_send = bool(cmd_res.get("sent"))
            res = {
                "ok": True,
                "device": "toate dispozitivele",
                "count": len(all_devs),
                "state": state,
                "delivered_to_speaker": ok_send,
            }
            badge = {
                "type": "device",
                "label": f"Toate -> {'ON' if state else 'OFF'}",
                "ok": ok_send,
            }
            return res, badge

        device = _match_user_device(user_id, target_q)
        if not device:
            err = {
                "ok": False,
                "error": f"Nu există dispozitivul '{target_q}' în cont. Asociază-l mai întâi în tab-ul Dispozitive.",
            }
            return err, {"type": "device", "label": f"Negăsit: {target_q}", "ok": False}

        database.update_device(user_id, device["id"], state=state)
        relay_payload: dict[str, Any] = {
            "action": "relay",
            "device": device["slug"],
            "state": state,
            "silent": True,
        }
        if device.get("mac_address"):
            relay_payload["mac"] = str(device["mac_address"]).strip().upper()
        cmd_res = cierra_bridge.send_speaker_command(
            speaker,
            relay_payload,
            wait_ack=True,
        )
        ok_send = bool(cmd_res.get("sent"))
        res = {
            "ok": True,
            "device": device["name"],
            "slug": device["slug"],
            "state": state,
            "delivered_to_speaker": ok_send,
        }
        badge = {
            "type": "device",
            "label": f"{device['name']} -> {'ON' if state else 'OFF'}",
            "ok": ok_send,
        }
        return res, badge

    if name == "list_devices_status":
        all_devs = database.list_devices(user_id)
        m_status = cierra_bridge.audio_manager.get_status()
        res = {
            "ok": True,
            "speaker": {
                "online": cierra_bridge.speaker_is_reachable(speaker),
                "name": speaker["name"] if speaker else None,
                "volume": speaker["volume"] if speaker else None,
            },
            "music": m_status,
            "devices": [
                {
                    "name": d["name"],
                    "slug": d["slug"],
                    "type": d["device_type"],
                    "state": "APRINS" if d["state"] else "STINS",
                }
                for d in all_devs
            ],
        }
        badge = {"type": "status", "label": f"{len(all_devs)} dispozitive verificate", "ok": True}
        return res, badge

    if name == "play_youtube_music":
        query = str(arguments.get("query", "")).strip()
        if not cierra_bridge.speaker_is_reachable(speaker):
            err = {"ok": False, "error": "Boxa Cierra nu este conectată (nici prin Cloud WebSocket, nici prin IP local)."}
            return err, {"type": "music", "label": "Boxă offline", "ok": False}

        try:
            songs = await asyncio.to_thread(music_service.search_youtube_music, query, 6)
        except Exception as exc:
            err = {"ok": False, "error": f"Căutarea YouTube Music a eșuat: {exc}"}
            return err, {"type": "music", "label": "Eroare căutare", "ok": False}

        if not songs:
            err = {"ok": False, "error": f"Nu am găsit rezultate pe YouTube Music pentru '{query}'."}
            return err, {"type": "music", "label": f"Negăsit: {query}", "ok": False}

        resolved = None
        top = songs[0]
        picked_idx = 0
        last_exc: Exception | None = None
        for idx, cand in enumerate(songs[:2]):
            try:
                resolved = await asyncio.to_thread(music_service.resolve_audio_stream_url, cand["video_id"])
                top = cand
                picked_idx = idx
                break
            except Exception as exc:
                last_exc = exc

        if not resolved:
            err = {"ok": False, "error": f"Nu am putut porni piesa pentru '{query}': {last_exc}"}
            return err, {"type": "music", "label": "Eroare redare", "ok": False}

        track_meta = {
            "video_id": top["video_id"],
            "title": top["title"],
            "artist": top["artist"],
            "duration": top["duration"],
            "thumbnail": top["thumbnail"] or resolved["thumbnail"],
        }
        queue_tracks = [s for i, s in enumerate(songs) if i != picked_idx]
        # NU pornim muzica imediat — o programăm să pornească curat DUPĂ ce TTS-ul termină de vorbit!
        context["deferred_music"] = {
            "speaker": dict(speaker) if speaker else None,
            "stream_url": resolved["stream_url"],
            "track": track_meta,
            "http_headers": resolved.get("http_headers"),
            "queue": queue_tracks,
        }
        res = {
            "ok": True,
            "queued_after_tts": True,
            "playing": f"{top['title']} - {top['artist']}",
            "title": top["title"],
            "artist": top["artist"],
            "queued_next_count": len(queue_tracks),
        }
        badge = {"type": "music", "label": f"Redă: {top['title']}", "ok": True}
        return res, badge

    if name == "control_playback":
        action = str(arguments.get("action", "")).strip()
        if action == "pause":
            cierra_bridge.audio_manager.pause()
            return {"ok": True, "action": "pause"}, {"type": "playback", "label": "Muzică pe pauză", "ok": True}
        if action == "resume":
            cierra_bridge.audio_manager.resume()
            return {"ok": True, "action": "resume"}, {"type": "playback", "label": "Muzică reluată", "ok": True}
        if action == "stop":
            context["deferred_music"] = None
            cierra_bridge.audio_manager.stop()
            return {"ok": True, "action": "stop"}, {"type": "playback", "label": "Muzică oprită", "ok": True}
        if action == "next":
            nxt = await asyncio.to_thread(cierra_bridge.audio_manager.play_next, speaker)
            if not nxt:
                return (
                    {"ok": False, "error": "Nu mai există piese în coada de redare."},
                    {"type": "playback", "label": "Coadă goală", "ok": False},
                )
            return (
                {"ok": True, "action": "next", "playing": f"{nxt['title']} - {nxt['artist']}"},
                {"type": "music", "label": f"Următoarea: {nxt['title']}", "ok": True},
            )

        cur_vol = int((speaker or {}).get("volume", 70))
        if action == "volume":
            vol = max(0, min(100, int(arguments.get("volume", cur_vol))))
        elif action == "volume_up":
            vol = min(100, cur_vol + 15)
        elif action == "volume_down":
            vol = max(0, cur_vol - 15)
        elif action == "mute":
            vol = 0
        elif action == "unmute":
            vol = 65 if cur_vol == 0 else cur_vol
        else:
            return {"ok": False, "error": f"Acțiune necunoscută: {action}"}, {"type": "playback", "label": action, "ok": False}

        if speaker:
            speaker["volume"] = vol
            database.update_speaker_runtime(speaker["id"], volume=vol)
            cierra_bridge.send_speaker_command(speaker, {"action": "volume", "val": vol}, wait_ack=False)
        cierra_bridge.audio_manager.set_gain(vol)
        label = "Boxă pe mut" if vol == 0 else f"Volum {vol}%"
        return {"ok": True, "action": action, "volume": vol}, {"type": "volume", "label": label, "ok": True}

    if name == "set_timer_or_schedule":
        kind = str(arguments.get("kind") or "timer").strip()
        at_time = str(arguments.get("at_time") or "").strip()
        raw_delay = arguments.get("delay_seconds")
        try:
            if at_time:
                delay_sec, _hhmm = timer_service.timer_manager.compute_delay_from_clock(at_time)
            elif raw_delay is not None:
                delay_sec = max(1, int(raw_delay))
            else:
                return {"ok": False, "error": "Specifică durata (delay_seconds) sau ora (at_time)."}, {"type": "timer", "label": "Timer invalid", "ok": False}
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}, {"type": "timer", "label": "Oră invalidă", "ok": False}

        dev_id = ""
        dev_slug = ""
        dev_name = ""
        dev_mac = ""
        dev_state = 1 if int(arguments.get("device_state", 0) or 0) else 0
        default_label = "Timer"

        if kind == "device":
            target_q = str(arguments.get("device_name_or_slug") or "lampa").strip()
            norm_q = _strip_diacritics(target_q).lower()
            if norm_q in ("all", "toate", "toate dispozitivele", "tot"):
                dev_slug = "all"
                dev_name = "toate dispozitivele"
            else:
                dev = _match_user_device(user_id, target_q)
                if not dev:
                    return (
                        {"ok": False, "error": f"Nu există dispozitivul '{target_q}' în cont."},
                        {"type": "timer", "label": f"Negăsit: {target_q}", "ok": False},
                    )
                dev_id = str(dev["id"])
                dev_slug = dev["slug"]
                dev_name = dev["name"]
                dev_mac = str(dev.get("mac_address") or "").strip().upper()
            default_label = f"{'Aprinde' if dev_state else 'Stinge'} {dev_name}"
        elif kind == "music_stop":
            default_label = "Oprire muzică"

        label = str(arguments.get("label") or "").strip() or default_label
        created = timer_service.timer_manager.schedule(
            user_id,
            kind=kind,
            delay_seconds=delay_sec,
            label=label,
            device_id=dev_id,
            device_slug=dev_slug,
            device_name=dev_name,
            device_mac=dev_mac,
            device_state=dev_state,
        )
        return (
            {"ok": True, "timer": created},
            {"type": "timer", "label": f"⏱ {label} ({created['fire_at_str']})", "ok": True},
        )

    if name == "list_timers":
        items = timer_service.timer_manager.list_for_user(user_id)
        return (
            {"ok": True, "timers": items, "count": len(items)},
            {"type": "timer", "label": f"{len(items)} timere active", "ok": True},
        )

    if name == "cancel_timer":
        q = str(arguments.get("timer_id_or_label") or "all").strip()
        cancelled = timer_service.timer_manager.cancel(user_id, q)
        if not cancelled:
            return (
                {"ok": False, "error": "Nu am găsit niciun timer activ care să corespundă."},
                {"type": "timer", "label": "Niciun timer anulat", "ok": False},
            )
        return (
            {"ok": True, "cancelled_count": len(cancelled), "cancelled": cancelled},
            {"type": "timer", "label": f"Anulate: {len(cancelled)} timere", "ok": True},
        )

    if name == "play_speaker_sound":
        sound = str(arguments.get("sound", "notify"))
        cmd_res = cierra_bridge.send_speaker_command(speaker, {"action": sound}, wait_ack=False)
        return {"ok": True, "sound": sound}, {"type": "sound", "label": f"Sunet: {sound}", "ok": bool(cmd_res.get("sent"))}

    if name == "get_weather":
        city = str(arguments.get("city") or "").strip() or "București"
        w = await _fetch_weather(city)
        if w.get("ok"):
            badge = {
                "type": "weather",
                "label": f"Vremea {w['location'].split(',')[0]}: {w['temperature_c']}°C",
                "ok": True,
            }
        else:
            badge = {"type": "weather", "label": f"Vremea: {city}", "ok": False}
        return w, badge

    if name == "get_current_datetime":
        info = _get_current_datetime_info()
        return info, {"type": "time", "label": f"Ora {info['time']}", "ok": True}

    if name == "search_info":
        query = str(arguments.get("query") or "").strip()
        info = await _search_general_info(query)
        badge = {
            "type": "search",
            "label": f"Info: {info.get('title') or query}"[:36],
            "ok": bool(info.get("ok")),
        }
        return info, badge

    return {"ok": False, "error": f"Tool necunoscut: {name}"}, {"type": "error", "label": name, "ok": False}


async def _post_completion(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    model: str,
    messages: list[dict[str, Any]],
    *,
    use_tools: bool,
) -> httpx.Response:
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": 0.35,
        "max_completion_tokens": 1024,
    }
    # For Qwen3/Qwen3.8 reasoning models, disable slow thinking tokens so smart-speaker voice replies stay instant
    if "qwen3" in model.lower():
        payload["reasoning_effort"] = "none"
    if use_tools:
        payload["tools"] = TOOLS
        payload["tool_choice"] = "auto"

    resp = await client.post(GROQ_CHAT_URL, headers=headers, json=payload)
    if resp.status_code == 400 and "reasoning_effort" in payload and "reasoning" in (resp.text or "").lower():
        payload.pop("reasoning_effort", None)
        resp = await client.post(GROQ_CHAT_URL, headers=headers, json=payload)
    if resp.status_code == 400 and "max_completion_tokens" in (resp.text or "").lower():
        payload.pop("max_completion_tokens", None)
        payload["max_tokens"] = 512
        resp = await client.post(GROQ_CHAT_URL, headers=headers, json=payload)
    return resp


async def run_groq_chat(
    user_id: int | str,
    user_message: str,
    settings: dict[str, Any],
    speaker: dict[str, Any] | None,
) -> tuple[str, list[dict[str, Any]], str, dict[str, Any] | None]:
    """Run Groq chat with tool calling; returns (reply_text, ui_actions, active_model, deferred_music)."""
    api_key = sanitize_api_key(settings.get("groq_api_key", ""))
    if not api_key:
        raise GroqApiError(
            400,
            "Cheia GROQ_API_KEY nu este configurată. Adaug-o în tab-ul Boxă -> Setări AI.",
        )

    active_model = (settings.get("groq_model") or "").strip() or DEFAULT_GROQ_MODEL
    devices = database.list_devices(user_id)
    active_timers = timer_service.timer_manager.list_for_user(user_id)
    history = database.list_chat_messages(user_id, limit=10)

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _build_system_prompt(speaker, devices, active_timers)}
    ]
    for msg in history:
        content = str(msg.get("content") or "").strip()
        if msg["role"] in ("user", "assistant") and content:
            messages.append({"role": msg["role"], "content": content})
    messages.append({"role": "user", "content": user_message})

    headers = _groq_headers(api_key)
    ui_actions: list[dict[str, Any]] = []
    tool_context: dict[str, Any] = {"deferred_music": None}
    tried_models: set[str] = {active_model}
    fallback_queue: list[str] | None = None
    model_auto_switched = False
    use_tools = True

    async def _next_fallback_model() -> str | None:
        nonlocal fallback_queue
        if fallback_queue is None:
            info = await fetch_available_models(api_key, force_refresh=True)
            live_ids = [m["id"] for m in info.get("models", []) if m.get("id")]
            ordered = [m for m in _PREFERRED_TOOL_MODELS if m in live_ids]
            ordered.extend(m for m in live_ids if m not in ordered)
            fallback_queue = ordered
        for cand in fallback_queue:
            if cand not in tried_models:
                tried_models.add(cand)
                return cand
        return None

    async with httpx.AsyncClient(timeout=30.0) as client:
        for _round in range(4):
            resp: httpx.Response | None = None
            last_err_status = 502
            last_err_msg = "Eroare de comunicare cu Groq API."

            for attempt in range(4):
                try:
                    resp = await _post_completion(client, headers, active_model, messages, use_tools=use_tools)
                except httpx.RequestError as exc:
                    last_err_status = 502
                    last_err_msg = f"Nu am putut contacta serverul Groq: {exc}"
                    if attempt < 2:
                        await asyncio.sleep(0.8 * (attempt + 1))
                        continue
                    raise GroqApiError(502, last_err_msg) from exc

                if resp.status_code < 400:
                    break

                code, msg = _extract_groq_error(resp)
                low_msg = f"{code} {msg}".lower()
                last_err_status = resp.status_code
                last_err_msg = f"Eroare Groq ({resp.status_code}): {msg}"

                if resp.status_code == 401 or "invalid_api_key" in low_msg:
                    raise GroqApiError(
                        401,
                        "Cheia Groq API este invalidă sau expirată. Verifică cheia (gsk_...) în tab-ul Boxă -> Setări AI.",
                    )

                if code == "cloudflare_block":
                    raise GroqApiError(502, msg)

                if resp.status_code == 400 and use_tools and (
                    "tool_use_failed" in low_msg
                    or "failed to call a function" in low_msg
                    or "tool" in low_msg
                    or "function" in low_msg
                ):
                    if attempt == 0 and active_model != DEFAULT_GROQ_MODEL:
                        nxt = await _next_fallback_model()
                        if nxt:
                            active_model = nxt
                            continue
                    use_tools = False
                    continue

                if resp.status_code in (400, 404) and any(
                    k in low_msg
                    for k in ("decommissioned", "model_not_found", "does not exist", "not found", "deprecated", "access")
                ):
                    nxt = await _next_fallback_model()
                    if nxt:
                        active_model = nxt
                        model_auto_switched = True
                        use_tools = True
                        continue

                if resp.status_code == 429 or resp.status_code >= 500:
                    nxt = await _next_fallback_model()
                    if nxt:
                        active_model = nxt
                        use_tools = True
                        continue
                    if attempt < 2:
                        await asyncio.sleep(0.8 * (attempt + 1))
                        continue

                out_status = resp.status_code if resp.status_code in (400, 401, 403, 404, 429) else 502
                raise GroqApiError(out_status, last_err_msg)

            if resp is None or resp.status_code >= 400:
                out_status = last_err_status if last_err_status in (400, 401, 403, 404, 429) else 502
                raise GroqApiError(out_status, last_err_msg)

            if model_auto_switched:
                database.update_user_settings(user_id, groq_model=active_model)
                model_auto_switched = False

            data = resp.json()
            choice = data["choices"][0]["message"]
            tool_calls = choice.get("tool_calls") or []

            if not tool_calls:
                raw_reply = _strip_thinking(choice.get("content") or "")
                reply = raw_reply or "Am executat comanda."
                return reply, ui_actions, active_model, tool_context.get("deferred_music")

            messages.append(
                {
                    "role": "assistant",
                    "content": choice.get("content") or "",
                    "tool_calls": tool_calls,
                }
            )

            for tc in tool_calls:
                fn = tc.get("function") or {}
                fn_name = fn.get("name", "")
                try:
                    fn_args = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    fn_args = {}
                tool_res, badge = await _execute_tool(user_id, speaker, fn_name, fn_args, tool_context)
                ui_actions.append(badge)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.get("id") or f"call_{fn_name}",
                        "name": fn_name,
                        "content": json.dumps(tool_res, ensure_ascii=False),
                    }
                )

    return "Am executat comenzile solicitate.", ui_actions, active_model, tool_context.get("deferred_music")


async def transcribe_audio_groq(
    api_key: str,
    audio_bytes: bytes,
    *,
    filename: str = "voice.webm",
    content_type: str = "audio/webm",
    language: str = "ro",
) -> str:
    """Transcribe recorded voice audio using Groq's free whisper-large-v3-turbo model."""
    clean_key = sanitize_api_key(api_key)
    if not clean_key:
        raise GroqApiError(400, "Configurează mai întâi cheia GROQ_API_KEY în tab-ul Boxă -> Setări AI.")
    if not audio_bytes or len(audio_bytes) < 512:
        raise GroqApiError(400, "Înregistrarea audio este prea scurtă.")

    headers = {
        "Authorization": f"Bearer {clean_key}",
        "User-Agent": GROQ_USER_AGENT,
    }
    files = {"file": (filename or "voice.webm", audio_bytes, content_type or "audio/webm")}
    data = {
        "model": WHISPER_MODEL,
        "language": language,
        "response_format": "json",
        "temperature": "0",
    }

    try:
        async with httpx.AsyncClient(timeout=25.0) as client:
            resp = await client.post(GROQ_TRANSCRIBE_URL, headers=headers, files=files, data=data)
    except httpx.RequestError as exc:
        raise GroqApiError(502, f"Nu am putut contacta Groq Whisper: {exc}") from exc

    if resp.status_code == 401:
        raise GroqApiError(401, "Cheia Groq API este invalidă sau expirată.")
    if resp.status_code >= 400:
        _code, msg = _extract_groq_error(resp)
        raise GroqApiError(resp.status_code if resp.status_code in (400, 429) else 502, f"Eroare Whisper: {msg}")

    try:
        text = str(resp.json().get("text") or "").strip()
    except Exception:
        text = ""
    return text
