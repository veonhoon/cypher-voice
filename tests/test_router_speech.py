"""Router rules, voice commands, and the pluggable STT/TTS/LLM clients
(exercised against a local mock OpenAI-compatible server, no keys needed)."""

import asyncio
import sys
import types

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from conftest import client_for, make_config, wait_for_event

from cypher_voice.router import resolve_folder, rules_route
from cypher_voice.speech import CommandTTS, LocalWhisper, speakable

AGENTS = {"claude": "Claude Code", "codex": "Codex", "fake": "Fake"}


def run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize("text,action,extra", [
    ("list sessions", "list", {}),
    ("What sessions are running?", "list", {}),
    ("stop session 2", "stop", {"session": "2"}),
    ("cancel", "cancel", {"session": None}),
    ("New session with codex in my-app", "new", {"agent": "codex", "folder": "my-app"}),
    ("start a new session in the api folder using claude code", "new", {"agent": "claude", "folder": "api"}),
    ("new session in proj: Fix the Failing Test", "new", {"folder": "proj", "text": "Fix the Failing Test"}),
    ("tell session 2 to Run the tests", "send", {"session": "2", "text": "Run the tests"}),
    ("session 1, What changed?", "send", {"session": "1", "text": "What changed?"}),
    ("Please refactor the parser", "send", {"session": None, "text": "Please refactor the parser"}),
])
def test_rules(text, action, extra):
    i = rules_route(text, AGENTS)
    assert i.action == action
    for k, v in extra.items():
        assert getattr(i, k) == v, (k, i)


def test_resolve_folder(tmp_path):
    (tmp_path / "Code" / "My-App").mkdir(parents=True)
    (tmp_path / "Code" / "other").mkdir()
    assert resolve_folder("my app", [tmp_path]) == tmp_path / "Code" / "My-App"
    assert resolve_folder("myap", [tmp_path]) == tmp_path / "Code" / "My-App"  # fuzzy
    assert resolve_folder("nothing like it", [tmp_path]) is None


def test_voice_commands_end_to_end(tmp_path):
    async def main():
        cfg = make_config(tmp_path)
        async with client_for(cfg) as (c, app):
            ws = await c.ws_connect("/api/ws")
            r = await (await c.post("/api/command", json={"text": "list sessions"})).json()
            assert r["say"] == "No sessions are running."
            r = await (await c.post("/api/command", json={"text": "new session in other app: hi there"})).json()
            assert r["action"] == "new" and r["session"], r
            sid = r["session"]
            ev = await wait_for_event(ws, lambda e: e["type"] == "turn_end")
            assert ev["reply"] == "echo: hi there"
            r = await (await c.post("/api/command", json={"text": "make it faster", "current": sid})).json()
            assert r["action"] == "send"
            ev = await wait_for_event(ws, lambda e: e["type"] == "turn_end")
            assert ev["reply"] == "echo: make it faster"
            # direct mode never routes: "stop session 1" typed in the box goes to the agent
            r = await (await c.post("/api/command", json={"text": "list sessions", "current": sid,
                                                          "direct": True})).json()
            assert r["action"] == "send"
            await wait_for_event(ws, lambda e: e["type"] == "turn_end")
            r = await (await c.post("/api/command", json={"text": "list sessions"})).json()
            assert "1 session." in r["say"]
            r = await (await c.post("/api/command", json={"text": "new session in nowhere-folder"})).json()
            assert r.get("need") == "folder"
            r = await (await c.post("/api/command", json={"text": "stop session 1"})).json()
            assert r["action"] == "stop"
            assert (await (await c.get("/api/sessions")).json())["sessions"] == []
    run(main())


def test_tts_browser_mode(tmp_path):
    async def main():
        cfg = make_config(tmp_path)
        async with client_for(cfg) as (c, app):
            r = await c.post("/api/tts", json={"text": "Hello **world**\n```py\nx=1\n```"})
            assert r.headers.get("X-TTS") == "client"
            assert (await r.json())["text"] == "Hello world (code omitted)"
            r = await c.post("/api/stt", data=b"abc", headers={"Content-Type": "audio/webm"})
            assert r.status == 501
    run(main())


def test_speakable_trims():
    out = speakable("Sentence one. " * 200, max_chars=100)
    assert len(out) < 140 and out.endswith("(reply trimmed)")


def _mock_openai_app(seen):
    async def transcribe(request):
        form = await request.post()
        seen["stt_auth"] = request.headers.get("Authorization")
        seen["stt_model"] = form["model"]
        seen["stt_bytes"] = form["file"].file.read()
        return web.json_response({"text": "list sessions"})

    async def speech(request):
        body = await request.json()
        seen["tts"] = body
        return web.Response(body=b"ID3fake-mp3", content_type="audio/mpeg")

    async def chat(request):
        body = await request.json()
        seen["chat"] = body
        return web.json_response({"choices": [{"message": {"content":
                                  '```json\n{"action":"list","session":null,"agent":null,"folder":null,"text":null}\n```'}}]})

    app = web.Application()
    app.router.add_post("/v1/audio/transcriptions", transcribe)
    app.router.add_post("/v1/audio/speech", speech)
    app.router.add_post("/v1/chat/completions", chat)
    return app


def test_openai_compatible_backends(tmp_path, monkeypatch):
    async def main():
        seen = {}
        mock = TestServer(_mock_openai_app(seen))
        await mock.start_server()
        base = str(mock.make_url("/v1"))
        monkeypatch.setenv("CV_TEST_KEY", "test-key-123")
        sec = {"base_url": base, "api_key_env": "CV_TEST_KEY"}
        cfg = make_config(tmp_path,
                          stt={"provider": "openai", "openai": {**sec, "model": "whisper-1"}},
                          tts={"provider": "openai", "openai": {**sec, "model": "tts-1", "voice": "alloy"}},
                          router={"provider": "openai", "openai": {**sec, "model": "small-model"}})
        try:
            async with client_for(cfg) as (c, app):
                me = await (await c.get("/api/me")).json()
                assert (me["stt"], me["tts"], me["router"]) == ("openai", "openai", "openai")
                r = await c.post("/api/stt", data=b"RIFFfake", headers={"Content-Type": "audio/webm"})
                assert (await r.json())["text"] == "list sessions"
                assert seen["stt_auth"] == "Bearer test-key-123" and seen["stt_bytes"] == b"RIFFfake"
                r = await c.post("/api/tts", json={"text": "Done."})
                assert r.content_type == "audio/mpeg" and await r.read() == b"ID3fake-mp3"
                assert seen["tts"]["input"] == "Done."
                r = await (await c.post("/api/command", json={"text": "what is going on"})).json()
                assert r["action"] == "list" and r["intent"]["source"] == "llm"
                assert seen["chat"]["model"] == "small-model"
        finally:
            await mock.close()
    run(main())


def test_llm_router_falls_back_to_rules(tmp_path):
    async def main():
        cfg = make_config(tmp_path, router={"provider": "openai", "openai": {
            "base_url": "http://127.0.0.1:9/v1", "api_key_env": ""}})  # nothing listens on port 9
        async with client_for(cfg) as (c, app):
            r = await (await c.post("/api/command", json={"text": "list sessions"})).json()
            assert r["action"] == "list" and r["intent"]["source"] == "rules"
    run(main())


def test_command_tts(tmp_path):
    script = tmp_path / "tts_stub.py"
    script.write_text("import sys\nopen(sys.argv[1],'wb').write(b'RIFF'+sys.stdin.buffer.read())\n")
    tts = CommandTTS({"command": sys.executable, "args": [str(script), "{out}"], "mime": "audio/wav"})
    data, mime = asyncio.run(tts.synth("hello"))
    assert data == b"RIFFhello" and mime == "audio/wav"


def test_local_whisper_falls_back_to_cpu(monkeypatch):
    """GPU reported but unusable -> CPU, no crash. Uses stand-in modules, no model download."""
    calls = []

    class FakeModel:
        def __init__(self, name, device, compute_type):
            calls.append((device, compute_type))
            if device == "cuda":
                raise RuntimeError("CUDA driver missing")

        def transcribe(self, path, **kw):
            return [types.SimpleNamespace(text=" hello ")], None

    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=FakeModel))
    monkeypatch.setitem(sys.modules, "ctranslate2", types.SimpleNamespace(get_cuda_device_count=lambda: 1))
    w = LocalWhisper({"model": "tiny", "device": "auto"})
    assert asyncio.run(w.transcribe(b"x", "audio/webm")) == "hello"
    assert calls == [("cuda", "float16"), ("cpu", "int8")]
    assert w.device == "cpu"


def test_local_whisper_no_gpu_goes_straight_to_cpu(monkeypatch):
    calls = []

    class FakeModel:
        def __init__(self, name, device, compute_type):
            calls.append(device)

        def transcribe(self, path, **kw):
            return [], None

    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=FakeModel))
    monkeypatch.setitem(sys.modules, "ctranslate2", types.SimpleNamespace(get_cuda_device_count=lambda: 0))
    w = LocalWhisper({"model": "tiny"})
    assert asyncio.run(w.transcribe(b"x", "audio/ogg")) == ""
    assert calls == ["cpu"]
