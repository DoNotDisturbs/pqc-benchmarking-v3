"""Paths and configuration (config/stacks.toml plus the optional config/local.toml)."""
from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "_build"
SRC = BUILD / "src"
STACKS = BUILD / "stacks"
LOGS = BUILD / "logs"


class BenchError(Exception):
    """An error to show to the user without a traceback."""


def _merge(base: dict, extra: dict) -> dict:
    out = dict(base)
    for key, value in extra.items():
        both = isinstance(value, dict) and isinstance(out.get(key), dict)
        out[key] = _merge(out[key], value) if both else value
    return out


def load() -> dict:
    cfg = tomllib.loads((ROOT / "config/stacks.toml").read_text())
    local = ROOT / "config/local.toml"
    return _merge(cfg, tomllib.loads(local.read_text())) if local.exists() else cfg


@dataclass(frozen=True)
class Stack:
    """One round with one profile, for example round3-ref."""

    round: str
    profile: str

    @property
    def name(self) -> str:
        return f"{self.round}-{self.profile}"

    @property
    def dir(self) -> Path:
        return STACKS / self.name

    @property
    def openssl_prefix(self) -> Path:
        return BUILD / "openssl" / self.profile / "install"

    @property
    def openssl(self) -> Path:
        return self.openssl_prefix / "bin/openssl"

    @property
    def liboqs_build(self) -> Path:
        return self.dir / "liboqs"

    @property
    def prefix(self) -> Path:
        return self.dir / "install"

    @property
    def modules(self) -> Path:
        return self.prefix / "ossl-modules"

    @property
    def openssl_conf(self) -> Path:
        return self.dir / "openssl.cnf"

    @property
    def info(self) -> Path:
        return self.dir / "stack.json"

    def env(self, only: str = "") -> dict[str, str]:
        """The complete environment for this stack's openssl. With only set, oqsprovider
        registers just that algorithm."""
        return ({"OQSPROV_ONLY": only} if only else {}) | {
            "PATH": "/usr/bin:/bin",
            "LC_ALL": "C",
            "OPENSSL_CONF": str(self.openssl_conf),
            "OPENSSL_MODULES": str(self.modules),
        }


def all_stacks(cfg: dict | None = None) -> list[Stack]:
    cfg = cfg or load()
    return [Stack(r, p) for r in cfg["rounds"] for p in cfg["profiles"]]


def pick_stacks(names: list[str], cfg: dict | None = None) -> list[Stack]:
    """Stacks by name ("round3-ref"), round ("round3") or profile ("ref"); empty means all."""
    stacks = all_stacks(cfg)
    if not names:
        return stacks
    picked = []
    for name in names:
        match = [s for s in stacks if name in (s.name, s.round, s.profile)]
        if not match:
            raise BenchError(f"unknown stack '{name}' (known: {', '.join(s.name for s in stacks)})")
        picked += [s for s in match if s not in picked]
    return picked
