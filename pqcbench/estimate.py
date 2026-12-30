"""How long will a run take? Remembers the time per iteration of everything measured so far."""
from __future__ import annotations

import json
import time

from .config import BUILD, Stack
from .measure import Bench
from .registry import Algorithm

FILE = BUILD / "timings.json"  # "<stack>/<algorithm>" -> seconds per iteration


def load() -> dict[str, float]:
    return json.loads(FILE.read_text()) if FILE.exists() else {}


def save(new: dict[str, float]) -> None:
    if new:
        FILE.parent.mkdir(parents=True, exist_ok=True)
        FILE.write_text(json.dumps(load() | new, indent=1, sort_keys=True) + "\n")


def seconds_per_run(pairs: list[tuple[Stack, Algorithm]], cpu: int, progress=lambda i, n: None) -> float:
    """Total for one iteration of every pair. Measures the ones never timed before."""
    known = load()
    unknown = [p for p in pairs if f"{p[0].name}/{p[1].name}" not in known]
    new: dict[str, float] = {}
    try:
        for stack in dict.fromkeys(s for s, _ in unknown):
            with Bench(stack, cpu) as bench:
                for alg in (a for s, a in unknown if s == stack):
                    progress(len(new) + 1, len(unknown))
                    begin = time.monotonic()
                    bench.iteration(alg)
                    new[f"{stack.name}/{alg.name}"] = time.monotonic() - begin
    finally:
        save(new)
    known |= new
    return sum(known[f"{s.name}/{a.name}"] for s, a in pairs)


def text(seconds: float) -> str:
    minutes = round(seconds / 60)
    if minutes < 1:
        return f"{seconds:.0f} s"
    days, minutes = divmod(minutes, 1440)
    hours, minutes = divmod(minutes, 60)
    return " ".join(f"{n} {u}" for n, u in ((days, "d"), (hours, "h"), (minutes, "min")) if n)
