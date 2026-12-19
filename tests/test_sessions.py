"""End-to-end tests over HTTP + WebSocket against the stub ACP agent."""

import asyncio

from conftest import client_for, fake_agent_spec, make_config, wait_for_event

from cypher_voice.acp import AcpConnection


def run(coro):
    return asyncio.run(coro)


def test_acp_connection_roundtrip(tmp_path):
    async def main():
        import sys
        from conftest import FAKE_AGENT

        updates = []
        conn = AcpConnection([sys.executable, "-u", FAKE_AGENT], str(tmp_path),
                             on_notification=lambda m, p: updates.append(p["update"]))
        await conn.start()
        init = await conn.initialize(timeout=10)
        assert init["protocolVersion"] == 1
        sid = (await conn.request("session/new", {"cwd": str(tmp_path), "mcpServers": []}))["sessionId"]
        res = await conn.request("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "hi"}]})
        assert res["stopReason"] == "end_turn"
        text = "".join(u["content"]["text"] for u in updates if u["sessionUpdate"] == "agent_message_chunk")
        assert text == "echo: hi"
        await conn.close()
        assert conn.proc.returncode is not None
    run(main())


def test_full_session_flow(tmp_path):
    async def main():
        cfg = make_config(tmp_path)
        folder = str(tmp_path / "work" / "proj")
        async with client_for(cfg) as (c, app):
            ws = await c.ws_connect("/api/ws")
            hello = await wait_for_event(ws, lambda e: e["type"] == "hello")
            assert hello["sessions"] == []
            r = await c.post("/api/sessions", json={"agent": "fake", "folder": folder})
            assert r.status == 201, await r.text()
            s = await r.json()
            assert s["status"] == "idle" and s["agent_name"] == "Fake Agent" and s["handle"] == 1
            r = await c.post(f"/api/sessions/{s['id']}/messages", json={"text": "hello there"})
            assert r.status == 202
            ev = await wait_for_event(ws, lambda e: e["type"] == "turn_end")
            assert ev["reply"] == "echo: hello there"
            assert ev["stop_reason"] == "end_turn"
            d = await (await c.get(f"/api/sessions/{s['id']}")).json()
            roles = [i["role"] for i in d["items"]]
            assert roles == ["user", "thought", "tool", "agent"]
            assert d["status"] == "idle"
            lst = await (await c.get("/api/sessions")).json()
            assert [x["id"] for x in lst["sessions"]] == [s["id"]]
            proc = app_session(app, s["id"]).conn.proc
            r = await c.delete(f"/api/sessions/{s['id']}")
            assert r.status == 200
            assert proc.returncode is not None, "agent process must be gone after stop"
            assert (await (await c.get("/api/sessions")).json())["sessions"] == []
            await ws.close()
    run(main())


def app_session(app, sid):
    from cypher_voice.server import K_MGR
    return app[K_MGR].sessions[sid]


def _perm_test(tmp_path, choice, expected):
    async def main():
        cfg = make_config(tmp_path)
        async with client_for(cfg) as (c, app):
            ws = await c.ws_connect("/api/ws")
            s = await (await c.post("/api/sessions", json={"agent": "fake", "folder": str(tmp_path / "work")})).json()
            await c.post(f"/api/sessions/{s['id']}/messages", json={"text": "permission please"})
            ev = await wait_for_event(ws, lambda e: e["type"] == "permission")
            perm = ev["permission"]
            assert perm["title"] == "Write notes.txt"
            assert "/tmp/notes.txt" in perm["detail"]
            assert [o["kind"] for o in perm["options"]] == ["allow_once", "reject_once"]
            d = await (await c.get(f"/api/sessions/{s['id']}")).json()
            assert d["status"] == "waiting" and len(d["permissions"]) == 1
            r = await c.post(f"/api/sessions/{s['id']}/permissions/{perm['id']}", json={"option_id": choice})
            assert r.status == 200
            ev = await wait_for_event(ws, lambda e: e["type"] == "turn_end")
            assert ev["reply"] == expected
            # answering twice is refused
            r = await c.post(f"/api/sessions/{s['id']}/permissions/{perm['id']}", json={"option_id": choice})
            assert r.status == 404
    run(main())


def test_permission_allow(tmp_path):
    _perm_test(tmp_path, "allow", "permission outcome: allow")


def test_permission_reject(tmp_path):
    _perm_test(tmp_path, "deny", "permission outcome: deny")


def test_skip_permissions_auto_approves(tmp_path):
    async def main():
        cfg = make_config(tmp_path)
        async with client_for(cfg) as (c, app):
            ws = await c.ws_connect("/api/ws")
            s = await (await c.post("/api/sessions", json={"agent": "fake", "folder": str(tmp_path / "work"),
                                                           "skip_permissions": True})).json()
            assert s["skip_permissions"] is True
            await c.post(f"/api/sessions/{s['id']}/messages", json={"text": "permission please"})
            ev = await wait_for_event(ws, lambda e: e["type"] in ("turn_end", "permission"))
            assert ev["type"] == "turn_end" and ev["reply"] == "permission outcome: allow"
    run(main())


def test_skip_permissions_can_be_disabled(tmp_path):
    async def main():
        cfg = make_config(tmp_path, permissions={"allow_skip": False})
        async with client_for(cfg) as (c, app):
            r = await c.post("/api/sessions", json={"agent": "fake", "folder": str(tmp_path / "work"),
                                                    "skip_permissions": True})
            assert r.status == 403
    run(main())


def test_cancel_turn(tmp_path):
    async def main():
        cfg = make_config(tmp_path)
        async with client_for(cfg) as (c, app):
            ws = await c.ws_connect("/api/ws")
            s = await (await c.post("/api/sessions", json={"agent": "fake", "folder": str(tmp_path / "work")})).json()
            await c.post(f"/api/sessions/{s['id']}/messages", json={"text": "slow job"})
            await wait_for_event(ws, lambda e: e["type"] == "item" and e["item"]["role"] == "agent")
            r = await c.post(f"/api/sessions/{s['id']}/messages", json={"text": "second"})
            assert r.status == 202 and (await r.json())["queued"] is True  # busy -> queued
            await c.post(f"/api/sessions/{s['id']}/cancel")  # cancel also drops the queue
            ev = await wait_for_event(ws, lambda e: e["type"] == "turn_end")
            assert ev["stop_reason"] == "cancelled" and ev["queued"] == 0
            await asyncio.sleep(0.3)
            d = await (await c.get(f"/api/sessions/{s['id']}")).json()
            assert d["status"] == "idle" and not any(i["role"] == "user" and i["text"] == "second" for i in d["items"])
    run(main())


def test_message_sent_while_busy_runs_after_turn(tmp_path):
    async def main():
        cfg = make_config(tmp_path)
        async with client_for(cfg) as (c, app):
            ws = await c.ws_connect("/api/ws")
            s = await (await c.post("/api/sessions", json={"agent": "fake", "folder": str(tmp_path / "work")})).json()
            await c.post(f"/api/sessions/{s['id']}/messages", json={"text": "permission please"})
            ev = await wait_for_event(ws, lambda e: e["type"] == "permission")
            r = await (await c.post(f"/api/sessions/{s['id']}/messages", json={"text": "next one"})).json()
            assert r["queued"] is True
            await c.post(f"/api/sessions/{s['id']}/permissions/{ev['permission']['id']}", json={"option_id": "allow"})
            first = await wait_for_event(ws, lambda e: e["type"] == "turn_end")
            assert first["queued"] == 1
            second = await wait_for_event(ws, lambda e: e["type"] == "turn_end")
            assert second["reply"] == "echo: next one"
    run(main())


def test_cancel_while_waiting_for_permission(tmp_path):
    async def main():
        cfg = make_config(tmp_path)
        async with client_for(cfg) as (c, app):
            ws = await c.ws_connect("/api/ws")
            s = await (await c.post("/api/sessions", json={"agent": "fake", "folder": str(tmp_path / "work")})).json()
            await c.post(f"/api/sessions/{s['id']}/messages", json={"text": "permission please"})
            await wait_for_event(ws, lambda e: e["type"] == "permission")
            await c.post(f"/api/sessions/{s['id']}/cancel")
            ev = await wait_for_event(ws, lambda e: e["type"] == "turn_end")
            assert ev["stop_reason"] == "cancelled"
    run(main())


def test_agent_crash_marks_session_exited(tmp_path):
    async def main():
        cfg = make_config(tmp_path)
        async with client_for(cfg) as (c, app):
            ws = await c.ws_connect("/api/ws")
            s = await (await c.post("/api/sessions", json={"agent": "fake", "folder": str(tmp_path / "work")})).json()
            await c.post(f"/api/sessions/{s['id']}/messages", json={"text": "crash"})
            ev = await wait_for_event(ws, lambda e: e["type"] == "session" and e["summary"]["status"] == "exited")
            assert ev["session"] == s["id"]
            r = await c.post(f"/api/sessions/{s['id']}/messages", json={"text": "hi"})
            assert r.status == 409
    run(main())


def test_folder_outside_roots_refused(tmp_path):
    async def main():
        cfg = make_config(tmp_path)
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        async with client_for(cfg) as (c, app):
            r = await c.post("/api/sessions", json={"agent": "fake", "folder": str(outside)})
            assert r.status == 403
            r = await c.post("/api/sessions", json={"agent": "fake", "folder": str(tmp_path / "work" / ".." / "elsewhere")})
            assert r.status == 403
            r = await c.get("/api/folders", params={"path": str(outside)})
            assert r.status == 403
            r = await c.post("/api/sessions", json={"agent": "nope", "folder": str(tmp_path / "work")})
            assert r.status == 400
    run(main())


def test_auth_required_flow(tmp_path):
    async def main():
        env_agent = fake_agent_spec(env={"FAKE_AGENT_AUTH": "1"})
        cfg = make_config(tmp_path, agents={
            "fake_noauth": env_agent,
            "fake_auth": {**env_agent, "auth_method": "fake-login"},
        }, default_agent="fake_auth")
        async with client_for(cfg) as (c, app):
            r = await c.post("/api/sessions", json={"agent": "fake_noauth", "folder": str(tmp_path / "work")})
            assert r.status == 400
            assert "sign in" in (await r.json())["error"]
            r = await c.post("/api/sessions", json={"agent": "fake_auth", "folder": str(tmp_path / "work")})
            assert r.status == 201, await r.text()
    run(main())


def test_configured_mode_is_applied(tmp_path):
    async def main():
        cfg = make_config(tmp_path, agents={"fake": fake_agent_spec(mode="ask"),
                                            "fake_auth": fake_agent_spec(mode="nonexistent")})
        async with client_for(cfg) as (c, app):
            s = await (await c.post("/api/sessions", json={"agent": "fake", "folder": str(tmp_path / "work")})).json()
            assert s["mode"] == "ask"
            s = await (await c.post("/api/sessions", json={"agent": "fake_auth", "folder": str(tmp_path / "work")})).json()
            assert s["mode"] == "yolo"
            assert "no mode 'nonexistent'" in s["items"][0]["text"]
    run(main())


def test_missing_agent_command(tmp_path):
    async def main():
        cfg = make_config(tmp_path, agents={"fake": {"command": "definitely-not-a-real-agent-xyz", "args": []}})
        async with client_for(cfg) as (c, app):
            r = await c.post("/api/sessions", json={"agent": "fake", "folder": str(tmp_path / "work")})
            assert r.status == 400
            assert "not found" in (await r.json())["error"]
    run(main())
