"""The indexers the deep pass needs and Auryn doesn't ship (core/deep_tools.py): which are missing for a
repo, the question about them in a terminal, their install, and what an agent is told.

Nothing is installed here: PATH holds only the stand-in programs a test puts there, and HOME is empty."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

import auryn.cli as cli_module
from auryn.cli import cli
from auryn.core import deep_tools, lifecycle, scip_runner
from auryn.core.app_config import (
    AgentRegistration, RepoRegistration, decline_tool, load_config, register_repo, unregister_repo,
)
from auryn.core.parser_version import tool_stamp
from auryn.core.source_filter import SourceFilter

GO = "go install github.com/scip-code/scip-go/cmd/scip-go@latest"
QUESTION = "This repo has Go code. For exact call links, Auryn needs scip-go.\nInstall it now? "


@pytest.fixture(autouse=True)
def machine(tmp_path, monkeypatch):
    """A machine with none of the tools or their installers. `git` stays: it lists a repo's files."""
    git = shutil.which("git")
    folder = tmp_path / "bin"
    folder.mkdir()
    monkeypatch.setenv("PATH", os.pathsep.join([str(folder), os.path.dirname(git)]) if os.name == "nt" else str(folder))
    if os.name != "nt":
        (folder / "git").symlink_to(git)
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    for name in ("GOBIN", "GOPATH", "AURYN_SCIP_GO", "AURYN_SCIP_TYPESCRIPT", "AURYN_RUST_ANALYZER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    return folder


def _program(path: Path, body: str = "") -> Path:
    """A stand-in program at `path` that runs the Python `body`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        path.with_suffix(".py").write_text(body)
        path = path.with_suffix(".cmd")
        path.write_text(f'@"{sys.executable}" "{path.with_suffix(".py")}" %*\n')
    else:
        path.write_text(f"#!{sys.executable}\n{body}\n")
        path.chmod(0o755)
    return path


def _go(machine: Path, home: Path, code: int = 0) -> Path:
    """A stand-in `go` whose `install` puts scip-go in ~/go/bin, as Go does, and leaves its arguments and
    working folder in ~/ran.txt."""
    name = "scip-go.cmd" if os.name == "nt" else "scip-go"
    return _program(machine / "go", f"""
import os, sys
open({str(home / 'ran.txt')!r}, "a").write(" ".join(sys.argv[1:]) + " in " + os.getcwd() + "\\n")
if not {code}:
    os.makedirs({str(home / 'go' / 'bin')!r}, exist_ok=True)
    tool = os.path.join({str(home / 'go' / 'bin')!r}, {name!r})
    open(tool, "w").close()
    os.chmod(tool, 0o755)
sys.exit({code})""")


def _repo(path: Path, files: dict[str, int], git: bool = True) -> Path:
    """A repo with this many files of each kind: {"pkg/a.go": 3} makes pkg/a0.go, pkg/a1.go and pkg/a2.go."""
    for name, count in files.items():
        file = path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        for i in range(count):
            file.with_name(f"{file.stem}{i}{file.suffix}").write_text("")
    if git:
        subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    return path.resolve()


def _missing(*args) -> list[str]:
    return [tool.name for tool in deep_tools.missing(*args)]


# -- which tools a repo misses --------------------------------------------------------------------

@pytest.mark.parametrize("git", [True, False])
@pytest.mark.parametrize("files, names", [
    ({"main.go": 1}, ["scip-go"]),
    ({"src/lib.rs": 1}, ["rust-analyzer"]),
    ({"web/app.tsx": 1}, ["scip-typescript"]),
    ({"main.go": 1, "lib.rs": 1, "app.js": 1}, ["scip-go", "rust-analyzer", "scip-typescript"]),
    ({"app.py": 3, "Main.java": 2, "a.cs": 1}, []),  # Jedi ships with Auryn; the others are not offered
    ({"README.md": 5}, []),
    ({"app.py": 30, "static/menu.js": 1}, []),  # one script doesn't make it a JavaScript project
    ({"app.py": 600, "web/view.ts": 50}, ["scip-typescript"]),  # a small share, and still a lot of code
    ({"app.py": 1, "vendor/lib/dep.go": 9, "node_modules/x/index.js": 9}, []),  # not its own code
])
def test_missing_names_the_tools_of_the_repos_languages(tmp_path, files, names, git):
    assert _missing(_repo(tmp_path / "shop", files, git)) == names


def test_missing_looks_at_the_files_the_ingest_takes(tmp_path):
    repo = _repo(tmp_path / "shop", {"main.go": 2, "web/app.ts": 2})
    (repo / ".gitignore").write_text("web/\n")
    assert _missing(repo) == ["scip-go"]
    assert _missing(repo, SourceFilter.build(exclude_suffixes=[".go"])) == []


def test_a_tool_on_path_or_named_by_the_user_is_not_missing(tmp_path, machine, monkeypatch):
    repo = _repo(tmp_path / "shop", {"main.go": 1, "app.ts": 1, "lib.rs": 1})
    _program(machine / "scip-typescript")
    assert _missing(repo) == ["scip-go", "rust-analyzer"]
    monkeypatch.setenv("AURYN_RUST_ANALYZER", "/somewhere/rust-analyzer")
    assert _missing(repo) == ["scip-go"]


def test_scip_go_is_found_where_go_install_puts_it(tmp_path, monkeypatch):
    """`go install` writes to a folder that is on nobody's PATH by default. The check, the deep pass and
    the engine's stamp all look there."""
    scip_go = pytest.importorskip("auryn.ingestors.go.scip_go")
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    for variables, folder in (({}, "home/go/bin"), ({"GOPATH": os.pathsep.join([str(tmp_path / "gp"), "/other"])}, "gp/bin"),
                              ({"GOBIN": str(tmp_path / "gobin")}, "gobin")):
        for name, value in variables.items():
            monkeypatch.setenv(name, value)
        assert _missing(repo) == ["scip-go"]
        with pytest.raises(scip_go.ScipGoUnavailable):
            scip_go._tool_command()
        tool = _program(tmp_path / folder / "scip-go")
        assert _missing(repo) == []
        assert scip_go._tool_command() == [os.path.realpath(tool)]
        assert not tool_stamp("AURYN_SCIP_GO", "scip-go", folders=scip_runner.go_bin_folders()).endswith("=none")


def test_a_relative_gobin_is_not_looked_up_in_the_repo(monkeypatch):
    monkeypatch.setenv("GOBIN", "bin")
    assert scip_runner.go_bin_folders() == ()


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a script, and rustup's is a copy of rustup.exe")
def test_rustups_stand_in_is_not_a_rust_analyzer(tmp_path, machine):
    """rustup puts a `rust-analyzer` on PATH for a component that isn't installed: it only prints an error."""
    repo = _repo(tmp_path / "shop", {"lib.rs": 1})
    rustup = _program(machine / "rustup", "import sys, os; sys.exit(0 if os.path.exists(os.environ['HOME'] + '/component') else 1)")
    (machine / "rust-analyzer").symlink_to(rustup)
    assert _missing(repo) == ["rust-analyzer"]
    (tmp_path / "home" / "component").touch()
    assert _missing(repo) == []


@pytest.mark.skipif(os.name == "nt", reason="the stand-ins are scripts")
def test_a_rust_analyzer_beside_rustup_counts(tmp_path, machine):
    repo = _repo(tmp_path / "shop", {"lib.rs": 1})
    _program(machine / "rustup", "import sys; sys.exit(1)")
    _program(machine / "rust-analyzer", "print('a real one')")
    assert _missing(repo) == []


# -- the install ----------------------------------------------------------------------------------

def test_install_runs_the_command_outside_the_repo_and_finds_the_tool(tmp_path, machine, monkeypatch):
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    monkeypatch.chdir(repo)
    _go(machine, tmp_path / "home")
    [tool] = deep_tools.missing(repo)

    assert deep_tools.install(tool, repo) is None

    command, folder = (tmp_path / "home" / "ran.txt").read_text().strip().split(" in ")
    assert f"go {command}" == GO and Path(folder).resolve() != repo
    assert deep_tools.missing(repo) == []


def test_rustup_runs_in_the_repo(tmp_path, machine):
    """A component goes into one toolchain, and the repo may pin another one than the default."""
    repo = _repo(tmp_path / "shop", {"lib.rs": 1})
    ran = tmp_path / "ran.txt"
    _program(machine / "rustup", f"import os, sys; open({str(ran)!r}, 'a').write(os.getcwd()); sys.exit(sys.argv[1] == 'which')")
    [tool] = deep_tools.missing(repo)
    ran.unlink()
    assert "not on PATH" in deep_tools.install(tool, repo)  # this stand-in installs nothing
    assert Path(ran.read_text()).resolve() == repo


def test_a_failed_install_says_why(tmp_path, machine):
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    [tool] = deep_tools.missing(repo)
    assert deep_tools.install(tool, repo) == "`go` is not on PATH"
    _go(machine, tmp_path / "home", code=3)
    assert deep_tools.install(tool, repo) == f"`{GO}` ended with exit code 3"


def test_a_program_of_the_repo_is_not_an_installer(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    [tool] = deep_tools.missing(repo)
    _go(repo / "tools", tmp_path / "home")
    monkeypatch.setenv("PATH", str(repo / "tools") + os.pathsep + os.environ["PATH"])
    assert tool.installer(str(repo)) is None


# -- the question, before an ingest ---------------------------------------------------------------

@pytest.fixture
def ingest_dir(monkeypatch):
    """`auryn ingest dir` with a stand-in for the ingest itself: what matters is what is asked before it
    and said after it. `ingested` holds, per run, whether scip-go was there when the ingest began."""
    ingested = []

    def ingest(writer, path, **options):
        ingested.append(scip_runner.find_on_path("scip-go", scip_runner.go_bin_folders()) is not None)
        return SimpleNamespace()

    monkeypatch.setattr("auryn.core.ingest.ingest_directory", ingest)
    monkeypatch.setattr("auryn.core.ingest.embed_after_ingest", lambda *a: None)
    monkeypatch.setattr(cli_module, "_ingest_writer", lambda ctx, graph: None)
    monkeypatch.setattr(cli_module, "_migrate_schema_if_stale", lambda *a: None)
    monkeypatch.setattr(cli_module, "_echo_ingest_report", lambda report, background_failures: [])

    def run(*args, answer: str | None = None):
        monkeypatch.setattr(cli_module, "_can_ask", lambda: answer is not None)
        result = CliRunner().invoke(cli, ["ingest", "dir", *map(str, args), "--trigger", "manual"], input=answer)
        assert result.exit_code == 0, result.output
        return result.output

    run.ingested = ingested
    return run


@pytest.mark.parametrize("answer", ["y\n", "\n"])
def test_a_yes_installs_the_tool_before_the_ingest(tmp_path, machine, ingest_dir, answer):
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    _go(machine, tmp_path / "home")

    output = ingest_dir(repo, answer=answer)

    assert f"{QUESTION}({GO}) [Y/n]" in output and "Installed scip-go.\n" in output
    assert ingest_dir.ingested == [True]
    assert "linked by name" not in output
    assert "Install it now?" not in ingest_dir(repo, answer="")  # it is there now


def test_a_no_is_remembered_for_that_repo(tmp_path, machine, ingest_dir):
    repo, other = (_repo(tmp_path / name, {"main.go": 1}) for name in ("shop", "bank"))
    _go(machine, tmp_path / "home")

    output = ingest_dir(repo, answer="n\n")

    assert ingest_dir.ingested == [False] and not (tmp_path / "home" / "ran.txt").exists()
    hint = ("Go calls are linked by name only, so some callers can be missing. For exact links, install scip-go:  "
            f"{GO}\nThen run this command again.\n")
    assert output.endswith(hint)
    again = ingest_dir(repo, answer="")
    assert "Install it now?" not in again and again.endswith(hint)
    assert "Install it now?" in ingest_dir(other, answer="n\n")
    unregister_repo(str(repo))  # `auryn forget`
    assert load_config().declined_tools == ((str(other), "scip-go"),)


def test_with_nobody_to_ask_nothing_is_installed(tmp_path, machine, ingest_dir):
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    _go(machine, tmp_path / "home")
    output = ingest_dir(repo)
    assert "Install it now?" not in output and GO in output
    assert not (tmp_path / "home" / "ran.txt").exists() and load_config().declined_tools == ()


def test_a_tool_this_machine_cant_install_is_not_asked_about(tmp_path, ingest_dir):
    output = ingest_dir(_repo(tmp_path / "shop", {"main.go": 1}), answer="")
    assert "Install it now?" not in output
    assert f"install scip-go (it needs `go`, which is not on PATH):  {GO}" in output


def test_a_failed_install_doesnt_stop_the_ingest(tmp_path, machine, ingest_dir):
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    _go(machine, tmp_path / "home", code=1)
    output = ingest_dir(repo, answer="y\n")
    assert f"Could not set up scip-go: `{GO}` ended with exit code 1. The graph is built without it." in output
    assert ingest_dir.ingested == [False] and "linked by name" in output


def test_a_look_that_fails_doesnt_stop_the_ingest(tmp_path, monkeypatch, ingest_dir):
    def broken(*args):
        raise OSError("no such disk")

    monkeypatch.setattr(deep_tools, "missing", broken)
    ingest_dir(_repo(tmp_path / "shop", {"main.go": 1}), answer="")
    assert ingest_dir.ingested == [False]


def test_the_ingests_options_decide_what_is_asked(tmp_path, machine, ingest_dir):
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    _go(machine, tmp_path / "home")
    for options in (["--deep", "off"], ["--exclude-ext", ".go"]):
        output = ingest_dir(repo, *options, answer="")
        assert "Install it now?" not in output and "linked by name" not in output


# -- the question in `auryn install` ----------------------------------------------------------------

@pytest.fixture
def setup(tmp_path, monkeypatch):
    """`auryn install` in a Go repo, with one stand-in agent and a stand-in index that is still running."""
    agent = SimpleNamespace(name="fake", detect=lambda: True, deregister=lambda reg: None,
                            register=lambda command: AgentRegistration(name="fake", scope="user", server_name="auryn"))
    monkeypatch.setattr("auryn.core.install.default_adapters", lambda: [agent])
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    monkeypatch.chdir(repo)
    events = []

    def index(args):
        events.append((args, scip_runner.find_on_path("scip-go", scip_runner.go_bin_folders()) is not None))
        return SimpleNamespace(follow=lambda seconds, progress: None, mark="index 0a1b2c")

    monkeypatch.setattr(lifecycle, "index_in_background", index)

    def run(*args, answer: str | None = None):
        monkeypatch.setattr(cli_module, "_can_ask", lambda: answer is not None)
        result = CliRunner().invoke(cli, ["install", "--backend", "remote", "--host", "db", "--port", "6400", "--username", "u",
                                          "--password", "p", "--git-info", "off", "--trigger", "manual", *args], input=answer)
        assert result.exit_code == 0, result.output
        return result.output

    return SimpleNamespace(run=run, repo=repo, events=events)


def test_install_asks_after_the_index_question_and_installs_before_the_index(tmp_path, machine, setup):
    _go(machine, tmp_path / "home")
    output = setup.run(answer="y\ny\n")
    assert output.index("Index this repo now") < output.index("Install it now?") < output.index("Installed scip-go.")
    assert setup.events == [(["ingest", "dir", str(setup.repo)], True)]
    assert "linked by name" not in output


@pytest.mark.parametrize("args, answer, asked", [(("-y",), "", False), ((), "y\nn\n", True)])
def test_install_without_a_yes_shows_the_commands(tmp_path, machine, setup, args, answer, asked):
    _go(machine, tmp_path / "home")
    output = setup.run(*args, answer=answer)
    assert ("Install it now?" in output) is asked
    assert setup.events[0][1] is False and not (tmp_path / "home" / "ran.txt").exists()
    assert f"For exact links, install scip-go:  {GO}\nThen run:  auryn ingest dir " in output


def test_install_that_indexes_nothing_asks_nothing(tmp_path, machine, setup):
    _go(machine, tmp_path / "home")
    assert "Install it now?" not in setup.run(answer="n\n")  # the repo isn't indexed
    register_repo(RepoRegistration(local_dir=str(setup.repo)))  # it has a graph: a resync runs no deep pass
    assert "Install it now?" not in setup.run(answer="")


def test_install_asks_when_a_new_database_gets_the_graph(tmp_path, machine, setup):
    _go(machine, tmp_path / "home")
    register_repo(RepoRegistration(local_dir=str(setup.repo)))  # its graph is in the database used before
    assert "Installed scip-go." in setup.run(answer="y\n")
    assert setup.events == [(["sync", "--deep", "inline", str(setup.repo)], True)]


# -- what an agent is told --------------------------------------------------------------------------

def test_the_agent_is_told_what_to_ask(tmp_path, machine):
    repo = str(_repo(tmp_path / "shop", {"main.go": 1}))
    told = deep_tools.for_agent(repo)
    assert told["tools"] == [{"language": "Go", "tool": "scip-go", "install": GO, "needs_first": "go"}]
    assert "Ask the user" in told["ask_user"] and repo in told["ask_user"]
    _go(machine, tmp_path / "home")
    assert "needs_first" not in deep_tools.for_agent(repo)["tools"][0]
    decline_tool(repo, "scip-go")
    assert deep_tools.for_agent(repo) is None


def test_the_agent_is_told_nothing_when_nothing_is_missing(tmp_path, monkeypatch):
    assert deep_tools.for_agent(str(_repo(tmp_path / "shop", {"app.py": 1}))) is None
    monkeypatch.setattr(deep_tools, "missing", lambda root: 1 / 0)  # nor when the look fails
    assert deep_tools.for_agent(str(tmp_path / "shop")) is None
