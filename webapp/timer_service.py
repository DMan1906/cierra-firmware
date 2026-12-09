"""Asyncio timers, alarms, sleep timers, and delayed smart-home device actions."""

from __future__ import annotations

import asyncio
import datetime as dt
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

import cierra_bridge
import database
import tts_service

try:
    from zoneinfo import ZoneInfo
except Exception:
    ZoneInfo = None  # type: ignore[assignment]


def _now_bucharest() -> dt.datetime:
    if ZoneInfo is not None:
        try:
            return dt.datetime.now(ZoneInfo("Europe/Bucharest"))
        except Exception:
            pass
    try:
        return dt.datetime.now().astimezone()
    except Exception:
        return dt.datetime.now(dt.timezone(dt.timedelta(hours=2)))


@dataclass
class ScheduledTimer:
    id: str
    user_id: str
    kind: str  # "timer" | "device" | "music_stop"
    label: str
    fire_at: float
    fire_at_str: str
    device_id: str = ""
    device_slug: str = ""
    device_name: str = ""
    device_mac: str = ""
    device_state: int = 0
    task: asyncio.Task[Any] | None = field(default=None, repr=False)

    def to_public(self) -> dict[str, Any]:
        rem = max(0, int(round(self.fire_at - time.time())))
        return {
            "id": self.id,
            "kind": self.kind,
            "label": self.label,
            "remaining_sec": rem,
            "fire_at": self.fire_at,
            "fire_at_str": self.fire_at_str,
            "device_slug": self.device_slug,
            "device_name": self.device_name,
            "device_state": self.device_state,
        }


class TimerManager:
    def __init__(self) -> None:
        self._timers: dict[str, ScheduledTimer] = {}

    def compute_delay_from_clock(self, at_time: str) -> tuple[int, str]:
        """Compute seconds until next occurrence of HH:MM (Bucharest time)."""
        raw = (at_time or "").strip()
        parts = raw.replace(".", ":").split(":")
        if len(parts) < 2:
            raise ValueError(f"Ora '{at_time}' trebuie să fie în formatul HH:MM (ex. 07:30).")
        hour = int(parts[0])
        minute = int(parts[1])
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError(f"Ora '{at_time}' este invalidă.")
        now = _now_bucharest()
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target = target + dt.timedelta(days=1)
        delay = max(1, int(round((target - now).total_seconds())))
        return delay, target.strftime("%H:%M")

    def schedule(
        self,
        user_id: int | str,
        *,
        kind: str,
        delay_seconds: int,
        label: str,
        device_id: str = "",
        device_slug: str = "",
        device_name: str = "",
        device_mac: str = "",
        device_state: int = 0,
    ) -> dict[str, Any]:
        delay = max(1, min(86400, int(delay_seconds)))
        now_dt = _now_bucharest()
        fire_dt = now_dt + dt.timedelta(seconds=delay)
        tid = f"tm_{secrets.token_hex(4)}"
        uid = str(user_id)

        item = ScheduledTimer(
            id=tid,
            user_id=uid,
            kind=kind,
            label=label.strip() or "Timer",
            fire_at=time.time() + delay,
            fire_at_str=fire_dt.strftime("%H:%M:%S" if delay < 120 else "%H:%M"),
            device_id=str(device_id or ""),
            device_slug=device_slug,
            device_name=device_name,
            device_mac=device_mac,
            device_state=1 if device_state else 0,
        )

        loop = asyncio.get_running_loop()
        item.task = loop.create_task(self._run_timer(item, delay, user_id))
        self._timers[tid] = item
        return item.to_public()

    async def _run_timer(self, item: ScheduledTimer, delay: int, raw_user_id: int | str) -> None:
        try:
            await asyncio.sleep(delay)
            await self._execute_expired(item, raw_user_id)
        except asyncio.CancelledError:
            pass
        finally:
            self._timers.pop(item.id, None)

    async def _execute_expired(self, item: ScheduledTimer, user_id: int | str) -> None:
        speaker = database.get_primary_speaker(user_id)
        settings = database.get_user_settings(user_id)

        if item.kind == "music_stop":
            cierra_bridge.audio_manager.stop()
            try:
                database.add_chat_message(
                    user_id,
                    "assistant",
                    f"Sleep timer activat: am oprit muzica ({item.label}).",
                    actions=[{"type": "timer", "label": f"Sleep timer: {item.label}", "ok": True}],
                )
            except Exception:
                pass
            return

        if item.kind == "device":
            if item.device_slug == "all":
                for dev in database.list_devices(user_id):
                    database.update_device(user_id, dev["id"], state=item.device_state)
            elif item.device_id:
                database.update_device(user_id, item.device_id, state=item.device_state)

            payload: dict[str, Any] = {
                "action": "relay",
                "device": item.device_slug or "lampa",
                "state": item.device_state,
                "silent": True,
            }
            if item.device_mac:
                payload["mac"] = item.device_mac
            await asyncio.to_thread(cierra_bridge.send_speaker_command, speaker, payload, wait_ack=False)

            state_word = "aprins" if item.device_state else "stins"
            target_label = item.device_name or item.device_slug or "dispozitivul"
            try:
                database.add_chat_message(
                    user_id,
                    "assistant",
                    f"Programare executată: am {state_word} {target_label}.",
                    actions=[{"type": "timer", "label": f"{target_label} -> {'ON' if item.device_state else 'OFF'}", "ok": True}],
                )
            except Exception:
                pass
            return

        # Implicit: timer / alarmă vocală
        if cierra_bridge.speaker_is_reachable(speaker):
            await asyncio.to_thread(
                cierra_bridge.send_speaker_command,
                speaker,
                {"action": "alert"},
                wait_ack=False,
            )
            await asyncio.sleep(0.75)

        announcement = f"Atenție, a expirat timerul: {item.label}."
        clip_id = ""
        if settings.get("tts_enabled", True) and cierra_bridge.speaker_is_reachable(speaker):
            try:
                clip_id, _mp3, pcm_bytes = await tts_service.synthesize_tts(
                    announcement, voice=settings.get("tts_voice", "ro-RO-AlinaNeural")
                )
                if pcm_bytes:
                    cierra_bridge.audio_manager.stream_tts_pcm(speaker, pcm_bytes)
            except Exception:
                pass
        try:
            database.add_chat_message(
                user_id,
                "assistant",
                announcement,
                actions=[{"type": "timer", "label": f"Expirat: {item.label}", "ok": True}],
                tts_clip_id=clip_id,
            )
        except Exception:
            pass

    def list_for_user(self, user_id: int | str) -> list[dict[str, Any]]:
        uid = str(user_id)
        now = time.time()
        items = [t.to_public() for t in self._timers.values() if t.user_id == uid and t.fire_at > now - 2]
        items.sort(key=lambda x: x["fire_at"])
        return items

    def cancel(self, user_id: int | str, timer_id_or_label: str) -> list[dict[str, Any]]:
        uid = str(user_id)
        q = (timer_id_or_label or "").strip().lower()
        cancelled: list[dict[str, Any]] = []
        for tid, item in list(self._timers.items()):
            if item.user_id != uid:
                continue
            match = (
                q in ("all", "toate", "tot", "*")
                or tid.lower() == q
                or (q and q in item.label.lower())
            )
            if match:
                if item.task and not item.task.done():
                    item.task.cancel()
                self._timers.pop(tid, None)
                cancelled.append(item.to_public())
        return cancelled


timer_manager = TimerManager()
