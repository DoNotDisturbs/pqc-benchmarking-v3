"""A benchmark session: every raw sample on disk, and resumable at any point.

_results/<session>/
  manifest.json                    what is measured, on which machine, built from what
  sizes.json                       stack -> algorithm -> sizes in bytes
  samples/<stack>/<algorithm>.jsonl   one line per command: iteration, step, metrics
  samples/<stack>/_startup.jsonl      openssl starts without cryptography, one per visit
"""
from __future__ import annotations

import json
import os
import platform
import random
import time
from dataclasses import dataclass
from pathlib import Path

from . import registry
from .config import ROOT, BenchError, Stack, pick_stacks
from .measure import STARTUP, STEPS, Bench

RESULTS = ROOT / "_results"
STARTUP_FILE = "_startup"


def _read(path: str) -> str | None:
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def cpu_list(text: str) -> set[int]:
    """Parse a kernel CPU list such as "0-3,8"."""
    out: set[int] = set()
    for part in filter(None, text.split(",")):
        lo, _, hi = part.partition("-")
        out |= set(range(int(lo), int(hi or lo) + 1))
    return out


def siblings(cpu: int) -> set[int]:
    return cpu_list(_read(f"/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list") or str(cpu))


def default_cpu() -> int:
    """The last performance core: CPU 0 handles most interrupts."""
    usable = os.sched_getaffinity(0)
    fast = cpu_list(_read("/sys/bus/event_source/devices/cpu_core/cpus") or "") & usable or usable
    best = max(fast)
    return min(siblings(best) & usable or {best})


def machine(cpu: int) -> dict:
    """Everything about this computer that can change the results."""
    model = next((x.split(":", 1)[1].strip() for x in (_read("/proc/cpuinfo") or "").splitlines()
                  if x.startswith("model name")), None)
    no_turbo = _read("/sys/devices/system/cpu/intel_pstate/no_turbo")
    boost = _read("/sys/devices/system/cpu/cpufreq/boost")
    return {
        "cpu_model": model,
        "measured_cpu": cpu,
        "cpu_siblings": sorted(siblings(cpu)),
        "governor": _read(f"/sys/devices/system/cpu/cpu{cpu}/cpufreq/scaling_governor"),
        "energy_performance_preference": _read(
            f"/sys/devices/system/cpu/cpu{cpu}/cpufreq/energy_performance_preference"),
        "max_khz": _read(f"/sys/devices/system/cpu/cpu{cpu}/cpufreq/scaling_max_freq"),
        "turbo": None if no_turbo is None and boost is None else no_turbo == "0" or boost == "1",
        "smt": _read("/sys/devices/system/cpu/smt/active") == "1",
        "perf_event_paranoid": _read("/proc/sys/kernel/perf_event_paranoid"),
        "kernel": platform.release(),
        "os": platform.freedesktop_os_release().get("PRETTY_NAME"),
        "memory_kb": int((_read("/proc/meminfo") or "x 0").split()[1]),
    }


@dataclass(frozen=True)
class Task:
    stack: Stack
    algorithm: registry.Algorithm


class Session:
    def __init__(self, directory: Path):
        self.dir = directory
        try:
            self.manifest = json.loads((directory / "manifest.json").read_text())
        except FileNotFoundError:
            raise BenchError(f"{directory} is not a benchmark session") from None

    # --- create and open ---

    @staticmethod
    def plan(stacks: list[Stack], select: list[str] | None) -> list[tuple[Stack, registry.Algorithm]]:
        """What a session of these stacks and algorithms would measure."""
        missing = [s.name for s in stacks if not s.info.exists()]
        if missing:
            raise BenchError(f"not built: {', '.join(missing)}; run: bench.py setup {' '.join(missing)}")
        pairs = [(s, a) for s in stacks for a in registry.for_stack(s, select)]
        if not pairs:
            raise BenchError(f"no algorithm matches {' '.join(select or [])}")
        return pairs

    @classmethod
    def create(cls, stacks: list[Stack], select: list[str] | None, runs: int, cpu: int,
               name: str | None = None) -> "Session":
        algorithms: dict[str, list[registry.Algorithm]] = {s.name: [] for s in stacks}
        for stack, alg in cls.plan(stacks, select):
            algorithms[stack.name].append(alg)
        name = name or time.strftime("%Y%m%d-%H%M%S")
        directory = RESULTS / name
        try:
            directory.mkdir(parents=True)
        except FileExistsError:
            raise BenchError(f"{directory} already exists; continue it with: bench.py run --resume {name}") from None
        manifest = {
            "session": name, "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "runs": runs,
            "steps": {k: ["openssl", *v] for k, v in STEPS.items()}, "startup": ["openssl", *STARTUP],
            "machine": machine(cpu),
            "stacks": {s.name: json.loads(s.info.read_text()) for s in stacks},
            "algorithms": {s: {a.name: {"family": a.family, "label": a.label, "level": a.level,
                                        "baseline": a.baseline} for a in algs} for s, algs in algorithms.items()},
        }
        _write_json(directory / "manifest.json", manifest)
        return cls(directory)

    @classmethod
    def open(cls, name: str) -> "Session":
        return cls(RESULTS / name)

    @property
    def tasks(self) -> list[Task]:
        out = []
        for stack in pick_stacks(list(self.manifest["algorithms"])):
            known = {a.name: a for a in registry.for_stack(stack)}
            out += [Task(stack, known[n]) for n in self.manifest["algorithms"][stack.name]]
        return out

    def check_unchanged(self) -> None:
        """A session must not mix samples from different builds or machine settings."""
        for name, info in self.manifest["stacks"].items():
            stack = pick_stacks([name])[0]
            if not stack.info.exists() or json.loads(stack.info.read_text()) != info:
                raise BenchError(f"{name} was rebuilt since this session started; start a new session")
        then, now = self.manifest["machine"], machine(self.manifest["machine"]["measured_cpu"])
        changed = [f"{k}: {then[k]} -> {now[k]}" for k in now if then.get(k) != now[k]]
        if changed:
            raise BenchError("this computer's settings changed since the session started:\n  "
                             + "\n  ".join(changed) + "\nRestore them, or start a new session.")

    # --- samples ---

    def samples_file(self, stack: str, algorithm: str) -> Path:
        return self.dir / "samples" / stack / f"{algorithm}.jsonl"

    def done(self, task: Task) -> int:
        """Complete iterations on disk. Removes an iteration that was cut off."""
        path = self.samples_file(task.stack.name, task.algorithm.name)
        if not path.exists():
            return 0
        lines = path.read_bytes().splitlines(keepends=True)
        whole = 0
        for start in range(0, len(lines), len(STEPS)):
            group = lines[start:start + len(STEPS)]
            if len(group) < len(STEPS) or not group[-1].endswith(b"\n"):
                break
            whole += 1
        keep = b"".join(lines[:whole * len(STEPS)])
        if len(keep) != path.stat().st_size:
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(keep)
            tmp.replace(path)
        return whole

    # --- run ---

    def run(self, block: int = 10, progress=lambda task, done, elapsed: None) -> dict[str, str]:
        """Measure until every algorithm has all its runs. Returns failures.

        Algorithms take turns: each visit does a few iterations, and the order is
        shuffled for every round of visits. Slow changes of the computer, such as its
        temperature, then affect all algorithms alike.
        """
        self.check_unchanged()
        runs, cpu = self.manifest["runs"], self.manifest["machine"]["measured_cpu"]
        others = os.sched_getaffinity(0) - siblings(cpu)
        if others:
            os.sched_setaffinity(0, others)  # keep this program away from the measured core
        remaining = {t: runs - self.done(t) for t in self.tasks}
        failures: dict[str, str] = {}
        sizes_file = self.dir / "sizes.json"
        sizes = json.loads(sizes_file.read_text()) if sizes_file.exists() else {}
        order = random.Random(self.manifest["session"])
        benches = {s: Bench(s, cpu) for s in dict.fromkeys(t.stack for t in remaining)}
        try:
            for bench in benches.values():
                bench.startup()  # load files into memory before the first sample
            while todo := [t for t, n in remaining.items() if n > 0]:
                order.shuffle(todo)
                for task in todo:
                    begin = time.monotonic()
                    count = min(block, remaining[task])
                    first = runs - remaining[task]
                    stack, alg, bench = task.stack.name, task.algorithm, benches[task.stack]
                    try:
                        self._append(stack, STARTUP_FILE, [bench.startup()])
                        for i in range(first, first + count):
                            result = bench.iteration(alg)
                            self._append(stack, alg.name, [{"i": i, "step": s, **m} for s, m in result.items()])
                        if alg.name not in sizes.setdefault(stack, {}):
                            sizes[stack][alg.name] = bench.sizes(alg)
                            _write_json(sizes_file, sizes)
                    except BenchError as err:
                        failures[f"{stack}/{alg.name}"] = str(err)
                        remaining[task] = 0
                        continue
                    remaining[task] -= count
                    progress(task, runs - remaining[task], time.monotonic() - begin)
        finally:
            for bench in benches.values():
                bench.__exit__()
        return failures

    def _append(self, stack: str, name: str, samples: list[dict]) -> None:
        path = self.samples_file(stack, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        text = "".join(json.dumps(s, separators=(",", ":")) + "\n" for s in samples)
        with path.open("a") as f:
            f.write(text)


def _write_json(path: Path, data: object) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1) + "\n")
    tmp.replace(path)
