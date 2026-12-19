"""A stub ACP agent for tests. Speaks ACP v1 over stdio; never runs anything.

Behaviour is driven by the prompt text:
  "permission ..."  -> asks session/request_permission, then reports the outcome
  "slow ..."        -> streams slowly until cancelled (session/cancel)
  "crash"           -> exits immediately
  anything else     -> echoes "echo: <text>" in two chunks, with a tool call
Env FAKE_AGENT_AUTH=1 makes session/new fail with auth_required until
`authenticate` is called.
"""

import json
import os
import sys
import threading
import time

lock = threading.Lock()
pending = {}  # request id -> threading.Event + result holder
next_id = [1000]
cancelled = set()
authed = [os.environ.get("FAKE_AGENT_AUTH") != "1"]


def send(msg):
    with lock:
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()


def update(sid, upd):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": upd}})


def request(method, params):
    next_id[0] += 1
    rid = next_id[0]
    ev = threading.Event()
    pending[rid] = [ev, None]
    send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
    ev.wait(30)
    return pending.pop(rid)[1]


def say(sid, text, mid):
    update(sid, {"sessionUpdate": "agent_message_chunk", "messageId": mid,
                 "content": {"type": "text", "text": text}})


def prompt_turn(rid, params):
    sid = params["sessionId"]
    text = " ".join(b.get("text", "") for b in params["prompt"] if b.get("type") == "text")
    mid = f"m{rid}"
    if text.startswith("crash"):
        os._exit(3)
    if text.startswith("permission"):
        update(sid, {"sessionUpdate": "tool_call", "toolCallId": "call_1", "title": "Write notes.txt",
                     "kind": "edit", "status": "pending", "locations": [{"path": "/tmp/notes.txt"}]})
        res = request("session/request_permission", {
            "sessionId": sid,
            "toolCall": {"toolCallId": "call_1", "title": "Write notes.txt", "kind": "edit"},
            "options": [
                {"optionId": "allow", "name": "Allow once", "kind": "allow_once"},
                {"optionId": "deny", "name": "Reject", "kind": "reject_once"},
            ],
        }) or {}
        outcome = res.get("result", {}).get("outcome", {})
        if outcome.get("outcome") == "cancelled":
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "cancelled"}})
            return
        chosen = outcome.get("optionId")
        update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": "call_1",
                     "status": "completed" if chosen == "allow" else "failed"})
        say(sid, f"permission outcome: {chosen}", mid)
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
        return
    if text.startswith("slow"):
        for i in range(200):
            if sid in cancelled:
                cancelled.discard(sid)
                send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "cancelled"}})
                return
            say(sid, ".", mid)
            time.sleep(0.05)
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
        return
    update(sid, {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "thinking"}})
    update(sid, {"sessionUpdate": "tool_call", "toolCallId": "call_r", "title": "Read README",
                 "kind": "read", "status": "completed"})
    say(sid, "echo: ", mid)
    say(sid, text, mid)
    send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})


def main():
    sessions = 0
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        method = msg.get("method")
        rid = msg.get("id")
        if method is None:  # response to one of our requests
            if rid in pending:
                pending[rid][1] = msg
                pending[rid][0].set()
            continue
        params = msg.get("params") or {}
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": 1,
                "agentCapabilities": {"loadSession": False},
                "agentInfo": {"name": "fake-agent", "title": "Fake Agent", "version": "0.0.1"},
                "authMethods": [{"id": "fake-login", "name": "Fake login"}],
            }})
        elif method == "authenticate":
            authed[0] = params.get("methodId") == "fake-login"
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
        elif method == "session/new":
            if not authed[0]:
                send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": "Authentication required"}})
                continue
            if not os.path.isabs(params.get("cwd", "")):
                send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "cwd must be absolute"}})
                continue
            sessions += 1
            send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": f"fake_{sessions}", "modes": {
                "currentModeId": "yolo",
                "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "yolo", "name": "Yolo"}]}}})
        elif method == "session/set_mode":
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
            update(params["sessionId"], {"sessionUpdate": "current_mode_update", "currentModeId": params["modeId"]})
        elif method == "session/prompt":
            threading.Thread(target=prompt_turn, args=(rid, params), daemon=True).start()
        elif method == "session/cancel":
            cancelled.add(params.get("sessionId"))
            # resolve any pending permission request as the client should do
        elif rid is not None:
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"method not found: {method}"}})


if __name__ == "__main__":
    main()
