"""Groq LLM chatbot with smart-home tool calling for Cierra speaker & XIAO C6 accessory devices."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx

import cierra_bridge
import database
import music_service

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"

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


def _build_system_prompt(speaker: dict[str, Any] | None, devices: list[dict[str, Any]]) -> str:
    if speaker:
        sp_desc = (
            f"Boxa Cierra conectată: '{speaker['name']}' (UUID={speaker['uuid']}, "
            f"IP={speaker['ip'] or 'necunoscut'}, volum={speaker['volume']}%)."
        )
    else:
        sp_desc = "Utilizatorul nu a conectat încă o boxă Cierra prin UUID."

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
        "- Când utilizatorul cere să aprindă/stingă o lumină, lampă sau priză, apelează control_device alegând dispozitivul cel mai potrivit din listă.\n"
        "- Dacă utilizatorul spune generic 'lumina' și există o singură lampă, folosește acea lampă.\n"
        "- Când cere muzică, apelează play_youtube_music.\n"
        "- Când cere pauză, stop sau schimbare de volum, apelează control_playback."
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


async def run_groq_chat(
    user_id: int,
    user_message: str,
    settings: dict[str, Any],
    speaker: dict[str, Any] | None,
) -> tuple[str, list[dict[str, Any]]]:
    api_key = settings.get("groq_api_key", "").strip()
    if not api_key:
        raise ValueError(
            "Cheia GROQ_API_KEY nu este configurată. Adaug-o în tab-ul Boxă -> Setări AI sau în webapp/.env."
        )

    model = settings.get("groq_model") or "llama-3.3-70b-versatile"
    devices = database.list_devices(user_id)
    history = database.list_chat_messages(user_id, limit=12)

    messages: list[dict[str, Any]] = [{"role": "system", "content": _build_system_prompt(speaker, devices)}]
    for msg in history:
        if msg["role"] in ("user", "assistant"):
            messages.append({"role": msg["role"], "content": msg["content"]})
    messages.append({"role": "user", "content": user_message})

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    ui_actions: list[dict[str, Any]] = []

    async with httpx.AsyncClient(timeout=30.0) as client:
        for _round in range(3):
            payload = {
                "model": model,
                "messages": messages,
                "tools": TOOLS,
                "tool_choice": "auto",
                "temperature": 0.4,
                "max_tokens": 300,
            }
            resp = await client.post(GROQ_URL, headers=headers, json=payload)
            if resp.status_code >= 400:
                detail = resp.text[:300]
                raise RuntimeError(f"Eroare Groq API ({resp.status_code}): {detail}")

            data = resp.json()
            choice = data["choices"][0]["message"]
            tool_calls = choice.get("tool_calls") or []

            if not tool_calls:
                reply = (choice.get("content") or "").strip() or "Am executat comanda."
                return reply, ui_actions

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
                        "tool_call_id": tc.get("id", ""),
                        "name": fn_name,
                        "content": json.dumps(tool_res, ensure_ascii=False),
                    }
                )

    return "Am executat comenzile solicitate.", ui_actions
