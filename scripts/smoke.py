"""Smoke test against a RUNNING Cypher Voice server, using the admin token.

    python scripts/smoke.py --agent claude --folder /abs/path/to/scratch/folder \
        --prompt "Reply with the single word: pong"

Creates ONE new session in the given folder, sends one prompt, prints the
events and the reply, answers permission prompts with "reject", then stops
the session. It never touches sessions it did not create.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from cypher_voice.auth import AuthStore  # noqa: E402
from cypher_voice.config import default_data_dir  # noqa: E402


async def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--url", default="http://127.0.0.1:9741")
    p.add_argument("--data-dir", default=str(default_data_dir()))
    p.add_argument("--agent", required=True)
    p.add_argument("--folder", required=True)
    p.add_argument("--prompt", default="Reply with the single word: pong")
    p.add_argument("--timeout", type=float, default=300)
    a = p.parse_args()

    token = AuthStore(Path(a.data_dir)).admin_token
    h = {"Authorization": f"Bearer {token}"}
    t0 = time.time()
    async with aiohttp.ClientSession(headers=h) as http:
        print(f"[{time.time()-t0:5.1f}s] creating {a.agent} session in {a.folder}")
        async with http.post(a.url + "/api/sessions", json={"agent": a.agent, "folder": a.folder}) as r:
            body = await r.json()
            if r.status != 201:
                print(f"[{time.time()-t0:5.1f}s] create failed ({r.status}): {body.get('error')}")
                return 1
        sid = body["id"]
        print(f"[{time.time()-t0:5.1f}s] session {sid} status={body['status']} agent_name={body['agent_name']}")
        rc = 1
        ws = await http.ws_connect(a.url + "/api/ws")  # after create: npx downloads can take minutes
        await ws.receive_json()
        try:
            async with http.post(f"{a.url}/api/sessions/{sid}/messages", json={"text": a.prompt}) as r:
                print(f"[{time.time()-t0:5.1f}s] prompt sent -> HTTP {r.status}")
            deadline = time.time() + a.timeout
            while time.time() < deadline:
                msg = await ws.receive(timeout=deadline - time.time())
                if msg.type != aiohttp.WSMsgType.TEXT:
                    break
                ev = json.loads(msg.data)
                if ev.get("session") != sid:
                    continue
                if ev["type"] == "item" and ev["item"]["role"] in ("tool", "system"):
                    print(f"[{time.time()-t0:5.1f}s] {ev['item']['role']}: {ev['item']['text'][:120]}")
                elif ev["type"] == "permission":
                    perm = ev["permission"]
                    print(f"[{time.time()-t0:5.1f}s] permission asked: {perm['title']} options="
                          f"{[o['kind'] for o in perm['options']]} -> rejecting")
                    rej = next((o for o in perm["options"] if o["kind"].startswith("reject")), None)
                    await http.post(f"{a.url}/api/sessions/{sid}/permissions/{perm['id']}",
                                    json={"option_id": rej["id"] if rej else None})
                elif ev["type"] == "turn_end":
                    print(f"[{time.time()-t0:5.1f}s] turn_end stop_reason={ev['stop_reason']} reply={ev['reply']!r}")
                    rc = 0 if ev["stop_reason"] == "end_turn" and ev["reply"] else 1
                    break
        finally:
            async with http.delete(f"{a.url}/api/sessions/{sid}") as r:
                print(f"[{time.time()-t0:5.1f}s] stopped session -> HTTP {r.status}")
        return rc


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
