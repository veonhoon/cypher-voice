"""Shared test helpers.

Every test config defines ONLY the stub agent in tests/fake_agent.py, which
replaces the built-in agent list, so tests cannot start a real agent. Session
folders and state live under pytest's tmp_path.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cypher_voice.config import load_config  # noqa: E402
from cypher_voice.server import K_AUTH, build_app  # noqa: E402

FAKE_AGENT = str(Path(__file__).with_name("fake_agent.py"))


def fake_agent_spec(**extra) -> dict:
    return {"title": "Fake", "command": sys.executable, "args": ["-u", FAKE_AGENT], "env": {}, **extra}


def make_config(tmp_path: Path, **over):
    work = tmp_path / "work"
    (work / "proj").mkdir(parents=True, exist_ok=True)
    (work / "other-app").mkdir(parents=True, exist_ok=True)
    overrides = {
        "default_agent": "fake",
        "workspace": {"roots": [str(work)]},
        "agents": {"fake": fake_agent_spec()},
        "stt": {"provider": "none"},
        "tts": {"provider": "browser"},
        "router": {"provider": "rules"},
    }
    for k, v in over.items():
        overrides[k] = v
    cfg = load_config(path=None, data_dir=tmp_path / "state", overrides=overrides)
    assert set(cfg.agents()) <= {"fake", "fake_auth", "fake_noauth"}, "tests must only use the stub agent"
    return cfg


@contextlib.asynccontextmanager
async def client_for(cfg, paired: bool = True):
    app = build_app(cfg)
    server = TestServer(app)
    client = TestClient(server)
    await client.start_server()
    try:
        if paired:
            code = app[K_AUTH].new_pair_code()
            r = await client.post("/api/pair", json={"code": code, "name": "test"})
            assert r.status == 200, await r.text()
        yield client, app
    finally:
        await client.close()


async def wait_for_event(ws, pred, timeout: float = 15.0) -> dict:
    async def _loop():
        while True:
            msg = await ws.receive()
            if msg.type.name != "TEXT":
                raise AssertionError(f"websocket closed: {msg}")
            ev = json.loads(msg.data)
            if pred(ev):
                return ev
    return await asyncio.wait_for(_loop(), timeout)


@pytest.fixture
def cfg(tmp_path):
    return make_config(tmp_path)
