"""The indexers a deep pass needs and Auryn doesn't ship: which of them a repo needs and this machine
lacks, and how each is installed. Without its indexer a language keeps the fast pass, which links calls
by name. So whoever builds a graph offers to install what is missing: `auryn ingest` and `auryn install`
ask in the terminal before they build it (cli._offer_deep_tools), and MCP `index_repository` tells the
agent, which asks in the chat (`for_agent`).

Only Go, Rust and TypeScript/JavaScript are here: their indexer is one command of a package manager their
developers have. Java's, C++'s and Lean's run the project's own build, so they stay an explicit opt-in
(AURYN_SCIP_JAVA, AURYN_SCIP_CLANG, AURYN_LEAN_LAKE), and C#'s is the .NET SDK, a large install of its own.

The core holds this list, as it holds plugins.PLUGIN_PACKAGES, because the question comes before the
ingest, and a first ingest is what installs the language's plugin.

SECURITY: the commands are constants. Nothing of the indexed repo goes into them, a program inside the
repo is never run as their installer, and none runs without a yes from the user."""

from __future__ import annotations

import filecmp
import logging
import os
import shutil
import subprocess
import tempfile
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from auryn.core import plugins
from auryn.core.local_source import LocalDirectorySource, WorkingTreeSource
from auryn.core.scip_runner import find_on_path, go_bin_folders, is_inside
from auryn.core.source_filter import SourceFilter

logger = logging.getLogger("auryn.ingest")


@dataclass(frozen=True)
class DeepTool:
    """An indexer, and the command that installs it."""

    name: str
    language: str  # as the user is told it
    package: str  # the catalog plugin whose files it reads (plugins.PLUGIN_PACKAGES)
    install: tuple[str, ...]
    found: Callable[[str], bool]  # whether a deep pass over the repo at this path finds it
    in_repo: bool = False  # whether the install must run in the repo

    @property
    def command(self) -> str:
        """The install command, for the user's shell."""
        return plugins._shell_command(list(self.install))

    def installer(self, root: str) -> str | None:
        """The program that installs it, or None when this machine has none."""
        program = shutil.which(self.install[0])
        return None if program is None or is_inside(program, root) else os.path.abspath(program)


def _has_scip_go(root: str) -> bool:
    return bool(os.environ.get("AURYN_SCIP_GO") or find_on_path("scip-go", go_bin_folders()))


def _has_scip_typescript(root: str) -> bool:
    return bool(os.environ.get("AURYN_SCIP_TYPESCRIPT") or find_on_path("scip-typescript"))


def _has_rust_analyzer(root: str) -> bool:
    """As the Rust deep pass finds it (rust_analyzer._tool_command), except that rustup's stand-in for a
    component that isn't installed doesn't count: it is on PATH, and it only prints an error."""
    if os.environ.get("AURYN_RUST_ANALYZER"):
        return True
    rustup = shutil.which("rustup")
    if rustup:
        rustup = os.path.abspath(rustup)
        # In the repo: it may pin a toolchain, and a look must not download that one. No stdin: an MCP
        # server's is its client.
        try:
            got = subprocess.run([rustup, "which", "rust-analyzer"], cwd=root, stdin=subprocess.DEVNULL,
                                 capture_output=True, timeout=30, check=False,
                                 env={**os.environ, "RUSTUP_AUTO_INSTALL": "0"})
            if got.returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            pass
    found = shutil.which("rust-analyzer")
    return bool(found) and not (rustup and filecmp.cmp(found, rustup, shallow=False))


TOOLS = (
    DeepTool("scip-go", "Go", "auryn-go",
             ("go", "install", "github.com/scip-code/scip-go/cmd/scip-go@latest"), _has_scip_go),
    # in the repo: rustup adds a component to one toolchain, and the deep pass uses the one the repo pins
    DeepTool("rust-analyzer", "Rust", "auryn-rust",
             ("rustup", "component", "add", "rust-analyzer"), _has_rust_analyzer, in_repo=True),
    DeepTool("scip-typescript", "TypeScript/JavaScript", "auryn-typescript",
             ("npm", "install", "-g", "@sourcegraph/scip-typescript"), _has_scip_typescript),
)

_NOT_ITS_CODE = frozenset({"node_modules", "vendor", "dist", "build", "target", "testdata"})

_MIN_SHARE = 0.1
_MIN_FILES = 50
"""A language is worth a question when it is this share of the repo's code files, or this many of them:
a Python project with one script for its web page is not asked about a TypeScript indexer."""


def missing(root: str | Path, file_filter: SourceFilter | None = None) -> list[DeepTool]:
    """The tools a deep pass over the repo at `root` needs and won't find. It lists the files an ingest
    with `file_filter` would, by name and without reading them. An indexer the user points Auryn at by an
    environment variable is theirs to set up, so it is never missing here."""
    root = str(Path(root).expanduser().resolve())
    source = (WorkingTreeSource if WorkingTreeSource.is_git_worktree(root) else LocalDirectorySource)(root, file_filter)
    files: Counter[str] = Counter()
    for path in source._iter_candidate_files():
        rel = path.relative_to(root).as_posix()
        package = plugins.PLUGIN_PACKAGES.get(PurePosixPath(rel).suffix)
        if package and not _NOT_ITS_CODE.intersection(rel.split("/")[:-1]) and source._filter.allows(rel):
            files[package] += 1
    needed = max(1, min(_MIN_FILES, _MIN_SHARE * files.total()))
    return [tool for tool in TOOLS if files[tool.package] >= needed and not tool.found(root)]


def install(tool: DeepTool, root: str | Path) -> str | None:
    """Install `tool` for the repo at `root`, with its installer's output shown to the user. Returns why
    the deep pass still can't use it, or None when it can."""
    root = str(root)
    program = tool.installer(root)
    if program is None:
        return f"`{tool.install[0]}` is not on PATH"
    with tempfile.TemporaryDirectory() as empty:  # not the repo, whose own settings could change what is installed
        try:
            code = subprocess.run([program, *tool.install[1:]], cwd=root if tool.in_repo else empty, check=False).returncode
        except OSError as e:
            return f"could not run `{tool.install[0]}`: {e}"
    if code:
        return f"`{tool.command}` ended with exit code {code}"
    return None if tool.found(root) else "it was installed, but its folder is not on PATH"


def for_agent(root: str) -> dict | None:
    """What an agent that just indexed the repo at `root` is told about the tools the deep pass misses there:
    None when it misses none, the user said no to them in a terminal, or the look failed."""
    from auryn.core.app_config import load_config

    try:
        declined = load_config().declined_tools
        tools = [tool for tool in missing(root) if (root, tool.name) not in declined]
    except Exception:  # noqa: BLE001 -- the graph is built: a hint must not turn that into an error
        logger.debug("could not look for the deep pass's tools", exc_info=True)
        return None
    if not tools:
        return None
    listed = []
    for tool in tools:
        entry = {"language": tool.language, "tool": tool.name, "install": tool.command}
        if tool.installer(root) is None:
            entry["needs_first"] = tool.install[0]
        listed.append(entry)
    return {
        "ask_user": ("Calls in these languages are linked by name only, so some callers can be missing. Ask the user "
                     "whether to install these tools for exact links, and install nothing without a yes. After a yes, "
                     f"run the `install` commands in {root} and call index_repository again. After a no, go on: "
                     "the graph works as it is."),
        "tools": listed,
    }
