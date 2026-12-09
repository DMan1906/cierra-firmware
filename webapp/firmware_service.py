"""Over-The-Air (OTA) firmware catalog, SHA-256 verification, and short-lived download tokens for S3 & C6 Hub."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

VALID_TARGETS = ("s3", "c6")
BASE_DIR = Path(__file__).resolve().parent
REPO_FIRMWARE_DIR = BASE_DIR / "firmware"
RUNTIME_FIRMWARE_DIR = Path(os.environ.get("CIERRA_OTA_DIR", str(Path(tempfile.gettempdir()) / "cierra_ota")))

_LOCK = threading.Lock()
_TOKENS: dict[str, tuple[str, float]] = {}  # token -> (target, expires_at)


def parse_semver(ver: str | None) -> tuple[int, int, int]:
    """Parse 'v1.2.3' or '1.2' into a comparable (major, minor, patch) tuple."""
    if not ver:
        return (0, 0, 0)
    nums = [int(n) for n in re.findall(r"\d+", str(ver))[:3]]
    while len(nums) < 3:
        nums.append(0)
    return (nums[0], nums[1], nums[2])


def is_newer_version(latest: str | None, installed: str | None) -> bool:
    if not latest or not latest.strip():
        return False
    if not installed or not installed.strip():
        return True
    return parse_semver(latest) > parse_semver(installed)


def _read_manifest_file(folder: Path) -> dict[str, dict[str, Any]]:
    mf = folder / "manifest.json"
    if not mf.is_file():
        return {}
    try:
        raw = json.loads(mf.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        out: dict[str, dict[str, Any]] = {}
        for target in VALID_TARGETS:
            entry = raw.get(target)
            if not isinstance(entry, dict):
                continue
            filename = str(entry.get("file") or f"{target}.bin").strip()
            bin_path = (folder / filename).resolve()
            if not bin_path.is_file():
                continue
            stat = bin_path.stat()
            if stat.st_size <= 65536:
                continue
            sha = str(entry.get("sha256") or "").strip().lower()
            if not sha:
                sha = hashlib.sha256(bin_path.read_bytes()).hexdigest()
            out[target] = {
                "target": target,
                "version": str(entry.get("version") or "").strip(),
                "notes": str(entry.get("notes") or "").strip(),
                "sha256": sha,
                "size_bytes": stat.st_size,
                "path": str(bin_path),
                "updated_at": float(entry.get("updated_at") or stat.st_mtime),
            }
        return out
    except Exception:
        return {}


def get_available_releases() -> dict[str, dict[str, Any]]:
    """Return latest available OTA binaries for 's3' and 'c6' (combining repo folder & runtime uploads)."""
    with _LOCK:
        merged = _read_manifest_file(REPO_FIRMWARE_DIR)
        runtime_entries = _read_manifest_file(RUNTIME_FIRMWARE_DIR)
        for target, rt_entry in runtime_entries.items():
            cur = merged.get(target)
            if not cur:
                merged[target] = rt_entry
            elif is_newer_version(rt_entry.get("version"), cur.get("version")) or (
                parse_semver(rt_entry.get("version")) == parse_semver(cur.get("version"))
                and rt_entry.get("updated_at", 0) >= cur.get("updated_at", 0)
            ):
                merged[target] = rt_entry
        return merged


def get_release(target: str) -> dict[str, Any] | None:
    clean = (target or "").strip().lower()
    if clean not in VALID_TARGETS:
        return None
    return get_available_releases().get(clean)


def save_uploaded_firmware(target: str, version: str, binary_bytes: bytes, notes: str = "") -> dict[str, Any]:
    """Store an uploaded ESP32 .bin firmware package (for 's3' or 'c6') and update its manifest."""
    clean_target = (target or "").strip().lower()
    if clean_target not in VALID_TARGETS:
        raise ValueError("Ținta OTA trebuie să fie 's3' (Boxă) sau 'c6' (Hub IoT).")
    clean_ver = (version or "").strip().lstrip("vV")
    if not clean_ver or parse_semver(clean_ver) == (0, 0, 0):
        raise ValueError("Introdu o versiune validă (ex. 1.2.0).")
    if not binary_bytes or len(binary_bytes) <= 65536:
        raise ValueError("Fișierul .bin este prea mic sau gol.")
    # ESP32 application image magic byte is always 0xE9
    if binary_bytes[0] != 0xE9:
        raise ValueError("Fișierul încărcat nu este o imagine firmware ESP32 validă (lipsește header-ul 0xE9).")

    sha256_hex = hashlib.sha256(binary_bytes).hexdigest()
    now = time.time()

    with _LOCK:
        target_dir = RUNTIME_FIRMWARE_DIR
        target_dir.mkdir(parents=True, exist_ok=True)
        bin_name = f"{clean_target}.bin"
        bin_path = target_dir / bin_name
        bin_path.write_bytes(binary_bytes)

        mf_path = target_dir / "manifest.json"
        manifest: dict[str, Any] = {}
        if mf_path.is_file():
            try:
                manifest = json.loads(mf_path.read_text(encoding="utf-8"))
                if not isinstance(manifest, dict):
                    manifest = {}
            except Exception:
                manifest = {}

        manifest[clean_target] = {
            "version": clean_ver,
            "file": bin_name,
            "sha256": sha256_hex,
            "size_bytes": len(binary_bytes),
            "notes": (notes or "").strip()[:300],
            "updated_at": now,
        }
        mf_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")

    return {
        "target": clean_target,
        "version": clean_ver,
        "sha256": sha256_hex,
        "size_bytes": len(binary_bytes),
        "notes": (notes or "").strip()[:300],
    }


def create_download_token(target: str, ttl_sec: float = 600.0) -> str:
    clean = (target or "").strip().lower()
    if clean not in VALID_TARGETS:
        raise ValueError("Țintă OTA invalidă.")
    token = secrets.token_urlsafe(24)
    now = time.time()
    with _LOCK:
        # Curăță token-urile expirate
        expired = [k for k, (_t, exp) in _TOKENS.items() if exp < now]
        for k in expired:
            _TOKENS.pop(k, None)
        _TOKENS[token] = (clean, now + ttl_sec)
    return token


def validate_download_token(target: str, token: str) -> bool:
    clean = (target or "").strip().lower()
    if not token or clean not in VALID_TARGETS:
        return False
    now = time.time()
    with _LOCK:
        entry = _TOKENS.get(token)
        if not entry:
            return False
        tok_target, exp = entry
        if exp < now:
            _TOKENS.pop(token, None)
            return False
        return tok_target == clean


def build_update_summary(s3_installed: str = "", c6_installed: str = "") -> dict[str, Any]:
    releases = get_available_releases()

    def _for_target(target: str, installed: str) -> dict[str, Any]:
        rel = releases.get(target)
        if not rel:
            return {
                "installed": installed,
                "latest": "",
                "update_available": False,
                "notes": "",
                "size_bytes": 0,
                "has_binary": False,
            }
        latest_ver = rel.get("version") or ""
        return {
            "installed": installed,
            "latest": latest_ver,
            "update_available": is_newer_version(latest_ver, installed),
            "notes": rel.get("notes") or "",
            "size_bytes": int(rel.get("size_bytes") or 0),
            "sha256": rel.get("sha256") or "",
            "has_binary": True,
        }

    return {
        "s3": _for_target("s3", s3_installed),
        "c6": _for_target("c6", c6_installed),
    }
