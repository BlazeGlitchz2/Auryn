"""Go tests below the top-level test function: each first-level subtest (`t.Run`, a testify suite's
methods) recorded apart, and the `go test` arguments that run a selection of them.

A go runner with `subtests = true` (.auryn/tests.toml) runs each top-level test once, as before, to
see its subtests (`-test.v`), then each first-level subtest alone, in a process of its own
(`-test.run '^TestX$/^Sub$'`): its coverage is everything that process ran -- package init, TestMain,
the suite's setup and the server it starts, and the subtest with its own subtests. So a change to the
setup selects every subtest, as it should, and a change only some subtests run selects those.

Why a process each, not counter snapshots around each subtest in one process (`runtime/coverage`):
code a test runs once and shares -- a pool that starts a server on first use, a cache, a registry --
runs inside whichever subtest asked first, and the subtests after it depend on it without running it.
Alone, each subtest runs the setup it depends on itself.

A subtest is a parameter case of its test (`dir::TestX/Sub`, test_impact.bare_id). Deeper subtests
count as their first-level ancestor's.
"""

from __future__ import annotations

import posixpath
import re
from collections import defaultdict
from collections.abc import Callable

_RUN_LINE = re.compile(r"^=== RUN\s+(\S+)", re.M)


def first_level(output: str, top: str) -> list[str]:
    """The first-level subtests of top-level test `top` a `-test.v` run started, by name below the
    test (as go rewrote it: `a b` -> `a_b`, a repeated name -> `a#01`), in order. A name holding `/`
    (`t.Run("a/b")`) counts by its first part, as `-run` matches it."""
    out: list[str] = []
    for m in _RUN_LINE.finditer(output):
        name = m.group(1)
        if name.startswith(top + "/"):
            sub = name[len(top) + 1:].split("/", 1)[0]
            if sub not in out:  # "" for `t.Run("/a")` (`TestX//a`): no pattern runs it alone
                out.append(sub)
    return out


def ran(output: str, top: str, sub: str) -> bool:
    """Whether a `-test.v` run started subtest `sub` of `top` (a name that changes from run to run --
    a time, a random value -- doesn't run when asked for by the last run's name)."""
    want = f"{top}/{sub}"
    return any(m.group(1) == want or m.group(1).startswith(want + "/") for m in _RUN_LINE.finditer(output))


def run_pattern(top: str, sub: str) -> str:
    """The `-test.run` pattern that runs subtest `sub` of `top` alone (with its own subtests)."""
    return f"{_anchored(top)}/{_anchored(sub)}"


# -- running a selection --------------------------------------------------------------------------

_META = set("\\.+*?()|[]{}^$")


def quote_meta(s: str) -> str:
    """Go's regexp.QuoteMeta: `s` as a literal in a Go regular expression."""
    return "".join("\\" + c if c in _META else c for c in s)


def _anchored(name: str) -> str:
    """A name as a `-run`/`-skip` pattern matching it alone: each `/`-level anchored (go matches each
    level of a test's name against the pattern's level of the same index)."""
    return "/".join(f"^{quote_meta(part)}$" for part in name.split("/"))


def run_args(selected: list[str], recorded: dict[str, list[str]], limit: int = 30000,
             module: Callable[[str], str] = lambda pkg: ".") -> list[list[str]]:
    """`go test` arguments that run the Go tests `selected` (runner ids `pkg::TestX` or
    `pkg::TestX/Sub`), as few invocations as fit: per package, `./pkg -run <tests> [-skip <subtests>]`,
    after `-C <module>` when the package is in a module below the repository's root (`module`: a
    package's repository-relative folder -> its module's).

    A top-level test selected whole runs whole. One selected by subtests runs whole minus the
    subtests the recording measured (`recorded`: bare id -> its subtests' names) that the selection
    leaves out, by `-skip`: a subtest no recording saw (added since) still runs. An invocation's
    patterns stay under `limit` characters (a command line's size); more go in more invocations, and
    a test whose `-skip` list alone would pass it runs whole."""
    by_pkg: dict[str, dict[str, set[str] | None]] = defaultdict(dict)
    for rid in selected:
        pkg, sep, name = rid.partition("::")
        if not sep or not name:
            continue
        top, _, sub = name.partition("/")
        tests = by_pkg[pkg]
        if not sub or tests.get(top, set()) is None:
            tests[top] = None  # whole
        else:
            tests.setdefault(top, set()).add(sub)
    out = []
    for pkg in sorted(by_pkg):
        groups: list[tuple[list[str], list[str]]] = []
        size = 0
        for top, subs in sorted(by_pkg[pkg].items()):
            skips = [] if subs is None else [run_pattern(top, s) for s in
                                             _left_out(subs, recorded.get(f"{pkg}::{top}", []))]
            if sum(len(s) + 1 for s in skips) > limit // 2:
                skips = []  # too many to name: run it whole
            cost = len(quote_meta(top)) + sum(len(s) + 1 for s in skips) + 1
            if not groups or size + cost > limit:
                groups.append(([], []))
                size = 0
            groups[-1][0].append(quote_meta(top))
            groups[-1][1].extend(skips)
            size += cost
        mod = module(pkg)
        rel = pkg if mod == "." else posixpath.relpath(pkg, mod)
        for tops, skips in groups:
            args = ([] if mod == "." else ["-C", mod]) + ["./" + rel if rel != "." else ".", "-run", f"^({'|'.join(tops)})$"]
            if skips:
                args += ["-skip", "|".join(skips)]
            out.append(args)
    return out


def _left_out(selected: set[str], recorded: list[str]) -> list[str]:
    """The highest recorded subtests neither selected, nor an ancestor or a descendant of one:
    skipping them runs exactly the selection, plus any subtest no recording saw."""
    def prefixes(name: str) -> list[str]:  # its ancestors, nearest last
        parts = name.split("/")
        return ["/".join(parts[:i]) for i in range(1, len(parts))]
    near = set(selected) | {a for s in selected for a in prefixes(s)}  # selected, or an ancestor of one
    keep = {r for r in recorded if r not in near and not any(a in selected for a in prefixes(r))}
    # the highest only: a skipped subtest skips its descendants
    return sorted(r for r in keep if not any(a in keep for a in prefixes(r)))
