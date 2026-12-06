"""YouTube Music search and audio stream URL resolution (with Deno/Node EJS & optional cookies support)."""

from __future__ import annotations

import base64
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

import yt_dlp
from ytmusicapi import YTMusic

_ytmusic = YTMusic()


def _best_thumbnail(thumbnails: list[dict[str, Any]] | None) -> str:
    if not thumbnails:
        return ""
    return thumbnails[-1].get("url", "")


def _resolve_cookiefile() -> str | None:
    """Support optional user YouTube cookies via YOUTUBE_COOKIES_FILE, YOUTUBE_COOKIES_B64, or YOUTUBE_COOKIES."""
    cookie_path = os.environ.get("YOUTUBE_COOKIES_FILE", "").strip()
    if cookie_path and Path(cookie_path).is_file():
        return cookie_path

    raw_b64 = os.environ.get("YOUTUBE_COOKIES_B64", "").strip()
    raw_txt = os.environ.get("YOUTUBE_COOKIES", "").strip()
    content = ""
    if raw_b64:
        try:
            content = base64.b64decode(raw_b64).decode("utf-8", errors="ignore").strip()
        except Exception:
            content = ""
    elif raw_txt:
        # Allow literal \n escaped in single-line env vars
        content = raw_txt.replace("\\n", "\n").strip()

    if not content:
        return None

    target = Path(tempfile.gettempdir()) / "cierra_yt_cookies.txt"
    try:
        target.write_text(content + "\n", encoding="utf-8")
        return str(target)
    except OSError:
        return None


def _detect_js_runtimes() -> dict[str, dict[str, str]]:
    runtimes: dict[str, dict[str, str]] = {}
    deno_path = "/usr/local/bin/deno" if Path("/usr/local/bin/deno").is_file() else shutil.which("deno")
    if deno_path:
        runtimes["deno"] = {"path": deno_path}
    node_path = shutil.which("node")
    if node_path:
        runtimes["node"] = {"path": node_path}
    return runtimes


def _js_runtime_diag(js_runtimes: dict[str, dict[str, str]]) -> str:
    import subprocess

    parts: list[str] = []
    for name, cfg in js_runtimes.items():
        exe = cfg.get("path", name)
        ver = "?"
        try:
            out = subprocess.check_output([exe, "--version"], stderr=subprocess.STDOUT, timeout=3).decode("utf-8", errors="ignore").strip()
            ver = out.splitlines()[0] if out else "?"
        except Exception:
            pass
        parts.append(f"{name}={ver}")
    try:
        import yt_dlp_ejs  # type: ignore
        parts.append(f"ejs={getattr(yt_dlp_ejs, '__version__', 'ok')}")
    except Exception:
        parts.append("ejs=missing")
    return ", ".join(parts) or "none"


def _pick_stream_and_headers(info: dict[str, Any]) -> tuple[str, dict[str, str]]:
    """Extract the best direct audio stream URL and HTTP headers from a yt-dlp info dict."""
    base_headers = dict(info.get("http_headers") or {})

    # 1. Direct selected format URL
    direct_url = info.get("url")
    if direct_url:
        return str(direct_url), base_headers

    # 2. Adaptive / requested_formats (prefer audio-only)
    req_fmts = info.get("requested_formats") or []
    for fmt in req_fmts:
        if fmt.get("url") and fmt.get("acodec") not in (None, "none") and fmt.get("vcodec") in (None, "none"):
            hdrs = dict(base_headers)
            hdrs.update(fmt.get("http_headers") or {})
            return str(fmt["url"]), hdrs
    for fmt in req_fmts:
        if fmt.get("url"):
            hdrs = dict(base_headers)
            hdrs.update(fmt.get("http_headers") or {})
            return str(fmt["url"]), hdrs

    # 3. Scan available formats for best audio stream
    formats = info.get("formats") or []
    audio_only = [
        f for f in formats
        if f.get("url") and f.get("acodec") not in (None, "none") and f.get("vcodec") in (None, "none")
    ]
    if audio_only:
        audio_only.sort(key=lambda f: float(f.get("abr") or f.get("tbr") or 0), reverse=True)
        best = audio_only[0]
        hdrs = dict(base_headers)
        hdrs.update(best.get("http_headers") or {})
        return str(best["url"]), hdrs

    any_playable = [f for f in formats if f.get("url") and f.get("acodec") not in (None, "none")]
    if any_playable:
        any_playable.sort(key=lambda f: float(f.get("tbr") or 0), reverse=True)
        best = any_playable[0]
        hdrs = dict(base_headers)
        hdrs.update(best.get("http_headers") or {})
        return str(best["url"]), hdrs

    return "", base_headers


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
    """Resolve a direct playable audio URL and HTTP headers for a YouTube Music videoId via yt-dlp."""
    url = f"https://www.youtube.com/watch?v={video_id}"
    cookiefile = _resolve_cookiefile()
    js_runtimes = _detect_js_runtimes()

    print(
        f"[MUSIC] Resolving {video_id} | yt-dlp={yt_dlp.version.__version__} "
        f"| {_js_runtime_diag(js_runtimes)} | cookies={bool(cookiefile)}",
        flush=True,
    )

    opts: dict[str, Any] = {
        "format": "bestaudio[ext=m4a]/bestaudio*/best",
        "quiet": True,
        "no_warnings": False,
        "noplaylist": True,
        "skip_download": True,
        "remote_components": ["ejs:github"],
    }
    if cookiefile:
        opts["cookiefile"] = cookiefile
    if js_runtimes:
        opts["js_runtimes"] = js_runtimes

    info: dict[str, Any] | None = None
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        msg = str(exc)
        low = msg.lower()
        # Fallback: extract full format list without selector filter and pick best audio manually
        if "requested format is not available" in low:
            fallback_opts = dict(opts)
            fallback_opts.pop("format", None)
            fallback_opts["check_formats"] = False
            try:
                with yt_dlp.YoutubeDL(fallback_opts) as ydl2:
                    raw_info = ydl2.extract_info(url, download=False, process=False)
                if isinstance(raw_info, dict):
                    fmts = raw_info.get("formats") or []
                    print(
                        f"[MUSIC] Fallback formats ({len(fmts)}): "
                        f"{[(f.get('format_id'), f.get('ext'), f.get('acodec'), f.get('vcodec')) for f in fmts[:12]]}",
                        flush=True,
                    )
                    cand_url, _ = _pick_stream_and_headers(raw_info)
                    if cand_url:
                        info = raw_info
            except Exception:
                pass

        if info is None:
            if "sign in to confirm" in low or "not a bot" in low or "login_required" in low:
                raise RuntimeError(
                    "YouTube solicită autentificare pe IP-ul acestui server (VPS). "
                    "Actualizează YOUTUBE_COOKIES_B64 în Dokploy -> Environment."
                ) from exc
            if "javascript runtime" in low or "n challenge" in low:
                raise RuntimeError(
                    "Lipsește runtime-ul JS (deno/node) pentru yt-dlp pe server. Dă Redeploy pe Dokploy."
                ) from exc
            if "requested format is not available" in low:
                raise RuntimeError(
                    "YouTube nu a returnat niciun flux audio accesibil pentru această piesă "
                    "(verifică logul Dokploy pentru avertismentele yt-dlp / deno / cookies)."
                ) from exc
            raise RuntimeError(msg) from exc

    if not isinstance(info, dict):
        raise RuntimeError("Nu am putut citi metadatele melodiei din YouTube.")

    stream_url, http_headers = _pick_stream_and_headers(info)
    if not stream_url:
        raise RuntimeError("Nu am putut extrage fluxul audio din YouTube Music.")

    return {
        "stream_url": stream_url,
        "http_headers": http_headers,
        "title": info.get("title", "Melodie"),
        "artist": info.get("artist") or info.get("uploader") or "YouTube Music",
        "duration": info.get("duration_string", ""),
        "thumbnail": info.get("thumbnail") or f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
        "video_id": video_id,
    }
