"""Turn a session's raw samples into tables.

_results/<session>/report/
  summary.csv   every stack, algorithm and step with its statistics
  sizes.csv     key, signature and certificate sizes
  rounds.csv    Round 3 divided by Round 2, for parameter sets that exist in both
  report.md     the same for reading, one section per family
"""
from __future__ import annotations

import csv
import json
import statistics
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from .config import BenchError
from .measure import STEPS
from .session import STARTUP_FILE, Session

# "keypair" is both key steps of one iteration together, as in earlier versions of this project.
ROWS = [*STEPS, "keypair"]
METRICS = ["wall_ms", "cpu_ms", "cycles", "instructions", "maxrss_kb"]
STATS = ["median", "mean", "stdev", "q1", "q3", "min", "max"]


def _sum(a, b):
    return None if a is None or b is None else a + b


def _metrics(sample: dict) -> dict[str, float | None]:
    return {
        "wall_ms": sample["wall_ns"] / 1e6,
        "cpu_ms": (sample["user_us"] + sample["sys_us"]) / 1e3,
        "cycles": _sum(sample["cycles_user"], sample["cycles_kernel"]),
        "instructions": _sum(sample["instructions_user"], sample["instructions_kernel"]),
        "maxrss_kb": sample["maxrss_kb"],
    }


def _stats(values: list) -> dict[str, float | None]:
    values = [v for v in values if v is not None]
    if not values:
        return dict.fromkeys(STATS)
    q1, median, q3 = statistics.quantiles(values, n=4, method="inclusive") if len(values) > 1 else values * 3
    return {"median": median, "mean": statistics.fmean(values), "q1": q1, "q3": q3,
            "stdev": statistics.stdev(values) if len(values) > 1 else 0.0, "min": min(values), "max": max(values)}


def summarize(path: Path) -> dict[str, dict]:
    """step -> {"n": count, metric: statistics} for one samples file."""
    by_step: dict[str, dict[int, dict]] = {}
    with path.open() as f:
        for number, line in enumerate(f):
            sample = json.loads(line)
            by_step.setdefault(sample.get("step", "startup"), {})[sample.get("i", number)] = _metrics(sample)
    if "private" in by_step:
        by_step["keypair"] = {
            i: {m: max(a[m], b[m]) if m == "maxrss_kb" else _sum(a[m], b[m]) for m in METRICS}
            for i, a in by_step["private"].items() if (b := by_step["public"].get(i))}
    return {step: {"n": len(runs), **{m: _stats([r[m] for r in runs.values()]) for m in METRICS}}
            for step, runs in by_step.items()}


def _num(value: float | None, digits: int = 3) -> str:
    return "" if value is None else f"{value:.{digits}f}".rstrip("0").rstrip(".") if digits else f"{value:.0f}"


def _write_csv(path: Path, header: list[str], rows: list[list]) -> None:
    with path.open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(header)
        writer.writerows(rows)


def _table(header: list[str], rows: list[list[str]]) -> str:
    line = lambda cells: "| " + " | ".join(map(str, cells)) + " |"
    return "\n".join([line(header), line(["---"] * len(header)), *map(line, rows)]) + "\n"


def report(session: Session) -> Path:
    manifest = session.manifest
    files = {(s, a): session.samples_file(s, a) for s, algs in manifest["algorithms"].items()
             for a in [*algs, STARTUP_FILE]}
    files = {k: p for k, p in files.items() if p.exists() and p.stat().st_size}
    if not files:
        raise BenchError(f"{session.dir.name} has no samples yet")
    with ProcessPoolExecutor() as pool:
        data = dict(zip(files, pool.map(summarize, files.values(), chunksize=4)))
    sizes = json.loads((session.dir / "sizes.json").read_text()) if (session.dir / "sizes.json").exists() else {}
    out = session.dir / "report"
    out.mkdir(exist_ok=True)

    def info(stack: str, alg: str) -> dict:
        return manifest["algorithms"][stack][alg]

    def split(stack: str) -> tuple[str, str]:
        return manifest["stacks"][stack]["round"], manifest["stacks"][stack]["profile"]

    header = ["round", "profile", "family", "level", "algorithm", "step", "runs",
              *(f"{m}_{s}" for m in METRICS for s in STATS)]
    rows = []
    for (stack, alg), steps in data.items():
        meta = {"label": "", "level": ""} if alg == STARTUP_FILE else info(stack, alg)
        for step in [*ROWS, "startup"]:
            if step in steps:
                rows.append([*split(stack), meta["label"], meta["level"], "" if alg == STARTUP_FILE else alg, step,
                             steps[step]["n"], *(_num(steps[step][m][s]) for m in METRICS for s in STATS)])
    _write_csv(out / "summary.csv", header, rows)

    keys = ["private_key", "public_key", "signature", "certificate_der",
            "file_private", "file_public", "file_csr", "file_cert"]
    _write_csv(out / "sizes.csv", ["round", "profile", "family", "level", "algorithm", *keys],
               [[*split(st), info(st, a)["label"], info(st, a)["level"], a, *(s[k] for k in keys)]
                for st, algs in sizes.items() for a, s in algs.items()])

    ratios = []
    for (stack, alg), steps in data.items():
        rnd, profile = split(stack)
        before = data.get((f"round2-{profile}", alg))
        if rnd == "round3" and before and alg != STARTUP_FILE and not info(stack, alg)["baseline"]:
            for step in ROWS:
                a, b = before[step]["wall_ms"]["median"], steps[step]["wall_ms"]["median"]
                c, d = before[step]["cycles"]["median"], steps[step]["cycles"]["median"]
                ratios.append([profile, info(stack, alg)["label"], info(stack, alg)["level"], alg, step,
                               _num(a), _num(b), _num(b / a), _num(d / c) if c and d else ""])
    _write_csv(out / "rounds.csv", ["profile", "family", "level", "algorithm", "step", "round2_wall_ms",
                                    "round3_wall_ms", "wall_ratio", "cycles_ratio"], ratios)
    (out / "report.md").write_text(_markdown(session, data, sizes, split))
    return out


def _markdown(session: Session, data: dict, sizes: dict, split) -> str:
    manifest, machine = session.manifest, session.manifest["machine"]
    counts = [s["n"] for (_, a), steps in data.items() if a != STARTUP_FILE for k, s in steps.items() if k in STEPS]
    text = [f"# Benchmark session {manifest['session']}\n",
            f"{machine['cpu_model']}, {machine['os']}, kernel {machine['kernel']}. Measured on CPU "
            f"{machine['measured_cpu']}; governor {machine['governor']}, turbo {'on' if machine['turbo'] else 'off'}, "
            f"hyper-threading {'on' if machine['smt'] else 'off'}. "
            f"{min(counts)}{'' if min(counts) == max(counts) else f' to {max(counts)}'} runs per algorithm.\n",
            "Times are medians of wall-clock time in milliseconds for one whole `openssl` command, "
            "including program start. Sizes are in bytes.\n",
            "- **keypair**: `genpkey` + `pkey -pubout`: one key generation\n"
            "- **csr**: `req -new`: one signature\n"
            "- **cert**: `x509 -req`: one verification and one signature\n"
            "- **verify**: `verify -check_ss_sig`: one verification\n"]
    overhead = []
    for stack in manifest["algorithms"]:
        start = data.get((stack, STARTUP_FILE))
        public = [steps["public"]["wall_ms"]["median"] for (s, a), steps in data.items()
                  if s == stack and a != STARTUP_FILE]
        if start and public:
            overhead.append([stack, _num(start["startup"]["wall_ms"]["median"], 2), _num(min(public), 2)])
    text += ["## Cost without cryptography\n",
             "**startup** only starts `openssl` and loads the providers. **public** reads and writes a key, again "
             "without any key generation, signature or verification (the smallest median of all algorithms). "
             "Differences between fast algorithms are small compared with this.\n",
             _table(["stack", "startup", "public"], overhead)]
    families: dict[str, list] = {}
    for (stack, alg), steps in data.items():
        if alg != STARTUP_FILE:
            meta = manifest["algorithms"][stack][alg]
            families.setdefault(meta["label"], []).append((meta["level"], *split(stack), alg, stack, steps))
    shown = ["keypair", "csr", "cert", "verify"]
    for label, entries in families.items():
        # one row per parameter set and round, with both profiles side by side
        merged: dict[tuple, dict] = {}
        for level, rnd, profile, alg, stack, steps in entries:
            merged.setdefault((level, rnd, alg), {})[profile] = (stack, steps)
        rows = []
        for (level, rnd, alg), profiles in sorted(merged.items()):
            stack = next(iter(profiles.values()))[0]
            s = sizes.get(stack, {}).get(alg, {})
            cells = [_num(profiles[p][1][step]["wall_ms"]["median"], 2) if p in profiles else ""
                     for step in shown for p in ("ref", "native")]
            base = manifest["algorithms"][stack][alg]["baseline"]
            rows.append([level or "-", "-" if base else rnd[-1], alg, s.get("public_key", ""),
                         s.get("signature", ""), *cells])
        text += [f"## {label}\n", _table(["level", "round", "parameter set", "public key", "signature",
                                         *(f"{x} {p}" for x in shown for p in ("ref", "native"))], rows)]
    return "\n".join(text)
