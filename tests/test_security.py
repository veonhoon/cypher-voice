import asyncio

from conftest import client_for, make_config

from cypher_voice.__main__ import main as cli_main
from cypher_voice.auth import AuthStore
from cypher_voice.server import K_AUTH


def run(coro):
    return asyncio.run(coro)


def test_everything_needs_pairing(tmp_path):
    async def main():
        cfg = make_config(tmp_path)
        async with client_for(cfg, paired=False) as (c, app):
            assert (await c.get("/api/health")).status == 200
            for path in ("/api/me", "/api/sessions", "/api/folders", "/api/devices"):
                assert (await c.get(path)).status == 401, path
            assert (await c.post("/api/sessions", json={})).status == 401
            assert (await c.post("/api/command", json={"text": "list sessions"})).status == 401
            # bad code
            r = await c.post("/api/pair", json={"code": "nope"})
            assert r.status == 403
            code = app[K_AUTH].new_pair_code()
            r = await c.post("/api/pair", json={"code": code, "name": "phone"})
            assert r.status == 200
            cookie = r.headers.get("Set-Cookie", "")
            assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
            assert (await c.get("/api/me")).status == 200
            # single use
            c.session.cookie_jar.clear()
            assert (await c.post("/api/pair", json={"code": code})).status == 403
            assert (await c.get("/api/me")).status == 401
    run(main())


def test_bearer_admin_token_and_revoke(tmp_path):
    async def main():
        cfg = make_config(tmp_path)
        async with client_for(cfg, paired=False) as (c, app):
            auth = app[K_AUTH]
            h = {"Authorization": f"Bearer {auth.admin_token}"}
            assert (await c.get("/api/me", headers=h)).status == 200
            assert (await c.get("/api/me", headers={"Authorization": "Bearer wrong"})).status == 401
            r = await c.post("/api/pair/new", headers=h)
            body = await r.json()
            assert "#pair=" in body["url"] and body["qr"].startswith("data:image/svg+xml")
            code = body["url"].split("#pair=")[1]
            await c.post("/api/pair", json={"code": code, "name": "tablet"})
            assert (await c.get("/api/me")).status == 200
            devs = (await (await c.get("/api/devices", headers=h)).json())["devices"]
            assert len(devs) == 1 and "hash" not in devs[0]
            assert (await c.delete(f"/api/devices/{devs[0]['id']}", headers=h)).status == 200
            assert (await c.get("/api/me")).status == 401
    run(main())


def test_cross_origin_refused(tmp_path):
    async def main():
        cfg = make_config(tmp_path)
        async with client_for(cfg) as (c, app):
            r = await c.post("/api/command", json={"text": "list sessions"},
                             headers={"Origin": "https://evil.example"})
            assert r.status == 403
            r = await c.post("/api/command", json={"text": "list sessions"})
            assert r.status == 200
    run(main())


def test_security_headers(tmp_path):
    async def main():
        cfg = make_config(tmp_path)
        async with client_for(cfg) as (c, app):
            r = await c.get("/")
            assert r.status == 200
            assert "default-src 'self'" in r.headers["Content-Security-Policy"]
            assert r.headers["X-Frame-Options"] == "DENY"
    run(main())


def test_tokens_stored_hashed(tmp_path):
    store = AuthStore(tmp_path)
    code = store.new_pair_code()
    token = store.redeem(code, "x")
    raw = (tmp_path / "auth.json").read_text()
    assert token not in raw
    assert store.check(token)["name"] == "x"
    assert AuthStore(tmp_path).check(token) is not None  # persisted
    assert store.redeem(code, "again") is None


def test_refuses_non_loopback_without_lan_flag(tmp_path, capsys):
    rc = cli_main(["--data-dir", str(tmp_path), "serve", "--host", "0.0.0.0", "--port", "9799"])
    assert rc == 2
    assert "--lan" in capsys.readouterr().err
