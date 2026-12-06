"""Groq LLM chatbot with dynamic free-model discovery, automatic failover, and smart-home tool calling."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from typing import Any

import httpx

import cierra_bridge
import database
import music_service

GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODELS_URL = "https://api.groq.com/openai/v1/models"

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

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "control_device",
            "description": (
                "Controlează un dispozitiv anexă din casa utilizatorului (ex: lampă, priză, releu XIAO ESP32-C6) "
                "prin boxa Cierra (S3 -> UART -> C6 -> ESP-NOW)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "device_name_or_slug": {
                        "type": "string",
                        "description": "Numele sau slug-ul dispozitivului înregistrat (ex: 'lampa', 'Lampa Birou').",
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
            "name": "play_youtube_music",
            "description": "Caută o melodie sau un artist pe YouTube Music și pornește redarea direct pe boxa Cierra.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Numele melodiei, artistului sau genului muzical de căutat.",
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
            "description": "Controlează redarea audio sau volumul boxei Cierra.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["pause", "resume", "stop", "volume"],
                        "description": "Acțiunea de control audio.",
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
            "name": "play_speaker_sound",
            "description": "Redă un sunet intern pe boxa Cierra (test_audio, notify sau alert).",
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
    # Remove any accidental embedded CR/LF or invisible whitespace
    key = re.sub(r"\s+", "", key)
    return key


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
    # Handle truncated unclosed <think>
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
    # Newest models first by `created` timestamp so newly released free Groq models always appear at top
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


def _build_system_prompt(speaker: dict[str, Any] | None, devices: list[dict[str, Any]]) -> str:
    if speaker:
        sp_desc = (
            f"Boxa Cierra conectată: '{speaker['name']}' (UUID={speaker['uuid']}, "
            f"IP={speaker['ip'] or 'Cloud WS'}, volum={speaker['volume']}%)."
        )
    else:
        sp_desc = "Utilizatorul nu a conectat încă o boxă Cierra."

    if devices:
        dev_lines = "\n".join(
            f"- {d['name']} (slug='{d['slug']}', tip='{d['device_type']}', stare={'APRINS' if d['state'] else 'STINS'})"
            for d in devices
        )
    else:
        dev_lines = "(Niciun dispozitiv anexă înregistrat încă.)"

    return (
        "Ești Cierra, asistenta vocală inteligentă a unei boxe smart home.\n"
        "Răspunde întotdeauna în limba română, natural, clar și concis (1-2 propoziții scurte, potrivite pentru citire TTS).\n"
        "Nu folosi markdown, liste cu buline sau emoji în răspunsul final, fiindcă răspunsul este citit cu voce tare pe boxă.\n\n"
        f"{sp_desc}\n"
        "Dispozitive anexe înregistrate în cont (recunoscute de boxă prin ESP-NOW):\n"
        f"{dev_lines}\n\n"
        "Reguli:\n"
        "- Apelează funcțiile disponibile (tools) DOAR când utilizatorul cere explicit o acțiune (aprinde/stinge dispozitive, redare muzică, volum/pauză/stop, sunet de test).\n"
        "- Pentru întrebări generale sau conversație normală, răspunde direct în text fără să apelezi nicio funcție.\n"
        "- Dacă utilizatorul spune generic 'lumina' și există o singură lampă, folosește acea lampă."
    )


async def _execute_tool(
    user_id: int,
    speaker: dict[str, Any] | None,
    name: str,
    arguments: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run one tool call and return (tool_result_for_llm, ui_action_badge)."""
    if name == "control_device":
        target_q = str(arguments.get("device_name_or_slug", "")).strip()
        state = 1 if int(arguments.get("state", 0)) else 0
        device = database.find_device_by_slug_or_name(user_id, target_q)
        if not device:
            all_devs = database.list_devices(user_id)
            if len(all_devs) == 1:
                device = all_devs[0]

        if not device:
            err = {"ok": False, "error": f"Nu există dispozitivul '{target_q}' în cont."}
            return err, {"type": "device", "label": f"Negasit: {target_q}", "ok": False}

        database.update_device(user_id, device["id"], state=state)
        cmd_res = cierra_bridge.send_speaker_command(
            speaker,
            {"action": "relay", "device": device["slug"], "state": state, "silent": True},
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

    if name == "play_youtube_music":
        query = str(arguments.get("query", "")).strip()
        if not cierra_bridge.speaker_is_reachable(speaker):
            err = {"ok": False, "error": "Boxa Cierra nu este conectată (nici prin Cloud WebSocket, nici prin IP local)."}
            return err, {"type": "music", "label": "Boxă offline", "ok": False}

        songs = await asyncio.to_thread(music_service.search_youtube_music, query, 3)
        if not songs:
            err = {"ok": False, "error": f"Nu am găsit rezultate pe YouTube Music pentru '{query}'."}
            return err, {"type": "music", "label": f"Negasit: {query}", "ok": False}

        top = songs[0]
        resolved = await asyncio.to_thread(music_service.resolve_audio_stream_url, top["video_id"])
        track_meta = {
            "video_id": top["video_id"],
            "title": top["title"],
            "artist": top["artist"],
            "duration": top["duration"],
            "thumbnail": top["thumbnail"] or resolved["thumbnail"],
        }
        cierra_bridge.audio_manager.play_url(
            speaker,
            resolved["stream_url"],
            track_meta,
            http_headers=resolved.get("http_headers"),
        )
        res = {"ok": True, "playing": f"{top['title']} - {top['artist']}"}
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
            cierra_bridge.audio_manager.stop()
            return {"ok": True, "action": "stop"}, {"type": "playback", "label": "Muzică oprită", "ok": True}
        if action == "volume":
            vol = max(0, min(100, int(arguments.get("volume", 70))))
            if speaker:
                database.update_speaker_runtime(speaker["id"], volume=vol)
                cierra_bridge.send_speaker_command(speaker, {"action": "volume", "val": vol}, wait_ack=False)
            cierra_bridge.audio_manager.set_gain(vol)
            return {"ok": True, "volume": vol}, {"type": "volume", "label": f"Volum {vol}%", "ok": True}

    if name == "play_speaker_sound":
        sound = str(arguments.get("sound", "notify"))
        cmd_res = cierra_bridge.send_speaker_command(speaker, {"action": sound}, wait_ack=False)
        return {"ok": True, "sound": sound}, {"type": "sound", "label": f"Sunet: {sound}", "ok": bool(cmd_res.get("sent"))}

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
        "temperature": 0.3,
        "max_completion_tokens": 1024,
    }
    # For Qwen3/Qwen3.8 reasoning models, disable slow thinking tokens so smart-speaker voice replies stay instant
    if "qwen3" in model.lower():
        payload["reasoning_effort"] = "none"
    if use_tools:
        payload["tools"] = TOOLS
        payload["tool_choice"] = "auto"

    resp = await client.post(GROQ_CHAT_URL, headers=headers, json=payload)
    # Fallback if a specific model rejects reasoning_effort
    if resp.status_code == 400 and "reasoning_effort" in payload and "reasoning" in (resp.text or "").lower():
        payload.pop("reasoning_effort", None)
        resp = await client.post(GROQ_CHAT_URL, headers=headers, json=payload)
    # Fallback for older OpenAI-compatible models that reject max_completion_tokens
    if resp.status_code == 400 and "max_completion_tokens" in (resp.text or "").lower():
        payload.pop("max_completion_tokens", None)
        payload["max_tokens"] = 512
        resp = await client.post(GROQ_CHAT_URL, headers=headers, json=payload)
    return resp


async def run_groq_chat(
    user_id: int,
    user_message: str,
    settings: dict[str, Any],
    speaker: dict[str, Any] | None,
) -> tuple[str, list[dict[str, Any]], str]:
    api_key = sanitize_api_key(settings.get("groq_api_key", ""))
    if not api_key:
        raise GroqApiError(
            400,
            "Cheia GROQ_API_KEY nu este configurată. Adaug-o în tab-ul Boxă -> Setări AI.",
        )

    active_model = (settings.get("groq_model") or "").strip() or DEFAULT_GROQ_MODEL
    devices = database.list_devices(user_id)
    history = database.list_chat_messages(user_id, limit=10)

    messages: list[dict[str, Any]] = [{"role": "system", "content": _build_system_prompt(speaker, devices)}]
    for msg in history:
        content = str(msg.get("content") or "").strip()
        if msg["role"] in ("user", "assistant") and content:
            messages.append({"role": msg["role"], "content": content})
    messages.append({"role": "user", "content": user_message})

    headers = _groq_headers(api_key)
    ui_actions: list[dict[str, Any]] = []
    tried_models: set[str] = {active_model}
    fallback_queue: list[str] | None = None
    model_auto_switched = False
    use_tools = True

    async def _next_fallback_model() -> str | None:
        nonlocal fallback_queue
        if fallback_queue is None:
            info = await fetch_available_models(api_key, force_refresh=True)
            live_ids = [m["id"] for m in info.get("models", []) if m.get("id")]
            # Put preferred tool-capable live models first, then remaining newest live models
            ordered = [m for m in _PREFERRED_TOOL_MODELS if m in live_ids]
            ordered.extend(m for m in live_ids if m not in ordered)
            fallback_queue = ordered
        for cand in fallback_queue:
            if cand not in tried_models:
                tried_models.add(cand)
                return cand
        return None

    async with httpx.AsyncClient(timeout=30.0) as client:
        for _round in range(3):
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

                # 1. Authentication error -> fail immediately with clear 401
                if resp.status_code == 401 or "invalid_api_key" in low_msg:
                    raise GroqApiError(
                        401,
                        "Cheia Groq API este invalidă sau expirată. Verifică cheia (gsk_...) în tab-ul Boxă -> Setări AI.",
                    )

                # 2. Cloudflare block -> clear diagnostic
                if code == "cloudflare_block":
                    raise GroqApiError(502, msg)

                # 3. Tool-calling quirk on Groq (very common 400 tool_use_failed):
                #    try a more reliable tool model once, then retry without tools so chat never fails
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

                # 4. Decommissioned / missing / unsupported model -> switch to latest live active model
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

                # 5. Rate limit (429) or transient Groq 5xx -> retry / switch to another free model
                if resp.status_code == 429 or resp.status_code >= 500:
                    nxt = await _next_fallback_model()
                    if nxt:
                        active_model = nxt
                        use_tools = True
                        continue
                    if attempt < 2:
                        await asyncio.sleep(0.8 * (attempt + 1))
                        continue

                # Unrecoverable 4xx error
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
                return reply, ui_actions, active_model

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
                tool_res, badge = await _execute_tool(user_id, speaker, fn_name, fn_args)
                ui_actions.append(badge)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.get("id") or f"call_{fn_name}",
                        "name": fn_name,
                        "content": json.dumps(tool_res, ensure_ascii=False),
                    }
                )

    return "Am executat comenzile solicitate.", ui_actions, active_model
