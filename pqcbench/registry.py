"""The algorithms to benchmark: config/algorithms.toml plus the oqs-provider source."""
from __future__ import annotations

import fnmatch
import re
import tomllib
from dataclasses import dataclass
from functools import cache

from .config import ROOT, SRC, BenchError, Stack

LEVELS = {128: 1, 192: 3, 256: 5}  # security bits in oqs-provider -> NIST level


@dataclass(frozen=True)
class Algorithm:
    name: str      # as OpenSSL knows it
    family: str    # key in config/algorithms.toml
    label: str     # family name for people
    level: int     # NIST level, 0 if none
    provider: str  # OpenSSL provider that implements it
    baseline: bool = False

    @property
    def only(self) -> str:
        """The one algorithm oqsprovider registers while this one is measured. For algorithms
        of OpenSSL itself it is an unrelated one, so that the overhead is always the same."""
        return self.name if self.provider == "oqsprovider" else "falcon512"

    @property
    def genpkey(self) -> list[str]:
        """Arguments that select this algorithm in "openssl genpkey"."""
        if self.family == "rsa":
            return ["-algorithm", "RSA", "-pkeyopt", f"rsa_keygen_bits:{self.name.split('-')[1]}"]
        if self.family == "ecdsa":
            return ["-algorithm", "EC", "-pkeyopt", f"ec_paramgen_curve:P-{self.name.split('-P')[1]}"]
        return ["-algorithm", self.name]


@cache
def _config() -> dict:
    return tomllib.loads((ROOT / "config/algorithms.toml").read_text())


@cache
def _provider_names(round_: str) -> dict[str, int]:
    """Signature names and security bits compiled into this round's oqs-provider."""
    source = SRC / f"oqs-provider-{round_}/oqsprov/oqsprov.c"
    if not source.exists():
        raise BenchError(f"{round_}: sources are missing; run: bench.py setup {round_}")
    return {n: int(b) for n, b in re.findall(r'\bSIGALG\(\s*"([^"]+)",\s*(\d+)', source.read_text())}


@cache
def candidates(round_: str) -> tuple[Algorithm, ...]:
    found = []
    names = _provider_names(round_)
    for key, fam in _config()["candidates"].items():
        sets = [Algorithm(n, key, fam["label"], LEVELS[bits], "oqsprovider")
                for n, bits in names.items() if re.fullmatch(fam["pattern"], n)]
        if len(sets) != fam["sets"][round_]:
            raise BenchError(f"{fam['label']} {round_}: found {len(sets)} parameter sets in oqs-provider, "
                             f"config/algorithms.toml expects {fam['sets'][round_]}")
        found += sets
    return tuple(found)


@cache
def baselines() -> tuple[Algorithm, ...]:
    return tuple(Algorithm(name, key, fam["label"], level, fam["provider"], True)
                 for key, fam in _config()["baselines"]["families"].items()
                 for name, level in fam["sets"].items())


def for_stack(stack: Stack, select: list[str] | None = None) -> list[Algorithm]:
    """This stack's algorithms. select holds family keys, names or name patterns (*, ?)."""
    algs = list(candidates(stack.round))
    if stack.round == _config()["baselines"]["round"]:
        algs += baselines()
    return [a for a in algs if matches(a, select)] if select else algs


def matches(alg: Algorithm, select: list[str]) -> bool:
    return any(s.lower() == alg.family or fnmatch.fnmatchcase(alg.name.lower(), s.lower()) for s in select)
