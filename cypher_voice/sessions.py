"""Agent sessions: one ACP agent subprocess per session.

Every session is created by this server in a folder the user picked; the
server never attaches to processes it did not start.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from pathlib import Path
from typing import Any

from .acp import AUTH_REQUIRED, METHOD_NOT_FOUND, AcpConnection, AcpError
from .config import AgentSpec, Config

log = logging.getLogger("cypher.sessions")

MAX_SESSIONS = 10
MAX_ITEMS = 400
START_TIMEOUT = 300.0  # first `npx -y` run may download the adapter


class UserError(Exception):
    """An error whose message is safe and useful to show the user."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class Hub:
    """Fan-out of events to connected clients."""

    def __init__(self) -> None:
        self._subs: set[asyncio.Queue] = set()

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=2000)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)

    def publish(self, event: dict) -> None:
        for q in list(self._subs):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass


def _text_of(content: Any) -> str:
    if isinstance(content, dict):
        if content.get("type") == "text":
            return str(content.get("text", ""))
        if content.get("type") == "resource_link":
            return f"[{content.get('name') or content.get('uri', 'link')}]"
        if content.get("type") in ("image", "audio"):
            return f"[{content['type']}]"
    return ""


def describe_tool(tool: dict) -> str:
    """Human-readable description of a tool call, showing commands and paths in full."""
    parts: list[str] = []
    raw = tool.get("rawInput")
    if isinstance(raw, dict):
        for key in ("command", "cmd", "file_path", "path", "url", "pattern"):
            if raw.get(key):
                val = raw[key]
                parts.append(f"{key}: {' '.join(val) if isinstance(val, list) else val}")
    for loc in tool.get("locations") or []:
        if isinstance(loc, dict) and loc.get("path"):
            p = f"path: {loc['path']}"
            if p not in parts:
                parts.append(p)
    for c in tool.get("content") or []:
        if not isinstance(c, dict):
            continue
        if c.get("type") == "diff":
            parts.append(f"edit: {c.get('path', '')}")
        elif c.get("type") == "content":
            t = _text_of(c.get("content"))
            if t:
                parts.append(t[:600])
        elif c.get("type") == "terminal":
            parts.append("terminal output")
    if not parts and isinstance(raw, dict) and raw:
        parts.append(json.dumps(raw, ensure_ascii=False)[:600])
    return "\n".join(parts)


class AgentSession:
    def __init__(self, manager: "SessionManager", spec: AgentSpec, cwd: Path,
                 title: str, handle: int, skip_permissions: bool):
        self.manager = manager
        self.spec = spec
        self.cwd = cwd
        self.title = title
        self.handle = handle
        self.skip_permissions = skip_permissions
        self.id = secrets.token_hex(5)
        self.created = time.time()
        self.status = "starting"  # starting|idle|working|waiting|exited|stopped|error
        self.error: str | None = None
        self.acp_session_id: str | None = None
        self.agent_name: str | None = None
        self.mode: str | None = None
        self.items: list[dict] = []
        self._items_by_id: dict[str, dict] = {}
        self._seq = 0
        self.permissions: dict[str, dict] = {}
        self._perm_futures: dict[str, asyncio.Future] = {}
        self.turn_task: asyncio.Task | None = None
        self._turn_start = 0
        self.queue: list[str] = []
        self.last_reply = ""
        self.conn: AcpConnection | None = None
        self._watch: asyncio.Task | None = None

    # -- events ----------------------------------------------------------
    def _publish(self, event: dict) -> None:
        event.setdefault("session", self.id)
        self.manager.hub.publish(event)

    def _set_status(self, status: str) -> None:
        self.status = status
        self._publish({"type": "session", "summary": self.summary()})

    def _add_item(self, role: str, text: str, **extra: Any) -> dict:
        self._seq += 1
        item = {"id": f"i{self._seq}", "n": self._seq, "role": role, "text": text, "ts": time.time(), **extra}
        self.items.append(item)
        self._items_by_id[item["id"]] = item
        if len(self.items) > MAX_ITEMS:
            old = self.items.pop(0)
            self._items_by_id.pop(old["id"], None)
        self._publish({"type": "item", "item": item})
        return item

    def _touch(self, item: dict) -> None:
        self._publish({"type": "item", "item": item})

    # -- lifecycle -------------------------------------------------------
    async def start(self) -> None:
        argv = [self.spec.command, *self.spec.args]
        self.conn = AcpConnection(argv, str(self.cwd), self.spec.env,
                                  on_notification=self._on_notification,
                                  on_request=self._on_request)
        try:
            await self.conn.start()
            init = await self.conn.initialize(timeout=START_TIMEOUT)
            info = init.get("agentInfo") or {}
            self.agent_name = info.get("title") or info.get("name")
            res = await self._new_session(init)
            self.acp_session_id = res["sessionId"]
            await self._apply_mode(res.get("modes") or {})
        except FileNotFoundError as e:
            await self._fail(str(e))
            raise UserError(f"{e}. Install the agent or fix its command in the config.")
        except asyncio.TimeoutError:
            await self._fail("agent did not answer in time")
            raise UserError("The agent did not start in time. " + self._stderr_hint())
        except AcpError as e:
            await self._fail(e.message)
            raise UserError(f"Agent failed to start: {e.message}. " + self._stderr_hint())
        self._watch = asyncio.create_task(self._watch_exit())
        self._set_status("idle")

    async def _new_session(self, init: dict) -> dict:
        assert self.conn
        params = {"cwd": str(self.cwd), "mcpServers": []}
        try:
            return await self.conn.request("session/new", params, timeout=START_TIMEOUT)
        except AcpError as e:
            if e.code != AUTH_REQUIRED:
                raise
            if not self.spec.auth_method:
                methods = ", ".join(m.get("name") or m.get("id", "?") for m in init.get("authMethods") or [])
                raise AcpError(AUTH_REQUIRED, "the agent needs you to sign in. Run the agent's CLI once in a "
                               "terminal and log in, or put an API key in its `env` in the config"
                               + (f" (agent offers: {methods})" if methods else ""))
            await self.conn.request("authenticate", {"methodId": self.spec.auth_method}, timeout=START_TIMEOUT)
            return await self.conn.request("session/new", params, timeout=START_TIMEOUT)

    async def _apply_mode(self, modes: dict) -> None:
        """Switch to the agent mode named in the config (e.g. one that asks before edits)."""
        assert self.conn
        self.mode = modes.get("currentModeId")
        want = self.spec.mode
        if not want or want == self.mode:
            return
        available = [m.get("id") for m in modes.get("availableModes") or [] if isinstance(m, dict)]
        if want not in available:
            self._add_item("system", f"Agent has no mode {want!r}"
                           + (f" (available: {', '.join(map(str, available))})" if available else ""))
            return
        await self.conn.request("session/set_mode", {"sessionId": self.acp_session_id, "modeId": want},
                                timeout=60)
        self.mode = want

    def _stderr_hint(self) -> str:
        if self.conn and self.conn.stderr_tail:
            return "Agent said: " + " | ".join(list(self.conn.stderr_tail)[-3:])
        return ""

    async def _fail(self, msg: str) -> None:
        self.error = msg
        if self.conn:
            await self.conn.close(grace=1.0)
        self.status = "error"

    async def _watch_exit(self) -> None:
        assert self.conn
        await self.conn.closed.wait()
        self._resolve_all_permissions_cancelled()
        if self.status not in ("stopped",):
            self.error = "agent exited. " + self._stderr_hint()
            self._add_item("system", self.error)
            self._set_status("exited")

    async def stop(self) -> None:
        self.status = "stopped"
        if self.turn_task and not self.turn_task.done():
            await self.cancel()
        self._resolve_all_permissions_cancelled()
        if self.conn:
            await self.conn.close()
        if self.turn_task and not self.turn_task.done():
            self.turn_task.cancel()
        if self._watch:
            self._watch.cancel()

    # -- prompting -------------------------------------------------------
    @property
    def busy(self) -> bool:
        return self.turn_task is not None and not self.turn_task.done()

    def send(self, text: str) -> bool:
        """Send a message. Returns True if it was queued behind the running turn."""
        text = text.strip()
        if not text:
            raise UserError("Empty message.")
        if not self.conn or not self.conn.alive or self.status in ("exited", "stopped", "error"):
            raise UserError("This session is no longer running.", 409)
        if self.busy:
            if len(self.queue) >= 20:
                raise UserError("Too many queued messages for this session.", 429)
            self.queue.append(text)
            self._add_item("system", f"Queued (agent is busy): {text[:200]}")
            return True
        self._start_turn(text)
        return False

    def _start_turn(self, text: str) -> None:
        self._add_item("user", text)
        self._turn_start = self._seq
        self._set_status("working")
        self.turn_task = asyncio.create_task(self._run_turn(text))

    async def _run_turn(self, text: str) -> None:
        assert self.conn and self.acp_session_id
        stop_reason = "error"
        try:
            res = await self.conn.request("session/prompt", {
                "sessionId": self.acp_session_id,
                "prompt": [{"type": "text", "text": text}],
            })
            stop_reason = (res or {}).get("stopReason", "end_turn")
        except AcpError as e:
            if self.status != "stopped":
                self._add_item("system", f"Error: {e.message}")
        except asyncio.CancelledError:
            stop_reason = "cancelled"
        reply = "\n\n".join(i["text"] for i in self.items
                            if i["n"] > self._turn_start and i["role"] == "agent" and i["text"].strip())
        self.last_reply = reply
        if stop_reason not in ("end_turn", "error"):
            self._add_item("system", f"Turn ended: {stop_reason}")
        if self.status in ("working", "waiting"):
            self._set_status("idle")
        self._publish({"type": "turn_end", "stop_reason": stop_reason, "reply": reply,
                       "title": self.title, "handle": self.handle, "queued": len(self.queue)})
        if self.queue and self.status == "idle" and self.conn and self.conn.alive:
            self._start_turn(self.queue.pop(0))

    async def cancel(self) -> None:
        if self.queue:
            self._add_item("system", f"Dropped {len(self.queue)} queued message(s).")
            self.queue.clear()
        if not self.busy or not self.conn or not self.acp_session_id:
            return
        self._resolve_all_permissions_cancelled()
        try:
            await self.conn.notify("session/cancel", {"sessionId": self.acp_session_id})
        except AcpError:
            pass

    # -- ACP callbacks ---------------------------------------------------
    async def _on_notification(self, method: str, params: dict) -> None:
        if method != "session/update":
            return
        upd = params.get("update") or {}
        kind = upd.get("sessionUpdate")
        if kind in ("agent_message_chunk", "agent_thought_chunk"):
            role = "agent" if kind == "agent_message_chunk" else "thought"
            text = _text_of(upd.get("content"))
            if not text:
                return
            mid = upd.get("messageId")
            last = self.items[-1] if self.items else None
            if last and last["role"] == role and last.get("mid") == mid:
                last["text"] += text
                self._touch(last)
            else:
                self._add_item(role, text, mid=mid)
        elif kind == "tool_call":
            tid = str(upd.get("toolCallId", ""))
            item = self._add_item("tool", upd.get("title") or "tool call", tool_id=tid,
                                  kind=upd.get("kind", "other"), status=upd.get("status", "pending"),
                                  detail=describe_tool(upd))
            self._items_by_id["t:" + tid] = item
        elif kind == "tool_call_update":
            tid = str(upd.get("toolCallId", ""))
            item = self._items_by_id.get("t:" + tid)
            if item is None:
                return
            if upd.get("title"):
                item["text"] = upd["title"]
            if upd.get("status"):
                item["status"] = upd["status"]
            d = describe_tool(upd)
            if d:
                item["detail"] = d
            self._touch(item)
        elif kind == "current_mode_update":
            self.mode = upd.get("currentModeId") or self.mode
            self._set_status(self.status)
        elif kind == "plan":
            entries = upd.get("entries") or []
            text = "\n".join(f"[{e.get('status', '')}] {e.get('content', '')}" for e in entries)
            self._add_item("plan", text)

    async def _on_request(self, method: str, params: dict) -> Any:
        if method == "session/request_permission":
            return await self._ask_permission(params)
        raise AcpError(METHOD_NOT_FOUND, f"method not found: {method}")

    async def _ask_permission(self, params: dict) -> dict:
        options = [o for o in params.get("options") or [] if isinstance(o, dict) and o.get("optionId")]
        tool = params.get("toolCall") or {}
        known = self._items_by_id.get("t:" + str(tool.get("toolCallId", "")))
        title = tool.get("title") or (known["text"] if known else "The agent wants to run a tool")
        detail = describe_tool(tool) or (known.get("detail", "") if known else "")
        if self.skip_permissions:
            for kind in ("allow_once", "allow_always"):
                for o in options:
                    if o.get("kind") == kind:
                        self._add_item("system", f"Auto-approved (skip permissions): {title}")
                        return {"outcome": {"outcome": "selected", "optionId": o["optionId"]}}
        pid = secrets.token_hex(4)
        perm = {"id": pid, "title": title, "detail": detail, "kind": tool.get("kind", "other"),
                "options": [{"id": o["optionId"], "name": o.get("name") or o["optionId"],
                             "kind": o.get("kind", "")} for o in options]}
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self.permissions[pid] = perm
        self._perm_futures[pid] = fut
        self._set_status("waiting")
        self._publish({"type": "permission", "permission": perm, "title": self.title, "handle": self.handle})
        try:
            return await fut
        finally:
            self.permissions.pop(pid, None)
            self._perm_futures.pop(pid, None)
            self._publish({"type": "permission_resolved", "permission_id": pid})
            if self.status == "waiting" and not self.permissions:
                self._set_status("working")

    def answer_permission(self, pid: str, option_id: str | None) -> None:
        fut = self._perm_futures.get(pid)
        perm = self.permissions.get(pid)
        if fut is None or perm is None or fut.done():
            raise UserError("That permission request is no longer pending.", 404)
        if option_id is None:
            fut.set_result({"outcome": {"outcome": "cancelled"}})
            self._add_item("system", f"Permission cancelled: {perm['title']}")
            return
        opt = next((o for o in perm["options"] if o["id"] == option_id), None)
        if opt is None:
            raise UserError("Unknown option for this permission request.")
        self._add_item("system", f"{opt['name']}: {perm['title']}")
        fut.set_result({"outcome": {"outcome": "selected", "optionId": option_id}})

    def _resolve_all_permissions_cancelled(self) -> None:
        for fut in list(self._perm_futures.values()):
            if not fut.done():
                fut.set_result({"outcome": {"outcome": "cancelled"}})

    # -- views -----------------------------------------------------------
    def summary(self) -> dict:
        return {
            "id": self.id, "handle": self.handle, "title": self.title,
            "agent": self.spec.name, "agent_title": self.spec.title, "agent_name": self.agent_name,
            "cwd": str(self.cwd), "status": self.status, "error": self.error,
            "skip_permissions": self.skip_permissions, "created": self.created, "mode": self.mode,
            "pending_permissions": len(self.permissions), "queued": len(self.queue),
        }

    def detail(self) -> dict:
        d = self.summary()
        d["items"] = [{k: v for k, v in i.items() if k != "mid"} for i in self.items]
        d["permissions"] = list(self.permissions.values())
        d["last_reply"] = self.last_reply
        return d


class SessionManager:
    def __init__(self, config: Config, hub: Hub):
        self.config = config
        self.hub = hub
        self.sessions: dict[str, AgentSession] = {}

    def check_folder(self, folder: str) -> Path:
        if not folder:
            raise UserError("Pick a folder for the session.")
        p = Path(folder).expanduser()
        if not p.is_absolute():
            raise UserError("Folder must be an absolute path.")
        p = p.resolve()
        if not p.is_dir():
            raise UserError(f"Folder does not exist: {p}")
        if not any(p == r or p.is_relative_to(r) for r in self.config.roots):
            raise UserError("That folder is outside the allowed workspace roots (see [workspace] in the config).", 403)
        return p

    def _next_handle(self) -> int:
        used = {s.handle for s in self.sessions.values()}
        n = 1
        while n in used:
            n += 1
        return n

    async def create(self, agent: str, folder: str, title: str | None = None,
                     skip_permissions: bool = False, prompt: str | None = None) -> AgentSession:
        agents = self.config.agents()
        if agent not in agents:
            raise UserError(f"Unknown agent {agent!r}. Configured: {', '.join(agents) or 'none'}.")
        if skip_permissions and not self.config.allow_skip:
            raise UserError("Skipping permissions is disabled in the config.", 403)
        if len([s for s in self.sessions.values() if s.status not in ("stopped",)]) >= MAX_SESSIONS:
            raise UserError(f"Too many sessions (max {MAX_SESSIONS}). Stop one first.", 429)
        cwd = self.check_folder(folder)
        spec = agents[agent]
        title = (title or "").strip() or f"{cwd.name or str(cwd)} ({spec.title})"
        s = AgentSession(self, spec, cwd, title, self._next_handle(), skip_permissions)
        self.sessions[s.id] = s
        self.hub.publish({"type": "session", "session": s.id, "summary": s.summary()})
        try:
            await s.start()
        except Exception:
            self.sessions.pop(s.id, None)
            self.hub.publish({"type": "removed", "session": s.id})
            raise
        if prompt and prompt.strip():
            s.send(prompt)
        return s

    def get(self, sid: str) -> AgentSession:
        s = self.sessions.get(sid)
        if s is None:
            raise UserError("No such session.", 404)
        return s

    def find(self, ref: str | int | None) -> AgentSession | None:
        """Resolve a user reference: handle number, id, or words from title/folder/agent."""
        if ref is None:
            return None
        live = list(self.sessions.values())
        r = str(ref).strip().lower()
        if not r:
            return None
        for s in live:
            if r == s.id or r == str(s.handle):
                return s
        scored = []
        for s in live:
            hay = " ".join([s.title, s.cwd.name, s.spec.name, s.spec.title]).lower()
            if r in hay:
                scored.append(s)
        if len(scored) == 1:
            return scored[0]
        if len(scored) > 1:
            exact = [s for s in scored if s.cwd.name.lower() == r or s.title.lower() == r]
            if len(exact) == 1:
                return exact[0]
        return None

    def list(self) -> list[dict]:
        return [s.summary() for s in self.sessions.values()]

    async def stop(self, sid: str) -> None:
        s = self.get(sid)
        await s.stop()
        self.sessions.pop(sid, None)
        self.hub.publish({"type": "removed", "session": sid})

    async def shutdown(self) -> None:
        await asyncio.gather(*(s.stop() for s in list(self.sessions.values())), return_exceptions=True)
        self.sessions.clear()
