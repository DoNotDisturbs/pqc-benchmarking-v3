"""Is this computer ready to measure? Optionally change its settings, one question at a time.

The settings last until the next restart. The old values are kept in
_build/doctor-saved.json, and "doctor --restore" puts them back.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from glob import glob
from pathlib import Path
from typing import Callable

from .config import BUILD, BenchError, all_stacks
from .measure import Bench

SAVED = BUILD / "doctor-saved.json"


def _readable(file: str) -> bool:
    """False for a CPU that is switched off, as half of them are without hyper-threading (EBUSY)."""
    try:
        Path(file).read_text()
    except OSError:
        return False
    return True


@dataclass(frozen=True)
class Setting:
    title: str
    paths: str                    # file, or a pattern for one file per CPU
    good: Callable[[str], bool]
    value: str
    why: str

    @property
    def files(self) -> list[str]:
        return sorted(filter(_readable, glob(self.paths)))

    @property
    def current(self) -> list[str]:
        return [Path(f).read_text().strip() for f in self.files]


SETTINGS = [
    Setting("hardware counters", "/proc/sys/kernel/perf_event_paranoid", lambda v: int(v) <= 1, "1",
            "lets normal users count cycles and instructions; without it those columns stay empty"),
    Setting("CPU governor", "/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_governor",
            lambda v: v == "performance", "performance", "keeps the clock speed from following the load"),
    Setting("turbo (Intel)", "/sys/devices/system/cpu/intel_pstate/no_turbo", lambda v: v == "1", "1",
            "turns turbo off: its speed depends on temperature and on the other cores"),
    Setting("turbo (AMD and others)", "/sys/devices/system/cpu/cpufreq/boost", lambda v: v == "0", "0",
            "turns turbo off: its speed depends on temperature and on the other cores"),
    Setting("hyper-threading", "/sys/devices/system/cpu/smt/control",
            lambda v: v in ("off", "forceoff", "notsupported", "notimplemented"), "off",
            "turns it off, so nothing shares the measured core; the computer has fewer CPUs until it is restored"),
]


def _write(files: list[str], value: str) -> None:
    # sudo asks for the password itself; this program never sees it.
    done = subprocess.run(["sudo", "tee", *files], input=value + "\n", text=True, stdout=subprocess.DEVNULL)
    if done.returncode:
        raise BenchError(f"could not write {files[0]}")


def _line(ok: bool, title: str, text: str) -> bool:
    print(f"  {'ok  ' if ok else 'WARN'}  {title:24} {text}")
    return ok


def check() -> tuple[bool, list[Setting]]:
    """Print the state of everything. Returns whether all is well, and the settings to change."""
    print("Settings of this computer")
    change = []
    for s in SETTINGS:
        if not s.files:
            continue
        values = s.current
        ok = all(map(s.good, values))
        if not _line(ok, s.title, "/".join(dict.fromkeys(values)) + ("" if ok else f"  (wanted: {s.value}; {s.why})")):
            change.append(s)
    print("Other checks")
    cpus = len(os.sched_getaffinity(0))
    load = os.getloadavg()[0]
    good = [_line(load < 0.5, "other work", f"load average {load:.2f} on {cpus} CPUs"
                  + ("" if load < 0.5 else "; close other programs before measuring"))]
    free = shutil.disk_usage(BUILD.parent).free / 1e9
    good.append(_line(free > 5, "disk space", f"{free:.0f} GB free"))
    built = [s for s in all_stacks() if s.info.exists()]
    missing = [s.name for s in all_stacks() if not s.info.exists()]
    good.append(_line(not missing, "stacks", "all built" if not missing else f"not built: {', '.join(missing)}"))
    if built:
        from .session import default_cpu  # avoids an import cycle
        with Bench(built[0], default_cpu()) as bench:
            sample = bench.startup()
        counted = [k for k, v in sample.items() if v is not None and k.startswith(("cycles", "instructions"))]
        good.append(_line(len(counted) == 4, "measuring", f"openssl starts in {sample['wall_ns'] / 1e6:.1f} ms; "
                          + ("counters work" if len(counted) == 4 else "hardware counters are not available")))
    return all(good) and not change, change


def fix(settings: list[Setting]) -> None:
    if not sys.stdin.isatty():
        raise BenchError("doctor --fix asks before every change, so it needs a terminal")
    saved = json.loads(SAVED.read_text()) if SAVED.exists() else {}
    for s in settings:
        print(f"\n{s.title}: {'/'.join(dict.fromkeys(s.current))} -> {s.value}\n  {s.why}\n"
              f"  sudo tee {s.paths}  <<< {s.value}")
        if input("  Change it? [y/N] ").strip().lower() not in ("y", "yes"):
            continue
        for file, value in zip(s.files, s.current):
            saved.setdefault(file, value)  # keep the original value if this runs twice
        SAVED.parent.mkdir(parents=True, exist_ok=True)
        SAVED.write_text(json.dumps(saved, indent=1) + "\n")
        _write(s.files, s.value)


def restore() -> None:
    if not SAVED.exists():
        print("nothing to restore")
        return
    saved = json.loads(SAVED.read_text())
    # Hyper-threading first: the other CPUs' files only exist while they are on.
    groups: dict[str, list[str]] = {}
    for file, value in sorted(saved.items(), key=lambda kv: "smt/control" not in kv[0]):
        groups.setdefault(value + "\0" + Path(file).name, []).append(file)
    for key, files in groups.items():
        value, name = key.split("\0")
        print(f"restoring {name} to {value}")
        _write(list(filter(_readable, files)), value)
    SAVED.unlink()
