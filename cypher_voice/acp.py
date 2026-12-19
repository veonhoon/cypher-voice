"""Minimal Agent Client Protocol (ACP) client over stdio.

Implements the client side of ACP v1 (https://agentclientprotocol.com):
JSON-RPC 2.0, one UTF-8 JSON message per line on the agent's stdin/stdout.

Only what a remote control needs is implemented: initialize, authenticate,
session/new, session/prompt, session/cancel, the session/update notification
and the session/request_permission request. The client advertises no fs or
terminal capabilities, so agents use their own built-in tools for those.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
from collections import deque
from typing import Any, Awaitable, Callable

from . import __version__

log = logging.getLogger("cypher.acp")

PROTOCOL_VERSION = 1

# JSON-RPC / ACP error codes
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
AUTH_REQUIRED = -32000

STREAM_LIMIT = 32 * 1024 * 1024  # ACP messages can carry whole files


class AcpError(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(f"{message} (code {code})")
        self.code = code
        self.message = message
        self.data = data


class AgentExited(AcpError):
    def __init__(self, detail: str = ""):
        super().__init__(-1, "agent process exited" + (f": {detail}" if detail else ""))


NotificationHandler = Callable[[str, dict], Awaitable[None] | None]
RequestHandler = Callable[[str, dict], Awaitable[Any]]


def resolve_command(command: str) -> str:
    """Find an executable on PATH (handles .cmd/.exe on Windows)."""
    found = shutil.which(command)
    if not found:
        raise FileNotFoundError(f"agent command not found on PATH: {command!r}")
    return found


class AcpConnection:
    """One agent subprocess speaking ACP over stdio."""

    def __init__(self, argv: list[str], cwd: str, env: dict[str, str] | None = None,
                 on_notification: NotificationHandler | None = None,
                 on_request: RequestHandler | None = None):
        self.argv = argv
        self.cwd = cwd
        self.env = env
        self.on_notification = on_notification
        self.on_request = on_request
        self.proc: asyncio.subprocess.Process | None = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._write_lock = asyncio.Lock()
        self._tasks: list[asyncio.Task] = []
        self.stderr_tail: deque[str] = deque(maxlen=40)
        self.closed = asyncio.Event()
        self.init_result: dict = {}

    # -- lifecycle -------------------------------------------------------
    async def start(self) -> None:
        exe = resolve_command(self.argv[0])
        env = dict(os.environ)
        if self.env:
            env.update(self.env)
        kwargs: dict[str, Any] = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        else:
            kwargs["start_new_session"] = True
        self.proc = await asyncio.create_subprocess_exec(
            exe, *self.argv[1:], cwd=self.cwd, env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, limit=STREAM_LIMIT, **kwargs,
        )
        self._tasks.append(asyncio.create_task(self._read_stdout()))
        self._tasks.append(asyncio.create_task(self._read_stderr()))

    async def initialize(self, timeout: float = 120.0) -> dict:
        self.init_result = await self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "clientCapabilities": {
                "fs": {"readTextFile": False, "writeTextFile": False},
                "terminal": False,
            },
            "clientInfo": {"name": "cypher-voice", "title": "Cypher Voice", "version": __version__},
        }, timeout=timeout)
        ver = self.init_result.get("protocolVersion")
        if ver != PROTOCOL_VERSION:
            raise AcpError(INVALID_PARAMS, f"agent speaks ACP protocol version {ver}, this client supports {PROTOCOL_VERSION}")
        return self.init_result

    async def close(self, grace: float = 3.0) -> None:
        """Close stdin, wait briefly, then terminate the whole process tree."""
        proc = self.proc
        if proc is None:
            return
        if proc.returncode is None:
            try:
                if proc.stdin and not proc.stdin.is_closing():
                    proc.stdin.close()
            except Exception:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=grace)
            except asyncio.TimeoutError:
                await _kill_tree(proc)
        for t in self._tasks:
            t.cancel()
        self._fail_pending(AgentExited("closed by client"))
        self.closed.set()

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None and not self.closed.is_set()

    # -- messaging -------------------------------------------------------
    async def _send(self, msg: dict) -> None:
        if not self.proc or not self.proc.stdin or self.proc.stdin.is_closing():
            raise AgentExited("stdin closed")
        data = (json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        async with self._write_lock:
            self.proc.stdin.write(data)
            await self.proc.stdin.drain()

    async def request(self, method: str, params: dict, timeout: float | None = None) -> Any:
        self._next_id += 1
        rid = self._next_id
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            await self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            if timeout:
                return await asyncio.wait_for(fut, timeout)
            return await fut
        finally:
            self._pending.pop(rid, None)

    async def notify(self, method: str, params: dict) -> None:
        await self._send({"jsonrpc": "2.0", "method": method, "params": params})

    async def _read_stdout(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            while True:
                line = await self.proc.stdout.readline()
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    log.warning("non-JSON line from agent: %r", line[:200])
                    continue
                await self._dispatch(msg)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("ACP reader failed")
        finally:
            tail = " | ".join(list(self.stderr_tail)[-3:])
            self._fail_pending(AgentExited(tail))
            self.closed.set()

    async def _read_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        try:
            while True:
                line = await self.proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").rstrip()
                if text:
                    self.stderr_tail.append(text)
                    log.debug("agent stderr: %s", text)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _dispatch(self, msg: dict) -> None:
        if "method" in msg:
            if "id" in msg and msg["id"] is not None:
                asyncio.create_task(self._handle_request(msg))
            else:
                if self.on_notification:
                    try:
                        r = self.on_notification(msg["method"], msg.get("params") or {})
                        if asyncio.iscoroutine(r):
                            await r
                    except Exception:
                        log.exception("notification handler failed")
            return
        rid = msg.get("id")
        fut = self._pending.get(rid) if isinstance(rid, int) else None
        if fut is None or fut.done():
            return
        if "error" in msg and msg["error"] is not None:
            e = msg["error"]
            fut.set_exception(AcpError(int(e.get("code", INTERNAL_ERROR)), str(e.get("message", "error")), e.get("data")))
        else:
            fut.set_result(msg.get("result"))

    async def _handle_request(self, msg: dict) -> None:
        rid = msg["id"]
        method = msg["method"]
        try:
            if self.on_request is None:
                raise AcpError(METHOD_NOT_FOUND, f"method not found: {method}")
            result = await self.on_request(method, msg.get("params") or {})
            reply = {"jsonrpc": "2.0", "id": rid, "result": result}
        except AcpError as e:
            reply = {"jsonrpc": "2.0", "id": rid, "error": {"code": e.code, "message": e.message}}
        except Exception as e:  # pragma: no cover - defensive
            log.exception("request handler failed")
            reply = {"jsonrpc": "2.0", "id": rid, "error": {"code": INTERNAL_ERROR, "message": str(e)}}
        try:
            await self._send(reply)
        except AcpError:
            pass

    def _fail_pending(self, exc: Exception) -> None:
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(exc)


async def _kill_tree(proc: asyncio.subprocess.Process) -> None:
    """Kill the agent and its children (npx -> node -> CLI)."""
    try:
        if sys.platform == "win32":
            # taskkill /T only targets the given PID and its descendants.
            p = await asyncio.create_subprocess_exec(
                "taskkill", "/PID", str(proc.pid), "/T", "/F",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            await p.wait()
        else:
            try:
                os.killpg(proc.pid, signal.SIGTERM)  # own process group (start_new_session)
            except ProcessLookupError:
                return
            try:
                await asyncio.wait_for(proc.wait(), timeout=2)
                return
            except asyncio.TimeoutError:
                os.killpg(proc.pid, signal.SIGKILL)
        await asyncio.wait_for(proc.wait(), timeout=5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
