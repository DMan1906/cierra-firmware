"""Cierra Smart Speaker Mobile-First WebApp & FastAPI Backend."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

# Load .env from project root or webapp/ without overriding Dokploy runtime env vars
load_dotenv(BASE_DIR.parent / ".env", override=False)
load_dotenv(BASE_DIR / ".env", override=False)

import appwrite_store  # noqa: E402
import cierra_bridge  # noqa: E402
import database  # noqa: E402
import firmware_service  # noqa: E402
import groq_service  # noqa: E402
import music_service  # noqa: E402
import timer_service  # noqa: E402
import tts_service  # noqa: E402

database.init_db()
cierra_bridge.audio_manager.set_track_resolver(music_service.resolve_audio_stream_url)

app = FastAPI(title="Cierra Smart Speaker API", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(appwrite_store.AppwriteError)
async def handle_appwrite_error(_request: Request, exc: appwrite_store.AppwriteError):
    return JSONResponse(status_code=502, content={"detail": str(exc), "storage": database.get_storage_info()})


# --- AUTH DEPENDENCY ---
def require_user(authorization: str = Header(default="")) -> dict[str, Any]:
    token = ""
    if authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    user = database.get_user_by_token(token)
    if not user:
        raise HTTPException(status_code=401, detail="Neautentificat. Te rugăm să te conectezi.")
    user["token"] = token
    return user


# --- REQUEST MODELS ---
class AuthRequest(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=4, max_length=128)


class ClaimCreateRequest(BaseModel):
    speaker_name: str = "Boxa Cierra"


class LinkSpeakerRequest(BaseModel):
    uuid: str = Field(min_length=8, max_length=64)
    name: str = "Boxa Cierra"
    ip: str = ""
    audio_port: int = 4444
    cmd_port: int = 4445


class VolumeRequest(BaseModel):
    volume: int = Field(ge=0, le=100)


class ToneRequest(BaseModel):
    tone: str = Field(pattern="^(test_audio|notify|alert)$")


class CreateDeviceRequest(BaseModel):
    name: str = Field(min_length=1, max_length=48)
    device_type: str = "lamp"
    slug: str | None = None
    mac_address: str = ""


class UpdateDeviceRequest(BaseModel):
    name: str | None = None
    device_type: str | None = None


class ToggleDeviceRequest(BaseModel):
    state: int | None = None


class PlayMusicRequest(BaseModel):
    video_id: str
    title: str = ""
    artist: str = ""
    duration: str = ""
    thumbnail: str = ""
    queue: list[dict[str, Any]] = Field(default_factory=list)


class TriggerOtaRequest(BaseModel):
    target: str = Field(pattern="^(s3|c6)$")


class ChatSendRequest(BaseModel):
    message: str = Field(min_length=1, max_length=1000)


class SettingsUpdateRequest(BaseModel):
    groq_api_key: str | None = None
    groq_model: str | None = None
    tts_voice: str | None = None
    tts_enabled: bool | None = None


def _enrich_speaker(sp: dict[str, Any] | None) -> dict[str, Any] | None:
    if not sp:
        return None
    out = dict(sp)
    meta = cierra_bridge.ws_hub.get_live_meta(out.get("uuid"))
    out["cloud_connected"] = meta["cloud_connected"]
    out["c6_online"] = meta["c6_online"]
    out["fw_version"] = meta["fw_version"]
    out["c6_fw_version"] = meta["c6_fw_version"]
    out["ota_status"] = meta["ota_status"]
    out["firmware_update"] = firmware_service.build_update_summary(
        meta["fw_version"], meta["c6_fw_version"]
    )
    return out


# --- HEALTH & CLOUD WEBSOCKET BRIDGE (DOKPLOY) ---
@app.get("/health")
@app.get("/api/health")
def api_health():
    return {
        "status": "ok",
        "cloud_speakers_online": len(cierra_bridge.ws_hub.list_connected()),
        "storage": database.get_storage_info(),
    }


@app.websocket("/ws/speaker/{speaker_uuid}")
async def ws_speaker_tunnel(websocket: WebSocket, speaker_uuid: str, claim: str = Query(default="")):
    """Persistent outbound WebSocket tunnel initiated by XIAO ESP32-S3 (works through NAT / Dokploy HTTPS)."""
    await websocket.accept()
    clean_uuid = speaker_uuid.strip().lower()
    loop = asyncio.get_running_loop()
    client_ip = websocket.client.host if websocket.client else ""
    cierra_bridge.ws_hub.register(clean_uuid, websocket, loop, ip=client_ip)

    async def _try_claim(code_str: str, ip_val: str = "", vol_val: int | None = None) -> dict[str, Any] | None:
        if not code_str:
            return None
        claimed = database.consume_claim_code(code_str, clean_uuid, ip=ip_val or client_ip, volume=vol_val)
        if not claimed:
            return None
        try:
            await websocket.send_text(json.dumps({"type": "claimed", "ok": True}, separators=(",", ":")))
        except Exception:
            pass
        return claimed["speaker"]

    sp = await _try_claim(claim, ip_val=client_ip) if claim else database.find_speaker_by_uuid(clean_uuid)
    if sp:
        database.update_speaker_runtime(sp["id"], last_seen=time.time())
        for dev in database.list_devices(sp["user_id"]):
            try:
                await websocket.send_text(
                    json.dumps({"action": "register_device", "device": dev["slug"]}, separators=(",", ":"))
                )
            except Exception:
                break

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue

            if msg.get("type") == "hello":
                hello_ip = msg.get("ip") or client_ip
                hello_vol = msg.get("volume")
                hello_fw = str(msg.get("fw_version") or "").strip()
                hello_c6_fw = str(msg.get("c6_fw_version") or "").strip()
                cierra_bridge.ws_hub.update_meta(
                    clean_uuid,
                    ip=hello_ip,
                    volume=hello_vol,
                    c6_online=msg.get("c6_online"),
                    tts_mono=bool(msg.get("tts_mono", False)),
                    adpcm=bool(msg.get("adpcm", False)),
                    fw_version=hello_fw or None,
                    c6_fw_version=hello_c6_fw or None,
                )
                hello_claim = str(msg.get("claim_code") or "").strip()
                just_claimed = False
                if hello_claim:
                    claimed_sp = await _try_claim(hello_claim, ip_val=hello_ip, vol_val=hello_vol)
                    if claimed_sp:
                        sp = claimed_sp
                        just_claimed = True
                        for dev in database.list_devices(sp["user_id"]):
                            try:
                                await websocket.send_text(
                                    json.dumps({"action": "register_device", "device": dev["slug"]}, separators=(",", ":"))
                                )
                            except Exception:
                                break
                if sp:
                    # Dacă boxa a fost repornită și are alt volum decât cel salvat în cont, sincronizăm volumul contului pe S3 (NVS)
                    saved_vol = sp.get("volume")
                    if (
                        not just_claimed
                        and saved_vol is not None
                        and hello_vol is not None
                        and int(saved_vol) != int(hello_vol)
                    ):
                        try:
                            await websocket.send_text(
                                json.dumps({"action": "volume", "val": int(saved_vol)}, separators=(",", ":"))
                            )
                        except Exception:
                            pass
                        sync_vol = int(saved_vol)
                    else:
                        sync_vol = hello_vol

                    sp = database.update_speaker_runtime(
                        sp["id"],
                        ip=hello_ip or sp["ip"] or "cloud-ws",
                        volume=sync_vol,
                        last_seen=time.time(),
                    ) or sp
            elif msg.get("type") == "buf":
                cierra_bridge.ws_hub.update_buffer_ms(clean_uuid, int(msg.get("ms", 0)))
            elif msg.get("type") == "ota_status":
                cierra_bridge.ws_hub.update_ota_status(
                    clean_uuid,
                    target=str(msg.get("target") or "s3"),
                    status=str(msg.get("status") or ""),
                    pct=int(msg.get("pct", 0) or 0),
                    version=str(msg.get("version") or ""),
                    msg=str(msg.get("msg") or ""),
                )
            elif "ok" in msg:
                cierra_bridge.ws_hub.notify_ack(clean_uuid, msg)
                if msg.get("fw_version") or msg.get("c6_fw_version"):
                    cierra_bridge.ws_hub.update_meta(
                        clean_uuid,
                        fw_version=str(msg.get("fw_version") or "") or None,
                        c6_fw_version=str(msg.get("c6_fw_version") or "") or None,
                        c6_online=msg.get("c6_online"),
                    )
            elif msg.get("event"):
                ev_name = str(msg.get("event") or "")
                dev_slug = str(msg.get("device") or "")
                ev_val = int(msg.get("val", 0) or 0)
                ev_mac = str(msg.get("mac") or "").strip().upper()
                ev_fw = str(msg.get("fw") or "").strip()
                cierra_bridge.ws_hub.update_meta(
                    clean_uuid,
                    c6_online=True,
                    c6_fw_version=ev_fw if (dev_slug == "c6" and ev_fw) else None,
                )

                if ev_name == "ota_status":
                    cierra_bridge.ws_hub.update_ota_status(
                        clean_uuid,
                        target=str(msg.get("target") or "c6"),
                        status=str(msg.get("status") or ""),
                        pct=int(msg.get("pct", 0) or 0),
                        version=str(msg.get("version") or ""),
                        msg=str(msg.get("msg") or ""),
                    )
                if ev_name in ("announce", "paired") or (ev_name == "state" and ev_mac):
                    cierra_bridge.ws_hub.record_discovered_node(
                        clean_uuid, ev_mac, dev_slug or "lampa", ev_val, ev_name
                    )
                if ev_name == "state" and dev_slug:
                    database.update_device_state_by_speaker_uuid(clean_uuid, dev_slug, ev_val)
    except WebSocketDisconnect:
        pass
    finally:
        cierra_bridge.ws_hub.unregister(clean_uuid, websocket)


# --- ZERO-UUID SETUP CLAIM ENDPOINTS ---
@app.post("/api/setup/claim")
def api_create_claim(body: ClaimCreateRequest, user: dict[str, Any] = Depends(require_user)):
    return database.create_claim_code(user["id"], speaker_name=body.speaker_name)


@app.get("/api/setup/claim/{code}")
def api_claim_status(code: str, user: dict[str, Any] = Depends(require_user)):
    status = database.get_claim_status(user["id"], code)
    if status.get("speaker"):
        status["speaker"]["cloud_connected"] = cierra_bridge.ws_hub.is_connected(status["speaker"]["uuid"])
    return status


# --- AUTH ROUTES ---
@app.post("/api/auth/register")
def api_register(body: AuthRequest):
    try:
        return database.create_user(body.username, body.password)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/auth/login")
def api_login(body: AuthRequest):
    user = database.authenticate_user(body.username, body.password)
    if not user:
        raise HTTPException(status_code=401, detail="Utilizator sau parolă incorectă.")
    return user


@app.get("/api/auth/me")
def api_me(user: dict[str, Any] = Depends(require_user)):
    return {"id": user["id"], "username": user["username"]}


@app.post("/api/auth/logout")
def api_logout(user: dict[str, Any] = Depends(require_user)):
    database.delete_session(user["token"])
    return {"ok": True}


# --- SPEAKER & UUID PAIRING ROUTES ---
@app.get("/api/speakers/discover")
async def api_discover_speakers(user: dict[str, Any] = Depends(require_user)):
    found = await asyncio.to_thread(cierra_bridge.discover_speakers, 4444, 2.0)
    # Refresh IP for already-linked speakers if found on LAN
    user_speakers = database.list_speakers(user["id"])
    by_uuid = {s["uuid"]: s for s in user_speakers}
    for sp in found:
        if sp["uuid"] in by_uuid:
            database.update_speaker_runtime(
                by_uuid[sp["uuid"]]["id"],
                ip=sp["ip"],
                volume=sp.get("volume"),
                last_seen=time.time(),
            )
    return {"discovered": found}


@app.get("/api/speakers")
def api_list_speakers(user: dict[str, Any] = Depends(require_user)):
    speakers = [_enrich_speaker(sp) for sp in database.list_speakers(user["id"])]
    return {"speakers": speakers}


@app.post("/api/speakers/link")
async def api_link_speaker(body: LinkSpeakerRequest, user: dict[str, Any] = Depends(require_user)):
    ip = body.ip.strip()
    audio_port = body.audio_port
    cmd_port = body.cmd_port

    # Check already-connected Cloud WebSocket speakers or LAN discovery by UUID
    if not ip:
        discovered = await asyncio.to_thread(cierra_bridge.discover_speakers, 4444, 1.5)
        for sp in discovered:
            if sp["uuid"].lower() == body.uuid.strip().lower():
                ip = sp["ip"]
                audio_port = sp["audio_port"]
                cmd_port = sp["cmd_port"]
                break

    try:
        speaker = database.link_speaker(
            user["id"],
            body.uuid,
            name=body.name,
            ip=ip,
            audio_port=audio_port,
            cmd_port=cmd_port,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Sync existing accessory devices to the newly linked speaker
    if cierra_bridge.speaker_is_reachable(speaker):
        for dev in database.list_devices(user["id"]):
            cierra_bridge.send_speaker_command(
                speaker,
                {"action": "register_device", "device": dev["slug"]},
                wait_ack=False,
            )
    speaker["cloud_connected"] = cierra_bridge.ws_hub.is_connected(speaker["uuid"])
    return {"speaker": speaker}


@app.delete("/api/speakers/{speaker_id}")
def api_delete_speaker(speaker_id: str, user: dict[str, Any] = Depends(require_user)):
    if not database.delete_speaker(user["id"], speaker_id):
        raise HTTPException(status_code=404, detail="Boxa nu a fost găsită.")
    return {"ok": True}


@app.post("/api/speakers/{speaker_id}/ping")
async def api_ping_speaker(speaker_id: str, user: dict[str, Any] = Depends(require_user)):
    speaker = database.get_speaker(user["id"], speaker_id)
    if not speaker:
        raise HTTPException(status_code=404, detail="Boxa nu a fost găsită.")

    res = await asyncio.to_thread(cierra_bridge.send_speaker_command, speaker, {"action": "ping"}, wait_ack=True)
    if not res.get("ack"):
        # Re-discover in case DHCP IP changed
        discovered = await asyncio.to_thread(cierra_bridge.discover_speakers, 4444, 1.8)
        for sp in discovered:
            if sp["uuid"].lower() == speaker["uuid"].lower():
                speaker = database.update_speaker_runtime(
                    speaker["id"], ip=sp["ip"], volume=sp.get("volume"), last_seen=time.time()
                )
                res = await asyncio.to_thread(
                    cierra_bridge.send_speaker_command, speaker, {"action": "ping"}, wait_ack=True
                )
                break
    else:
        ack = res["ack"]
        speaker = database.update_speaker_runtime(
            speaker["id"],
            ip=ack.get("ip") or speaker["ip"],
            volume=ack.get("volume"),
            last_seen=time.time(),
        )

    if speaker:
        speaker = _enrich_speaker(speaker)
    return {"online": bool(res.get("ack")), "ack": res.get("ack"), "speaker": speaker}


@app.post("/api/speakers/{speaker_id}/volume")
def api_speaker_volume(speaker_id: str, body: VolumeRequest, user: dict[str, Any] = Depends(require_user)):
    speaker = database.get_speaker(user["id"], speaker_id)
    if not speaker:
        raise HTTPException(status_code=404, detail="Boxa nu a fost găsită.")
    updated = database.update_speaker_runtime(speaker_id, volume=body.volume)
    cierra_bridge.audio_manager.set_gain(body.volume)
    cmd = cierra_bridge.send_speaker_command(updated, {"action": "volume", "val": body.volume}, wait_ack=False)
    return {"speaker": updated, "sent": cmd["sent"]}


@app.post("/api/speakers/{speaker_id}/tone")
def api_speaker_tone(speaker_id: str, body: ToneRequest, user: dict[str, Any] = Depends(require_user)):
    speaker = database.get_speaker(user["id"], speaker_id)
    if not speaker:
        raise HTTPException(status_code=404, detail="Boxa nu a fost găsită.")
    cmd = cierra_bridge.send_speaker_command(speaker, {"action": body.tone}, wait_ack=True)
    return {"ok": True, "sent": cmd["sent"], "ack": cmd.get("ack")}


@app.post("/api/speakers/{speaker_id}/setup_mode")
def api_speaker_setup_mode(speaker_id: str, user: dict[str, Any] = Depends(require_user)):
    speaker = database.get_speaker(user["id"], speaker_id)
    if not speaker:
        raise HTTPException(status_code=404, detail="Boxa nu a fost găsită.")
    cmd = cierra_bridge.send_speaker_command(speaker, {"action": "setup_mode"}, wait_ack=False)
    return {"ok": True, "sent": cmd["sent"]}


# --- ACCESSORY DEVICES (XIAO ESP32-C6 NODES) ---
@app.get("/api/devices")
def api_list_devices(user: dict[str, Any] = Depends(require_user)):
    return {"devices": database.list_devices(user["id"])}


@app.post("/api/devices/discover")
async def api_discover_devices(user: dict[str, Any] = Depends(require_user)):
    speaker = database.get_primary_speaker(user["id"])
    if not cierra_bridge.speaker_is_reachable(speaker):
        raise HTTPException(
            status_code=400,
            detail="Conectează mai întâi boxa Cierra (online) ca să scanezi dispozitivele ESP-NOW din apropiere.",
        )

    await asyncio.to_thread(
        cierra_bridge.send_speaker_command,
        speaker,
        {"action": "discover_devices"},
        wait_ack=False,
    )
    # Oferă timp nodurilor XIAO ESP32-C6 din cameră să răspundă cu pachetul ESP-NOW 'announce'
    await asyncio.sleep(1.6)

    nodes = cierra_bridge.ws_hub.list_discovered_nodes(speaker["uuid"], max_age_sec=25.0)
    existing = database.list_devices(user["id"])
    by_mac = {str(d.get("mac_address") or "").strip().upper(): d for d in existing if d.get("mac_address")}
    by_slug = {str(d.get("slug") or "").strip().lower(): d for d in existing if d.get("slug")}

    enriched: list[dict[str, Any]] = []
    for n in nodes:
        mac = str(n.get("mac") or "").strip().upper()
        slug = str(n.get("slug") or "lampa").strip()
        matched = by_mac.get(mac) if mac else None
        if not matched and not mac:
            matched = by_slug.get(slug.lower())
        enriched.append(
            {
                "mac": mac,
                "slug": slug,
                "state": int(n.get("state", 0) or 0),
                "event": n.get("event") or "announce",
                "already_paired": matched is not None,
                "paired_device_id": matched["id"] if matched else None,
                "paired_device_name": matched["name"] if matched else "",
            }
        )
    return {"nodes": enriched, "speaker_online": True}


@app.post("/api/devices")
def api_create_device(body: CreateDeviceRequest, user: dict[str, Any] = Depends(require_user)):
    clean_mac = body.mac_address.strip().upper()
    try:
        dev = database.create_device(
            user["id"],
            name=body.name,
            device_type=body.device_type,
            slug=body.slug,
            mac_address=clean_mac,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    speaker = database.get_primary_speaker(user["id"])
    synced = False
    paired_over_air = False
    if cierra_bridge.speaker_is_reachable(speaker):
        if clean_mac:
            pair_cmd = cierra_bridge.send_speaker_command(
                speaker,
                {"action": "pair_device", "device": dev["slug"], "mac": clean_mac},
                wait_ack=True,
            )
            paired_over_air = bool(pair_cmd.get("sent"))
        cmd = cierra_bridge.send_speaker_command(
            speaker, {"action": "register_device", "device": dev["slug"]}, wait_ack=True
        )
        synced = bool(cmd.get("sent")) or paired_over_air
    return {"device": dev, "synced_to_speaker": synced, "paired_over_air": paired_over_air}


@app.post("/api/devices/{device_id}/pair")
def api_pair_device(device_id: str, user: dict[str, Any] = Depends(require_user)):
    dev = database.get_device(user["id"], device_id)
    if not dev:
        raise HTTPException(status_code=404, detail="Dispozitivul nu a fost găsit.")
    speaker = database.get_primary_speaker(user["id"])
    if not cierra_bridge.speaker_is_reachable(speaker):
        raise HTTPException(status_code=400, detail="Boxa Cierra este offline.")
    payload: dict[str, Any] = {"action": "pair_device", "device": dev["slug"]}
    if dev.get("mac_address"):
        payload["mac"] = str(dev["mac_address"]).strip().upper()
    cmd = cierra_bridge.send_speaker_command(speaker, payload, wait_ack=True)
    return {"ok": True, "sent": bool(cmd.get("sent")), "device": dev}


@app.patch("/api/devices/{device_id}")
def api_update_device(device_id: str, body: UpdateDeviceRequest, user: dict[str, Any] = Depends(require_user)):
    dev = database.update_device(user["id"], device_id, name=body.name, device_type=body.device_type)
    if not dev:
        raise HTTPException(status_code=404, detail="Dispozitivul nu a fost găsit.")
    return {"device": dev}


@app.post("/api/devices/{device_id}/toggle")
def api_toggle_device(device_id: str, body: ToggleDeviceRequest, user: dict[str, Any] = Depends(require_user)):
    dev = database.get_device(user["id"], device_id)
    if not dev:
        raise HTTPException(status_code=404, detail="Dispozitivul nu a fost găsit.")
    new_state = (1 if body.state else 0) if body.state is not None else (0 if dev["state"] else 1)
    updated = database.update_device(user["id"], device_id, state=new_state)
    speaker = database.get_primary_speaker(user["id"])
    relay_payload: dict[str, Any] = {"action": "relay", "device": dev["slug"], "state": new_state}
    if dev.get("mac_address"):
        relay_payload["mac"] = str(dev["mac_address"]).strip().upper()
    cmd = cierra_bridge.send_speaker_command(
        speaker,
        relay_payload,
        wait_ack=True,
    )
    return {"device": updated, "sent": cmd["sent"], "ack": cmd.get("ack")}


@app.delete("/api/devices/{device_id}")
def api_delete_device(device_id: str, user: dict[str, Any] = Depends(require_user)):
    if not database.delete_device(user["id"], device_id):
        raise HTTPException(status_code=404, detail="Dispozitivul nu a fost găsit.")
    return {"ok": True}


# --- YOUTUBE MUSIC ROUTES ---
@app.get("/api/music/search")
async def api_music_search(q: str = Query(min_length=1), user: dict[str, Any] = Depends(require_user)):
    try:
        items = await asyncio.to_thread(music_service.search_youtube_music, q, 12)
        return {"results": items}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Căutarea YouTube Music a eșuat: {exc}") from exc


@app.post("/api/music/play")
async def api_music_play(body: PlayMusicRequest, user: dict[str, Any] = Depends(require_user)):
    speaker = database.get_primary_speaker(user["id"])
    if not cierra_bridge.speaker_is_reachable(speaker):
        raise HTTPException(
            status_code=400,
            detail="Conectează mai întâi boxa Cierra (Cloud WebSocket sau IP activ pe Wi-Fi).",
        )

    try:
        resolved = await asyncio.to_thread(music_service.resolve_audio_stream_url, body.video_id)
    except Exception as exc:
        # Folosim 422 (nu 502) ca proxy-ul Dokploy/Cloudflare să nu ascundă mesajul exact de eroare
        raise HTTPException(status_code=422, detail=f"Nu am putut porni piesa: {exc}") from exc

    track = {
        "video_id": body.video_id,
        "title": body.title or resolved["title"],
        "artist": body.artist or resolved["artist"],
        "duration": body.duration or resolved["duration"],
        "thumbnail": body.thumbnail or resolved["thumbnail"],
    }
    cierra_bridge.audio_manager.play_url(
        speaker,
        resolved["stream_url"],
        track,
        http_headers=resolved.get("http_headers"),
        queue=body.queue if body.queue else None,
    )
    return {"ok": True, "status": cierra_bridge.audio_manager.get_status()}


@app.post("/api/music/next")
async def api_music_next(user: dict[str, Any] = Depends(require_user)):
    speaker = database.get_primary_speaker(user["id"])
    nxt = await asyncio.to_thread(cierra_bridge.audio_manager.play_next, speaker)
    if not nxt:
        raise HTTPException(status_code=404, detail="Nu mai există piese în coada de redare.")
    return {"ok": True, "track": nxt, "status": cierra_bridge.audio_manager.get_status()}


@app.post("/api/music/pause")
def api_music_pause(user: dict[str, Any] = Depends(require_user)):
    cierra_bridge.audio_manager.pause()
    return {"status": cierra_bridge.audio_manager.get_status()}


@app.post("/api/music/resume")
def api_music_resume(user: dict[str, Any] = Depends(require_user)):
    cierra_bridge.audio_manager.resume()
    return {"status": cierra_bridge.audio_manager.get_status()}


@app.post("/api/music/stop")
def api_music_stop(user: dict[str, Any] = Depends(require_user)):
    cierra_bridge.audio_manager.stop()
    return {"status": cierra_bridge.audio_manager.get_status()}


@app.get("/api/music/status")
def api_music_status(user: dict[str, Any] = Depends(require_user)):
    return {"status": cierra_bridge.audio_manager.get_status()}


# --- GROQ CHATBOT + TTS ROUTES ---
@app.get("/api/chat/history")
def api_chat_history(user: dict[str, Any] = Depends(require_user)):
    return {"messages": database.list_chat_messages(user["id"], limit=50)}


@app.delete("/api/chat/history")
def api_chat_clear(user: dict[str, Any] = Depends(require_user)):
    database.clear_chat_messages(user["id"])
    return {"ok": True}


@app.post("/api/chat/send")
async def api_chat_send(body: ChatSendRequest, user: dict[str, Any] = Depends(require_user)):
    settings = database.get_user_settings(user["id"])
    speaker = database.get_primary_speaker(user["id"])

    try:
        reply_text, actions, used_model, deferred_music = await groq_service.run_groq_chat(
            user["id"], body.message, settings, speaker
        )
    except groq_service.GroqApiError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Eroare neașteptată chat: {exc}") from exc

    tts_clip_id = ""
    tts_sent_to_speaker = False
    tts_error = ""
    if settings.get("tts_enabled", True):
        try:
            tts_clip_id, _mp3, pcm_bytes = await tts_service.synthesize_tts(
                reply_text, voice=settings.get("tts_voice", "ro-RO-AlinaNeural")
            )
            if pcm_bytes:
                tts_sent_to_speaker = cierra_bridge.audio_manager.stream_tts_pcm(
                    speaker,
                    pcm_bytes,
                    on_complete_play=deferred_music,
                )
        except Exception as exc:
            tts_error = str(exc)

    # Dacă TTS este dezactivat sau a eșuat, pornim imediat muzica cerută ca să nu se piardă comanda
    if deferred_music and not tts_sent_to_speaker:
        cierra_bridge.audio_manager.play_url(
            deferred_music["speaker"],
            deferred_music["stream_url"],
            deferred_music["track"],
            http_headers=deferred_music.get("http_headers"),
            queue=deferred_music.get("queue"),
        )

    user_msg = database.add_chat_message(user["id"], "user", body.message)
    assistant_msg = database.add_chat_message(
        user["id"], "assistant", reply_text, actions=actions, tts_clip_id=tts_clip_id
    )
    updated_speaker = _enrich_speaker(database.get_primary_speaker(user["id"]))
    return {
        "user_message": user_msg,
        "assistant_message": assistant_msg,
        "used_model": used_model,
        "tts_clip_url": f"/api/tts/{tts_clip_id}" if tts_clip_id else "",
        "tts_sent_to_speaker": tts_sent_to_speaker,
        "tts_error": tts_error,
        "devices": database.list_devices(user["id"]),
        "speaker": updated_speaker,
        "timers": timer_service.timer_manager.list_for_user(user["id"]),
        "music_status": cierra_bridge.audio_manager.get_status(),
    }


@app.post("/api/chat/transcribe")
async def api_chat_transcribe(
    request: Request,
    filename: str = Query(default="voice.webm"),
    user: dict[str, Any] = Depends(require_user),
):
    settings = database.get_user_settings(user["id"])
    raw_audio = await request.body()
    content_type = request.headers.get("content-type", "audio/webm").split(";")[0].strip() or "audio/webm"
    try:
        text = await groq_service.transcribe_audio_groq(
            settings.get("groq_api_key", ""),
            raw_audio,
            filename=filename,
            content_type=content_type,
            language="ro",
        )
    except groq_service.GroqApiError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return {"text": text}


# --- TIMERS & SCHEDULED ACTIONS ---
@app.get("/api/timers")
def api_list_timers(user: dict[str, Any] = Depends(require_user)):
    return {"timers": timer_service.timer_manager.list_for_user(user["id"])}


@app.delete("/api/timers/{timer_id}")
def api_cancel_timer(timer_id: str, user: dict[str, Any] = Depends(require_user)):
    cancelled = timer_service.timer_manager.cancel(user["id"], timer_id)
    if not cancelled:
        raise HTTPException(status_code=404, detail="Timerul nu a fost găsit.")
    return {"ok": True, "cancelled": cancelled, "timers": timer_service.timer_manager.list_for_user(user["id"])}


# --- LIVE POLLING SYNC (MUSIC + SPEAKER + OTA + DEVICES + TIMERS) ---
@app.get("/api/live/state")
def api_live_state(user: dict[str, Any] = Depends(require_user)):
    sp = _enrich_speaker(database.get_primary_speaker(user["id"]))
    return {
        "music_status": cierra_bridge.audio_manager.get_status(),
        "speaker": sp,
        "devices": database.list_devices(user["id"]),
        "timers": timer_service.timer_manager.list_for_user(user["id"]),
    }


# --- OVER-THE-AIR (OTA) FIRMWARE UPDATES FOR XIAO S3 & C6 HUB ---
@app.get("/api/firmware/status")
def api_firmware_status(user: dict[str, Any] = Depends(require_user)):
    sp = _enrich_speaker(database.get_primary_speaker(user["id"]))
    s3_fw = sp["fw_version"] if sp else ""
    c6_fw = sp["c6_fw_version"] if sp else ""
    return {
        "updates": firmware_service.build_update_summary(s3_fw, c6_fw),
        "ota_status": sp.get("ota_status") if sp else None,
    }


@app.post("/api/firmware/upload")
async def api_firmware_upload(
    request: Request,
    target: str = Query(pattern="^(s3|c6)$"),
    version: str = Query(min_length=1, max_length=32),
    notes: str = Query(default="", max_length=300),
    user: dict[str, Any] = Depends(require_user),
):
    raw_bin = await request.body()
    try:
        saved = firmware_service.save_uploaded_firmware(target, version, raw_bin, notes=notes)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    sp = _enrich_speaker(database.get_primary_speaker(user["id"]))
    return {
        "ok": True,
        "release": saved,
        "speaker": sp,
    }


@app.post("/api/speakers/{speaker_id}/ota")
async def api_trigger_speaker_ota(
    speaker_id: str,
    body: TriggerOtaRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_user),
):
    speaker = database.get_speaker(user["id"], speaker_id)
    if not speaker:
        raise HTTPException(status_code=404, detail="Boxa nu a fost găsită.")
    if not cierra_bridge.ws_hub.is_connected(speaker["uuid"]):
        raise HTTPException(
            status_code=400,
            detail="Boxa Cierra trebuie să fie conectată online (Cloud WebSocket) pentru actualizare OTA.",
        )

    rel = firmware_service.get_release(body.target)
    if not rel:
        raise HTTPException(
            status_code=404,
            detail=f"Nu există niciun fișier firmware publicat pentru {body.target.upper()}.",
        )

    token = firmware_service.create_download_token(body.target, ttl_sec=600.0)
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "https"
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    download_url = f"{proto}://{host}/api/firmware/download/{body.target}?token={token}"

    cierra_bridge.audio_manager.stop()
    cierra_bridge.ws_hub.update_ota_status(
        speaker["uuid"],
        target=body.target,
        status="starting",
        pct=2,
        version=rel["version"],
        msg=f"Se trimite comanda de actualizare {body.target.upper()} v{rel['version']}...",
    )
    cmd = await asyncio.to_thread(
        cierra_bridge.send_speaker_command,
        speaker,
        {
            "action": "ota_update",
            "target": body.target,
            "url": download_url,
            "version": rel["version"],
            "sha256": rel["sha256"],
        },
        wait_ack=True,
        timeout=2.0,
    )
    if not cmd.get("sent"):
        raise HTTPException(status_code=502, detail="Nu am putut trimite comanda OTA către boxă.")
    return {
        "ok": True,
        "target": body.target,
        "version": rel["version"],
        "speaker": _enrich_speaker(speaker),
    }


@app.get("/api/firmware/download/{target}")
def api_download_firmware(target: str, token: str = Query(default="")):
    if not firmware_service.validate_download_token(target, token):
        raise HTTPException(status_code=403, detail="Token OTA invalid sau expirat.")
    rel = firmware_service.get_release(target)
    if not rel or not Path(rel["path"]).is_file():
        raise HTTPException(status_code=404, detail="Fișierul firmware nu a fost găsit.")
    return FileResponse(
        path=rel["path"],
        media_type="application/octet-stream",
        filename=f"cierra_{target}_{rel['version']}.bin",
    )


@app.get("/api/tts/{clip_id}")
def api_get_tts(clip_id: str):
    mp3 = tts_service.get_cached_mp3(clip_id)
    if not mp3:
        raise HTTPException(status_code=404, detail="Clipul audio a expirat.")
    return Response(content=mp3, media_type="audio/mpeg")


# --- SETTINGS & LIVE GROQ MODELS ROUTES ---
@app.get("/api/groq/models")
async def api_groq_models(refresh: bool = Query(default=False), user: dict[str, Any] = Depends(require_user)):
    s = database.get_user_settings(user["id"])
    info = await groq_service.fetch_available_models(s["groq_api_key"], force_refresh=refresh)
    selected = groq_service.pick_best_default_model(info["models"], s["groq_model"])
    if info["source"] == "groq_live" and selected and selected != s["groq_model"]:
        database.update_user_settings(user["id"], groq_model=selected)
    return {
        "models": info["models"],
        "selected_model": selected,
        "source": info["source"],
        "key_valid": info["key_valid"],
        "error": info["error"],
    }


@app.get("/api/settings")
def api_get_settings(user: dict[str, Any] = Depends(require_user)):
    s = database.get_user_settings(user["id"])
    return {
        "has_groq_key": s["has_groq_key"],
        "groq_key_preview": (s["groq_api_key"][:7] + "..." + s["groq_api_key"][-4:]) if len(s["groq_api_key"]) > 12 else "",
        "groq_model": s["groq_model"],
        "tts_voice": s["tts_voice"],
        "tts_enabled": s["tts_enabled"],
        "storage": database.get_storage_info(),
    }


@app.put("/api/settings")
async def api_put_settings(body: SettingsUpdateRequest, user: dict[str, Any] = Depends(require_user)):
    clean_key = groq_service.sanitize_api_key(body.groq_api_key) if body.groq_api_key is not None else None
    s = database.update_user_settings(
        user["id"],
        groq_api_key=clean_key,
        groq_model=body.groq_model,
        tts_voice=body.tts_voice,
        tts_enabled=body.tts_enabled,
    )
    models_info = await groq_service.fetch_available_models(
        s["groq_api_key"], force_refresh=bool(clean_key)
    )
    selected = groq_service.pick_best_default_model(models_info["models"], s["groq_model"])
    if models_info["source"] == "groq_live" and selected and selected != s["groq_model"]:
        s = database.update_user_settings(user["id"], groq_model=selected)
    return {
        "has_groq_key": s["has_groq_key"],
        "groq_key_preview": (s["groq_api_key"][:7] + "..." + s["groq_api_key"][-4:]) if len(s["groq_api_key"]) > 12 else "",
        "groq_model": s["groq_model"],
        "tts_voice": s["tts_voice"],
        "tts_enabled": s["tts_enabled"],
        "models": models_info["models"],
        "models_source": models_info["source"],
        "key_valid": models_info["key_valid"],
        "models_error": models_info["error"],
    }


# --- STATIC MOBILE-FIRST PWA FRONTEND ---
STATIC_DIR = BASE_DIR / "static"
if STATIC_DIR.exists():
    app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")


if __name__ == "__main__":
    import uvicorn

    host = os.environ.get("CIERRA_HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", os.environ.get("CIERRA_PORT", "8000")))
    lan_ip = cierra_bridge.get_lan_ip()
    print("\n========================================================")
    print("  Cierra Smart Speaker — Mobile WebApp Server")
    print(f"  Deschide pe telefon (același Wi-Fi): http://{lan_ip}:{port}")
    print(f"  Local pe PC:                         http://127.0.0.1:{port}")
    print("========================================================\n")
    uvicorn.run(app, host=host, port=port)
