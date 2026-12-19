"""Turn a spoken/typed sentence into an action.

Actions: new, send, list, stop, cancel, none.
With no router model configured, simple English rules are used; anything
that is not a recognised command goes to the currently selected session.
"""

from __future__ import annotations

import difflib
import json
import logging
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path

import aiohttp

from .config import Config, resolve_key
from .sessions import SessionManager, UserError

log = logging.getLogger("cypher.router")


@dataclass
class Intent:
    action: str  # new | send | list | stop | cancel | none
    session: str | None = None  # reference: handle, id or words
    agent: str | None = None
    folder: str | None = None
    text: str | None = None
    source: str = "rules"


# --------------------------------------------------------------------------
# rules
# --------------------------------------------------------------------------

_LIST = re.compile(r"^(?:(?:list|show)(?: me)?(?: (?:my|the|all))?(?: (?:sessions|agents))|"
                   r"(?:what|which) (?:sessions|agents)(?: are)?(?: (?:running|open))?|sessions|status)$")
_STOP = re.compile(r"^(?:stop|kill|close|end|terminate|quit)(?: the)? session (?P<ref>.+)$")
_CANCEL = re.compile(r"^(?:cancel|interrupt|stop|abort|halt)(?: (?:that|it|this|now|the turn))?"
                     r"(?: (?:in |on )?session (?P<ref>.+))?$")
_NEW = re.compile(r"^(?:new|start|create|open|launch)(?: an?)?(?: new)? (?:session|chat|agent)\b(?P<rest>.*)$")
_TELL = re.compile(r"^(?:tell|ask) (?:session )?(?P<ref>[\w.\- ]+?)(?:,| to | that |: )(?P<text>.+)$")
_SEND = re.compile(r"^(?:send|say)(?: to)? (?:session )?(?P<ref>[\w.\-]+)[:,]? (?P<text>.+)$")
_ADDRESS = re.compile(r"^session (?P<ref>[\w.\-]+)[:,] ?(?P<text>.+)$")


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip().strip(".!?").strip()).lower()


def rules_route(text: str, agents: dict[str, str]) -> Intent:
    raw = text.strip()
    t = _norm(raw)
    if not t:
        return Intent("none")
    if _LIST.match(t):
        return Intent("list")
    m = _STOP.match(t)
    if m:
        return Intent("stop", session=m["ref"].strip())
    m = _CANCEL.match(t)
    if m:
        return Intent("cancel", session=(m["ref"] or "").strip() or None)
    m = _NEW.match(t)
    if m:
        return _parse_new(raw, m["rest"], agents)
    original = re.sub(r"\s+", " ", raw.strip())  # same prefix as t, original case + punctuation
    for rx in (_ADDRESS, _TELL, _SEND):
        m = rx.match(t)
        if m:
            msg = original[m.start("text"):] if original.lower().startswith(t) else m["text"]
            return Intent("send", session=m["ref"].strip(), text=msg.strip())
    return Intent("send", text=raw)


def _parse_new(raw: str, rest_lower: str, agents: dict[str, str]) -> Intent:
    rest = rest_lower
    intent = Intent("new")
    # prompt after ":" or "and ask/tell it to"
    pm = re.search(r"(?::|\b(?:and|then) (?:ask|tell) it(?: to)?|\band say)\s*(?P<p>.+)$", rest)
    if pm:
        # recover original-case prompt from the raw text
        idx = raw.lower().rfind(pm["p"])
        intent.text = raw[idx:idx + len(pm["p"])] if idx >= 0 else pm["p"]
        rest = rest[:pm.start()]
    # agent (longest names first, so "claude code" wins over "claude")
    for name, title in agents.items():
        for word in sorted({name.lower(), title.lower()}, key=len, reverse=True):
            if re.search(rf"\b{re.escape(word)}\b", rest):
                intent.agent = name
                rest = re.sub(rf"\b(?:with|using|on)?\s*{re.escape(word)}\b", " ", rest)
                break
        if intent.agent:
            break
    fm = re.search(r"\b(?:in|at|on|for|inside|under)\s+(?:the\s+)?(?:folder|project|directory|repo)?\s*"
                   r"(?P<f>[^,]+?)\s*(?:folder|project|directory|repo)?\s*$", rest.strip())
    if fm and fm["f"].strip():
        intent.folder = fm["f"].strip()
    return intent


# --------------------------------------------------------------------------
# folders
# --------------------------------------------------------------------------

_SKIP_DIRS = {"node_modules", "__pycache__", "venv", ".venv", "dist", "build", "target"}


def candidate_folders(roots: list[Path], depth: int = 2, limit: int = 3000) -> list[Path]:
    out: list[Path] = []
    frontier = [(r, 0) for r in roots if r.is_dir()]
    out.extend(r for r, _ in frontier)
    while frontier and len(out) < limit:
        d, lvl = frontier.pop(0)
        if lvl >= depth:
            continue
        try:
            for e in sorted(os.scandir(d), key=lambda e: e.name.lower()):
                if e.name.startswith(".") or e.name in _SKIP_DIRS:
                    continue
                try:
                    if e.is_dir(follow_symlinks=False):
                        p = Path(e.path)
                        out.append(p)
                        frontier.append((p, lvl + 1))
                except OSError:
                    continue
        except OSError:
            continue
    return out[:limit]


def _key(s: str) -> str:
    return re.sub(r"[\s_\-.]+", "", s.lower())


def resolve_folder(spoken: str, roots: list[Path]) -> Path | None:
    p = Path(spoken).expanduser()
    if p.is_absolute() and p.is_dir():
        return p
    want = _key(spoken)
    if not want:
        return None
    cands = candidate_folders(roots)
    exact = [c for c in cands if _key(c.name) == want]
    if exact:
        return min(exact, key=lambda c: len(c.parts))
    names = {_key(c.name): c for c in reversed(cands)}
    close = difflib.get_close_matches(want, list(names), n=1, cutoff=0.8)
    return names[close[0]] if close else None


# --------------------------------------------------------------------------
# LLM router (any OpenAI-compatible chat endpoint)
# --------------------------------------------------------------------------

SYSTEM_PROMPT = """You route voice commands for a remote control of coding-agent sessions.
Reply with ONE JSON object and nothing else:
{"action": "new"|"send"|"list"|"stop"|"cancel"|"none", "session": string|null,
 "agent": string|null, "folder": string|null, "text": string|null}
- new: start a session. agent = one of the agent ids, folder = folder name or path, text = optional first message.
- send: pass a message to a session. session = its number or name (null = the current session). text = the message, verbatim.
- list: list sessions. stop: end a session. cancel: interrupt the current turn of a session.
If the sentence is not a command, it is a message for the current session: action "send", session null, text = the sentence verbatim."""


class LLMRouter:
    def __init__(self, cfg: dict):
        self.base = str(cfg.get("base_url", "https://api.openai.com/v1")).rstrip("/")
        self.model = str(cfg.get("model", "gpt-4o-mini"))
        self.key = resolve_key(cfg)

    async def route(self, text: str, context: dict) -> Intent:
        headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        body = {
            "model": self.model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": "Context:\n" + json.dumps(context, ensure_ascii=False)
                 + "\n\nSentence:\n" + text},
            ],
        }
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as http:
            async with http.post(f"{self.base}/chat/completions", json=body, headers=headers) as r:
                r.raise_for_status()
                data = await r.json(content_type=None)
        content = data["choices"][0]["message"]["content"] or ""
        m = re.search(r"\{.*\}", content, re.S)
        if not m:
            raise ValueError("router reply had no JSON")
        obj = json.loads(m.group(0))
        action = str(obj.get("action") or "none")
        if action not in ("new", "send", "list", "stop", "cancel", "none"):
            raise ValueError(f"router returned unknown action {action!r}")

        def s(k):
            v = obj.get(k)
            return str(v) if v not in (None, "") else None

        return Intent(action, session=s("session"), agent=s("agent"), folder=s("folder"),
                      text=s("text"), source="llm")


class Router:
    def __init__(self, config: Config, manager: SessionManager):
        self.config = config
        self.manager = manager
        sec = config.section("router")
        self.provider = str(sec.get("provider", "rules")).lower()
        self.llm = LLMRouter(config.section("router", "openai")) if self.provider == "openai" else None

    def _agents(self) -> dict[str, str]:
        return {n: a.title for n, a in self.config.agents().items()}

    async def route(self, text: str) -> Intent:
        if self.llm:
            try:
                ctx = {
                    "agents": self._agents(),
                    "sessions": [{"number": s["handle"], "title": s["title"], "agent": s["agent"],
                                  "folder": Path(s["cwd"]).name} for s in self.manager.list()],
                    "top_level_folders": [p.name for p in candidate_folders(self.config.roots, depth=1, limit=150)],
                }
                return await self.llm.route(text, ctx)
            except Exception as e:
                log.warning("router model failed (%s); using rules", e)
        return rules_route(text, self._agents())

    async def execute(self, intent: Intent, current: str | None, raw_text: str = "") -> dict:
        """Run an intent. ``current`` is the id of the session selected in the UI."""
        m = self.manager
        base = {"intent": asdict(intent)}
        if intent.action == "list":
            items = m.list()
            if not items:
                return {**base, "action": "list", "say": "No sessions are running."}
            parts = [f"{s['handle']}: {s['title']}, {s['status']}" for s in items]
            return {**base, "action": "list", "sessions": items,
                    "say": f"{len(items)} session{'s' if len(items) != 1 else ''}. " + ". ".join(parts) + "."}

        if intent.action == "new":
            agent = intent.agent or self.config.default_agent
            if not agent or agent not in self.config.agents():
                agent = next(iter(self.config.agents()), None)
            if not agent:
                raise UserError("No agents are configured.")
            if not intent.folder:
                return {**base, "action": "new", "need": "folder",
                        "say": "Which folder should the new session use?"}
            folder = resolve_folder(intent.folder, self.config.roots)
            if folder is None:
                return {**base, "action": "new", "need": "folder",
                        "say": f"I could not find a folder called {intent.folder}."}
            s = await m.create(agent, str(folder), prompt=intent.text)
            return {**base, "action": "new", "session": s.id,
                    "say": f"Started session {s.handle}, {s.title}."
                    + (" Sent your message." if intent.text else "")}

        target = m.find(intent.session) if intent.session else (m.sessions.get(current) if current else None)
        if intent.session and target is None:
            # "tell X to ..." where X is not a session: treat the whole thing as a message
            if intent.action == "send" and current in m.sessions:
                target = m.sessions[current]
                intent.text = None
            else:
                return {**base, "action": intent.action, "say": f"I don't know a session called {intent.session}."}

        if intent.action in ("stop", "cancel"):
            if target is None:
                return {**base, "action": intent.action, "say": "Which session?"}
            if intent.action == "stop":
                await m.stop(target.id)
                return {**base, "action": "stop", "session": target.id, "say": f"Stopped session {target.handle}."}
            await target.cancel()
            return {**base, "action": "cancel", "session": target.id, "say": f"Cancelling session {target.handle}."}

        if intent.action == "send":
            if target is None:
                return {**base, "action": "send",
                        "say": "No session is selected. Say 'new session in' and a folder, or pick one."}
            text = intent.text if intent.text is not None else raw_text
            queued = target.send(text or "")
            return {**base, "action": "send", "session": target.id, "queued": queued,
                    "say": "Queued. The agent is still working." if queued else ""}

        return {**base, "action": "none", "say": "Sorry, I didn't catch that."}
