"""Tokens and device pairing.

* A random admin token is generated on first run and stored in
  ``<data dir>/auth.json`` (file mode 600 where supported). It works as
  ``Authorization: Bearer <token>`` for scripts.
* Browsers pair with a one-time code (valid 10 minutes, single use) shown as
  a link/QR in the terminal. The code travels in the URL *fragment*, which is
  never sent to the server or logged; the page posts it to /api/pair and
  receives its own device token as an HttpOnly cookie. Tokens are never put
  in URLs.
* Only SHA-256 hashes of device tokens are stored, so they can be revoked.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path

PAIR_TTL = 600
COOKIE = "cv_device"


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class AuthStore:
    def __init__(self, data_dir: Path):
        self.path = data_dir / "auth.json"
        data_dir.mkdir(parents=True, exist_ok=True)
        self._pair_codes: dict[str, float] = {}
        if self.path.exists():
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        else:
            self.data = {"admin_token": secrets.token_urlsafe(32), "devices": []}
            self._save()

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)

    @property
    def admin_token(self) -> str:
        return self.data["admin_token"]

    # -- pairing ---------------------------------------------------------
    def new_pair_code(self) -> str:
        now = time.time()
        self._pair_codes = {c: t for c, t in self._pair_codes.items() if t > now}
        code = secrets.token_urlsafe(24)
        self._pair_codes[code] = now + PAIR_TTL
        return code

    def redeem(self, code: str, name: str) -> str | None:
        """Exchange a one-time pairing code for a new device token."""
        exp = self._pair_codes.pop(code, None) if isinstance(code, str) else None
        if exp is None or exp < time.time():
            return None
        token = secrets.token_urlsafe(32)
        self.data["devices"].append({
            "id": secrets.token_hex(4), "name": (name or "device")[:60],
            "hash": _h(token), "created": int(time.time()),
        })
        self._save()
        return token

    # -- checking --------------------------------------------------------
    def check(self, token: str | None) -> dict | None:
        if not token:
            return None
        if hmac.compare_digest(token, self.admin_token):
            return {"id": "admin", "name": "admin token"}
        h = _h(token)
        for d in self.data["devices"]:
            if hmac.compare_digest(h, d["hash"]):
                return d
        return None

    def devices(self) -> list[dict]:
        return [{k: v for k, v in d.items() if k != "hash"} for d in self.data["devices"]]

    def revoke(self, device_id: str) -> bool:
        before = len(self.data["devices"])
        self.data["devices"] = [d for d in self.data["devices"] if d["id"] != device_id]
        if len(self.data["devices"]) != before:
            self._save()
            return True
        return False
