"""The arrow-key menu shown by "bench.py" without arguments."""
from __future__ import annotations

import curses
from dataclasses import dataclass

from . import registry
from .config import BenchError, all_stacks
from .session import RESULTS

HELP_ONE = "up/down: move   enter: choose   q: back"
HELP_MANY = "up/down: move   space: on/off   a: all/none   enter: continue   q: back"


@dataclass
class Item:
    text: str
    value: object
    on: bool = False


def _show(title: str, items: list[Item], many: bool, help_text: str, on_right=None) -> int | None:
    """Returns the chosen position (0 for a confirmed multiple choice), or None for "back"."""

    def loop(screen) -> int | None:
        curses.curs_set(0)
        curses.use_default_colors()
        at = top = 0
        while True:
            screen.erase()
            height, width = screen.getmaxyx()
            rows = max(height - 4, 1)
            top = min(max(top, at - rows + 1), at)
            screen.addnstr(0, 0, title, width - 1, curses.A_BOLD)
            for row, item in enumerate(items[top:top + rows]):
                mark = ("[x] " if item.on else "[ ] ") if many else ""
                style = curses.A_REVERSE if top + row == at else curses.A_NORMAL
                screen.addnstr(row + 2, 1, f" {mark}{item.text} ", max(width - 2, 1), style)
            screen.addnstr(height - 1, 0, help_text, width - 1, curses.A_DIM)
            key = screen.getch()
            if key in (curses.KEY_UP, ord("k")):
                at = (at - 1) % len(items)
            elif key in (curses.KEY_DOWN, ord("j")):
                at = (at + 1) % len(items)
            elif key in (curses.KEY_HOME, curses.KEY_PPAGE):
                at = 0
            elif key in (curses.KEY_END, curses.KEY_NPAGE):
                at = len(items) - 1
            elif key in (ord("q"), 27):
                return None
            elif key in (10, 13, curses.KEY_ENTER):
                if not many:
                    return at
                if any(i.on for i in items):
                    return 0
            elif many and key == ord(" "):
                items[at].on = not items[at].on
            elif many and key == ord("a"):
                new = not all(i.on for i in items)
                for i in items:
                    i.on = new
            elif many and on_right and key == curses.KEY_RIGHT:
                on_right(items[at])
                screen.clear()

    return curses.wrapper(loop)


def choose(title: str, items: list[Item]) -> object | None:
    at = _show(title, items, False, HELP_ONE)
    return None if at is None else items[at].value


def choose_many(title: str, items: list[Item], help_text: str = HELP_MANY, on_right=None) -> list | None:
    if _show(title, items, True, help_text, on_right) is None:
        return None
    return [i.value for i in items if i.on]


def _algorithms(stacks: list) -> list[str] | None:
    """Families first; the right arrow opens one family's parameter sets."""
    by_family: dict[str, dict[str, registry.Algorithm]] = {}
    for stack in stacks:
        for a in registry.for_stack(stack):
            by_family.setdefault(a.family, {})[a.name] = a
    picked = {f: {n: True for n in algs} for f, algs in by_family.items()}

    def label(family: str) -> str:
        first = next(iter(by_family[family].values()))
        on, total = sum(picked[family].values()), len(picked[family])
        return (f"{first.label:9} {f'{on} of {total}' if on != total else total} parameter sets"
                + ("  (baseline)" if first.baseline else ""))

    def open_family(item: Item) -> None:
        family = item.value
        sets = [Item(f"{n}  (level {a.level})" if a.level else n, n, item.on and picked[family][n])
                for n, a in by_family[family].items()]
        names = choose_many(f"Parameter sets of {next(iter(by_family[family].values())).label}", sets)
        if names is not None:
            picked[family] = {n: n in names for n in picked[family]}
            item.on, item.text = True, label(family)

    items = [Item(label(f), f, True) for f in by_family]
    chosen = choose_many("Which algorithms?", items, HELP_MANY + "   right: single sets", open_family)
    if chosen is None:
        return None
    if all(i.on for i in items) and all(all(p.values()) for p in picked.values()):
        return []  # everything
    return [n for f in chosen for n, on in picked[f].items() if on]


def _new_run() -> list[str] | None:
    built = [s for s in all_stacks() if s.info.exists()]
    if not built:
        raise BenchError("no stack is built yet; choose Setup first")
    stacks = choose_many("Which stacks?", [Item(s.name, s, True) for s in built])
    if stacks is None:
        return None
    algorithms = _algorithms(stacks)
    if algorithms is None:
        return None
    runs = choose("How many runs of each algorithm?",
                  [Item(f"{n}", n) for n in (1000, 500, 200, 100, 30, 10)])
    if runs is None:
        return None
    return ["run", *(s.name for s in stacks), "-n", str(runs), *(x for a in algorithms for x in ("-a", a))]


def _session(title: str) -> str | None:
    sessions = sorted((p.parent.name for p in RESULTS.glob("*/manifest.json")), reverse=True)
    if not sessions:
        raise BenchError("there are no sessions yet")
    return choose(title, [Item(s, s) for s in sessions])


def _resume() -> list[str] | None:
    name = _session("Continue which session?")
    return None if name is None else ["run", "--resume", name]


def _report() -> list[str] | None:
    name = _session("Report of which session?")
    return None if name is None else ["report", name]


def main() -> list[str] | None:
    """The command the user put together, as bench.py arguments; None to quit."""
    while True:
        action = choose("PQC signature benchmarks: Round 2 and Round 3 through OpenSSL", [
            Item("Start a new benchmark", _new_run),
            Item("Continue a benchmark", _resume),
            Item("Report of a session", _report),
            Item("Doctor: is this computer ready to measure?", lambda: ["doctor"]),
            Item("Doctor: change settings, asking first", lambda: ["doctor", "--fix"]),
            Item("Doctor: restore settings", lambda: ["doctor", "--restore"]),
            Item("Test every algorithm once", lambda: ["test"]),
            Item("Audit the builds", lambda: ["audit"]),
            Item("Setup: fetch and build everything", lambda: ["setup"]),
            Item("Status of the builds", lambda: ["status"]),
            Item("Quit", lambda: None),
        ])
        if action is None:
            return None
        command = action()
        if command is not None or action.__name__ == "<lambda>":
            return command
