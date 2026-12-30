"""An MCP server its client starts in the plugin's own folder (Google Antigravity does): each call
works on the folder the client says is open, and indexing sets up only the resync it may."""

from __future__ import annotations

import asyncio

import git
import pytest
from mcp.client import Client
from mcp_types import ListRootsResult, Root

from auryn.core.app_config import get_repo
from auryn.core.project import default_graph_name, started_in_plugin_folder
from auryn.mcp.server import _uri_path, create_server


@pytest.fixture(autouse=True)
def _in_the_plugin_folder(monkeypatch, tmp_path):
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    for name in ("CLAUDE_PROJECT_DIR", "AURYN_GRAPH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PLUGIN_ROOT", str(plugin))
    monkeypatch.chdir(plugin)


@pytest.fixture
def repos(falkordb_connection, tmp_path):
    made = {}
    for name, body in {"one repo": "def charge(a):\n    return a\n",
                       "two": "def charge(b):\n    return b\n\n\ndef refund(b):\n    return charge(b)\n"}.items():
        root = tmp_path / name
        root.mkdir()
        (root / "pay.py").write_text(body)
        git.Repo.init(root).close()
        made[name] = root
    yield made
    held = set(falkordb_connection.list_graphs())
    for root in made.values():
        if default_graph_name(root) in held:
            falkordb_connection.select_graph(default_graph_name(root)).delete()


def _call(server, tool, args, *folders, mode="auto"):
    async def roots(_context):
        return ListRootsResult(roots=[Root(uri=f.as_uri()) for f in folders])

    async def run():
        async with Client(server, mode=mode, list_roots_callback=roots if folders else None) as client:
            return await client.call_tool(tool, args)

    return asyncio.run(run())


def _follower(connection, graph, **kwargs):
    return create_server(connection, graph.name, follow_open_folder=True, **kwargs)


def _hooks(root):
    return [p.name for p in (root / ".git" / "hooks").iterdir() if p.suffix != ".sample"]


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_each_open_folder_has_its_own_graph(falkordb_connection, graph, repos, mode):
    server = _follower(falkordb_connection, graph)
    for root in repos.values():
        done = _call(server, "index_repository", {"deep": "off"}, root, mode=mode)
        assert not done.is_error, done.content
        assert done.structured_content["graph"] == default_graph_name(root)
        assert done.structured_content["repo_uri"] == str(root)

    one, two = (
        [r["id"] for r in _call(server, "locate", {"name": "charge", "format": "json"}, root, mode=mode)
         .structured_content["results"]] for root in repos.values())
    assert len(one) == len(two) == 1 and one != two
    assert not graph.query("MATCH (n) RETURN n").result_set  # nothing went to the plugin folder's graph


def test_a_folder_indexed_into_a_named_graph_keeps_it(falkordb_connection, graph, repos):
    server = _follower(falkordb_connection, graph)
    root = repos["two"]
    _call(server, "index_repository", {"deep": "off", "graph": graph.name}, root)
    assert _call(server, "auryn_status", {}, root).structured_content["graph"] == graph.name


def test_use_graph_wins_over_the_open_folder(falkordb_connection, graph, repos):
    server = _follower(falkordb_connection, graph, tools="all")
    root = repos["two"]
    _call(server, "index_repository", {"deep": "off", "graph": graph.name}, repos["one repo"])
    _call(server, "use_graph", {"name": graph.name}, root)
    assert _call(server, "auryn_status", {}, root).structured_content["graph"] == graph.name
    # ... for that folder only: the server may be serving other projects too
    other = _call(server, "index_repository", {"deep": "off"}, repos["one repo"]).structured_content
    assert other["graph"] == graph.name  # registered there above
    fresh = root.parent / "fresh"
    fresh.mkdir()
    assert _call(server, "auryn_status", {}, fresh).structured_content["graph"] == default_graph_name(fresh)


def test_an_open_subfolder_indexed_into_a_named_graph_keeps_it(falkordb_connection, graph, repos):
    server = _follower(falkordb_connection, graph)
    part = repos["two"] / "part"
    part.mkdir()
    (part / "a.py").write_text("def a():\n    return 1\n")
    _call(server, "index_repository", {"deep": "off", "graph": graph.name}, part)
    assert _call(server, "auryn_status", {}, part).structured_content["graph"] == graph.name


def test_with_no_open_folder_it_asks_for_a_path_and_never_indexes_the_plugin(falkordb_connection, graph, repos):
    server = _follower(falkordb_connection, graph, tools="all")
    assert not _call(server, "list_graphs", {}).is_error
    for tool, args in (("index_repository", {}), ("locate", {"name": "charge"})):
        refused = _call(server, tool, args)
        assert refused.is_error and "no project folder" in refused.content[0].text
    root = repos["two"]
    done = _call(server, "index_repository", {"path": str(root), "deep": "off"}).structured_content
    assert done["graph"] == default_graph_name(root)
    found = _call(server, "locate", {"name": "refund", "graph": done["graph"]})
    assert "refund" in found.content[0].text


def test_the_open_folder_is_not_an_argument_the_agent_sees(falkordb_connection, graph):
    async def schemas(server):
        async with Client(server) as client:
            return {t.name: t.input_schema for t in (await client.list_tools()).tools}

    assert asyncio.run(schemas(_follower(falkordb_connection, graph))) == \
        asyncio.run(schemas(create_server(falkordb_connection, graph.name)))


def test_only_a_server_started_in_the_plugin_folder_follows(monkeypatch, tmp_path):
    assert started_in_plugin_folder()
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    assert not started_in_plugin_folder()
    monkeypatch.delenv("CLAUDE_PROJECT_DIR")
    monkeypatch.chdir(tmp_path)  # a client that starts plugin servers in the project
    assert not started_in_plugin_folder()
    monkeypatch.delenv("PLUGIN_ROOT")
    assert not started_in_plugin_folder()


def test_resync_manual_adds_no_git_hooks_and_a_reindex_remembers_it(falkordb_connection, graph, repos):
    server = _follower(falkordb_connection, graph)
    root = repos["two"]
    for args in ({"resync": "manual"}, {}):
        done = _call(server, "index_repository", {"deep": "off", **args}, root).structured_content
        assert done["resync"]["trigger"] == "manual"
        assert _hooks(root) == []


def test_a_servers_own_resync_default_adds_hooks_only_when_asked(falkordb_connection, graph, repos):
    server = _follower(falkordb_connection, graph, resync="manual")
    root = repos["two"]
    _call(server, "index_repository", {"deep": "off"}, root)
    assert _hooks(root) == []
    for args in ({"resync": "commit"}, {}):  # the user said yes, and is not asked again
        done = _call(server, "index_repository", {"deep": "off", **args}, root).structured_content
        assert done["resync"]["trigger"] == "commit"
        assert "post-commit" in _hooks(root)


def test_a_repo_already_kept_fresh_stays_so(falkordb_connection, graph, repos):
    root = repos["two"]
    _call(_follower(falkordb_connection, graph), "index_repository", {"deep": "off"}, root)  # install default: commit
    again = _call(_follower(falkordb_connection, graph, resync="manual"), "index_repository", {"deep": "off"}, root)
    assert again.structured_content["resync"]["trigger"] == "commit"
    assert get_repo(str(root)).trigger is None


def test_an_unknown_resync_is_refused_before_indexing(falkordb_connection, graph, repos):
    root = repos["two"]
    refused = _call(_follower(falkordb_connection, graph), "index_repository", {"resync": "never"}, root)
    assert refused.is_error and "resync" in refused.content[0].text
    assert get_repo(str(root)) is None


def test_ingest_repository_of_the_open_checkout_adds_no_hooks_either(falkordb_connection, graph, repos):
    server = _follower(falkordb_connection, graph, tools="all", resync="manual")
    root = repos["two"]
    git.Repo(root).git.add(A=True)
    git.Repo(root).git.execute(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x"])
    done = _call(server, "ingest_repository", {"repo_uri": ".", "deep": "off"}, root)
    assert not done.is_error, done.content
    assert done.structured_content["resync"]["trigger"] == "manual"
    assert _hooks(root) == []


@pytest.mark.parametrize("os_name, host, asked", [
    ("posix", "", "/share/project"), ("posix", "localhost", "/share/project"), ("posix", "fileserver", None),
    ("nt", "", "/share/project"), ("nt", "fileserver", "//fileserver/share/project")])
def test_a_network_folder_keeps_its_host(os_name, host, asked):
    assert _uri_path(f"file://{host}/share/project", os_name) == asked
    assert _uri_path("https://example.com/share/project", os_name) is None
