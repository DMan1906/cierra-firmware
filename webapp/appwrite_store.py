"""Appwrite Databases persistent storage backend for Cierra Smart Speaker WebApp.

Automatically creates the Appwrite database, collections, attributes, and indexes on first boot
so deploying on Dokploy requires zero manual schema setup in the Appwrite Console.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import threading
import time
import unicodedata
from typing import Any

import httpx

COL_USERS = "cierra_users"
COL_SESSIONS = "cierra_sessions"
COL_SPEAKERS = "cierra_speakers"
COL_DEVICES = "cierra_devices"
COL_SETTINGS = "cierra_settings"
COL_CHAT = "cierra_chat"
COL_CLAIMS = "cierra_claims"

# Declarative Appwrite collection schemas: (collection_id, display_name, attributes, index_user_id)
# Attribute tuple: (type, key, required, extra_dict)
_SCHEMA: list[tuple[str, str, list[tuple[str, str, bool, dict[str, Any]]], bool]] = [
    (
        COL_USERS,
        "Cierra Users",
        [
            ("string", "username", True, {"size": 64}),
            ("string", "password_hash", True, {"size": 128}),
            ("string", "salt", True, {"size": 64}),
            ("float", "created_at", True, {}),
        ],
        False,
    ),
    (
        COL_SESSIONS,
        "Cierra Sessions",
        [
            ("string", "user_id", True, {"size": 64}),
            ("string", "username", True, {"size": 64}),
            ("float", "created_at", True, {}),
        ],
        False,
    ),
    (
        COL_SPEAKERS,
        "Cierra Speakers",
        [
            ("string", "user_id", True, {"size": 64}),
            ("string", "uuid", True, {"size": 64}),
            ("string", "name", True, {"size": 128}),
            ("string", "ip", False, {"size": 64, "default": ""}),
            ("integer", "audio_port", False, {"default": 4444}),
            ("integer", "cmd_port", False, {"default": 4445}),
            ("integer", "volume", False, {"default": 100}),
            ("float", "last_seen", False, {"default": 0.0}),
            ("float", "created_at", True, {}),
        ],
        True,
    ),
    (
        COL_DEVICES,
        "Cierra Devices",
        [
            ("string", "user_id", True, {"size": 64}),
            ("string", "speaker_id", False, {"size": 64, "default": ""}),
            ("string", "name", True, {"size": 128}),
            ("string", "slug", True, {"size": 32}),
            ("string", "device_type", False, {"size": 32, "default": "lamp"}),
            ("string", "mac_address", False, {"size": 64, "default": ""}),
            ("integer", "state", False, {"default": 0}),
            ("float", "created_at", True, {}),
        ],
        True,
    ),
    (
        COL_SETTINGS,
        "Cierra Settings",
        [
            ("string", "user_id", True, {"size": 64}),
            ("string", "groq_api_key", False, {"size": 256, "default": ""}),
            ("string", "groq_model", False, {"size": 128, "default": "qwen/qwen3.8-27b"}),
            ("string", "tts_voice", False, {"size": 64, "default": "ro-RO-AlinaNeural"}),
            ("boolean", "tts_enabled", False, {"default": True}),
        ],
        False,
    ),
    (
        COL_CHAT,
        "Cierra Chat",
        [
            ("string", "user_id", True, {"size": 64}),
            ("string", "role", True, {"size": 32}),
            ("string", "content", True, {"size": 4096}),
            ("string", "actions_json", False, {"size": 4096, "default": "[]"}),
            ("string", "tts_clip_id", False, {"size": 64, "default": ""}),
            ("float", "created_at", True, {}),
        ],
        True,
    ),
    (
        COL_CLAIMS,
        "Cierra Setup Claims",
        [
            ("string", "code", True, {"size": 32}),
            ("string", "user_id", True, {"size": 64}),
            ("string", "speaker_name", False, {"size": 128, "default": "Boxa Cierra"}),
            ("float", "expires_at", True, {}),
            ("string", "claimed_uuid", False, {"size": 64, "default": ""}),
        ],
        False,
    ),
]


def _clean_env(*names: str, default: str = "", remove_inner_ws: bool = False) -> str:
    """Read the first non-empty env var from aliases, stripping quotes, angle brackets, and whitespace."""
    for name in names:
        raw = os.environ.get(name)
        if raw is not None and raw.strip():
            val = raw.strip().strip('"').strip("'").strip()
            if val.startswith("<") and val.endswith(">") and len(val) > 2:
                val = val[1:-1].strip()
            if remove_inner_ws:
                val = re.sub(r"\s+", "", val)
            if val:
                return val
    return default


def _normalize_endpoint(raw: str) -> str:
    ep = (raw or "").strip().strip('"').strip("'").strip().rstrip("/")
    if ep.startswith("<") and ep.endswith(">") and len(ep) > 2:
        ep = ep[1:-1].strip().rstrip("/")
    if not ep:
        return "https://cloud.appwrite.io/v1"
    if not ep.startswith(("http://", "https://")):
        ep = f"https://{ep}"
    if not ep.endswith("/v1"):
        ep = f"{ep}/v1"
    return ep


def _slugify_espnow(name: str) -> str:
    normalized = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", normalized.strip().lower()).strip("_")
    return (cleaned or "dev")[:15]


def _hash_password(password: str, salt: str) -> str:
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return dk.hex()


def _det_id(prefix: str, value: str) -> str:
    """Deterministic Appwrite-valid document ID (<= 27 chars, lowercase alphanumeric + '_')."""
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]
    return f"{prefix}_{digest}"


def _q_equal(attribute: str, values: list[Any]) -> str:
    return json.dumps({"method": "equal", "attribute": attribute, "values": values}, separators=(",", ":"))


def _q_limit(n: int) -> str:
    return json.dumps({"method": "limit", "values": [int(n)]}, separators=(",", ":"))


def _q_order_desc(attribute: str) -> str:
    return json.dumps({"method": "orderDesc", "attribute": attribute}, separators=(",", ":"))


class AppwriteError(RuntimeError):
    def __init__(self, status_code: int, message: str, err_type: str = ""):
        super().__init__(message)
        self.status_code = status_code
        self.err_type = err_type


class AppwriteStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._client: httpx.Client | None = None
        self._client_sig: tuple[str, str, str, bool] | None = None
        self._ready = False
        self._database_id = ""
        self._last_error = ""

    @staticmethod
    def is_configured() -> bool:
        proj = _clean_env("APPWRITE_PROJECT_ID", "NEXT_PUBLIC_APPWRITE_PROJECT_ID", "APPWRITE_PROJECT", remove_inner_ws=True)
        key = _clean_env("APPWRITE_API_KEY", "APPWRITE_KEY", "APPWRITE_SECRET_KEY", remove_inner_ws=True)
        return bool(proj and key)

    def _config(self) -> tuple[str, str, str, str, bool]:
        raw_ep = _clean_env(
            "APPWRITE_ENDPOINT",
            "NEXT_PUBLIC_APPWRITE_ENDPOINT",
            "APPWRITE_URL",
            "APPWRITE_API_ENDPOINT",
            default="https://cloud.appwrite.io/v1",
            remove_inner_ws=True,
        )
        endpoint = _normalize_endpoint(raw_ep)
        project_id = _clean_env(
            "APPWRITE_PROJECT_ID",
            "NEXT_PUBLIC_APPWRITE_PROJECT_ID",
            "APPWRITE_PROJECT",
            remove_inner_ws=True,
        )
        api_key = _clean_env("APPWRITE_API_KEY", "APPWRITE_KEY", "APPWRITE_SECRET_KEY", remove_inner_ws=True)
        db_id = _clean_env("APPWRITE_DATABASE_ID", "APPWRITE_DB_ID", default="cierra", remove_inner_ws=True)
        verify_ssl = _clean_env("APPWRITE_VERIFY_SSL", default="true").lower() not in ("0", "false", "no")
        return endpoint, project_id, api_key, db_id, verify_ssl

    def _get_client(self) -> tuple[httpx.Client, str]:
        endpoint, project_id, api_key, _db_id, verify_ssl = self._config()
        sig = (endpoint, project_id, api_key, verify_ssl)
        if self._client is None or self._client_sig != sig:
            if self._client is not None:
                try:
                    self._client.close()
                except Exception:
                    pass
            self._client = httpx.Client(
                base_url=endpoint,
                headers={
                    "X-Appwrite-Project": project_id,
                    "X-Appwrite-Key": api_key,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                timeout=20.0,
                verify=verify_ssl,
            )
            self._client_sig = sig
            self._ready = False
        return self._client, endpoint

    def _req(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: list[tuple[str, str]] | None = None,
        allow_status: tuple[int, ...] = (),
    ) -> tuple[int, dict[str, Any]]:
        client, endpoint = self._get_client()
        try:
            resp = client.request(method, path, json=json_body, params=params)
        except httpx.RequestError as exc:
            msg = f"Nu pot contacta serverul Appwrite ({endpoint}): {exc}"
            self._last_error = msg
            raise AppwriteError(502, msg, err_type="connection_error") from exc
        data: dict[str, Any] = {}
        if resp.content:
            try:
                parsed = resp.json()
                if isinstance(parsed, dict):
                    data = parsed
            except Exception:
                data = {"message": resp.text[:300]}

        if resp.status_code < 400 or resp.status_code in allow_status:
            return resp.status_code, data

        msg = str(data.get("message") or resp.text[:300] or f"HTTP {resp.status_code}")
        err_type = str(data.get("type") or "")
        full_msg = f"Appwrite ({resp.status_code} @ {endpoint}): {msg}"
        self._last_error = full_msg
        raise AppwriteError(resp.status_code, full_msg, err_type=err_type)

    def get_storage_info(self) -> dict[str, Any]:
        endpoint, project_id, api_key, db_id, _verify = self._config()
        has_explicit_ep = bool(
            _clean_env("APPWRITE_ENDPOINT", "NEXT_PUBLIC_APPWRITE_ENDPOINT", "APPWRITE_URL", "APPWRITE_API_ENDPOINT")
        )
        return {
            "backend": "appwrite",
            "ready": self._ready,
            "endpoint": endpoint,
            "project_id": project_id,
            "database_id": self._database_id or db_id,
            "env_seen": {
                "endpoint": has_explicit_ep,
                "project_id": bool(project_id),
                "api_key": bool(api_key),
                "database_id": bool(_clean_env("APPWRITE_DATABASE_ID", "APPWRITE_DB_ID")),
            },
            "error": self._last_error,
        }

    # --- SCHEMA BOOTSTRAP (AUTO-CREATE DATABASE, COLLECTIONS, ATTRIBUTES, INDEXES) ---
    def _ensure_database(self, preferred_id: str) -> str:
        st, _ = self._req("GET", f"/databases/{preferred_id}", allow_status=(404,))
        if st == 200:
            return preferred_id

        st, data = self._req(
            "POST",
            "/databases",
            json_body={"databaseId": preferred_id, "name": "Cierra Smart Speaker", "enabled": True},
            allow_status=(403, 409),
        )
        if st in (200, 201, 409):
            return preferred_id

        # Appwrite Cloud Free Tier allows 1 database per project: reuse first existing DB automatically!
        st_list, listed = self._req("GET", "/databases", allow_status=(403, 404))
        if st_list == 200:
            dbs = listed.get("databases") or []
            if dbs:
                reused_id = str(dbs[0]["$id"])
                print(f"[APPWRITE] Plan limit for new DB; reusing existing database '{reused_id}'.")
                return reused_id

        raise AppwriteError(st, f"Appwrite nu a putut crea/găsi baza de date '{preferred_id}': {data.get('message', '')}")

    def _ensure_collection(
        self,
        db_id: str,
        col_id: str,
        name: str,
        attrs: list[tuple[str, str, bool, dict[str, Any]]],
        index_user_id: bool,
    ) -> None:
        st, col_data = self._req("GET", f"/databases/{db_id}/collections/{col_id}", allow_status=(404,))
        existing_attrs: dict[str, str] = {}
        existing_indexes: set[str] = set()

        if st == 404:
            self._req(
                "POST",
                f"/databases/{db_id}/collections",
                json_body={
                    "collectionId": col_id,
                    "name": name,
                    "permissions": [],
                    "documentSecurity": False,
                    "enabled": True,
                },
                allow_status=(409,),
            )
        else:
            for a in col_data.get("attributes") or []:
                existing_attrs[str(a.get("key", ""))] = str(a.get("status", ""))
            for idx in col_data.get("indexes") or []:
                existing_indexes.add(str(idx.get("key", "")))

        created_any = False
        for attr_type, key, required, extra in attrs:
            if key in existing_attrs:
                continue
            body: dict[str, Any] = {"key": key, "required": required}
            if attr_type == "string":
                body["size"] = int(extra.get("size", 255))
            if not required and "default" in extra:
                body["default"] = extra["default"]
            self._req(
                "POST",
                f"/databases/{db_id}/collections/{col_id}/attributes/{attr_type}",
                json_body=body,
                allow_status=(409,),
            )
            created_any = True

        # Wait until newly created attributes become 'available' (Appwrite creates them asynchronously)
        need_wait = created_any or any(s != "available" for s in existing_attrs.values())
        if need_wait:
            deadline = time.monotonic() + 25.0
            expected_keys = {k for _, k, _, _ in attrs}
            while time.monotonic() < deadline:
                _, cur = self._req("GET", f"/databases/{db_id}/collections/{col_id}")
                statuses = {str(a.get("key", "")): str(a.get("status", "")) for a in (cur.get("attributes") or [])}
                if all(statuses.get(k) == "available" for k in expected_keys):
                    break
                time.sleep(0.35)

        if index_user_id and "idx_user_id" not in existing_indexes:
            self._req(
                "POST",
                f"/databases/{db_id}/collections/{col_id}/indexes",
                json_body={"key": "idx_user_id", "type": "key", "attributes": ["user_id"]},
                allow_status=(400, 409),
            )

    def init_db(self) -> None:
        if not self.is_configured():
            return
        with self._lock:
            if self._ready:
                return
            try:
                _ep, _proj, _key, preferred_db, _ssl = self._config()
                db_id = self._ensure_database(preferred_db)
                self._database_id = db_id
                for col_id, name, attrs, index_uid in _SCHEMA:
                    self._ensure_collection(db_id, col_id, name, attrs, index_uid)
                self._ready = True
                self._last_error = ""
                print(f"[APPWRITE] Conectat și pregătit! Database='{db_id}' (7 colecții active).")
            except Exception as exc:
                self._last_error = str(exc)
                print(f"[APPWRITE] Eroare inițializare: {exc}")
                raise

    def _ensure_ready(self) -> str:
        if not self._ready:
            self.init_db()
        return self._database_id

    # --- LOW-LEVEL DOCUMENT HELPERS ---
    def _get_doc(self, col_id: str, doc_id: str) -> dict[str, Any] | None:
        db_id = self._ensure_ready()
        st, data = self._req("GET", f"/databases/{db_id}/collections/{col_id}/documents/{doc_id}", allow_status=(404,))
        return data if st == 200 else None

    def _create_doc(self, col_id: str, doc_id: str, data: dict[str, Any]) -> dict[str, Any]:
        db_id = self._ensure_ready()
        _, doc = self._req(
            "POST",
            f"/databases/{db_id}/collections/{col_id}/documents",
            json_body={"documentId": doc_id, "data": data},
        )
        return doc

    def _update_doc(self, col_id: str, doc_id: str, data: dict[str, Any]) -> dict[str, Any]:
        db_id = self._ensure_ready()
        _, doc = self._req(
            "PATCH",
            f"/databases/{db_id}/collections/{col_id}/documents/{doc_id}",
            json_body={"data": data},
        )
        return doc

    def _delete_doc(self, col_id: str, doc_id: str) -> bool:
        db_id = self._ensure_ready()
        st, _ = self._req("DELETE", f"/databases/{db_id}/collections/{col_id}/documents/{doc_id}", allow_status=(404,))
        return st in (200, 204)

    def _list_docs(self, col_id: str, queries: list[str] | None = None) -> list[dict[str, Any]]:
        db_id = self._ensure_ready()
        params = [("queries[]", q) for q in (queries or [])]
        _, res = self._req("GET", f"/databases/{db_id}/collections/{col_id}/documents", params=params)
        return list(res.get("documents") or [])

    # --- ROW MAPPERS (IDENTICAL SHAPE TO SQLITE DATABASE.PY) ---
    @staticmethod
    def _map_speaker(doc: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": str(doc["$id"]),
            "user_id": str(doc.get("user_id", "")),
            "uuid": str(doc.get("uuid", "")),
            "name": str(doc.get("name", "Boxa Cierra")),
            "ip": str(doc.get("ip") or ""),
            "audio_port": int(doc.get("audio_port") or 4444),
            "cmd_port": int(doc.get("cmd_port") or 4445),
            "volume": int(doc.get("volume") if doc.get("volume") is not None else 100),
            "last_seen": float(doc.get("last_seen") or 0.0),
            "created_at": float(doc.get("created_at") or 0.0),
        }

    @staticmethod
    def _map_device(doc: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": str(doc["$id"]),
            "user_id": str(doc.get("user_id", "")),
            "speaker_id": doc.get("speaker_id") or None,
            "name": str(doc.get("name", "")),
            "slug": str(doc.get("slug", "")),
            "device_type": str(doc.get("device_type") or "lamp"),
            "mac_address": str(doc.get("mac_address") or ""),
            "state": int(bool(doc.get("state"))),
            "created_at": float(doc.get("created_at") or 0.0),
        }

    @staticmethod
    def _map_chat(doc: dict[str, Any]) -> dict[str, Any]:
        try:
            actions = json.loads(doc.get("actions_json") or "[]")
        except json.JSONDecodeError:
            actions = []
        return {
            "id": str(doc["$id"]),
            "role": str(doc.get("role", "assistant")),
            "content": str(doc.get("content", "")),
            "actions": actions,
            "tts_clip_id": str(doc.get("tts_clip_id") or ""),
            "created_at": float(doc.get("created_at") or 0.0),
        }

    # --- AUTH ---
    def create_user(self, username: str, password: str) -> dict[str, Any]:
        uname = username.strip().lower()
        if len(uname) < 3:
            raise ValueError("Numele de utilizator trebuie să aibă cel puțin 3 caractere.")
        if len(password) < 4:
            raise ValueError("Parola trebuie să aibă cel puțin 4 caractere.")

        user_id = _det_id("u", uname)
        salt = secrets.token_hex(16)
        pw_hash = _hash_password(password, salt)
        now = time.time()

        try:
            self._create_doc(
                COL_USERS,
                user_id,
                {"username": uname, "password_hash": pw_hash, "salt": salt, "created_at": now},
            )
        except AppwriteError as exc:
            if exc.status_code == 409:
                raise ValueError("Acest utilizator există deja.") from exc
            raise

        # Initialize default settings for the new account
        try:
            self._create_doc(
                COL_SETTINGS,
                user_id,
                {
                    "user_id": user_id,
                    "groq_api_key": "",
                    "groq_model": os.environ.get("GROQ_MODEL", "qwen/qwen3.8-27b").strip() or "qwen/qwen3.8-27b",
                    "tts_voice": os.environ.get("TTS_VOICE", "ro-RO-AlinaNeural").strip() or "ro-RO-AlinaNeural",
                    "tts_enabled": True,
                },
            )
        except AppwriteError:
            pass

        token = secrets.token_urlsafe(32)
        self._create_doc(
            COL_SESSIONS,
            _det_id("s", token),
            {"user_id": user_id, "username": uname, "created_at": now},
        )
        return {"id": user_id, "username": uname, "token": token}

    def authenticate_user(self, username: str, password: str) -> dict[str, Any] | None:
        uname = username.strip().lower()
        user_id = _det_id("u", uname)
        doc = self._get_doc(COL_USERS, user_id)
        if not doc:
            return None
        if not secrets.compare_digest(_hash_password(password, doc["salt"]), doc["password_hash"]):
            return None

        token = secrets.token_urlsafe(32)
        self._create_doc(
            COL_SESSIONS,
            _det_id("s", token),
            {"user_id": user_id, "username": doc["username"], "created_at": time.time()},
        )
        return {"id": user_id, "username": doc["username"], "token": token}

    def get_user_by_token(self, token: str) -> dict[str, Any] | None:
        if not token:
            return None
        sess = self._get_doc(COL_SESSIONS, _det_id("s", token))
        if not sess:
            return None
        return {"id": str(sess["user_id"]), "username": str(sess["username"])}

    def delete_session(self, token: str) -> None:
        if token:
            self._delete_doc(COL_SESSIONS, _det_id("s", token))

    # --- SPEAKERS ---
    def list_speakers(self, user_id: str | int) -> list[dict[str, Any]]:
        docs = self._list_docs(COL_SPEAKERS, [_q_equal("user_id", [str(user_id)]), _q_limit(50)])
        items = [self._map_speaker(d) for d in docs]
        items.sort(key=lambda x: x["created_at"])
        return items

    def get_primary_speaker(self, user_id: str | int) -> dict[str, Any] | None:
        speakers = self.list_speakers(user_id)
        return speakers[0] if speakers else None

    def get_speaker(self, user_id: str | int, speaker_id: str | int) -> dict[str, Any] | None:
        doc = self._get_doc(COL_SPEAKERS, str(speaker_id))
        if not doc or str(doc.get("user_id")) != str(user_id):
            return None
        return self._map_speaker(doc)

    def link_speaker(
        self,
        user_id: str | int,
        uuid_str: str,
        name: str = "Boxa Cierra",
        ip: str = "",
        audio_port: int = 4444,
        cmd_port: int = 4445,
    ) -> dict[str, Any]:
        clean_uuid = uuid_str.strip().lower()
        if len(clean_uuid) < 8:
            raise ValueError("UUID-ul dispozitivului este invalid.")
        clean_name = name.strip() or "Boxa Cierra"
        uid = str(user_id)
        doc_id = _det_id("sp", clean_uuid)
        now = time.time()

        existing = self._get_doc(COL_SPEAKERS, doc_id)
        if existing:
            if str(existing.get("user_id")) != uid:
                raise ValueError("Această boxă (UUID) este deja conectată la alt cont.")
            updated = self._update_doc(
                COL_SPEAKERS,
                doc_id,
                {
                    "name": clean_name,
                    "ip": ip.strip() or existing.get("ip") or "",
                    "audio_port": int(audio_port),
                    "cmd_port": int(cmd_port),
                    "last_seen": now if ip else float(existing.get("last_seen") or 0.0),
                },
            )
            return self._map_speaker(updated)

        created = self._create_doc(
            COL_SPEAKERS,
            doc_id,
            {
                "user_id": uid,
                "uuid": clean_uuid,
                "name": clean_name,
                "ip": ip.strip(),
                "audio_port": int(audio_port),
                "cmd_port": int(cmd_port),
                "volume": 100,
                "last_seen": now if ip else 0.0,
                "created_at": now,
            },
        )
        return self._map_speaker(created)

    def update_speaker_runtime(
        self,
        speaker_id: str | int,
        *,
        ip: str | None = None,
        volume: int | None = None,
        last_seen: float | None = None,
    ) -> dict[str, Any] | None:
        doc_id = str(speaker_id)
        existing = self._get_doc(COL_SPEAKERS, doc_id)
        if not existing:
            return None
        patch: dict[str, Any] = {}
        if ip is not None:
            patch["ip"] = ip
        if volume is not None:
            patch["volume"] = int(volume)
        if last_seen is not None:
            patch["last_seen"] = float(last_seen)
        if not patch:
            return self._map_speaker(existing)
        updated = self._update_doc(COL_SPEAKERS, doc_id, patch)
        return self._map_speaker(updated)

    def delete_speaker(self, user_id: str | int, speaker_id: str | int) -> bool:
        sp = self.get_speaker(user_id, speaker_id)
        if not sp:
            return False
        return self._delete_doc(COL_SPEAKERS, str(speaker_id))

    def find_speaker_by_uuid(self, uuid_str: str) -> dict[str, Any] | None:
        clean = uuid_str.strip().lower()
        doc = self._get_doc(COL_SPEAKERS, _det_id("sp", clean))
        return self._map_speaker(doc) if doc else None

    def update_device_state_by_speaker_uuid(self, uuid_str: str, slug: str, state: int) -> bool:
        sp = self.find_speaker_by_uuid(uuid_str)
        if not sp:
            return False
        clean_slug = _slugify_espnow(slug)
        devices = self.list_devices(sp["user_id"])
        for d in devices:
            if d["slug"] == clean_slug:
                self._update_doc(COL_DEVICES, d["id"], {"state": int(bool(state))})
                return True
        return False

    # --- ZERO-UUID SETUP CLAIM CODES ---
    def create_claim_code(self, user_id: str | int, speaker_name: str = "Boxa Cierra", ttl_sec: int = 600) -> dict[str, Any]:
        now = time.time()
        clean_name = speaker_name.strip() or "Boxa Cierra"
        expires_at = now + ttl_sec
        code = ""
        for _ in range(15):
            cand = f"{secrets.randbelow(900000) + 100000}"
            doc_id = f"c_{cand}"
            existing = self._get_doc(COL_CLAIMS, doc_id)
            if not existing or float(existing.get("expires_at") or 0) < now:
                if existing:
                    self._delete_doc(COL_CLAIMS, doc_id)
                code = cand
                break
        if not code:
            code = secrets.token_hex(3).upper()

        self._create_doc(
            COL_CLAIMS,
            f"c_{code}",
            {
                "code": code,
                "user_id": str(user_id),
                "speaker_name": clean_name,
                "expires_at": expires_at,
                "claimed_uuid": "",
            },
        )
        return {"code": code, "speaker_name": clean_name, "expires_at": expires_at}

    def consume_claim_code(
        self,
        code: str,
        uuid_str: str,
        *,
        ip: str = "",
        volume: int | None = None,
    ) -> dict[str, Any] | None:
        clean_code = re.sub(r"[^a-zA-Z0-9]", "", code.strip())
        clean_uuid = uuid_str.strip().lower()
        if not clean_code or len(clean_uuid) < 8:
            return None
        now = time.time()
        claim_doc_id = f"c_{clean_code}"
        row = self._get_doc(COL_CLAIMS, claim_doc_id)
        if not row or float(row.get("expires_at") or 0) < now:
            return None

        uid = str(row["user_id"])
        sp_name = str(row.get("speaker_name") or "Boxa Cierra")
        sp_doc_id = _det_id("sp", clean_uuid)
        existing = self._get_doc(COL_SPEAKERS, sp_doc_id)
        if existing:
            sp_doc = self._update_doc(
                COL_SPEAKERS,
                sp_doc_id,
                {
                    "user_id": uid,
                    "name": sp_name,
                    "ip": ip.strip() or existing.get("ip") or "cloud-ws",
                    "volume": int(volume) if volume is not None else int(existing.get("volume") or 100),
                    "last_seen": now,
                },
            )
        else:
            sp_doc = self._create_doc(
                COL_SPEAKERS,
                sp_doc_id,
                {
                    "user_id": uid,
                    "uuid": clean_uuid,
                    "name": sp_name,
                    "ip": ip.strip() or "cloud-ws",
                    "audio_port": 4444,
                    "cmd_port": 4445,
                    "volume": int(volume) if volume is not None else 100,
                    "last_seen": now,
                    "created_at": now,
                },
            )

        self._update_doc(COL_CLAIMS, claim_doc_id, {"claimed_uuid": clean_uuid})
        return {"user_id": uid, "speaker": self._map_speaker(sp_doc)}

    def get_claim_status(self, user_id: str | int, code: str) -> dict[str, Any]:
        clean_code = re.sub(r"[^a-zA-Z0-9]", "", code.strip())
        if not clean_code:
            return {"claimed": False, "expired": True, "speaker": None}
        row = self._get_doc(COL_CLAIMS, f"c_{clean_code}")
        if not row or str(row.get("user_id")) != str(user_id):
            return {"claimed": False, "expired": True, "speaker": None}
        claimed_uuid = str(row.get("claimed_uuid") or "")
        if claimed_uuid:
            sp = self.find_speaker_by_uuid(claimed_uuid)
            if sp and sp["user_id"] == str(user_id):
                return {"claimed": True, "expired": False, "speaker": sp}
            return {"claimed": True, "expired": False, "speaker": None}
        return {"claimed": False, "expired": float(row.get("expires_at") or 0) < time.time(), "speaker": None}

    # --- ACCESSORY DEVICES ---
    def list_devices(self, user_id: str | int) -> list[dict[str, Any]]:
        docs = self._list_docs(COL_DEVICES, [_q_equal("user_id", [str(user_id)]), _q_limit(100)])
        items = [self._map_device(d) for d in docs]
        items.sort(key=lambda x: x["created_at"])
        return items

    def get_device(self, user_id: str | int, device_id: str | int) -> dict[str, Any] | None:
        doc = self._get_doc(COL_DEVICES, str(device_id))
        if not doc or str(doc.get("user_id")) != str(user_id):
            return None
        return self._map_device(doc)

    def find_device_by_slug_or_name(self, user_id: str | int, query: str) -> dict[str, Any] | None:
        q = query.strip().lower()
        q_slug = _slugify_espnow(query)
        devices = self.list_devices(user_id)
        for d in devices:
            if d["slug"].lower() == q or d["slug"].lower() == q_slug or d["name"].lower() == q:
                return d
        for d in devices:
            if q in d["name"].lower() or q_slug in d["slug"].lower() or d["slug"].lower() in q_slug:
                return d
        return None

    def create_device(
        self,
        user_id: str | int,
        name: str,
        device_type: str = "lamp",
        slug: str | None = None,
        mac_address: str = "",
        speaker_id: str | int | None = None,
    ) -> dict[str, Any]:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Numele dispozitivului nu poate fi gol.")
        clean_slug = _slugify_espnow(slug if slug and slug.strip() else clean_name)

        uid = str(user_id)
        if speaker_id is None:
            sp = self.get_primary_speaker(uid)
            speaker_id_str = sp["id"] if sp else ""
        else:
            speaker_id_str = str(speaker_id)

        existing_slugs = {d["slug"] for d in self.list_devices(uid)}
        candidate = clean_slug
        idx = 2
        while candidate in existing_slugs:
            suffix = f"_{idx}"
            candidate = f"{clean_slug[: 15 - len(suffix)]}{suffix}"
            idx += 1

        doc = self._create_doc(
            COL_DEVICES,
            f"d_{secrets.token_hex(12)}",
            {
                "user_id": uid,
                "speaker_id": speaker_id_str,
                "name": clean_name,
                "slug": candidate,
                "device_type": device_type.strip() or "lamp",
                "mac_address": mac_address.strip(),
                "state": 0,
                "created_at": time.time(),
            },
        )
        return self._map_device(doc)

    def update_device(
        self,
        user_id: str | int,
        device_id: str | int,
        *,
        name: str | None = None,
        device_type: str | None = None,
        state: int | None = None,
    ) -> dict[str, Any] | None:
        existing = self.get_device(user_id, device_id)
        if not existing:
            return None
        patch: dict[str, Any] = {}
        if name is not None and name.strip():
            patch["name"] = name.strip()
        if device_type is not None and device_type.strip():
            patch["device_type"] = device_type.strip()
        if state is not None:
            patch["state"] = int(bool(state))
        if not patch:
            return existing
        updated = self._update_doc(COL_DEVICES, str(device_id), patch)
        return self._map_device(updated)

    def delete_device(self, user_id: str | int, device_id: str | int) -> bool:
        if not self.get_device(user_id, device_id):
            return False
        return self._delete_doc(COL_DEVICES, str(device_id))

    # --- CHAT HISTORY ---
    def list_chat_messages(self, user_id: str | int, limit: int = 50) -> list[dict[str, Any]]:
        docs = self._list_docs(
            COL_CHAT,
            [_q_equal("user_id", [str(user_id)]), _q_order_desc("$createdAt"), _q_limit(min(limit, 100))],
        )
        items = [self._map_chat(d) for d in docs]
        items.reverse()
        return items

    def add_chat_message(
        self,
        user_id: str | int,
        role: str,
        content: str,
        actions: list[dict[str, Any]] | None = None,
        tts_clip_id: str = "",
    ) -> dict[str, Any]:
        now = time.time()
        actions_list = actions or []
        doc_id = f"m_{int(now * 1000)}_{secrets.token_hex(5)}"
        doc = self._create_doc(
            COL_CHAT,
            doc_id,
            {
                "user_id": str(user_id),
                "role": role,
                "content": content[:4000],
                "actions_json": json.dumps(actions_list, ensure_ascii=False)[:4000],
                "tts_clip_id": tts_clip_id[:64],
                "created_at": now,
            },
        )
        return self._map_chat(doc)

    def clear_chat_messages(self, user_id: str | int) -> None:
        uid = str(user_id)
        for _ in range(10):
            docs = self._list_docs(COL_CHAT, [_q_equal("user_id", [uid]), _q_limit(50)])
            if not docs:
                break
            for d in docs:
                self._delete_doc(COL_CHAT, str(d["$id"]))

    # --- USER SETTINGS ---
    def get_user_settings(self, user_id: str | int) -> dict[str, Any]:
        uid = str(user_id)
        doc = self._get_doc(COL_SETTINGS, uid)
        env_key = os.environ.get("GROQ_API_KEY", "").strip()
        env_model = os.environ.get("GROQ_MODEL", "qwen/qwen3.8-27b").strip() or "qwen/qwen3.8-27b"
        env_voice = os.environ.get("TTS_VOICE", "ro-RO-AlinaNeural").strip() or "ro-RO-AlinaNeural"

        if not doc:
            doc = self._create_doc(
                COL_SETTINGS,
                uid,
                {
                    "user_id": uid,
                    "groq_api_key": "",
                    "groq_model": env_model,
                    "tts_voice": env_voice,
                    "tts_enabled": True,
                },
            )

        saved_key = str(doc.get("groq_api_key") or "").strip()
        effective_key = saved_key or env_key
        saved_model = str(doc.get("groq_model") or "").strip()
        saved_voice = str(doc.get("tts_voice") or "").strip()
        return {
            "groq_api_key": effective_key,
            "has_groq_key": bool(effective_key),
            "groq_model": saved_model or env_model,
            "tts_voice": saved_voice or env_voice,
            "tts_enabled": bool(doc.get("tts_enabled") if doc.get("tts_enabled") is not None else True),
        }

    def update_user_settings(
        self,
        user_id: str | int,
        *,
        groq_api_key: str | None = None,
        groq_model: str | None = None,
        tts_voice: str | None = None,
        tts_enabled: bool | None = None,
    ) -> dict[str, Any]:
        uid = str(user_id)
        # Ensure doc exists first
        current = self.get_user_settings(uid)
        patch: dict[str, Any] = {}
        if groq_api_key is not None:
            patch["groq_api_key"] = groq_api_key.strip()[:256]
        if groq_model is not None and groq_model.strip():
            patch["groq_model"] = groq_model.strip()[:128]
        if tts_voice is not None and tts_voice.strip():
            patch["tts_voice"] = tts_voice.strip()[:64]
        if tts_enabled is not None:
            patch["tts_enabled"] = bool(tts_enabled)
        if patch:
            self._update_doc(COL_SETTINGS, uid, patch)
            return self.get_user_settings(uid)
        return current


store = AppwriteStore()
