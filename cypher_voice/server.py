"""HTTP + WebSocket server (aiohttp)."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
from pathlib import Path
from urllib.parse import urlsplit

import segno
from aiohttp import WSMsgType, web

from . import __version__
from .auth import COOKIE, AuthStore
from .config import Config
from .router import Intent, Router, rules_route
from .sessions import Hub, SessionManager, UserError
from .speech import make_stt, make_tts, speakable

log = logging.getLogger("cypher.server")

WEB_DIR = Path(__file__).with_name("web")
MAX_AUDIO = 25 * 1024 * 1024
PUBLIC_API = {"/api/pair", "/api/health"}

CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
       "media-src 'self' blob:; connect-src 'self'; manifest-src 'self'; worker-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")

K_CONFIG = web.AppKey("config", Config)
K_AUTH = web.AppKey("auth", AuthStore)
K_HUB = web.AppKey("hub", Hub)
K_MGR = web.AppKey("manager", SessionManager)
K_ROUTER = web.AppKey("router", Router)
K_SPEECH = web.AppKey("speech", dict)
K_DEVICE = web.RequestKey("device", dict) if hasattr(web, "RequestKey") else "device"


# --------------------------------------------------------------------------
# middleware
# --------------------------------------------------------------------------

def _token_from(request: web.Request) -> str | None:
    h = request.headers.get("Authorization", "")
    if h.lower().startswith("bearer "):
        return h[7:].strip()
    return request.cookies.get(COOKIE)


def _origin_ok(request: web.Request) -> bool:
    origin = request.headers.get("Origin")
    if not origin:
        return True  # non-browser client (curl, scripts) - still needs a token
    try:
        return urlsplit(origin).netloc.lower() == request.host.lower()
    except ValueError:
        return False


@web.middleware
async def security_mw(request: web.Request, handler):
    try:
        path = request.path
        if path.startswith("/api/"):
            if request.method not in ("GET", "HEAD", "OPTIONS") or path == "/api/ws":
                if not _origin_ok(request):
                    return web.json_response({"error": "cross-origin request refused"}, status=403)
            if path not in PUBLIC_API:
                who = request.app[K_AUTH].check(_token_from(request))
                if who is None:
                    return web.json_response({"error": "not paired"}, status=401)
                request[K_DEVICE] = who
        resp = await handler(request)
    except UserError as e:
        resp = web.json_response({"error": str(e)}, status=e.status)
    except web.HTTPException as e:
        e.headers.setdefault("Content-Security-Policy", CSP)
        e.headers.setdefault("X-Content-Type-Options", "nosniff")
        raise
    if not isinstance(resp, web.WebSocketResponse):
        resp.headers.setdefault("Content-Security-Policy", CSP)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Permissions-Policy", "microphone=(self)")
        if request.path.startswith("/api/"):
            resp.headers.setdefault("Cache-Control", "no-store")
    return resp


async def _json(request: web.Request) -> dict:
    try:
        data = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise UserError("Body must be JSON.")
    if not isinstance(data, dict):
        raise UserError("Body must be a JSON object.")
    return data


# --------------------------------------------------------------------------
# pages
# --------------------------------------------------------------------------

async def index(request: web.Request) -> web.StreamResponse:
    resp = web.FileResponse(WEB_DIR / "index.html")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


def _static(name: str, ctype: str | None = None):
    async def h(request: web.Request) -> web.StreamResponse:
        resp = web.FileResponse(WEB_DIR / name)
        if ctype:
            resp.content_type = ctype
        resp.headers["Cache-Control"] = "no-cache"
        return resp
    return h


# --------------------------------------------------------------------------
# auth endpoints
# --------------------------------------------------------------------------

async def health(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "version": __version__})


async def pair(request: web.Request) -> web.Response:
    data = await _json(request)
    token = request.app[K_AUTH].redeem(str(data.get("code", "")), str(data.get("name", "browser")))
    if token is None:
        return web.json_response({"error": "This pairing link is invalid, used or expired. "
                                           "Restart the server or create a new link from a paired device."},
                                 status=403)
    resp = web.json_response({"ok": True})
    resp.set_cookie(COOKIE, token, httponly=True, samesite="Strict", secure=request.secure,
                    path="/", max_age=365 * 24 * 3600)
    return resp


def pair_url(base: str, code: str) -> str:
    return f"{base.rstrip('/')}/#pair={code}"


def qr_data_uri(data: str) -> str:
    return segno.make(data, error="m").svg_data_uri(scale=6, dark="#000", light="#fff")


async def pair_new(request: web.Request) -> web.Response:
    code = request.app[K_AUTH].new_pair_code()
    url = pair_url(f"{request.scheme}://{request.host}", code)
    return web.json_response({"url": url, "qr": qr_data_uri(url), "expires_in": 600})


async def devices(request: web.Request) -> web.Response:
    return web.json_response({"devices": request.app[K_AUTH].devices(),
                              "you": request[K_DEVICE].get("id")})


async def revoke_device(request: web.Request) -> web.Response:
    ok = request.app[K_AUTH].revoke(request.match_info["id"])
    return web.json_response({"ok": ok}, status=200 if ok else 404)


async def logout(request: web.Request) -> web.Response:
    dev = request[K_DEVICE]
    if dev.get("id") not in (None, "admin"):
        request.app[K_AUTH].revoke(dev["id"])
    resp = web.json_response({"ok": True})
    resp.del_cookie(COOKIE, path="/")
    return resp


# --------------------------------------------------------------------------
# app info / folders
# --------------------------------------------------------------------------

async def me(request: web.Request) -> web.Response:
    cfg = request.app[K_CONFIG]
    sp = request.app[K_SPEECH]
    return web.json_response({
        "version": __version__,
        "device": {k: v for k, v in request[K_DEVICE].items() if k != "hash"},
        "agents": [{"id": n, "title": a.title} for n, a in cfg.agents().items()],
        "default_agent": cfg.default_agent,
        "roots": [str(r) for r in cfg.roots],
        "allow_skip": cfg.allow_skip,
        "stt": sp["stt_name"], "tts": sp["tts_name"],
        "router": request.app[K_ROUTER].provider,
    })


async def folders(request: web.Request) -> web.Response:
    cfg = request.app[K_CONFIG]
    roots = cfg.roots
    path = request.query.get("path", "")
    if not path:
        return web.json_response({"path": "", "parent": None,
                                  "dirs": [{"name": str(r), "path": str(r)} for r in roots if r.is_dir()]})
    p = request.app[K_MGR].check_folder(path)
    dirs = []
    try:
        for e in sorted(os.scandir(p), key=lambda e: e.name.lower()):
            try:
                if e.is_dir() and not e.name.startswith("."):
                    dirs.append({"name": e.name, "path": e.path})
            except OSError:
                continue
    except OSError as e:
        raise UserError(f"Cannot read folder: {e.strerror}")
    parent = None
    if p not in roots and any(p.parent == r or p.parent.is_relative_to(r) for r in roots):
        parent = str(p.parent)
    return web.json_response({"path": str(p), "parent": parent, "dirs": dirs[:500]})


# --------------------------------------------------------------------------
# sessions
# --------------------------------------------------------------------------

async def list_sessions(request: web.Request) -> web.Response:
    return web.json_response({"sessions": request.app[K_MGR].list()})


async def create_session(request: web.Request) -> web.Response:
    d = await _json(request)
    cfg = request.app[K_CONFIG]
    s = await request.app[K_MGR].create(
        agent=str(d.get("agent") or cfg.default_agent),
        folder=str(d.get("folder") or ""),
        title=d.get("title"),
        skip_permissions=bool(d.get("skip_permissions", False)),
        prompt=d.get("prompt"),
    )
    return web.json_response(s.detail(), status=201)


async def get_session(request: web.Request) -> web.Response:
    return web.json_response(request.app[K_MGR].get(request.match_info["sid"]).detail())


async def stop_session(request: web.Request) -> web.Response:
    await request.app[K_MGR].stop(request.match_info["sid"])
    return web.json_response({"ok": True})


async def send_message(request: web.Request) -> web.Response:
    d = await _json(request)
    s = request.app[K_MGR].get(request.match_info["sid"])
    queued = s.send(str(d.get("text", "")))
    return web.json_response({"ok": True, "queued": queued}, status=202)


async def cancel_turn(request: web.Request) -> web.Response:
    s = request.app[K_MGR].get(request.match_info["sid"])
    await s.cancel()
    return web.json_response({"ok": True})


async def answer_permission(request: web.Request) -> web.Response:
    d = await _json(request)
    s = request.app[K_MGR].get(request.match_info["sid"])
    opt = d.get("option_id")
    s.answer_permission(request.match_info["pid"], str(opt) if opt is not None else None)
    return web.json_response({"ok": True})


# --------------------------------------------------------------------------
# voice
# --------------------------------------------------------------------------

async def stt(request: web.Request) -> web.Response:
    sp = request.app[K_SPEECH]
    backend = sp["stt"]
    if backend is None:
        raise UserError(f"Server-side speech-to-text is not enabled (stt.provider = {sp['stt_name']}).", 501)
    if request.content_length and request.content_length > MAX_AUDIO:
        raise UserError("Recording too large.", 413)
    audio = await request.read()
    if not audio:
        raise UserError("Empty recording.")
    try:
        text = await backend.transcribe(audio, request.content_type)
    except UserError:
        raise
    except Exception as e:
        log.exception("transcription failed")
        raise UserError(f"Transcription failed: {e}", 500)
    return web.json_response({"text": text})


async def tts(request: web.Request) -> web.StreamResponse:
    sp = request.app[K_SPEECH]
    d = await _json(request)
    cfg = request.app[K_CONFIG]
    text = speakable(str(d.get("text", "")), int(cfg.section("tts").get("max_chars", 1200)))
    if sp["tts"] is None or not text:
        return web.json_response({"provider": sp["tts_name"], "text": text}, status=200,
                                 headers={"X-TTS": "client"})
    data, mime = await sp["tts"].synth(text)
    return web.Response(body=data, content_type=mime)


async def command(request: web.Request) -> web.Response:
    d = await _json(request)
    text = str(d.get("text", "")).strip()
    if not text:
        raise UserError("Say or type something.")
    current = d.get("current") or None
    router = request.app[K_ROUTER]
    if d.get("direct") and current:
        intent = Intent("send", text=text)  # message box in a session: no routing
    else:
        intent = await router.route(text)
    result = await router.execute(intent, current, raw_text=text)
    return web.json_response(result)


async def route_only(request: web.Request) -> web.Response:
    """Dry run: show how a sentence would be interpreted (rules only)."""
    d = await _json(request)
    cfg = request.app[K_CONFIG]
    intent = rules_route(str(d.get("text", "")), {n: a.title for n, a in cfg.agents().items()})
    return web.json_response(intent.__dict__)


# --------------------------------------------------------------------------
# websocket
# --------------------------------------------------------------------------

async def ws_handler(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse(heartbeat=25)
    await ws.prepare(request)
    hub = request.app[K_HUB]
    q = hub.subscribe()
    await ws.send_json({"type": "hello", "sessions": request.app[K_MGR].list()})

    async def pump():
        while True:
            ev = await q.get()
            await ws.send_json(ev)

    task = asyncio.create_task(pump())
    try:
        async for msg in ws:
            if msg.type == WSMsgType.TEXT and msg.data == "ping":
                await ws.send_str("pong")
            elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                break
    finally:
        task.cancel()
        hub.unsubscribe(q)
    return ws


# --------------------------------------------------------------------------
# app
# --------------------------------------------------------------------------

def build_app(config: Config, auth: AuthStore | None = None) -> web.Application:
    app = web.Application(middlewares=[security_mw], client_max_size=MAX_AUDIO)
    hub = Hub()
    mgr = SessionManager(config, hub)
    app[K_CONFIG] = config
    app[K_AUTH] = auth or AuthStore(config.data_dir)
    app[K_HUB] = hub
    app[K_MGR] = mgr
    app[K_ROUTER] = Router(config, mgr)
    stt_name, stt_backend = make_stt(config)
    tts_name, tts_backend = make_tts(config)
    app[K_SPEECH] = {"stt_name": stt_name, "stt": stt_backend, "tts_name": tts_name, "tts": tts_backend}

    r = app.router
    r.add_get("/", index)
    r.add_get("/sw.js", _static("sw.js", "text/javascript"))
    r.add_get("/manifest.webmanifest", _static("manifest.webmanifest", "application/manifest+json"))
    r.add_static("/static/", WEB_DIR, show_index=False)
    r.add_get("/api/health", health)
    r.add_post("/api/pair", pair)
    r.add_post("/api/pair/new", pair_new)
    r.add_post("/api/logout", logout)
    r.add_get("/api/devices", devices)
    r.add_delete("/api/devices/{id}", revoke_device)
    r.add_get("/api/me", me)
    r.add_get("/api/folders", folders)
    r.add_get("/api/sessions", list_sessions)
    r.add_post("/api/sessions", create_session)
    r.add_get("/api/sessions/{sid}", get_session)
    r.add_delete("/api/sessions/{sid}", stop_session)
    r.add_post("/api/sessions/{sid}/messages", send_message)
    r.add_post("/api/sessions/{sid}/cancel", cancel_turn)
    r.add_post("/api/sessions/{sid}/permissions/{pid}", answer_permission)
    r.add_post("/api/stt", stt)
    r.add_post("/api/tts", tts)
    r.add_post("/api/command", command)
    r.add_post("/api/route", route_only)
    r.add_get("/api/ws", ws_handler)

    async def cleanup(app: web.Application) -> None:
        await mgr.shutdown()

    app.on_cleanup.append(cleanup)
    return app


def is_loopback(host: str) -> bool:
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False
