"""Cloud WebSocket hub, LAN UDP/MQTT bridge, and real-time 24 kHz audio streaming for Cierra S3."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import numpy as np
from fastapi import WebSocket

try:
    import imageio_ffmpeg
except Exception:
    imageio_ffmpeg = None

try:
    import paho.mqtt.publish as mqtt_publish
except Exception:
    mqtt_publish = None

AUDIO_SAMPLE_RATE = 24000
AUDIO_CHANNELS = 2
CHUNK_BYTES = 1024        # 256 stereo 16-bit frames (~10.67 ms) per LAN UDP datagram
WS_CHUNK_BYTES = 4096     # 1024 stereo 16-bit frames (~42.67 ms) per Cloud WebSocket frame
WS_MUSIC_PREROLL = 114688 # ~1.2 s pre-buffer blând pentru muzică YouTube prin Cloud WebSocket
WS_TTS_PREROLL = 786432   # ~8 s (mono: ~16 s) — tot răspunsul TTS intră complet în PSRAM-ul de 1 MB înainte de redare
DISCOVER_REQ = b"CIERRA_DISCOVER"


def resolve_ffmpeg_exe() -> str:
    """Prefer system ffmpeg (installed via Nixpacks on Linux), fall back to imageio-ffmpeg on Windows."""
    sys_ffmpeg = shutil.which("ffmpeg")
    if sys_ffmpeg:
        return sys_ffmpeg
    if imageio_ffmpeg is not None:
        return imageio_ffmpeg.get_ffmpeg_exe()
    raise RuntimeError("FFmpeg nu este instalat (pe Dokploy/Nixpacks este furnizat automat via nixpacks.toml).")


def get_lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def _broadcast_targets() -> list[str]:
    targets = []
    lan_ip = get_lan_ip()
    parts = lan_ip.split(".")
    if len(parts) == 4 and lan_ip != "127.0.0.1":
        targets.append(f"{parts[0]}.{parts[1]}.{parts[2]}.255")
    if "255.255.255.255" not in targets:
        targets.append("255.255.255.255")
    return targets


@dataclass
class SpeakerConnection:
    uuid: str
    ws: WebSocket
    loop: asyncio.AbstractEventLoop
    ip: str = ""
    volume: int = 100
    c6_online: bool = False
    tts_mono: bool = False
    adpcm: bool = False
    fw_version: str = ""
    c6_fw_version: str = ""
    buf_ms: int = 0
    buf_updated_at: float = 0.0
    connected_at: float = field(default_factory=time.time)
    last_ack: dict[str, Any] | None = None
    ack_event: threading.Event = field(default_factory=threading.Event)


class SpeakerWsHub:
    """Tracks outbound persistent WebSocket connections initiated by XIAO ESP32-S3 speakers."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._conns: dict[str, SpeakerConnection] = {}
        self._discovered_nodes: dict[str, dict[str, dict[str, Any]]] = {}
        self._ota_status: dict[str, dict[str, Any]] = {}
        self._last_fw: dict[str, dict[str, str]] = {}

    def register(self, uuid_str: str, ws: WebSocket, loop: asyncio.AbstractEventLoop, ip: str = "") -> SpeakerConnection:
        key = uuid_str.strip().lower()
        conn = SpeakerConnection(uuid=key, ws=ws, loop=loop, ip=ip)
        with self._lock:
            self._conns[key] = conn
        return conn

    def unregister(self, uuid_str: str, ws: WebSocket) -> None:
        key = uuid_str.strip().lower()
        with self._lock:
            cur = self._conns.get(key)
            if cur is not None and cur.ws is ws:
                del self._conns[key]

    def get(self, uuid_str: str | None) -> SpeakerConnection | None:
        if not uuid_str:
            return None
        with self._lock:
            return self._conns.get(uuid_str.strip().lower())

    def is_connected(self, uuid_str: str | None) -> bool:
        return self.get(uuid_str) is not None

    def update_meta(
        self,
        uuid_str: str,
        *,
        ip: str | None = None,
        volume: int | None = None,
        c6_online: bool | None = None,
        tts_mono: bool | None = None,
        adpcm: bool | None = None,
        fw_version: str | None = None,
        c6_fw_version: str | None = None,
    ) -> None:
        key = uuid_str.strip().lower()
        conn = self.get(key)
        with self._lock:
            if fw_version or c6_fw_version:
                fw_rec = self._last_fw.setdefault(key, {"s3": "", "c6": ""})
                if fw_version:
                    fw_rec["s3"] = str(fw_version).strip()
                if c6_fw_version:
                    fw_rec["c6"] = str(c6_fw_version).strip()
            if not conn:
                return
            if ip:
                conn.ip = ip
            if volume is not None:
                conn.volume = volume
            if c6_online is not None:
                conn.c6_online = c6_online
            if tts_mono is not None:
                conn.tts_mono = tts_mono
            if adpcm is not None:
                conn.adpcm = adpcm
            if fw_version:
                conn.fw_version = str(fw_version).strip()
            if c6_fw_version:
                conn.c6_fw_version = str(c6_fw_version).strip()

    def update_ota_status(
        self,
        uuid_str: str,
        *,
        target: str,
        status: str,
        pct: int = 0,
        version: str = "",
        msg: str = "",
    ) -> None:
        key = uuid_str.strip().lower()
        with self._lock:
            self._ota_status[key] = {
                "target": (target or "s3").strip().lower(),
                "status": (status or "").strip().lower(),
                "pct": max(0, min(100, int(pct))),
                "version": str(version or "").strip(),
                "msg": str(msg or "").strip(),
                "updated_at": time.time(),
            }

    def get_live_meta(self, uuid_str: str | None) -> dict[str, Any]:
        if not uuid_str:
            return {
                "cloud_connected": False,
                "c6_online": False,
                "fw_version": "",
                "c6_fw_version": "",
                "ota_status": None,
            }
        key = uuid_str.strip().lower()
        now = time.time()
        with self._lock:
            conn = self._conns.get(key)
            fw_rec = self._last_fw.get(key) or {}
            ota = self._ota_status.get(key)
            if ota and (now - float(ota.get("updated_at") or 0)) > 180.0:
                ota = None
            return {
                "cloud_connected": conn is not None,
                "c6_online": bool(conn.c6_online) if conn else False,
                "fw_version": (conn.fw_version if conn and conn.fw_version else fw_rec.get("s3", "")),
                "c6_fw_version": (conn.c6_fw_version if conn and conn.c6_fw_version else fw_rec.get("c6", "")),
                "ota_status": dict(ota) if ota else None,
            }

    def update_buffer_ms(self, uuid_str: str, buf_ms: int) -> None:
        conn = self.get(uuid_str)
        if not conn:
            return
        with self._lock:
            conn.buf_ms = max(0, int(buf_ms))
            conn.buf_updated_at = time.monotonic()

    def notify_ack(self, uuid_str: str, ack_payload: dict[str, Any]) -> None:
        conn = self.get(uuid_str)
        if not conn:
            return
        conn.last_ack = ack_payload
        conn.ack_event.set()

    def record_discovered_node(
        self,
        speaker_uuid: str,
        mac: str,
        slug: str,
        state: int = 0,
        event: str = "announce",
    ) -> None:
        key = speaker_uuid.strip().lower()
        clean_mac = (mac or "").strip().upper()
        clean_slug = (slug or "lampa").strip() or "lampa"
        node_key = clean_mac or f"slug:{clean_slug.lower()}"
        with self._lock:
            bucket = self._discovered_nodes.setdefault(key, {})
            bucket[node_key] = {
                "mac": clean_mac,
                "slug": clean_slug,
                "state": 1 if state else 0,
                "event": event,
                "last_seen": time.time(),
            }

    def list_discovered_nodes(self, speaker_uuid: str | None, max_age_sec: float = 25.0) -> list[dict[str, Any]]:
        if not speaker_uuid:
            return []
        key = speaker_uuid.strip().lower()
        now = time.time()
        with self._lock:
            bucket = self._discovered_nodes.get(key) or {}
            fresh = [
                dict(node)
                for node in bucket.values()
                if (now - float(node.get("last_seen") or 0)) <= max_age_sec
            ]
        fresh.sort(key=lambda n: float(n.get("last_seen") or 0), reverse=True)
        return fresh

    def list_connected(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {
                    "uuid": c.uuid,
                    "ip": c.ip or "cloud-ws",
                    "audio_port": 4444,
                    "cmd_port": 4445,
                    "volume": c.volume,
                    "c6_online": c.c6_online,
                    "transport": "cloud_ws",
                }
                for c in self._conns.values()
            ]

    def send_text_sync(self, uuid_str: str, text: str, timeout: float = 1.0) -> bool:
        conn = self.get(uuid_str)
        if not conn:
            return False
        try:
            fut = asyncio.run_coroutine_threadsafe(conn.ws.send_text(text), conn.loop)
            fut.result(timeout=timeout)
            return True
        except Exception:
            return False

    def send_bytes_sync(self, uuid_str: str, data: bytes, timeout: float = 2.0) -> bool:
        conn = self.get(uuid_str)
        if not conn:
            return False
        try:
            fut = asyncio.run_coroutine_threadsafe(conn.ws.send_bytes(data), conn.loop)
            fut.result(timeout=timeout)
            return True
        except Exception:
            return False


ws_hub = SpeakerWsHub()


def speaker_is_reachable(speaker: dict[str, Any] | None) -> bool:
    if not speaker:
        return False
    if ws_hub.is_connected(speaker.get("uuid")):
        return True
    ip = (speaker.get("ip") or "").strip()
    return bool(ip and ip != "cloud-ws")


def discover_speakers(audio_port: int = 4444, timeout: float = 1.6) -> list[dict[str, Any]]:
    """Return both Cloud WebSocket speakers and LAN UDP-discovered Cierra S3 speakers."""
    found: dict[str, dict[str, Any]] = {}

    # 1. Already-connected Cloud WebSocket speakers (works on Dokploy cloud!)
    for item in ws_hub.list_connected():
        found[item["uuid"]] = item

    # 2. Local LAN UDP broadcast scan (works when running locally on home Wi-Fi)
    targets = _broadcast_targets()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.settimeout(0.2)

            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                for bcast in targets:
                    try:
                        sock.sendto(DISCOVER_REQ, (bcast, audio_port))
                    except OSError:
                        pass

                try:
                    data, addr = sock.recvfrom(512)
                    if data == b"CIERRA_S3_AUDIO":
                        key = f"legacy-{addr[0].replace('.', '-')}"
                        found.setdefault(
                            key,
                            {
                                "uuid": key,
                                "ip": addr[0],
                                "audio_port": audio_port,
                                "cmd_port": 4445,
                                "volume": 100,
                                "c6_online": False,
                                "transport": "lan_udp",
                            },
                        )
                        continue
                    payload = json.loads(data.decode("utf-8", errors="ignore"))
                    if payload.get("type") == "CIERRA_S3" and payload.get("uuid"):
                        uuid_val = str(payload["uuid"]).lower()
                        found.setdefault(
                            uuid_val,
                            {
                                "uuid": uuid_val,
                                "ip": payload.get("ip") or addr[0],
                                "audio_port": int(payload.get("audio_port", audio_port)),
                                "cmd_port": int(payload.get("cmd_port", 4445)),
                                "volume": int(payload.get("volume", 100)),
                                "c6_online": bool(payload.get("c6_online", False)),
                                "transport": "lan_udp",
                            },
                        )
                except socket.timeout:
                    continue
                except (OSError, json.JSONDecodeError):
                    continue
    except OSError:
        pass

    return list(found.values())


def send_speaker_command(
    speaker: dict[str, Any] | None,
    payload: dict[str, Any],
    *,
    wait_ack: bool = True,
    timeout: float = 0.8,
) -> dict[str, Any]:
    """Send JSON command to Cierra S3 via Cloud WebSocket (priority), LAN UDP 4445, and optional MQTT."""
    result: dict[str, Any] = {"sent": False, "ack": None, "transport": []}
    raw_str = json.dumps(payload, separators=(",", ":"))
    raw = raw_str.encode("utf-8")

    # 1. Cloud WebSocket tunnel (primary when hosted on Dokploy!)
    uuid_str = (speaker or {}).get("uuid", "")
    conn = ws_hub.get(uuid_str)
    if conn is not None:
        conn.ack_event.clear()
        if ws_hub.send_text_sync(uuid_str, raw_str, timeout=timeout):
            result["sent"] = True
            result["transport"].append("cloud_ws")
            if wait_ack and conn.ack_event.wait(timeout=timeout):
                result["ack"] = conn.last_ack

    # 2. Direct LAN UDP command (fallback / local mode)
    ip = (speaker or {}).get("ip", "").strip()
    cmd_port = int((speaker or {}).get("cmd_port", 4445))
    if not result["sent"] and ip and ip != "cloud-ws":
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(timeout)
                sock.sendto(raw, (ip, cmd_port))
                result["sent"] = True
                result["transport"].append("lan_udp")
                if wait_ack:
                    try:
                        data, _ = sock.recvfrom(512)
                        result["ack"] = json.loads(data.decode("utf-8", errors="ignore"))
                    except (socket.timeout, json.JSONDecodeError):
                        pass
        except OSError as exc:
            result["udp_error"] = str(exc)

    # 3. Optional MQTT publish if MQTT_BROKER is configured
    broker = os.environ.get("MQTT_BROKER", "").strip()
    if broker and mqtt_publish is not None:
        port = int(os.environ.get("MQTT_PORT", "1883"))
        topic = f"cierra/{uuid_str}/cmd" if uuid_str else "cierra/cmd"
        try:
            mqtt_publish.single(topic, payload=raw, hostname=broker, port=port)
            mqtt_publish.single("cierra/cmd", payload=raw, hostname=broker, port=port)
            result["sent"] = True
            result["transport"].append("mqtt")
        except Exception as exc:
            result["mqtt_error"] = str(exc)

    return result


class AudioStreamManager:
    """Streams YouTube Music (via FFmpeg) and TTS PCM over Cloud WebSocket or LAN UDP 4444."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tts_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._tts_active = threading.Event()
        self._tts_cancel = threading.Event()
        self._deferred_gen: int = 0
        self._pending_track: dict[str, Any] | None = None
        self._music_thread: threading.Thread | None = None
        self._ffmpeg_proc: subprocess.Popen | None = None
        self._active_speaker: dict[str, Any] | None = None
        self._track: dict[str, Any] | None = None
        self._queue: list[dict[str, Any]] = []
        self._track_resolver: Callable[[str], dict[str, Any]] | None = None
        self._started_at: float = 0.0
        self._gain: float = 1.0
        self._last_error: str = ""

    def set_track_resolver(self, resolver: Callable[[str], dict[str, Any]]) -> None:
        self._track_resolver = resolver

    def set_gain(self, volume_percent: int) -> None:
        with self._lock:
            self._gain = max(0.0, min(1.5, volume_percent / 100.0))

    def set_queue(self, tracks: list[dict[str, Any]], speaker: dict[str, Any] | None = None) -> None:
        with self._lock:
            self._queue = [dict(t) for t in tracks if t and t.get("video_id")]
            if speaker is not None:
                self._active_speaker = dict(speaker)

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            running = self._music_thread is not None and self._music_thread.is_alive()
            paused = self._pause_event.is_set()
            queued = (not running) and (self._pending_track is not None)
            active_track = self._track if running else (self._pending_track if queued else None)
            next_track = dict(self._queue[0]) if self._queue else None
            return {
                "playing": running and not paused,
                "paused": running and paused,
                "queued": queued,
                "tts_speaking": self._tts_active.is_set(),
                "track": active_track,
                "queue_len": len(self._queue),
                "next_track": next_track,
                "elapsed_sec": int(time.time() - self._started_at) if running and self._started_at else 0,
                "error": self._last_error,
            }

    @staticmethod
    def _send_audio_stop_now(speaker: dict[str, Any] | None) -> None:
        """Immediately flush ESP32-S3 PSRAM & ISR buffers so Stop/Pause reacts in <50 ms."""
        if not speaker:
            return
        uuid_str = speaker.get("uuid", "")
        if uuid_str and ws_hub.is_connected(uuid_str):
            ws_hub.send_text_sync(uuid_str, '{"action":"audio_stop"}', timeout=0.4)
            return
        ip = (speaker.get("ip") or "").strip()
        cmd_port = int(speaker.get("cmd_port", 4445))
        if ip and ip != "cloud-ws":
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                    sock.sendto(b'{"action":"audio_stop"}', (ip, cmd_port))
            except OSError:
                pass

    def stop(self, *, clear_queue: bool = True) -> None:
        self._stop_event.set()
        self._pause_event.clear()
        with self._lock:
            self._deferred_gen += 1
            self._pending_track = None
            if clear_queue:
                self._queue.clear()
            cancel_ev = self._tts_cancel
            proc = self._ffmpeg_proc
            self._ffmpeg_proc = None
            thread = self._music_thread
            sp = self._active_speaker
        cancel_ev.set()
        # Oprește instant redarea pe boxă (golește buffer-ul PSRAM în <50 ms)
        self._send_audio_stop_now(sp)
        if proc is not None:
            try:
                proc.kill()
                proc.wait(timeout=0.5)
            except Exception:
                pass
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=0.8)
        with self._lock:
            self._music_thread = None
            self._track = None
            self._started_at = 0.0

    def pause(self) -> None:
        self._pause_event.set()
        with self._lock:
            sp = self._active_speaker
        self._send_audio_stop_now(sp)

    def resume(self) -> None:
        self._pause_event.clear()

    def play_next(self, speaker: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Advance to the next track in the playback queue (blocking resolve; run in thread from async code)."""
        resolver = self._track_resolver
        if resolver is None:
            return None

        while True:
            with self._lock:
                if not self._queue:
                    return None
                next_item = self._queue.pop(0)
                sp = dict(speaker) if speaker is not None else (dict(self._active_speaker) if self._active_speaker else None)

            if not speaker_is_reachable(sp):
                return None

            vid = str(next_item.get("video_id") or "").strip()
            if not vid:
                continue
            try:
                resolved = resolver(vid)
                track_meta = {
                    "video_id": vid,
                    "title": next_item.get("title") or resolved.get("title") or "Melodie",
                    "artist": next_item.get("artist") or resolved.get("artist") or "YouTube Music",
                    "duration": next_item.get("duration") or resolved.get("duration") or "",
                    "thumbnail": next_item.get("thumbnail") or resolved.get("thumbnail") or "",
                }
                self.play_url(
                    sp,
                    resolved["stream_url"],
                    track_meta,
                    http_headers=resolved.get("http_headers"),
                    queue=None,  # Păstrează restul cozii
                )
                return track_meta
            except Exception as exc:
                with self._lock:
                    self._last_error = f"Nu am putut reda următoarea piesă: {exc}"
                continue

    def play_url(
        self,
        speaker: dict[str, Any],
        stream_url: str,
        track_info: dict[str, Any],
        http_headers: dict[str, str] | None = None,
        queue: list[dict[str, Any]] | None = None,
    ) -> None:
        self.stop(clear_queue=False)
        self._stop_event.clear()
        self._pause_event.clear()
        speaker_uuid = speaker.get("uuid", "")
        ip = (speaker.get("ip") or "").strip()
        audio_port = int(speaker.get("audio_port", 4444))
        with self._lock:
            self._active_speaker = dict(speaker)
            self._track = track_info
            if queue is not None:
                self._queue = [dict(t) for t in queue if t and t.get("video_id")]
            self._started_at = time.time()
            self._last_error = ""
            t = threading.Thread(
                target=self._stream_worker,
                args=(speaker_uuid, ip, audio_port, stream_url, dict(http_headers or {})),
                daemon=True,
                name="CierraMusicStream",
            )
            self._music_thread = t
        t.start()

    def _scale_pcm(self, chunk: bytes) -> bytes:
        # Volumul este reglat hardware pe ESP32-S3 (volumePercent); păstrăm dinamica completă pe 16-bit
        return chunk

    @staticmethod
    def _apply_fade_pcm(pcm_bytes: bytes, fade_ms: int = 8) -> bytes:
        """Apply smooth 8 ms fade-in and fade-out to 24 kHz stereo s16le PCM to eliminate clicks."""
        usable = len(pcm_bytes) & ~3
        if usable < 16:
            return pcm_bytes[:usable]
        samples = np.frombuffer(pcm_bytes[:usable], dtype="<i2").reshape(-1, 2).astype(np.float32)
        fade_frames = min((AUDIO_SAMPLE_RATE * fade_ms) // 1000, len(samples) // 2)
        if fade_frames > 1:
            ramp = np.linspace(0.0, 1.0, fade_frames, dtype=np.float32)[:, None]
            samples[:fade_frames] *= ramp
            samples[-fade_frames:] *= ramp[::-1]
        return np.clip(samples, -32768.0, 32767.0).astype("<i2").tobytes()

    @staticmethod
    def _read_exact(stream, size: int) -> bytes:
        buf = bytearray()
        while len(buf) < size:
            part = stream.read(size - len(buf))
            if not part:
                break
            buf.extend(part)
        return bytes(buf)

    @staticmethod
    def _send_audio_chunk(sock: socket.socket | None, speaker_uuid: str, ip: str, audio_port: int, packet: bytes) -> bool:
        if ws_hub.is_connected(speaker_uuid):
            return ws_hub.send_bytes_sync(speaker_uuid, packet, timeout=2.0)
        if sock is not None and ip and ip != "cloud-ws":
            sock.sendto(packet, (ip, audio_port))
            return True
        return False

    @staticmethod
    def _skip_wav_header(stream) -> bool:
        """Advance an FFmpeg WAV stdout pipe past the 'data' chunk header so aligned ADPCM blocks follow."""
        riff = AudioStreamManager._read_exact(stream, 12)
        if len(riff) < 12 or riff[:4] != b"RIFF" or riff[8:12] != b"WAVE":
            return False
        while True:
            ch = AudioStreamManager._read_exact(stream, 8)
            if len(ch) < 8:
                return False
            cid = ch[:4]
            csz = int.from_bytes(ch[4:8], "little")
            if cid == b"data":
                return True
            skip = csz + (csz & 1)
            if skip > 65536:
                return False
            if len(AudioStreamManager._read_exact(stream, skip)) < skip:
                return False

    def _stream_worker(
        self,
        speaker_uuid: str,
        ip: str,
        audio_port: int,
        stream_url: str,
        http_headers: dict[str, str] | None = None,
    ) -> None:
        try:
            ffmpeg_exe = resolve_ffmpeg_exe()
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)
            return

        conn = ws_hub.get(speaker_uuid)
        use_ws = conn is not None
        use_adpcm = bool(conn and conn.adpcm)

        cmd = [ffmpeg_exe, "-loglevel", "error"]
        if stream_url.startswith(("http://", "https://")):
            cmd.extend(["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"])
        if http_headers:
            ua = http_headers.get("User-Agent") or http_headers.get("user-agent")
            if ua:
                cmd.extend(["-user_agent", ua])
            extra_lines = [
                f"{k}: {v}"
                for k, v in http_headers.items()
                if k.lower() not in ("user-agent", "accept-encoding") and v
            ]
            if extra_lines:
                cmd.extend(["-headers", "\r\n".join(extra_lines) + "\r\n"])
        cmd.extend(["-i", stream_url, "-vn", "-ar", str(AUDIO_SAMPLE_RATE), "-ac", str(AUDIO_CHANNELS)])
        if use_adpcm:
            # 24 kHz Stereo IMA ADPCM (1024 B/bloc = 1017 frame-uri = 42.375 ms -> doar 193 kbps, 4x mai ușor!)
            cmd.extend(["-c:a", "adpcm_ima_wav", "-block_size", "1024", "-f", "wav", "pipe:1"])
        else:
            cmd.extend(["-f", "s16le", "pipe:1"])

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=creationflags,
            )
        except Exception as exc:
            with self._lock:
                self._last_error = f"FFmpeg start error: {exc}"
            return

        with self._lock:
            self._ffmpeg_proc = proc

        total_sent = 0
        try:
            assert proc.stdout is not None
            if use_adpcm and not self._skip_wav_header(proc.stdout):
                if proc.stderr is not None:
                    err_txt = proc.stderr.read().decode("utf-8", errors="ignore").strip()
                    if err_txt:
                        with self._lock:
                            self._last_error = f"FFmpeg: {err_txt[:220]}"
                return

            if use_ws:
                codec_name = "adpcm_ima" if use_adpcm else "pcm16"
                ws_hub.send_text_sync(
                    speaker_uuid,
                    json.dumps({"action": "stream_begin", "codec": codec_name}, separators=(",", ":")),
                    timeout=1.0,
                )
                ws_hub.update_buffer_ms(speaker_uuid, 0)

            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                chunk_size = WS_CHUNK_BYTES if use_ws else CHUNK_BYTES
                # ADPCM: 4096 B = 4 blocuri × 1017 frame-uri = 169.5 ms; 18 cadre (~72 KB) = 3.05 s pre-buffer!
                preroll_left = (WS_CHUNK_BYTES * 18) if use_adpcm else (WS_MUSIC_PREROLL if use_ws else (CHUNK_BYTES * 16))
                was_paused = False
                next_tick = time.perf_counter()

                while not self._stop_event.is_set():
                    if self._pause_event.is_set() or self._tts_active.is_set():
                        was_paused = True
                        self._stop_event.wait(0.05)
                        next_tick = time.perf_counter()
                        continue

                    if was_paused:
                        was_paused = False
                        if use_ws:
                            codec_name = "adpcm_ima" if use_adpcm else "pcm16"
                            ws_hub.send_text_sync(
                                speaker_uuid,
                                json.dumps({"action": "stream_begin", "codec": codec_name}, separators=(",", ":")),
                                timeout=1.0,
                            )
                            ws_hub.update_buffer_ms(speaker_uuid, 0)
                        preroll_left = (WS_CHUNK_BYTES * 18) if use_adpcm else (WS_MUSIC_PREROLL if use_ws else (CHUNK_BYTES * 16))
                        next_tick = time.perf_counter()

                    data = self._read_exact(proc.stdout, chunk_size)
                    if not data:
                        break
                    if use_adpcm:
                        usable = len(data) - (len(data) % 1024)
                    else:
                        usable = len(data) & ~3
                    if usable == 0:
                        continue

                    packet = data[:usable] if use_adpcm else self._scale_pcm(data[:usable])
                    if not self._send_audio_chunk(sock, speaker_uuid, ip, audio_port, packet):
                        break
                    total_sent += usable

                    if preroll_left > 0:
                        preroll_left -= usable
                        self._stop_event.wait(0.014 if use_ws else 0.008)
                        next_tick = time.perf_counter()
                    else:
                        if use_adpcm:
                            blocks = usable // 1024
                            frame_dur = (blocks * 1017) / float(AUDIO_SAMPLE_RATE)
                        else:
                            frame_dur = (usable // 4) / float(AUDIO_SAMPLE_RATE)

                        # Flow control în buclă închisă după telemetria buf_ms de la ESP32-S3 (țintă: ~3.5 s în PSRAM)
                        rate_scale = 0.99
                        c_now = ws_hub.get(speaker_uuid) if use_ws else None
                        if c_now and (time.monotonic() - c_now.buf_updated_at) < 3.0:
                            if c_now.buf_ms < 2500:
                                rate_scale = 0.72  # Reumple rapid la 3.5 s
                            elif c_now.buf_ms > 5500:
                                rate_scale = 1.28  # Încetinește ușor ca să nu dea pe-afară

                        next_tick += frame_dur * rate_scale
                        sleep_s = next_tick - time.perf_counter()
                        if sleep_s > 0:
                            self._stop_event.wait(sleep_s)
                        elif sleep_s < -0.5:
                            next_tick = time.perf_counter()

            if total_sent == 0 and not self._stop_event.is_set() and proc.stderr is not None:
                err_txt = proc.stderr.read().decode("utf-8", errors="ignore").strip()
                if err_txt:
                    with self._lock:
                        self._last_error = f"FFmpeg: {err_txt[:220]}"
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)
        finally:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            should_autoplay = False
            with self._lock:
                if self._ffmpeg_proc is proc:
                    self._ffmpeg_proc = None
                if self._music_thread is threading.current_thread():
                    self._music_thread = None
                    self._track = None
                    self._started_at = 0.0
                    if (
                        total_sent > 0
                        and not self._stop_event.is_set()
                        and self._queue
                        and self._track_resolver is not None
                    ):
                        should_autoplay = True
            if should_autoplay:
                threading.Thread(target=self.play_next, daemon=True, name="CierraAutoplayNext").start()

    def stream_tts_pcm(
        self,
        speaker: dict[str, Any] | None,
        pcm_bytes: bytes,
        *,
        on_complete_play: dict[str, Any] | None = None,
    ) -> bool:
        """Duck active music, stream TTS 24 kHz PCM over Cloud WS or LAN UDP, then start/resume music after TTS ends."""
        if not speaker_is_reachable(speaker) or not pcm_bytes:
            return False

        speaker_uuid = speaker.get("uuid", "")
        ip = (speaker.get("ip") or "").strip()
        audio_port = int(speaker.get("audio_port", 4444))
        clean_pcm = self._apply_fade_pcm(pcm_bytes, fade_ms=8)
        tts_duration_s = (len(clean_pcm) // 4) / float(AUDIO_SAMPLE_RATE)

        if on_complete_play is not None:
            # Oprește eventuala melodie veche ca să nu se suprapună sau să reia înainte de piesa nouă
            self.stop()

        cancel_ev = threading.Event()
        with self._lock:
            self._active_speaker = dict(speaker)
            self._tts_cancel = cancel_ev
            if on_complete_play is not None:
                self._deferred_gen += 1
                my_gen = self._deferred_gen
                self._pending_track = dict(on_complete_play.get("track") or {})
            else:
                my_gen = self._deferred_gen

        def _worker() -> None:
            should_start_deferred = False
            with self._tts_lock:
                self._tts_active.set()
                time.sleep(0.12)
                conn = ws_hub.get(speaker_uuid)
                use_ws = conn is not None
                use_mono = bool(conn and conn.tts_mono)
                chunk_size = WS_CHUNK_BYTES if use_ws else CHUNK_BYTES

                if use_ws and use_mono:
                    # Extrage canalul mono (16-bit 24 kHz) -> jumătate din traficul pe Wi-Fi/Internet!
                    mono_samples = np.frombuffer(clean_pcm, dtype="<i2").reshape(-1, 2)[:, 0].copy()
                    payload_pcm = mono_samples.tobytes()
                    bytes_per_frame = 2
                else:
                    payload_pcm = clean_pcm
                    bytes_per_frame = 4

                preroll_budget = (WS_TTS_PREROLL // (4 // bytes_per_frame)) if use_ws else (CHUNK_BYTES * 24)
                send_started_at = time.monotonic()
                try:
                    if use_ws:
                        ws_hub.send_text_sync(
                            speaker_uuid,
                            json.dumps({"action": "tts_begin", "channels": 1 if use_mono else 2}, separators=(",", ":")),
                            timeout=1.0,
                        )
                    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                        usable = len(payload_pcm) - (len(payload_pcm) % bytes_per_frame)
                        sent_bytes = 0
                        next_tick = time.perf_counter()
                        for off in range(0, usable, chunk_size):
                            if cancel_ev.is_set():
                                break
                            pkt = payload_pcm[off : off + chunk_size]
                            if not self._send_audio_chunk(sock, speaker_uuid, ip, audio_port, pkt):
                                break
                            sent_bytes += len(pkt)
                            if sent_bytes <= preroll_budget:
                                # Ritm blând (~270 KB/s, fără congestie Wi-Fi/TCP) — descarcă complet în PSRAM!
                                if cancel_ev.wait(0.014 if use_ws else 0.009):
                                    break
                                next_tick = time.perf_counter()
                            else:
                                next_tick += (len(pkt) // bytes_per_frame) / float(AUDIO_SAMPLE_RATE)
                                sleep_s = next_tick - time.perf_counter()
                                if sleep_s > 0:
                                    if cancel_ev.wait(sleep_s):
                                        break
                                elif sleep_s < -0.25:
                                    next_tick = time.perf_counter()
                        if not cancel_ev.is_set():
                            # Mic tail de liniște pentru oprire curată
                            silence = b"\x00" * chunk_size
                            for _ in range(2 if use_ws else 8):
                                self._send_audio_chunk(sock, speaker_uuid, ip, audio_port, silence)
                                time.sleep(0.008)
                finally:
                    if use_ws and not cancel_ev.is_set():
                        ws_hub.send_text_sync(
                            speaker_uuid,
                            json.dumps({"action": "tts_end"}, separators=(",", ":")),
                            timeout=1.0,
                        )
                        # Pe Cloud WS, ESP32-S3 pornește redarea TTS abia după tts_end (sau după 6s hold).
                        # Așteptăm terminarea vorbirii înainte să reluăm sau să pornim muzica!
                        send_elapsed = time.monotonic() - send_started_at
                        if send_elapsed < 6.0:
                            wait_after = tts_duration_s + 0.45
                        else:
                            wait_after = max(0.45, tts_duration_s - (send_elapsed - 6.0) + 0.45)
                        cancel_ev.wait(wait_after)
                    elif not cancel_ev.is_set():
                        # Pe LAN UDP redarea merge în timp real; așteptăm doar golirea cozii (~0.45s)
                        cancel_ev.wait(0.45)

                    self._tts_active.clear()
                    if on_complete_play is not None and not cancel_ev.is_set():
                        with self._lock:
                            if self._deferred_gen == my_gen:
                                should_start_deferred = True
                                self._pending_track = None

            if should_start_deferred and on_complete_play is not None:
                self.play_url(
                    on_complete_play["speaker"],
                    on_complete_play["stream_url"],
                    on_complete_play["track"],
                    http_headers=on_complete_play.get("http_headers"),
                    queue=on_complete_play.get("queue"),
                )

        threading.Thread(target=_worker, daemon=True, name="CierraTtsStream").start()
        return True


audio_manager = AudioStreamManager()
