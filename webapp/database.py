"""Persistence layer for Cierra Smart Speaker mobile WebApp.

Automatically uses Appwrite Databases when APPWRITE_PROJECT_ID and APPWRITE_API_KEY are set
(zero data loss across Dokploy redeploys!), and falls back cleanly to local SQLite otherwise.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import appwrite_store

DB_PATH = Path(os.environ.get("CIERRA_DB_PATH", str(Path(__file__).parent / "cierra.db")))


def _use_appwrite() -> bool:
    return appwrite_store.store.is_configured()


def _to_sqlite_int(val: Any) -> int | None:
    if val is None:
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def get_storage_info() -> dict[str, Any]:
    if _use_appwrite():
        return appwrite_store.store.get_storage_info()
    return {
        "backend": "sqlite",
        "ready": True,
        "database_id": DB_PATH.name,
        "endpoint": "",
        "error": "",
    }


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def get_db():
    conn = _connect()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    if _use_appwrite():
        try:
            appwrite_store.store.init_db()
        except Exception as exc:
            # Don't crash Uvicorn startup on transient network race; will retry on first request
            print(f"[DB] Appwrite init deferred: {exc}")
        return

    with get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                salt TEXT NOT NULL,
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS speakers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                uuid TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                ip TEXT NOT NULL DEFAULT '',
                audio_port INTEGER NOT NULL DEFAULT 4444,
                cmd_port INTEGER NOT NULL DEFAULT 4445,
                volume INTEGER NOT NULL DEFAULT 100,
                last_seen REAL NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS devices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                speaker_id INTEGER REFERENCES speakers(id) ON DELETE SET NULL,
                name TEXT NOT NULL,
                slug TEXT NOT NULL,
                device_type TEXT NOT NULL DEFAULT 'lamp',
                mac_address TEXT NOT NULL DEFAULT '',
                state INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                UNIQUE(user_id, slug)
            );

            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                actions_json TEXT NOT NULL DEFAULT '[]',
                tts_clip_id TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS user_settings (
                user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                groq_api_key TEXT NOT NULL DEFAULT '',
                groq_model TEXT NOT NULL DEFAULT 'qwen/qwen3.8-27b',
                tts_voice TEXT NOT NULL DEFAULT 'ro-RO-AlinaNeural',
                tts_enabled INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS claim_codes (
                code TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                speaker_name TEXT NOT NULL DEFAULT 'Boxa Cierra',
                expires_at REAL NOT NULL,
                claimed_uuid TEXT NOT NULL DEFAULT ''
            );
            """
        )
        # One-time migration: switch legacy default model to qwen/qwen3.8-27b
        ver = conn.execute("PRAGMA user_version").fetchone()[0]
        if ver < 1:
            conn.execute(
                "UPDATE user_settings SET groq_model = 'qwen/qwen3.8-27b' "
                "WHERE groq_model = '' OR groq_model = 'llama-3.3-70b-versatile'"
            )
            conn.execute("PRAGMA user_version = 1")


def slugify_espnow(name: str) -> str:
    """Convert a Romanian display name into a <=15-char ASCII ESP-NOW device slug."""
    normalized = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", normalized.strip().lower()).strip("_")
    slug = (cleaned or "dev")[:15]
    return slug


def _hash_password(password: str, salt: str) -> str:
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return dk.hex()


# --- AUTH ---
def create_user(username: str, password: str) -> dict[str, Any]:
    if _use_appwrite():
        return appwrite_store.store.create_user(username, password)

    uname = username.strip().lower()
    if len(uname) < 3:
        raise ValueError("Numele de utilizator trebuie să aibă cel puțin 3 caractere.")
    if len(password) < 4:
        raise ValueError("Parola trebuie să aibă cel puțin 4 caractere.")

    salt = secrets.token_hex(16)
    pw_hash = _hash_password(password, salt)
    now = time.time()
    with get_db() as conn:
        try:
            cur = conn.execute(
                "INSERT INTO users (username, password_hash, salt, created_at) VALUES (?, ?, ?, ?)",
                (uname, pw_hash, salt, now),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("Acest utilizator există deja.") from exc
        user_id = cur.lastrowid
        conn.execute("INSERT OR IGNORE INTO user_settings (user_id) VALUES (?)", (user_id,))
        token = secrets.token_urlsafe(32)
        conn.execute(
            "INSERT INTO sessions (token, user_id, created_at) VALUES (?, ?, ?)",
            (token, user_id, now),
        )
    return {"id": user_id, "username": uname, "token": token}


def authenticate_user(username: str, password: str) -> dict[str, Any] | None:
    if _use_appwrite():
        return appwrite_store.store.authenticate_user(username, password)

    uname = username.strip().lower()
    with get_db() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (uname,)).fetchone()
        if not row:
            return None
        if not secrets.compare_digest(_hash_password(password, row["salt"]), row["password_hash"]):
            return None
        token = secrets.token_urlsafe(32)
        conn.execute(
            "INSERT INTO sessions (token, user_id, created_at) VALUES (?, ?, ?)",
            (token, row["id"], time.time()),
        )
        return {"id": row["id"], "username": row["username"], "token": token}


def get_user_by_token(token: str) -> dict[str, Any] | None:
    if _use_appwrite():
        return appwrite_store.store.get_user_by_token(token)

    if not token:
        return None
    with get_db() as conn:
        row = conn.execute(
            """
            SELECT u.id, u.username
            FROM sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token = ?
            """,
            (token,),
        ).fetchone()
        return dict(row) if row else None


def delete_session(token: str) -> None:
    if _use_appwrite():
        appwrite_store.store.delete_session(token)
        return

    with get_db() as conn:
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))


# --- SPEAKERS (UUID PAIRING) ---
def list_speakers(user_id: int | str) -> list[dict[str, Any]]:
    if _use_appwrite():
        return appwrite_store.store.list_speakers(user_id)

    uid = _to_sqlite_int(user_id)
    if uid is None:
        return []
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM speakers WHERE user_id = ? ORDER BY created_at ASC",
            (uid,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_primary_speaker(user_id: int | str) -> dict[str, Any] | None:
    if _use_appwrite():
        return appwrite_store.store.get_primary_speaker(user_id)

    speakers = list_speakers(user_id)
    return speakers[0] if speakers else None


def get_speaker(user_id: int | str, speaker_id: int | str) -> dict[str, Any] | None:
    if _use_appwrite():
        return appwrite_store.store.get_speaker(user_id, speaker_id)

    uid = _to_sqlite_int(user_id)
    sid = _to_sqlite_int(speaker_id)
    if uid is None or sid is None:
        return None
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM speakers WHERE id = ? AND user_id = ?",
            (sid, uid),
        ).fetchone()
        return dict(row) if row else None


def link_speaker(
    user_id: int | str,
    uuid_str: str,
    name: str = "Boxa Cierra",
    ip: str = "",
    audio_port: int = 4444,
    cmd_port: int = 4445,
) -> dict[str, Any]:
    if _use_appwrite():
        return appwrite_store.store.link_speaker(
            user_id, uuid_str, name=name, ip=ip, audio_port=audio_port, cmd_port=cmd_port
        )

    clean_uuid = uuid_str.strip().lower()
    if len(clean_uuid) < 8:
        raise ValueError("UUID-ul dispozitivului este invalid.")
    clean_name = name.strip() or "Boxa Cierra"
    uid = _to_sqlite_int(user_id)
    now = time.time()

    with get_db() as conn:
        existing = conn.execute("SELECT * FROM speakers WHERE uuid = ?", (clean_uuid,)).fetchone()
        if existing:
            if existing["user_id"] != uid:
                raise ValueError("Această boxă (UUID) este deja conectată la alt cont.")
            conn.execute(
                """
                UPDATE speakers
                SET name = ?, ip = COALESCE(NULLIF(?, ''), ip),
                    audio_port = ?, cmd_port = ?, last_seen = ?
                WHERE id = ?
                """,
                (clean_name, ip.strip(), audio_port, cmd_port, now if ip else existing["last_seen"], existing["id"]),
            )
            row = conn.execute("SELECT * FROM speakers WHERE id = ?", (existing["id"],)).fetchone()
            return dict(row)

        cur = conn.execute(
            """
            INSERT INTO speakers (user_id, uuid, name, ip, audio_port, cmd_port, volume, last_seen, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 100, ?, ?)
            """,
            (uid, clean_uuid, clean_name, ip.strip(), audio_port, cmd_port, now if ip else 0, now),
        )
        row = conn.execute("SELECT * FROM speakers WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)


def update_speaker_runtime(
    speaker_id: int | str,
    *,
    ip: str | None = None,
    volume: int | None = None,
    last_seen: float | None = None,
) -> dict[str, Any] | None:
    if _use_appwrite():
        return appwrite_store.store.update_speaker_runtime(speaker_id, ip=ip, volume=volume, last_seen=last_seen)

    sid = _to_sqlite_int(speaker_id)
    if sid is None:
        return None
    with get_db() as conn:
        row = conn.execute("SELECT * FROM speakers WHERE id = ?", (sid,)).fetchone()
        if not row:
            return None
        new_ip = ip if ip is not None else row["ip"]
        new_vol = volume if volume is not None else row["volume"]
        new_seen = last_seen if last_seen is not None else row["last_seen"]
        conn.execute(
            "UPDATE speakers SET ip = ?, volume = ?, last_seen = ? WHERE id = ?",
            (new_ip, new_vol, new_seen, sid),
        )
        updated = conn.execute("SELECT * FROM speakers WHERE id = ?", (sid,)).fetchone()
        return dict(updated)


def delete_speaker(user_id: int | str, speaker_id: int | str) -> bool:
    if _use_appwrite():
        return appwrite_store.store.delete_speaker(user_id, speaker_id)

    uid = _to_sqlite_int(user_id)
    sid = _to_sqlite_int(speaker_id)
    if uid is None or sid is None:
        return False
    with get_db() as conn:
        cur = conn.execute("DELETE FROM speakers WHERE id = ? AND user_id = ?", (sid, uid))
        return cur.rowcount > 0


def find_speaker_by_uuid(uuid_str: str) -> dict[str, Any] | None:
    if _use_appwrite():
        return appwrite_store.store.find_speaker_by_uuid(uuid_str)

    clean = uuid_str.strip().lower()
    with get_db() as conn:
        row = conn.execute("SELECT * FROM speakers WHERE uuid = ?", (clean,)).fetchone()
        return dict(row) if row else None


def update_device_state_by_speaker_uuid(uuid_str: str, slug: str, state: int) -> bool:
    if _use_appwrite():
        return appwrite_store.store.update_device_state_by_speaker_uuid(uuid_str, slug, state)

    sp = find_speaker_by_uuid(uuid_str)
    if not sp:
        return False
    clean_slug = slugify_espnow(slug)
    with get_db() as conn:
        cur = conn.execute(
            "UPDATE devices SET state = ? WHERE user_id = ? AND slug = ?",
            (int(bool(state)), sp["user_id"], clean_slug),
        )
        return cur.rowcount > 0


# --- ZERO-UUID SETUP CLAIM CODES (BLE / SOFTAP AUTO-PAIRING) ---
def create_claim_code(user_id: int | str, speaker_name: str = "Boxa Cierra", ttl_sec: int = 600) -> dict[str, Any]:
    if _use_appwrite():
        return appwrite_store.store.create_claim_code(user_id, speaker_name=speaker_name, ttl_sec=ttl_sec)

    uid = _to_sqlite_int(user_id)
    now = time.time()
    clean_name = speaker_name.strip() or "Boxa Cierra"
    with get_db() as conn:
        conn.execute("DELETE FROM claim_codes WHERE expires_at < ?", (now,))
        code = ""
        for _ in range(20):
            candidate = f"{secrets.randbelow(900000) + 100000}"
            if not conn.execute("SELECT 1 FROM claim_codes WHERE code = ?", (candidate,)).fetchone():
                code = candidate
                break
        if not code:
            code = secrets.token_hex(3).upper()
        expires_at = now + ttl_sec
        conn.execute(
            "INSERT INTO claim_codes (code, user_id, speaker_name, expires_at, claimed_uuid) VALUES (?, ?, ?, ?, '')",
            (code, uid, clean_name, expires_at),
        )
    return {"code": code, "speaker_name": clean_name, "expires_at": expires_at}


def consume_claim_code(
    code: str,
    uuid_str: str,
    *,
    ip: str = "",
    volume: int | None = None,
) -> dict[str, Any] | None:
    if _use_appwrite():
        return appwrite_store.store.consume_claim_code(code, uuid_str, ip=ip, volume=volume)

    clean_code = code.strip()
    clean_uuid = uuid_str.strip().lower()
    if not clean_code or len(clean_uuid) < 8:
        return None
    now = time.time()
    with get_db() as conn:
        row = conn.execute("SELECT * FROM claim_codes WHERE code = ?", (clean_code,)).fetchone()
        if not row or row["expires_at"] < now:
            return None
        user_id = row["user_id"]
        sp_name = row["speaker_name"] or "Boxa Cierra"

        existing = conn.execute("SELECT * FROM speakers WHERE uuid = ?", (clean_uuid,)).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE speakers
                SET user_id = ?, name = ?, ip = COALESCE(NULLIF(?, ''), ip),
                    volume = COALESCE(?, volume), last_seen = ?
                WHERE id = ?
                """,
                (user_id, sp_name, ip.strip(), volume, now, existing["id"]),
            )
            sp_row = conn.execute("SELECT * FROM speakers WHERE id = ?", (existing["id"],)).fetchone()
        else:
            cur = conn.execute(
                """
                INSERT INTO speakers (user_id, uuid, name, ip, audio_port, cmd_port, volume, last_seen, created_at)
                VALUES (?, ?, ?, ?, 4444, 4445, ?, ?, ?)
                """,
                (user_id, clean_uuid, sp_name, ip.strip() or "cloud-ws", volume if volume is not None else 100, now, now),
            )
            sp_row = conn.execute("SELECT * FROM speakers WHERE id = ?", (cur.lastrowid,)).fetchone()

        conn.execute("UPDATE claim_codes SET claimed_uuid = ? WHERE code = ?", (clean_uuid, clean_code))
        return {"user_id": user_id, "speaker": dict(sp_row)}


def get_claim_status(user_id: int | str, code: str) -> dict[str, Any]:
    if _use_appwrite():
        return appwrite_store.store.get_claim_status(user_id, code)

    uid = _to_sqlite_int(user_id)
    clean_code = code.strip()
    now = time.time()
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM claim_codes WHERE code = ? AND user_id = ?",
            (clean_code, uid),
        ).fetchone()
        if not row:
            return {"claimed": False, "expired": True, "speaker": None}
        claimed_uuid = row["claimed_uuid"]
        if claimed_uuid:
            sp = conn.execute(
                "SELECT * FROM speakers WHERE uuid = ? AND user_id = ?",
                (claimed_uuid, uid),
            ).fetchone()
            return {"claimed": True, "expired": False, "speaker": dict(sp) if sp else None}
        return {"claimed": False, "expired": row["expires_at"] < now, "speaker": None}


# --- ACCESSORY DEVICES (ESP-NOW C6 NODES) ---
def list_devices(user_id: int | str) -> list[dict[str, Any]]:
    if _use_appwrite():
        return appwrite_store.store.list_devices(user_id)

    uid = _to_sqlite_int(user_id)
    if uid is None:
        return []
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM devices WHERE user_id = ? ORDER BY created_at ASC",
            (uid,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_device(user_id: int | str, device_id: int | str) -> dict[str, Any] | None:
    if _use_appwrite():
        return appwrite_store.store.get_device(user_id, device_id)

    uid = _to_sqlite_int(user_id)
    did = _to_sqlite_int(device_id)
    if uid is None or did is None:
        return None
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM devices WHERE id = ? AND user_id = ?",
            (did, uid),
        ).fetchone()
        return dict(row) if row else None


def find_device_by_slug_or_name(user_id: int | str, query: str) -> dict[str, Any] | None:
    if _use_appwrite():
        return appwrite_store.store.find_device_by_slug_or_name(user_id, query)

    q = query.strip().lower()
    q_slug = slugify_espnow(query)
    devices = list_devices(user_id)
    for d in devices:
        if d["slug"].lower() == q or d["slug"].lower() == q_slug or d["name"].lower() == q:
            return d
    for d in devices:
        if q in d["name"].lower() or q_slug in d["slug"].lower() or d["slug"].lower() in q_slug:
            return d
    return None


def create_device(
    user_id: int | str,
    name: str,
    device_type: str = "lamp",
    slug: str | None = None,
    mac_address: str = "",
    speaker_id: int | str | None = None,
) -> dict[str, Any]:
    if _use_appwrite():
        return appwrite_store.store.create_device(
            user_id,
            name=name,
            device_type=device_type,
            slug=slug,
            mac_address=mac_address,
            speaker_id=speaker_id,
        )

    clean_name = name.strip()
    if not clean_name:
        raise ValueError("Numele dispozitivului nu poate fi gol.")
    clean_slug = slugify_espnow(slug if slug and slug.strip() else clean_name)
    uid = _to_sqlite_int(user_id)
    sid = _to_sqlite_int(speaker_id)

    with get_db() as conn:
        if sid is None:
            sp = conn.execute(
                "SELECT id FROM speakers WHERE user_id = ? ORDER BY created_at ASC LIMIT 1",
                (uid,),
            ).fetchone()
            sid = sp["id"] if sp else None

        base = clean_slug
        candidate = base
        idx = 2
        while conn.execute(
            "SELECT 1 FROM devices WHERE user_id = ? AND slug = ?", (uid, candidate)
        ).fetchone():
            suffix = f"_{idx}"
            candidate = f"{base[: 15 - len(suffix)]}{suffix}"
            idx += 1

        cur = conn.execute(
            """
            INSERT INTO devices (user_id, speaker_id, name, slug, device_type, mac_address, state, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (uid, sid, clean_name, candidate, device_type.strip() or "lamp", mac_address.strip(), time.time()),
        )
        row = conn.execute("SELECT * FROM devices WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)


def update_device(
    user_id: int | str,
    device_id: int | str,
    *,
    name: str | None = None,
    device_type: str | None = None,
    state: int | None = None,
) -> dict[str, Any] | None:
    if _use_appwrite():
        return appwrite_store.store.update_device(user_id, device_id, name=name, device_type=device_type, state=state)

    uid = _to_sqlite_int(user_id)
    did = _to_sqlite_int(device_id)
    if uid is None or did is None:
        return None
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM devices WHERE id = ? AND user_id = ?", (did, uid)
        ).fetchone()
        if not row:
            return None
        new_name = name.strip() if name is not None and name.strip() else row["name"]
        new_type = device_type.strip() if device_type is not None and device_type.strip() else row["device_type"]
        new_state = int(bool(state)) if state is not None else row["state"]
        conn.execute(
            "UPDATE devices SET name = ?, device_type = ?, state = ? WHERE id = ?",
            (new_name, new_type, new_state, did),
        )
        updated = conn.execute("SELECT * FROM devices WHERE id = ?", (did,)).fetchone()
        return dict(updated)


def delete_device(user_id: int | str, device_id: int | str) -> bool:
    if _use_appwrite():
        return appwrite_store.store.delete_device(user_id, device_id)

    uid = _to_sqlite_int(user_id)
    did = _to_sqlite_int(device_id)
    if uid is None or did is None:
        return False
    with get_db() as conn:
        cur = conn.execute("DELETE FROM devices WHERE id = ? AND user_id = ?", (did, uid))
        return cur.rowcount > 0


# --- CHAT HISTORY ---
def list_chat_messages(user_id: int | str, limit: int = 50) -> list[dict[str, Any]]:
    if _use_appwrite():
        return appwrite_store.store.list_chat_messages(user_id, limit=limit)

    uid = _to_sqlite_int(user_id)
    if uid is None:
        return []
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT id, role, content, actions_json, tts_clip_id, created_at
            FROM chat_messages
            WHERE user_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (uid, limit),
        ).fetchall()
    out = []
    for r in reversed(rows):
        d = dict(r)
        try:
            d["actions"] = json.loads(d.pop("actions_json", "[]"))
        except json.JSONDecodeError:
            d["actions"] = []
        out.append(d)
    return out


def add_chat_message(
    user_id: int | str,
    role: str,
    content: str,
    actions: list[dict[str, Any]] | None = None,
    tts_clip_id: str = "",
) -> dict[str, Any]:
    if _use_appwrite():
        return appwrite_store.store.add_chat_message(
            user_id, role, content, actions=actions, tts_clip_id=tts_clip_id
        )

    uid = _to_sqlite_int(user_id)
    now = time.time()
    actions_list = actions or []
    with get_db() as conn:
        cur = conn.execute(
            """
            INSERT INTO chat_messages (user_id, role, content, actions_json, tts_clip_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (uid, role, content, json.dumps(actions_list, ensure_ascii=False), tts_clip_id, now),
        )
        return {
            "id": cur.lastrowid,
            "role": role,
            "content": content,
            "actions": actions_list,
            "tts_clip_id": tts_clip_id,
            "created_at": now,
        }


def clear_chat_messages(user_id: int | str) -> None:
    if _use_appwrite():
        appwrite_store.store.clear_chat_messages(user_id)
        return

    uid = _to_sqlite_int(user_id)
    if uid is None:
        return
    with get_db() as conn:
        conn.execute("DELETE FROM chat_messages WHERE user_id = ?", (uid,))


# --- USER SETTINGS ---
def get_user_settings(user_id: int | str) -> dict[str, Any]:
    if _use_appwrite():
        return appwrite_store.store.get_user_settings(user_id)

    uid = _to_sqlite_int(user_id)
    with get_db() as conn:
        conn.execute("INSERT OR IGNORE INTO user_settings (user_id) VALUES (?)", (uid,))
        row = conn.execute("SELECT * FROM user_settings WHERE user_id = ?", (uid,)).fetchone()
        data = dict(row)
    env_key = os.environ.get("GROQ_API_KEY", "").strip()
    env_model = os.environ.get("GROQ_MODEL", "qwen/qwen3.8-27b").strip()
    env_voice = os.environ.get("TTS_VOICE", "ro-RO-AlinaNeural").strip()
    effective_key = data["groq_api_key"].strip() or env_key
    return {
        "groq_api_key": effective_key,
        "has_groq_key": bool(effective_key),
        "groq_model": data["groq_model"].strip() or env_model,
        "tts_voice": data["tts_voice"].strip() or env_voice,
        "tts_enabled": bool(data["tts_enabled"]),
    }


def update_user_settings(
    user_id: int | str,
    *,
    groq_api_key: str | None = None,
    groq_model: str | None = None,
    tts_voice: str | None = None,
    tts_enabled: bool | None = None,
) -> dict[str, Any]:
    if _use_appwrite():
        return appwrite_store.store.update_user_settings(
            user_id,
            groq_api_key=groq_api_key,
            groq_model=groq_model,
            tts_voice=tts_voice,
            tts_enabled=tts_enabled,
        )

    uid = _to_sqlite_int(user_id)
    with get_db() as conn:
        conn.execute("INSERT OR IGNORE INTO user_settings (user_id) VALUES (?)", (uid,))
        row = conn.execute("SELECT * FROM user_settings WHERE user_id = ?", (uid,)).fetchone()
        new_key = groq_api_key.strip() if groq_api_key is not None else row["groq_api_key"]
        new_model = groq_model.strip() if groq_model is not None and groq_model.strip() else row["groq_model"]
        new_voice = tts_voice.strip() if tts_voice is not None and tts_voice.strip() else row["tts_voice"]
        new_tts = int(bool(tts_enabled)) if tts_enabled is not None else row["tts_enabled"]
        conn.execute(
            """
            UPDATE user_settings
            SET groq_api_key = ?, groq_model = ?, tts_voice = ?, tts_enabled = ?
            WHERE user_id = ?
            """,
            (new_key, new_model, new_voice, new_tts, uid),
        )
    return get_user_settings(uid)
