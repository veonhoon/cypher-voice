"""Configuration loading.

The shipped ``config.example.toml`` doubles as the defaults: the user's
config file is deep-merged on top of it.
"""

from __future__ import annotations

import copy
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

EXAMPLE_PATH = Path(__file__).with_name("config.example.toml")


def default_data_dir() -> Path:
    env = os.environ.get("CYPHER_VOICE_HOME")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".cypher-voice"


def _deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


@dataclass
class AgentSpec:
    name: str
    title: str
    command: str
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    auth_method: str | None = None
    mode: str | None = None
    enabled: bool = True


@dataclass
class Config:
    raw: dict[str, Any]
    data_dir: Path
    path: Path | None

    # -- convenience accessors -------------------------------------------
    @property
    def host(self) -> str:
        return str(self.raw["server"]["host"])

    @property
    def port(self) -> int:
        return int(self.raw["server"]["port"])

    @property
    def tls(self) -> tuple[str, str] | None:
        s = self.raw["server"]
        if s.get("tls_cert") and s.get("tls_key"):
            return str(Path(s["tls_cert"]).expanduser()), str(Path(s["tls_key"]).expanduser())
        return None

    @property
    def roots(self) -> list[Path]:
        out = []
        for r in self.raw.get("workspace", {}).get("roots", ["~"]):
            p = Path(os.path.expandvars(str(r))).expanduser().resolve()
            out.append(p)
        return out

    @property
    def allow_skip(self) -> bool:
        return bool(self.raw.get("permissions", {}).get("allow_skip", True))

    @property
    def default_agent(self) -> str:
        return str(self.raw.get("default_agent", ""))

    def agents(self) -> dict[str, AgentSpec]:
        out: dict[str, AgentSpec] = {}
        for name, a in (self.raw.get("agents") or {}).items():
            if not isinstance(a, dict) or not a.get("command"):
                continue
            spec = AgentSpec(
                name=name,
                title=str(a.get("title") or name),
                command=str(a["command"]),
                args=[str(x) for x in a.get("args", [])],
                env={str(k): str(v) for k, v in (a.get("env") or {}).items()},
                auth_method=a.get("auth_method") or None,
                mode=a.get("mode") or None,
                enabled=bool(a.get("enabled", True)),
            )
            if spec.enabled:
                out[name] = spec
        return out

    def section(self, *keys: str) -> dict:
        cur: Any = self.raw
        for k in keys:
            cur = (cur or {}).get(k, {})
        return cur or {}


def resolve_key(section: dict) -> str | None:
    """API key from ``api_key_env`` (preferred) or inline ``api_key``."""
    env_name = section.get("api_key_env")
    if env_name:
        val = os.environ.get(str(env_name))
        if val:
            return val
    key = section.get("api_key")
    return str(key) if key else None


def load_config(path: Path | None = None, data_dir: Path | None = None,
                overrides: dict | None = None) -> Config:
    defaults = tomllib.loads(EXAMPLE_PATH.read_text(encoding="utf-8"))
    data_dir = (data_dir or default_data_dir()).expanduser()
    if path is None:
        candidate = data_dir / "config.toml"
        path = candidate if candidate.exists() else None
    raw = defaults
    layers = []
    if path is not None:
        layers.append(tomllib.loads(Path(path).read_text(encoding="utf-8")))
    if overrides:
        layers.append(overrides)
    for layer in layers:
        # An [agents] table replaces the built-in agent list instead of merging,
        # so the agents you list are exactly the agents that can be started.
        agents = layer.get("agents")
        raw = _deep_merge(raw, {k: v for k, v in layer.items() if k != "agents"})
        if agents is not None:
            raw["agents"] = copy.deepcopy(agents)
    return Config(raw=raw, data_dir=data_dir, path=path)


def write_example(dest: Path) -> bool:
    if dest.exists():
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(EXAMPLE_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    return True
