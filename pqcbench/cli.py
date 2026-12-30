"""Command line of bench.py."""
from __future__ import annotations

import argparse
import json
import shlex
import sys

from . import audit, build, doctor, estimate, menu, report, selftest
from .config import ROOT, BenchError, pick_stacks
from .session import RESULTS, Session, default_cpu


def cmd_setup(args: argparse.Namespace) -> int:
    build.setup(pick_stacks(args.stacks), args.jobs, fetch=not args.no_fetch)
    return 0


def cmd_test(args: argparse.Namespace) -> int:
    results = [selftest.test(stack, args.algorithms, args.jobs) for stack in pick_stacks(args.stacks)]
    return 0 if all(results) else 1


def cmd_audit(args: argparse.Namespace) -> int:
    results = [audit.audit(stack, args.algorithms, args.jobs) for stack in pick_stacks(args.stacks)]
    return 0 if all(results) else 1


def cmd_doctor(args: argparse.Namespace) -> int:
    if args.restore:
        doctor.restore()
        return 0
    ok, change = doctor.check()
    if args.fix and change:
        doctor.fix(change)
        print()
        ok, _ = doctor.check()
    elif change:
        print("\nbench.py doctor --fix changes these settings; it asks before each one.")
    return 0 if ok else 1


def cmd_run(args: argparse.Namespace) -> int:
    if args.resume:
        session = Session.open(args.resume)
    else:
        stacks = pick_stacks(args.stacks)
        cpu = default_cpu() if args.cpu is None else args.cpu
        pairs = Session.plan(stacks, args.algorithms)
        per_run = estimate.seconds_per_run(
            pairs, cpu, lambda i, n: print(f"timing new algorithms: {i}/{n}", end="\r", flush=True))
        print(f"{len(pairs)} algorithm/stack pairs x {args.runs} runs on CPU {cpu}: "
              f"about {estimate.text(per_run * args.runs)}")
        if sys.stdin.isatty() and not args.yes and input("Start? [Y/n] ").strip().lower() in ("n", "no"):
            return 0
        session = Session.create(stacks, args.algorithms, args.runs, cpu, args.name)
    return measure_session(session, args.block)


def measure_session(session: Session, block: int) -> int:
    tasks, runs = session.tasks, session.manifest["runs"]
    done = {t: session.done(t) for t in tasks}
    total, known, live = len(tasks) * runs, estimate.load(), sys.stdout.isatty()
    key = lambda t: f"{t.stack.name}/{t.algorithm.name}"
    spent: dict = {}
    print(f"session {session.dir.name}: {sum(done.values())} of {total} iterations done; "
          f"Ctrl-C stops, and bench.py run --resume {session.dir.name} continues")

    def progress(task, count: int, elapsed: float) -> None:
        seconds, iterations = spent.get(task, (0.0, 0))
        spent[task] = (seconds + elapsed, iterations + count - done[task])
        known[key(task)] = spent[task][0] / spent[task][1]
        done[task] = count
        text = f"{sum(done.values())}/{total}  {task.stack.name} {task.algorithm.name}"
        if all(key(t) in known for t in tasks):
            text += f"  about {estimate.text(sum((runs - done[t]) * known[key(t)] for t in tasks))} left"
        print(f"\r\x1b[K{text}" if live else text, end="" if live else "\n", flush=True)

    try:
        failures = session.run(block, progress)
    finally:
        estimate.save({key(t): s / n for t, (s, n) in spent.items()})
        if live:
            print()
    for name, reason in failures.items():
        print(f"FAILED {name}: {reason}", file=sys.stderr)
    print(f"results: {session.dir.relative_to(ROOT)}")
    return 1 if failures else 0


def cmd_report(args: argparse.Namespace) -> int:
    name = args.session or max((p.parent.name for p in RESULTS.glob("*/manifest.json")),
                               key=lambda n: (RESULTS / n / "manifest.json").stat().st_mtime, default=None)
    if name is None:
        raise BenchError("there are no sessions yet")
    out = report.report(Session.open(name))
    print(f"wrote {out.relative_to(ROOT)}: " + ", ".join(sorted(f.name for f in out.iterdir())))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    for stack in pick_stacks(args.stacks):
        if not stack.info.exists():
            print(f"{stack.name:15} not built")
            continue
        info = json.loads(stack.info.read_text())
        print(f"{stack.name:15} liboqs {info['liboqs']['commit'][:8]} ({info['liboqs']['opt']}, "
              f"{info['liboqs']['target']})  provider {info['oqs-provider']['commit'][:8]}  "
              f"{info['openssl']['version']}  built {info['built']}")
    return 0


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="bench.py", description=__doc__)
    sub = top.add_subparsers(dest="command", required=True, title="commands (without one, a menu opens)")

    def add(name: str, func, text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=text, description=text)
        p.set_defaults(func=func)
        p.add_argument("stacks", nargs="*", metavar="STACK",
                       help="round2-ref, round3 (both profiles), native (both rounds), ...; default: all")
        return p

    p = add("setup", cmd_setup, "Fetch the sources and build the stacks.")
    p.add_argument("-j", "--jobs", type=int, help="parallel build jobs (default: all CPUs)")
    p.add_argument("--no-fetch", action="store_true", help="build the sources already in _build/src")
    p = add("test", cmd_test, "Run the whole workflow once per algorithm, and check that forgeries are rejected.")
    p.add_argument("-a", "--algorithms", action="append", metavar="NAME",
                   help="family (faest) or name pattern (faest128*); repeatable; default: all")
    p.add_argument("-j", "--jobs", type=int, help="algorithms to test at the same time (default: all CPUs)")
    p = add("audit", cmd_audit, "Check that the stacks contain and run the code they claim to.")
    p.add_argument("-a", "--algorithms", action="append", metavar="NAME",
                   help="family (faest) or name pattern (faest128*); repeatable; default: all")
    p.add_argument("-j", "--jobs", type=int, help="profiles to run at the same time (default: all CPUs)")
    p = sub.add_parser("doctor", help="Check that this computer is ready to measure.",
                       description="Check that this computer is ready to measure.")
    p.set_defaults(func=cmd_doctor)
    p.add_argument("--fix", action="store_true", help="change settings with sudo, asking before each one")
    p.add_argument("--restore", action="store_true", help="put the settings back to what they were before --fix")
    p = add("run", cmd_run, "Measure. Every sample is saved; stop with Ctrl-C and continue with --resume.")
    p.add_argument("-a", "--algorithms", action="append", metavar="NAME",
                   help="family (faest) or name pattern (faest128*); repeatable; default: all")
    p.add_argument("-n", "--runs", type=int, default=1000, help="iterations of each algorithm (default: 1000)")
    p.add_argument("--block", type=int, default=10, help="iterations per turn of an algorithm (default: 10)")
    p.add_argument("--cpu", type=int, help="CPU to measure on (default: the last performance core)")
    p.add_argument("--name", help="session name (default: date and time)")
    p.add_argument("-y", "--yes", action="store_true", help="start without asking")
    p.add_argument("--resume", metavar="SESSION", help="continue a session; other options are ignored")
    p = sub.add_parser("report", help="Write tables for a session.", description="Write tables for a session.")
    p.set_defaults(func=cmd_report)
    p.add_argument("session", nargs="?", help="session name (default: the newest)")
    add("status", cmd_status, "Show which stacks are built, and from which commits.")
    return top


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    try:
        if not argv and sys.stdin.isatty() and sys.stdout.isatty():
            argv = menu.main()
            if argv is None:
                return 0
            print(f"$ bench.py {shlex.join(argv)}", flush=True)
        args = parser().parse_args(argv)
        return args.func(args)
    except BenchError as err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
