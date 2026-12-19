"""Command line: ``cypher-voice [serve|init|pair|devices|revoke]``."""

from __future__ import annotations

import argparse
import io
import json
import logging
import socket
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path

import segno

from . import __version__
from .auth import AuthStore
from .config import default_data_dir, load_config, write_example

BANNER_LAN = """
!! NETWORK EXPOSURE ENABLED (--lan) !!
Cypher Voice is listening on {host}:{port}. Anyone who can reach this port can
try to use it. Every request still needs a paired-device token, but:
  * plain http:// on a network sends that token unencrypted - use tls_cert /
    tls_key in the config, or put it behind an HTTPS reverse proxy or a private
    VPN such as Tailscale;
  * a paired device can run coding agents with your user's rights on this
    machine. Only pair devices you own.
"""


def _print_qr(url: str) -> None:
    try:
        buf = io.StringIO()
        segno.make(url, error="m").terminal(out=buf, compact=True)
        sys.stdout.write(buf.getvalue())
        sys.stdout.flush()
    except Exception:
        print("(QR code could not be drawn in this terminal; open the link instead)")


def _lan_addresses() -> list[str]:
    addrs: set[str] = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))  # TEST-NET address: no packet is sent for UDP connect
        addrs.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for a in socket.gethostbyname_ex(socket.gethostname())[2]:
            if not a.startswith("127."):
                addrs.add(a)
    except OSError:
        pass
    return sorted(addrs)


def cmd_serve(args) -> int:
    from aiohttp import web

    from .server import build_app, is_loopback, pair_url

    overrides: dict = {"server": {}}
    if args.host:
        overrides["server"]["host"] = args.host
    if args.port:
        overrides["server"]["port"] = args.port
    cfg = load_config(Path(args.config) if args.config else None,
                      Path(args.data_dir) if args.data_dir else None, overrides)
    host, port = cfg.host, cfg.port
    if args.lan and is_loopback(host):
        host = "0.0.0.0"
    if not is_loopback(host) and not args.lan:
        print(f"Refusing to listen on {host}: only loopback is allowed without --lan.\n"
              "Run with --lan if you really want other devices on your network to reach it.",
              file=sys.stderr)
        return 2
    if not cfg.agents():
        print("No agents are configured. Run `cypher-voice init` and edit the config.", file=sys.stderr)
        return 2

    auth = AuthStore(cfg.data_dir)
    app = build_app(cfg, auth)
    ssl_ctx = None
    if cfg.tls:
        ssl_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ssl_ctx.load_cert_chain(*cfg.tls)
    scheme = "https" if ssl_ctx else "http"

    code = auth.new_pair_code()
    print(f"\nCypher Voice {__version__}")
    print(f"  config:   {cfg.path or '(built-in defaults)'}")
    print(f"  data dir: {cfg.data_dir}  (admin token in auth.json)")
    print(f"  agents:   {', '.join(cfg.agents())}")
    print(f"  roots:    {', '.join(str(r) for r in cfg.roots)}")
    if args.lan:
        print(BANNER_LAN.format(host=host, port=port))
    local = f"{scheme}://127.0.0.1:{port}"
    print(f"\nOpen {local}/ on this computer.")
    print("To pair a browser, open this one-time link (valid 10 minutes, single use):")
    print(f"  {pair_url(local, code)}")
    if args.lan:
        for a in _lan_addresses():
            print(f"  {pair_url(f'{scheme}://{a}:{port}', code)}")
        lan = _lan_addresses()
        if lan:
            _print_qr(pair_url(f"{scheme}://{lan[0]}:{port}", code))
    else:
        print("(Phones need --lan, a VPN or a reverse proxy to reach this computer. See README.)")
    print("Need another link later? Run `cypher-voice pair` or use 'Pair a device' in the app.\n")
    web.run_app(app, host=host, port=port, ssl_context=ssl_ctx, print=None, access_log=None)
    return 0


def _api(args, method: str, path: str):
    cfg = load_config(Path(args.config) if args.config else None,
                      Path(args.data_dir) if args.data_dir else None)
    auth = AuthStore(cfg.data_dir)
    scheme = "https" if cfg.tls else "http"
    base = args.url or f"{scheme}://127.0.0.1:{cfg.port}"
    req = urllib.request.Request(base + path, method=method, data=b"{}" if method == "POST" else None,
                                 headers={"Authorization": f"Bearer {auth.admin_token}",
                                          "Content-Type": "application/json"})
    ctx = None
    if base.startswith("https://127.0.0.1") or base.startswith("https://localhost"):
        ctx = ssl._create_unverified_context()  # own certificate on loopback
    try:
        with urllib.request.urlopen(req, timeout=10, context=ctx) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.URLError as e:
        print(f"Could not reach the server at {base} ({e}). Is it running?", file=sys.stderr)
        sys.exit(1)


def cmd_pair(args) -> int:
    res = _api(args, "POST", "/api/pair/new")
    print("One-time pairing link (valid 10 minutes):")
    print("  " + res["url"])
    _print_qr(res["url"])
    return 0


def cmd_devices(args) -> int:
    res = _api(args, "GET", "/api/devices")
    for d in res["devices"]:
        print(f"{d['id']}  {d['name']}  paired {d['created']}")
    if not res["devices"]:
        print("No paired devices.")
    return 0


def cmd_revoke(args) -> int:
    res = _api(args, "DELETE", f"/api/devices/{args.device_id}")
    print("revoked" if res.get("ok") else "no such device")
    return 0


def cmd_init(args) -> int:
    data_dir = Path(args.data_dir) if args.data_dir else default_data_dir()
    dest = Path(args.config) if args.config else data_dir / "config.toml"
    if write_example(dest):
        print(f"Wrote {dest}. Edit it, then run `cypher-voice`.")
    else:
        print(f"{dest} already exists; left unchanged.")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="cypher-voice", description="Voice-first remote for ACP coding agents.")
    p.add_argument("--config", help="config file (default: <data dir>/config.toml)")
    p.add_argument("--data-dir", help=f"state directory (default: {default_data_dir()})")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("serve", help="run the server (default)")
    for sp in (p, s):
        sp.add_argument("--host", help="bind address (default 127.0.0.1)")
        sp.add_argument("--port", type=int, help="port (default 9741)")
        sp.add_argument("--lan", action="store_true",
                        help="allow binding to a non-loopback address (exposes the server to your network)")
        sp.add_argument("-v", "--verbose", action="store_true")
    sub.add_parser("init", help="write an example config file")
    for name, helptext in (("pair", "print a new one-time pairing link (server must be running)"),
                           ("devices", "list paired devices")):
        x = sub.add_parser(name, help=helptext)
        x.add_argument("--url", help="server base URL (default http://127.0.0.1:<port>)")
    r = sub.add_parser("revoke", help="revoke a paired device")
    r.add_argument("device_id")
    r.add_argument("--url")
    args = p.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        except Exception:
            pass
    logging.basicConfig(level=logging.DEBUG if getattr(args, "verbose", False) else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cmd = args.cmd or "serve"
    return {"serve": cmd_serve, "init": cmd_init, "pair": cmd_pair, "devices": cmd_devices,
            "revoke": cmd_revoke}[cmd](args)


if __name__ == "__main__":
    sys.exit(main())
