"""Build S3 and/or C6 Hub firmware with PlatformIO and publish .bin + SHA-256 into webapp/firmware/manifest.json."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "webapp" / "firmware"
TARGETS = {
    "s3": "xiao_esp32s3",
    "c6": "xiao_esp32c6",
}


def find_pio() -> str:
    pio = shutil.which("pio")
    if pio:
        return pio
    win_pio = Path.home() / ".platformio" / "penv" / "Scripts" / "pio.exe"
    if win_pio.is_file():
        return str(win_pio)
    raise FileNotFoundError("PlatformIO CLI (pio) nu a fost găsit.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Build & publish Cierra OTA firmware binaries (S3 / C6 Hub).")
    parser.add_argument("--target", choices=["s3", "c6", "both"], default="both")
    parser.add_argument("--version", required=True, help="Versiunea noului firmware (ex. 1.2.0)")
    parser.add_argument("--notes", default="", help="Descrierea modificărilor afișată în aplicație")
    parser.add_argument("--skip-build", action="store_true", help="Folosește .bin-urile deja compilate în .pio/build/")
    args = parser.parse_args()

    selected = ["s3", "c6"] if args.target == "both" else [args.target]
    clean_ver = args.version.strip().lstrip("vV")

    if not args.skip_build:
        pio = find_pio()
        env = dict(os.environ)
        env["PLATFORMIO_OFFLINE"] = "1"
        cmd = [pio, "run"]
        for t in selected:
            cmd.extend(["-e", TARGETS[t]])
        print(f"[OTA] Compilare PlatformIO: {' '.join(cmd)}")
        subprocess.run(cmd, cwd=str(ROOT), env=env, check=True)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    mf_path = OUT_DIR / "manifest.json"
    manifest = {}
    if mf_path.is_file():
        try:
            manifest = json.loads(mf_path.read_text(encoding="utf-8"))
        except Exception:
            manifest = {}

    for t in selected:
        src_bin = ROOT / ".pio" / "build" / TARGETS[t] / "firmware.bin"
        if not src_bin.is_file():
            raise FileNotFoundError(f"Nu există {src_bin}. Rulează fără --skip-build.")
        dst_bin = OUT_DIR / f"{t}.bin"
        data = src_bin.read_bytes()
        dst_bin.write_bytes(data)
        sha = hashlib.sha256(data).hexdigest()
        manifest[t] = {
            "version": clean_ver,
            "file": f"{t}.bin",
            "sha256": sha,
            "size_bytes": len(data),
            "notes": args.notes.strip(),
            "updated_at": time.time(),
        }
        print(f"[OTA] Publicat {t.upper()} v{clean_ver}: {dst_bin.name} ({len(data)} bytes, sha256={sha[:12]}...)")

    mf_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[OTA] Manifest actualizat: {mf_path}")


if __name__ == "__main__":
    main()
