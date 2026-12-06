"""YouTube Music search and audio stream URL resolution."""

from __future__ import annotations

from typing import Any

import yt_dlp
from ytmusicapi import YTMusic

_ytmusic = YTMusic()


def _best_thumbnail(thumbnails: list[dict[str, Any]] | None) -> str:
    if not thumbnails:
        return ""
    return thumbnails[-1].get("url", "")


def search_youtube_music(query: str, limit: int = 12) -> list[dict[str, Any]]:
    q = query.strip()
    if not q:
        return []

    # Primary: YouTube Music catalog search
    try:
        raw = _ytmusic.search(q, filter="songs", limit=limit)
        results: list[dict[str, Any]] = []
        for item in raw:
            vid = item.get("videoId")
            if not vid:
                continue
            artists = ", ".join(a.get("name", "") for a in (item.get("artists") or []) if a.get("name"))
            album = (item.get("album") or {}).get("name", "")
            results.append(
                {
                    "video_id": vid,
                    "title": item.get("title", "Necunoscut"),
                    "artist": artists or "YouTube Music",
                    "album": album,
                    "duration": item.get("duration", ""),
                    "thumbnail": _best_thumbnail(item.get("thumbnails")),
                }
            )
        if results:
            return results[:limit]
    except Exception:
        pass

    # Fallback: yt-dlp flat YouTube search
    opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "skip_download": True,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch{limit}:{q}", download=False)
    entries = (info or {}).get("entries") or []
    out: list[dict[str, Any]] = []
    for e in entries:
        vid = e.get("id")
        if not vid:
            continue
        dur_s = e.get("duration")
        dur_str = f"{int(dur_s) // 60}:{int(dur_s) % 60:02d}" if isinstance(dur_s, (int, float)) else ""
        out.append(
            {
                "video_id": vid,
                "title": e.get("title", "Necunoscut"),
                "artist": e.get("uploader") or e.get("channel") or "YouTube Music",
                "album": "",
                "duration": dur_str,
                "thumbnail": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
            }
        )
    return out


def resolve_audio_stream_url(video_id: str) -> dict[str, Any]:
    """Resolve a direct playable audio URL for a YouTube Music videoId via yt-dlp."""
    url = f"https://music.youtube.com/watch?v={video_id}"
    opts = {
        "format": "bestaudio/best",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    stream_url = info.get("url")
    if not stream_url:
        raise RuntimeError("Nu am putut extrage fluxul audio din YouTube Music.")
    return {
        "stream_url": stream_url,
        "title": info.get("title", "Melodie"),
        "artist": info.get("artist") or info.get("uploader") or "YouTube Music",
        "duration": info.get("duration_string", ""),
        "thumbnail": info.get("thumbnail") or f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
        "video_id": video_id,
    }
