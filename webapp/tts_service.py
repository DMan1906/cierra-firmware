"""Romanian Neural TTS synthesis (edge-tts -> MP3 + 24 kHz stereo 16-bit PCM via FFmpeg)."""

from __future__ import annotations

import subprocess
import uuid
from collections import OrderedDict

import edge_tts

import cierra_bridge

_CLIP_CACHE: OrderedDict[str, bytes] = OrderedDict()
_MAX_CLIPS = 25


async def synthesize_tts(text: str, voice: str = "ro-RO-AlinaNeural") -> tuple[str, bytes, bytes]:
    """Generate MP3 and 24 kHz stereo 16-bit PCM bytes; returns (clip_id, mp3_bytes, pcm_bytes)."""
    clean_text = " ".join(text.strip().split())
    if not clean_text:
        return "", b"", b""

    communicate = edge_tts.Communicate(clean_text, voice=voice)
    mp3_buf = bytearray()
    async for chunk in communicate.stream():
        if chunk.get("type") == "audio":
            mp3_buf.extend(chunk["data"])

    mp3_bytes = bytes(mp3_buf)
    if not mp3_bytes:
        raise RuntimeError("Edge-TTS nu a returnat date audio.")

    ffmpeg_exe = cierra_bridge.resolve_ffmpeg_exe()
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(
        [
            ffmpeg_exe,
            "-loglevel",
            "error",
            "-f",
            "mp3",
            "-i",
            "pipe:0",
            "-f",
            "s16le",
            "-ar",
            "24000",
            "-ac",
            "2",
            "pipe:1",
        ],
        input=mp3_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
        creationflags=creationflags,
    )
    pcm_bytes = proc.stdout

    clip_id = uuid.uuid4().hex[:12]
    _CLIP_CACHE[clip_id] = mp3_bytes
    while len(_CLIP_CACHE) > _MAX_CLIPS:
        _CLIP_CACHE.popitem(last=False)

    return clip_id, mp3_bytes, pcm_bytes


def get_cached_mp3(clip_id: str) -> bytes | None:
    return _CLIP_CACHE.get(clip_id)
