"""`related` answers in compact text by default: it follows calls unless told otherwise, lists every
node one line each (nothing cut), and names the links it did not follow."""

from __future__ import annotations

import asyncio
import json

import pytest
from mcp.client import Client

from auryn.core import compact
from auryn.core import graph_queries as gq
from auryn.mcp.server import create_server


@pytest.fixture(autouse=True)
def _isolated_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))


def _related(server, **args) -> str:
    async def run():
        async with Client(server) as client:
            return await client.call_tool("related", args)

    return asyncio.run(run()).content[0].text


def _seed(graph) -> None:
    # target <- helper <- cmd ; a file DEFINES target, a package HAS_FILE that file, and 30 other
    # files import the package: the structure a "follow any edge" walk used to flood the answer with.
    graph.query(
        "CREATE (t:Function {id: 'target', name: 'target', line_start: 3, line_end: 5}), "
        "(h:Function {id: 'helper', name: 'helper', line_start: 10, line_end: 13, "
        " source: 'func helper() {\\n  x := 1\\n  target()\\n}'}), "
        "(c:Function {id: 'cmd', name: 'cmd', line_start: 20, line_end: 22}), "
        "(h)-[:CALLS {lines: [12]}]->(t), (c)-[:CALLS {lines: [21]}]->(h), "
        "(f:File {id: 'f', name: 'a.go', path: 'pkg/a.go'}), (f)-[:DEFINES]->(t), (f)-[:DEFINES]->(h), "
        "(f)-[:DEFINES]->(c), (p:Package {id: 'p', name: 'pkg'}), (p)-[:HAS_FILE]->(f)"
    )
    graph.query("MATCH (p:Package {id: 'p'}) UNWIND range(1, 30) AS i "
                "CREATE (:File {id: 'u' + toString(i), name: 'u.go', path: 'other/u' + toString(i) + '.go'})"
                "-[:IMPORTS]->(p)")


def test_blank_edge_types_follow_calls_only(falkordb_connection, graph):
    _seed(graph)
    text = _related(create_server(falkordb_connection, graph.name), node_id="target", max_depth=3)
    assert "2 callers in 1 file" in text and "hops" not in text  # this walk records no distances
    assert "L10  helper" in text and "call L12: target()" in text
    assert "L20  cmd" in text
    assert "other/u" not in text and "a.go\n" not in text.replace("pkg/a.go\n", "")  # no imports / files
    assert "other links here, not followed: DEFINES 1 -- pass edge_types=[...]" in text


def test_named_edge_types_are_followed(falkordb_connection, graph):
    _seed(graph)
    text = _related(create_server(falkordb_connection, graph.name), node_id="p", edge_types=["IMPORTS"])
    assert text.startswith("IMPORTS links (in) of pkg") and "30 nodes in 30 files" in text
    assert "not followed" not in text  # the caller chose the links


def test_nothing_is_cut(falkordb_connection, graph):
    graph.query("CREATE (:Function {id: 'target', name: 'target'})")
    graph.query("MATCH (t:Function {id: 'target'}) UNWIND range(1, 150) AS i "
                "CREATE (:Function {id: 'c' + toString(i), name: 'caller' + toString(i), "
                "file_path: 'src/f' + toString(i) + '.go', line_start: i})-[:CALLS {lines: [i]}]->(t)")
    text = _related(create_server(falkordb_connection, graph.name), node_id="target")
    assert "150 callers in 150 files" in text
    assert all(f"caller{i}" in text for i in range(1, 151)) and "more" not in text


def test_a_walk_that_hits_the_limit_says_so(falkordb_connection, graph):
    graph.query("CREATE (:Function {id: 'target', name: 'target'})")
    graph.query("MATCH (t:Function {id: 'target'}) UNWIND range(1, 5) AS i "
                "CREATE (:Function {id: 'c' + toString(i), name: 'caller' + toString(i)})-[:CALLS]->(t)")
    text = _related(create_server(falkordb_connection, graph.name), node_id="target", limit=3)
    assert "walk stopped at limit=3 nodes -- raise `limit`" in text


def test_a_class_answers_with_the_calls_of_its_methods(falkordb_connection, graph):
    # A class is not called itself: its callers are the callers of its methods (tagged with the
    # method they reach); calls between its own methods are left out.
    graph.query(
        "CREATE (k:Class {id: 'K', name: 'K', file_path: 'k.ts'}), "
        "(m1:Method {id: 'K.a', name: 'a', file_path: 'k.ts', line_start: 2}), "
        "(m2:Method {id: 'K.b', name: 'b', file_path: 'k.ts', line_start: 5}), "
        "(k)-[:HAS_METHOD]->(m1), (k)-[:HAS_METHOD]->(m2), (m1)-[:CALLS]->(m2), "
        "(u:Function {id: 'use', name: 'use', file_path: 'u.ts', line_start: 9}), "
        "(u)-[:CALLS]->(m1), (u)-[:CALLS]->(m2)"
    )
    server = create_server(falkordb_connection, graph.name)
    text = _related(server, node_id="K")
    assert "1 callers in 1 file; of it and its 2 methods/functions (calls between them left out)" in text
    assert "L9  use [calls a, b]" in text
    assert "L2  a" not in text  # its own method calling another is not a caller of the class


def test_a_module_that_holds_only_classes_answers_with_their_callers(falkordb_connection, graph):
    # Python: Module -HAS_TYPE-> Class -HAS_METHOD-> Method, and a nested class one step further. A call
    # to a class without an `__init__` is an edge to the class itself.
    graph.query(
        "CREATE (m:Module {id: 'm', name: 'store', file_path: 'app/store.py'}), "
        "(s:Class {id: 'Store', name: 'Store'}), (m)-[:HAS_TYPE]->(s), "
        "(save:Method {id: 'Store.save', name: 'save'}), (s)-[:HAS_METHOD]->(save), "
        "(n:Class {id: 'Row', name: 'Row'}), (s)-[:HAS_NESTED_TYPE]->(n), "
        "(pack:Method {id: 'Row.pack', name: 'pack'}), (n)-[:HAS_METHOD]->(pack), "
        "(c:Class {id: 'Config', name: 'Config'}), (m)-[:HAS_TYPE]->(c), "
        "(u1:Function {id: 'u1', name: 'saver', file_path: 'app/a.py', line_start: 1})-[:CALLS]->(save), "
        "(u2:Function {id: 'u2', name: 'packer', file_path: 'app/a.py', line_start: 2})-[:CALLS]->(pack), "
        "(u3:Function {id: 'u3', name: 'maker', file_path: 'app/a.py', line_start: 3})-[:CALLS]->(c)"
    )
    text = _related(create_server(falkordb_connection, graph.name), node_id="m")
    assert "3 callers in 1 file; of it and its 2 methods/functions" in text
    assert "saver [calls save]" in text and "packer [calls pack]" in text and "maker [calls Config]" in text


def test_a_plsql_package_answers_with_the_callers_of_its_procedures(falkordb_connection, graph):
    graph.query(
        "CREATE (p:Package {id: 'pkg', name: 'BILLING'}), (x:Procedure {id: 'x', name: 'CHARGE'}), "
        "(p)-[:HAS_PROCEDURE]->(x), (:Procedure {id: 'y', name: 'NIGHTLY'})-[:CALLS]->(x)"
    )
    assert "NIGHTLY [calls CHARGE]" in _related(create_server(falkordb_connection, graph.name), node_id="pkg")


def _seed_go_package(graph) -> None:
    # Two files of one Go package. Each File DEFINES the Package they share, and the Package HAS the
    # functions of both. `Store` is declared in a.go; its method `Flush` is written in b.go.
    graph.query(
        "CREATE (a:File {id: 'a.go', name: 'a.go', path: 'store/a.go'}), "
        "(b:File {id: 'b.go', name: 'b.go', path: 'store/b.go'}), "
        "(p:Package {id: 'p', name: 'store'}), (a)-[:DEFINES]->(p), (b)-[:DEFINES]->(p), "
        "(open:Function {id: 'open', name: 'Open'}), (a)-[:DEFINES]->(open), (p)-[:HAS_FUNCTION]->(open), "
        "(shut:Function {id: 'shut', name: 'Shut'}), (b)-[:DEFINES]->(shut), (p)-[:HAS_FUNCTION]->(shut), "
        "(s:Struct {id: 's', name: 'Store'}), (a)-[:DEFINES]->(s), (s)-[:DEFINED_IN]->(a), (p)-[:HAS_TYPE]->(s), "
        "(flush:Method {id: 'flush', name: 'Flush'}), (b)-[:DEFINES]->(flush), (s)-[:HAS_METHOD]->(flush), "
        "(:Function {id: 'u1', name: 'opener'})-[:CALLS]->(open), "
        "(:Function {id: 'u2', name: 'shutter'})-[:CALLS]->(shut), "
        "(:Function {id: 'u3', name: 'flusher'})-[:CALLS]->(flush)"
    )


@pytest.mark.parametrize("node_id, callers", [
    ("a.go", {"opener"}),  # not the callers of what b.go defines, though the files share a package
    ("b.go", {"shutter", "flusher"}),
    ("s", {"flusher"}),
    ("p", {"opener", "shutter", "flusher"}),
])
def test_a_file_answers_for_itself_not_for_its_package(falkordb_connection, graph, node_id, callers):
    _seed_go_package(graph)
    text = _related(create_server(falkordb_connection, graph.name), node_id=node_id)
    assert {n for n in ("opener", "shutter", "flusher") if n in text} == callers


def test_a_file_only_its_types_point_at(falkordb_connection, graph):
    # Kotlin, C#, Ruby, Swift: the File defines nothing itself, its types are DEFINED_IN it. A method of
    # that type written in another file (a reopened Ruby class) carries that file's path.
    graph.query(
        "CREATE (f:File {id: 'f', name: 'cart.rb', path: 'lib/cart.rb'}), (c:Class {id: 'c', name: 'Cart'}), "
        "(c)-[:DEFINED_IN]->(f), (here:Method {id: 'here', name: 'add', file_path: 'lib/cart.rb'}), "
        "(there:Method {id: 'there', name: 'ship', file_path: 'lib/cart_ship.rb'}), "
        "(none:Method {id: 'none', name: 'drop'}), "
        "(c)-[:HAS_METHOD]->(here), (c)-[:HAS_METHOD]->(there), (c)-[:HAS_METHOD]->(none), "
        "(:Function {id: 'u1', name: 'adder'})-[:CALLS]->(here), "
        "(:Function {id: 'u2', name: 'shipper'})-[:CALLS]->(there), "
        "(:Function {id: 'u3', name: 'dropper'})-[:CALLS]->(none)"
    )
    text = _related(create_server(falkordb_connection, graph.name), node_id="f")
    assert "adder [calls add]" in text and "dropper [calls drop]" in text and "shipper" not in text


def test_a_file_answers_for_the_functions_that_carry_its_path(falkordb_connection, graph):
    # Ruby: a top-level `def` hangs off the Project and a method of a reopened class off the class, whose
    # File is the one that opened it first. Only `file_path` (Roslyn: `file`) says they are in tasks.rb.
    # Another project of the graph has a tasks.rb too, and its id starts with this one's.
    graph.query(
        "CREATE (p:Project {id: 'ruby://shop', name: 'shop'}), (q:Project {id: 'ruby://shop.admin', name: 'admin'}), "
        "(f:File {id: 'ruby://shop/file/tasks.rb', name: 'tasks.rb', path: 'tasks.rb'}), (p)-[:HAS_FILE]->(f), "
        "(g:File {id: 'ruby://shop.admin/file/tasks.rb', name: 'tasks.rb', path: 'tasks.rb'}), (q)-[:HAS_FILE]->(g), "
        "(run:Function {id: 'ruby://shop.func.run()', name: 'run', file_path: 'tasks.rb'}), "
        "(p)-[:HAS_FUNCTION]->(run), "
        "(c:Class {id: 'ruby://shop/class/cart', name: 'Cart'}), "
        "(ship:Method {id: 'ruby://shop/class/cart.func.ship()', name: 'ship', file_path: 'tasks.rb'}), "
        "(add:Method {id: 'ruby://shop/class/cart.func.add()', name: 'add', file_path: 'cart.rb'}), "
        "(pay:Method {id: 'ruby://shop/class/cart.func.pay()', name: 'pay', file: 'tasks.rb'}), "
        "(c)-[:HAS_METHOD]->(ship), (c)-[:HAS_METHOD]->(add), (c)-[:HAS_METHOD]->(pay), "
        "(wipe:Function {id: 'ruby://shop.admin.func.wipe()', name: 'wipe', file_path: 'tasks.rb'}), "
        "(:Function {id: 'u1', name: 'runner'})-[:CALLS]->(run), "
        "(:Function {id: 'u2', name: 'shipper'})-[:CALLS]->(ship), "
        "(:Function {id: 'u3', name: 'adder'})-[:CALLS]->(add), "
        "(:Function {id: 'u4', name: 'payer'})-[:CALLS]->(pay), "
        "(:Function {id: 'u5', name: 'wiper'})-[:CALLS]->(wipe)"
    )
    text = _related(create_server(falkordb_connection, graph.name), node_id="ruby://shop/file/tasks.rb")
    assert {n for n in ("runner", "shipper", "adder", "payer", "wiper") if n in text} == {"runner", "shipper", "payer"}


@pytest.mark.parametrize("project", ["ruby://shop", "swift://shop", "csharp://shop/api"])
def test_a_linked_function_does_not_hide_those_that_only_carry_the_path(falkordb_connection, graph, project):
    # These readers link no function to its File today. Should one start to, the others must still be found.
    graph.query(
        "CREATE (f:File {id: $p + '/file/a.src', name: 'a.src', path: 'a.src'}), "
        "(tied:Method {id: $p + '/class/cart.func.tied()', name: 'tied', file_path: 'a.src'}), "
        "(tied)-[:DEFINED_IN]->(f), (loose:Method {id: $p + '/class/cart.func.loose()', name: 'loose', "
        "file_path: 'a.src'}), (:Function {id: 'u1', name: 'puller'})-[:CALLS]->(tied), "
        "(:Function {id: 'u2', name: 'pusher'})-[:CALLS]->(loose)", {"p": project}
    )
    text = _related(create_server(falkordb_connection, graph.name), node_id=f"{project}/file/a.src")
    assert "puller [calls tied]" in text and "pusher [calls loose]" in text


@pytest.mark.parametrize("project, searched", [
    ("ruby://shop", True), ("swift://shop", True), ("csharp://shop/api", True),
    ("go://shop", False), ("java://shop", False), ("kotlin://shop", False), ("docker://shop", False),
])
def test_functions_are_searched_by_path_only_where_a_path_is_all_they_have(graph, project, searched):
    # The search reads every Function and Method of the graph. The File here holds one type and no function.
    file_id = f"{project}/file/a.src"
    graph.query("CREATE (f:File {id: $id, name: 'a.src', path: 'a.src'}), "
                "(:Interface {id: 'i', name: 'Store'})-[:DEFINED_IN]->(f)", {"id": file_id})
    counting = _Counting(graph)
    result = {"center": {"id": file_id, "label": "File", "name": "a.src"}, "related": [], "truncated": False}
    gq.member_calls(counting, result, direction="in", max_depth=1, limit=10)
    assert any("m.file_path = $path OR" in query for query in counting.texts) is searched


def test_a_julia_file_answers_for_the_functions_its_methods_belong_to(falkordb_connection, graph):
    graph.query(
        "CREATE (f:File {id: 'julia://geo/file/area.jl', name: 'area.jl', path: 'area.jl'}), "
        "(fn:Function {id: 'julia://geo.func.area', name: 'area'}), "
        "(m:Method {id: 'julia://geo.func.area(circle)', name: 'area'}), "
        "(fn)-[:HAS_METHOD]->(m), (m)-[:DEFINED_IN]->(f), "
        "(:Method {id: 'julia://geo.func.report()', name: 'report'})-[:CALLS]->(fn)"
    )
    text = _related(create_server(falkordb_connection, graph.name), node_id="julia://geo/file/area.jl")
    assert "report [calls area]" in text


def test_a_kotlin_file_says_its_functions_are_not_linked_to_it(falkordb_connection, graph):
    # The top-level `fun` hangs off the package and carries no file: `boot` can't be found from the File.
    graph.query(
        "CREATE (f:File {id: 'kotlin://shop/file/Util.kt', name: 'Util.kt', path: 'Util.kt'}), "
        "(p:Package {id: 'kotlin://shop/package/shop', name: 'shop'}), (p)-[:HAS_FILE]->(f), "
        "(t:Function {id: 'kotlin://shop/package/shop.fn.tax()', name: 'tax'}), (p)-[:HAS_FUNCTION]->(t), "
        "(:Function {id: 'kotlin://shop/package/shop.fn.boot()', name: 'boot'})-[:CALLS]->(t)"
    )
    server = create_server(falkordb_connection, graph.name)
    text = _related(server, node_id="kotlin://shop/file/Util.kt")
    assert "no callers found" in text and "in the graph -- ask for one by name, or for their package" in text
    assert "no callers in the graph" not in text
    assert "not linked" not in _related(server, node_id="kotlin://shop/package/shop")


def test_a_kotlin_file_whose_functions_are_linked_says_nothing_about_them(falkordb_connection, graph):
    # A graph whose reader links a top-level `fun` to its File. Cart.kt holds a class and no such function.
    graph.query(
        "CREATE (f:File {id: 'kotlin://shop/file/Util.kt', name: 'Util.kt', path: 'Util.kt'}), "
        "(m:File {id: 'kotlin://shop/file/Main.kt', name: 'Main.kt', path: 'Main.kt'}), "
        "(c:File {id: 'kotlin://shop/file/Cart.kt', name: 'Cart.kt', path: 'Cart.kt'}), "
        "(t:Function {id: 'kotlin://shop/package/shop.fn.tax()', name: 'tax'}), (t)-[:DEFINED_IN]->(f), "
        "(b:Function {id: 'kotlin://shop/package/shop.fn.boot()', name: 'boot'}), (b)-[:DEFINED_IN]->(m), "
        "(b)-[:CALLS]->(t), (:Class {id: 'kotlin://shop/package/shop/class/cart', name: 'Cart'})-[:DEFINED_IN]->(c)"
    )
    server = create_server(falkordb_connection, graph.name)
    util = _related(server, node_id="kotlin://shop/file/Util.kt")
    assert "boot [calls tax]" in util and "not linked" not in util
    cart = _related(server, node_id="kotlin://shop/file/Cart.kt")
    assert "no callers in the graph" in cart and "not linked" not in cart

    # one function without a File: it may be Cart.kt's, but the functions of Util.kt are still known
    graph.query("CREATE (:Function {id: 'kotlin://shop/package/shop.fn.old()', name: 'old'})")
    assert "not linked" in _related(server, node_id="kotlin://shop/file/Cart.kt")
    assert "not linked" not in _related(server, node_id="kotlin://shop/file/Util.kt")


@pytest.mark.parametrize("link", ["HAS_MODULE", "HAS_SUBMODULE"])  # Ruby; Rust and Julia
def test_a_module_holds_the_modules_nested_in_it(falkordb_connection, graph, link):
    # billing.rb: `module Billing; def self.open`. charges.rb: `module Billing; module Charges; def self.run`.
    graph.query(
        "CREATE (a:File {id: 'ruby://shop/file/billing.rb', name: 'billing.rb', path: 'billing.rb'}), "
        "(b:File {id: 'ruby://shop/file/charges.rb', name: 'charges.rb', path: 'charges.rb'}), "
        "(m:Module {id: 'ruby://shop/module/billing', name: 'Billing'}), (m)-[:DEFINED_IN]->(a), "
        "(n:Module {id: 'ruby://shop/module/billing.charges', name: 'Charges'}), (n)-[:DEFINED_IN]->(b), "
        f"(m)-[:{link}]->(n), "
        "(open:Method {id: 'ruby://shop/module/billing.func.open()', name: 'open', file_path: 'billing.rb'}), "
        "(run:Method {id: 'ruby://shop/module/billing.charges.func.run()', name: 'run', file_path: 'charges.rb'}), "
        "(m)-[:HAS_METHOD]->(open), (n)-[:HAS_METHOD]->(run), "
        "(:Function {id: 'u1', name: 'opener'})-[:CALLS]->(open), "
        "(:Function {id: 'u2', name: 'charger'})-[:CALLS]->(run)"
    )
    server = create_server(falkordb_connection, graph.name)
    module = _related(server, node_id="ruby://shop/module/billing")
    assert "opener [calls open]" in module and "charger [calls run]" in module
    # a file still answers for itself: the nested module is written in the other one
    first = _related(server, node_id="ruby://shop/file/billing.rb")
    assert "opener [calls open]" in first and "charger" not in first
    second = _related(server, node_id="ruby://shop/file/charges.rb")
    assert "charger [calls run]" in second and "opener" not in second


def test_a_header_with_a_forward_declaration_does_not_hold_the_class(falkordb_connection, graph):
    # store.h: `class IStore { virtual int read() = 0; };`. service.h: `class IStore;`. The class is DEFINED_IN
    # both. No file has a body for `read`: the header that declares it is the only one it can belong to.
    graph.query(
        "CREATE (a:File {id: 'cpp://db/file/store.h', name: 'store.h', path: 'store.h'}), "
        "(b:File {id: 'cpp://db/file/service.h', name: 'service.h', path: 'service.h'}), "
        "(c:Class {id: 'cpp://db.class.istore', name: 'IStore'}), (c)-[:DEFINED_IN]->(a), (c)-[:DEFINED_IN]->(b), "
        "(a)-[:DEFINES]->(c), (b)-[:DECLARES]->(c), "
        "(r:Method {id: 'cpp://db.class.istore.method.read()', name: 'read'}), (c)-[:HAS_METHOD]->(r), "
        "(a)-[:DECLARES]->(r), (:Function {id: 'cpp://db.func.load()', name: 'load'})-[:CALLS]->(r)"
    )
    server = create_server(falkordb_connection, graph.name)
    assert "load [calls read]" in _related(server, node_id="cpp://db/file/store.h")
    assert "no callers in the graph" in _related(server, node_id="cpp://db/file/service.h")


def test_a_header_answers_for_the_functions_it_declares(falkordb_connection, graph):
    # api.h: `int parse(void);` and `struct ctx;`. api.c has the body, and a helper of its own.
    graph.query(
        "CREATE (h:File {id: 'c://app/file/api.h', name: 'api.h', path: 'api.h'}), "
        "(c:File {id: 'c://app/file/api.c', name: 'api.c', path: 'api.c'}), "
        "(parse:Function {id: 'c://app/func/parse', name: 'parse', file_path: 'api.c'}), "
        "(h)-[:DECLARES]->(parse), (c)-[:DEFINES]->(parse), "
        "(skip:Function {id: 'c://app/func/skip', name: 'skip', file_path: 'api.c'}), (c)-[:DEFINES]->(skip), "
        "(s:Struct {id: 'c://app/struct/ctx', name: 'ctx'}), (h)-[:DECLARES]->(s), (c)-[:DEFINES]->(s), "
        "(:Function {id: 'c://app/func/boot', name: 'boot'})-[:CALLS]->(parse), "
        "(:Function {id: 'c://app/func/tick', name: 'tick'})-[:CALLS]->(skip)"
    )
    server = create_server(falkordb_connection, graph.name)
    header = _related(server, node_id="c://app/file/api.h")
    assert "boot [calls parse]" in header and "tick" not in header
    body = _related(server, node_id="c://app/file/api.c")
    assert "boot [calls parse]" in body and "tick [calls skip]" in body


def test_a_node_that_holds_too_much_keeps_its_own_calls_and_says_so(falkordb_connection, graph, monkeypatch):
    # With its member list cut, `f1` calling `f4` would look like a call from outside.
    graph.query(
        "CREATE (m:Module {id: 'ts://app/module/a.ts', name: 'a.ts'}), (setup:Function {id: 'setup', name: 'setup'}), "
        "(m)-[:CALLS]->(setup), (:Function {id: 'outside', name: 'outside'})-[:CALLS]->(m)"
    )
    graph.query("MATCH (m:Module {id: 'ts://app/module/a.ts'}) UNWIND range(1, 4) AS i "
                "CREATE (m)-[:HAS_FUNCTION]->(:Function {id: 'f' + toString(i), name: 'f' + toString(i)})")
    graph.query("MATCH (a:Function {id: 'f1'}), (b:Function {id: 'f4'}) "
                "CREATE (a)-[:CALLS]->(b), (:Function {id: 'inner', name: 'inner'})-[:CALLS]->(a)")
    server = create_server(falkordb_connection, graph.name)
    says = "it holds more than 3 functions and types"
    whole = _related(server, node_id="ts://app/module/a.ts")
    assert "inner [calls f1]" in whole and "outside" in whole and "holds more than" not in whole

    monkeypatch.setattr(gq, "_MAX_MEMBERS", 3)
    text = _related(server, node_id="ts://app/module/a.ts")
    assert "outside" in text and says in text and "inner" not in text and "f1" not in text
    assert "setup" in _related(server, node_id="ts://app/module/a.ts", direction="out")
    assert says in json.loads(_related(server, node_id="ts://app/module/a.ts", format="json"))["hint"]


def test_only_what_is_in_the_file_counts_as_too_much(falkordb_connection, graph, monkeypatch):
    # Ruby: a.rb opens `module Billing` first, so the module is DEFINED_IN it; b.rb adds most of its methods.
    graph.query(
        "CREATE (f:File {id: 'ruby://shop/file/a.rb', name: 'a.rb', path: 'a.rb'}), "
        "(m:Module {id: 'ruby://shop/module/billing', name: 'Billing'}), (m)-[:DEFINED_IN]->(f), "
        "(open:Method {id: 'ruby://shop/module/billing.func.open()', name: 'open', file_path: 'a.rb'}), "
        "(m)-[:HAS_METHOD]->(open), (:Function {id: 'u1', name: 'opener'})-[:CALLS]->(open)"
    )
    graph.query("MATCH (m:Module {id: 'ruby://shop/module/billing'}) UNWIND range(1, 5) AS i "
                "CREATE (m)-[:HAS_METHOD]->(:Method {id: 'ruby://shop/module/billing.func.b' + toString(i) + '()', "
                "name: 'b' + toString(i), file_path: 'b.rb'})")
    monkeypatch.setattr(gq, "_MAX_MEMBERS", 3)
    server = create_server(falkordb_connection, graph.name)
    text = _related(server, node_id="ruby://shop/file/a.rb")
    assert "opener [calls open]" in text and "holds more than" not in text
    assert "holds more than 3" in _related(server, node_id="ruby://shop/module/billing")


def test_a_project_is_not_answered_for_what_it_holds(falkordb_connection, graph):
    # Python: a Project HAS its top-level modules, while its packages hang off HAS_PACKAGE. `worker` is code of
    # the project itself, not a caller from outside.
    graph.query(
        "CREATE (p:Project {id: 'python://app', name: 'app'}), (m:Module {id: 'python://app/cli', name: 'cli'}), "
        "(p)-[:HAS_MODULE]->(m), (main:Function {id: 'python://app/cli.main', name: 'main'}), "
        "(m)-[:HAS_FUNCTION]->(main), (k:Package {id: 'python://app/jobs', name: 'jobs'}), (p)-[:HAS_PACKAGE]->(k), "
        "(w:Function {id: 'python://app/jobs.worker', name: 'worker'}), (k)-[:HAS_FUNCTION]->(w), (w)-[:CALLS]->(main)"
    )
    server = create_server(falkordb_connection, graph.name)
    text = _related(server, node_id="python://app")
    assert "no callers found" in text and "worker" not in text
    assert "it is a whole project" in text and "ask for one of its modules, files or classes" in text
    assert "it is a whole project" in json.loads(_related(server, node_id="python://app", format="json"))["hint"]
    # a blank `edge_types` would add nothing here
    assert "leave `edge_types` blank" not in _related(server, node_id="python://app", edge_types=["CALLS"])
    assert "worker [calls main]" in _related(server, node_id="python://app/cli")


def test_naming_calls_on_a_class_says_that_its_methods_are_left_out(falkordb_connection, graph):
    graph.query(
        "CREATE (k:Class {id: 'K', name: 'K'}), (a:Method {id: 'K.a', name: 'a'}), (k)-[:HAS_METHOD]->(a), "
        "(:Function {id: 'use', name: 'use'})-[:CALLS]->(a)"
    )
    server = create_server(falkordb_connection, graph.name)
    named = _related(server, node_id="K", edge_types=["CALLS"])
    assert "use" not in named.split("(its own calls only")[0] and "leave `edge_types` blank" in named
    assert "its own calls only" not in _related(server, node_id="K")
    assert "its own calls only" not in _related(server, node_id="K.a", edge_types=["CALLS"])


def test_a_module_keeps_its_own_top_level_calls(falkordb_connection, graph):
    # app.py calls `setup` at the top level and `main` under `if __name__ == ...`; `main` calls `serve`.
    # A Module stores no source: the edge carries the code of its call lines.
    graph.query(
        "CREATE (m:Module {id: 'app', name: 'app', file_path: 'app.py'}), "
        "(main:Function {id: 'main', name: 'main', file_path: 'app.py', line_start: 5, "
        " source: 'def main():\\n    serve(80)'}), (m)-[:HAS_FUNCTION]->(main), "
        "(setup:Function {id: 'setup', name: 'setup', file_path: 'lib.py', line_start: 1}), "
        "(serve:Function {id: 'serve', name: 'serve', file_path: 'lib.py', line_start: 9}), "
        "(m)-[:CALLS {lines: [3], site_code: ['3:setup(debug=True)']}]->(setup), "
        "(m)-[:CALLS {lines: [9], site_code: ['9:main()']}]->(main), (main)-[:CALLS {lines: [6]}]->(serve)"
    )
    server = create_server(falkordb_connection, graph.name)
    text = _related(server, node_id="app", direction="out")
    assert "2 callees in 1 file; of it and its 1 methods/functions" in text  # `main` is the module's own
    assert "setup [called by app]\n      call L3: setup(debug=True)" in text
    assert "serve [called by main]\n      call L6: serve(80)" in text
    assert "setup" not in _related(server, node_id="app")  # and none of them calls the module


def test_a_big_answer_is_not_cut_at_the_budget_cap(falkordb_connection, graph):
    # `budget` tops out at 200,000 characters, and `related` has no `budget` to ask for the rest with.
    graph.query("CREATE (:Function {id: 'target', name: 'target'})")
    graph.query("MATCH (t:Function {id: 'target'}) UNWIND range(1, 2500) AS i "
                "CREATE (:Function {id: 'c' + toString(i), name: 'caller_' + $pad + toString(i), "
                "file_path: 'src/f.go', line_start: i})-[:CALLS]->(t)", {"pad": "x" * 90})
    text = _related(create_server(falkordb_connection, graph.name), node_id="target", limit=3000)
    assert len(text) > 200_000 and text.count("caller_") == 2500
    assert "budget" not in text and " more" not in text


def test_both_directions_say_which_is_which(falkordb_connection, graph):
    graph.query(
        "CREATE (mid:Function {id: 'mid', name: 'mid', file_path: 'mid.go', line_start: 10, "
        " source: 'func mid() {\\n  down()\\n  loop()\\n}'}), "
        "(up:Function {id: 'up', name: 'up', file_path: 'up.go', line_start: 1, source: 'func up() {\\n  mid()\\n}'}), "
        "(down:Function {id: 'down', name: 'down', file_path: 'down.go', line_start: 1}), "
        "(loop:Function {id: 'loop', name: 'loop', file_path: 'loop.go', line_start: 1, "
        " source: 'func loop() {\\n  mid()\\n}'}), "
        "(up)-[:CALLS {lines: [2]}]->(mid), (mid)-[:CALLS {lines: [11]}]->(down), "
        "(mid)-[:CALLS {lines: [12]}]->(loop), (loop)-[:CALLS {lines: [2]}]->(mid)"
    )
    text = _related(create_server(falkordb_connection, graph.name), node_id="mid", direction="both")
    assert "up [caller]\n      call L2: mid()" in text
    assert "down [callee]\n      call mid.go:11: down()" in text  # the line is in the center's file
    assert "loop [caller and callee]\n      call L2: mid()\n      call mid.go:12: loop()" in text


def test_both_directions_of_a_class_keep_the_member_each_one_goes_with(falkordb_connection, graph):
    graph.query(
        "CREATE (k:Class {id: 'K', name: 'K', file_path: 'k.ts'}), "
        "(a:Method {id: 'K.a', name: 'a', file_path: 'k.ts', line_start: 2}), "
        "(b:Method {id: 'K.b', name: 'b', file_path: 'k.ts', line_start: 5}), "
        "(k)-[:HAS_METHOD]->(a), (k)-[:HAS_METHOD]->(b), "
        "(u:Function {id: 'use', name: 'use', file_path: 'u.ts', line_start: 9}), (u)-[:CALLS]->(a), "
        "(b)-[:CALLS]->(u), (s:Function {id: 'save', name: 'save', file_path: 's.ts', line_start: 1}), "
        "(a)-[:CALLS]->(s)"
    )
    server = create_server(falkordb_connection, graph.name)
    text = _related(server, node_id="K", direction="both")
    assert "use [calls a; called by b]" in text and "save [called by a]" in text
    recs = {r["id"]: r for r in json.loads(_related(server, node_id="K", direction="both", format="json"))["related"]}
    assert (recs["use"]["direction"], recs["save"]["direction"]) == ("both", "out")
    assert recs["use"]["members"] == {"in": {"hop": 1, "names": ["a"]}, "out": {"hop": 1, "names": ["b"]}}


def test_a_class_shows_the_call_lines_of_its_callers(falkordb_connection, graph):
    graph.query(
        "CREATE (k:Class {id: 'K', name: 'K', file_path: 'k.ts'}), (a:Method {id: 'K.a', name: 'a'}), "
        "(b:Method {id: 'K.b', name: 'b'}), (k)-[:HAS_METHOD]->(a), (k)-[:HAS_METHOD]->(b), "
        "(u:Function {id: 'use', name: 'use', file_path: 'u.ts', line_start: 9, "
        " source: 'function use(k) {\\n  k.a()\\n  k.b()\\n}'}), "
        "(u)-[:CALLS {lines: [10]}]->(a), (u)-[:CALLS {lines: [11]}]->(b)"
    )
    text = _related(create_server(falkordb_connection, graph.name), node_id="K")
    assert "use [calls a, b]\n      call L10: k.a()\n      call L11: k.b()" in text


def test_a_call_to_another_symbol_of_that_name_is_not_shown_as_the_call(falkordb_connection, graph):
    # cmd -> helper -> run (the center); cmd also calls another `run`, which says nothing about this one.
    graph.query(
        "CREATE (run:Function {id: 'run', name: 'run'}), (other:Function {id: 'other', name: 'run'}), "
        "(h:Function {id: 'helper', name: 'helper', file_path: 'a.go', line_start: 1}), "
        "(c:Function {id: 'cmd', name: 'cmd', file_path: 'a.go', line_start: 20}), "
        "(h)-[:CALLS {lines: [2]}]->(run), (c)-[:CALLS {lines: [21]}]->(h), (c)-[:CALLS {lines: [22]}]->(other)"
    )
    text = _related(create_server(falkordb_connection, graph.name), node_id="run", max_depth=2)
    assert "helper\n      call L2" in text and "cmd" in text and "L22" not in text


def test_a_caller_through_an_interface_shows_the_call_to_the_interface_method(falkordb_connection, graph):
    graph.query(
        "CREATE (i:Interface {id: 'I', name: 'IStore'}), (im:Method {id: 'I.read', name: 'read'}), "
        "(i)-[:HAS_METHOD]->(im), (c:Class {id: 'C', name: 'Store', file_path: 's.ts'}), (c)-[:IMPLEMENTS]->(i), "
        "(cm:Method {id: 'C.read', name: 'read', file_path: 's.ts', line_start: 4}), (c)-[:HAS_METHOD]->(cm), "
        "(x:Function {id: 'x', name: 'read'}), "
        "(u:Function {id: 'u', name: 'loader', file_path: 'u.ts', line_start: 1}), "
        "(u)-[:CALLS {lines: [2]}]->(x), (u)-[:CALLS {lines: [5]}]->(im)"
    )
    server = create_server(falkordb_connection, graph.name)
    method = _related(server, node_id="C.read")
    assert "loader [via interface]\n      call L5" in method and "L2" not in method  # not the unrelated `read`
    whole = _related(server, node_id="C")
    assert "loader [via interface; calls read]\n      call L5" in whole and "L2" not in whole


def test_a_node_further_away_is_not_said_to_call_the_member(falkordb_connection, graph):
    graph.query(
        "CREATE (k:Class {id: 'K', name: 'K', file_path: 'k.ts'}), (a:Method {id: 'K.a', name: 'a'}), "
        "(k)-[:HAS_METHOD]->(a), (near:Function {id: 'near', name: 'near'}), (far:Function {id: 'far', name: 'far'}), "
        "(near)-[:CALLS]->(a), (far)-[:CALLS]->(near), (down:Function {id: 'down', name: 'down'}), "
        "(deep:Function {id: 'deep', name: 'deep'}), (a)-[:CALLS]->(down), (down)-[:CALLS]->(deep)"
    )
    server = create_server(falkordb_connection, graph.name)
    text = _related(server, node_id="K", max_depth=2)
    assert "2 callers in 0 files; 1 direct, 1 up to 2 hops" in text
    assert "near [calls a]" in text and "far [reaches a] (hop 2)" in text
    out = _related(server, node_id="K", max_depth=2, direction="out")
    assert "down [called by a]" in out and "deep [reached from a] (hop 2)" in out


class _Counting:
    def __init__(self, graph):
        self._graph, self.queries, self.texts = graph, 0, []

    def ro_query(self, *args, **kwargs):
        self.queries += 1
        self.texts.append(args[0])
        return self._graph.ro_query(*args, **kwargs)


def _member_calls(graph, **kwargs) -> tuple[dict, int]:
    counting = _Counting(graph)
    result = {"center": {"id": "K", "label": "Class", "name": "K"}, "related": [], "truncated": False}
    return gq.member_calls(counting, result, direction="in", **kwargs)[0], counting.queries


def test_members_are_walked_together_and_not_past_the_limit(graph):
    graph.query("CREATE (:Class {id: 'K', name: 'K'})")
    add = ("MATCH (k:Class {id: 'K'}) UNWIND range($lo, $hi) AS i "
           "CREATE (k)-[:HAS_METHOD]->(:Method {id: 'm' + toString(i), name: 'm' + toString(i)})"
           "<-[:CALLS]-(:Function {id: 'c' + toString(i), name: 'c' + toString(i), file_path: 'c.ts'})"
           "<-[:CALLS]-(:Function {id: 'd' + toString(i), name: 'd' + toString(i), file_path: 'd.ts'})")
    graph.query(add, {"lo": 1, "hi": 2})
    few, few_queries = _member_calls(graph, max_depth=1, limit=200)
    graph.query(add, {"lo": 3, "hi": 60})
    many, many_queries = _member_calls(graph, max_depth=1, limit=200)
    assert (few["total"], many["total"]) == (2, 60) and many_queries == few_queries  # not one walk per method
    capped, capped_queries = _member_calls(graph, max_depth=3, limit=5)
    assert (capped["total"], capped["truncated"]) == (5, True) and capped_queries <= many_queries


def test_the_limit_line_names_the_limit_not_the_nodes(falkordb_connection, graph):
    graph.query("CREATE (:Function {id: 'mid', name: 'mid'})")
    graph.query("MATCH (t:Function {id: 'mid'}) UNWIND range(1, 5) AS i "
                "CREATE (:Function {id: 'u' + toString(i), name: 'u' + toString(i)})-[:CALLS]->(t), "
                "(t)-[:CALLS]->(:Function {id: 'd' + toString(i), name: 'd' + toString(i)})")
    text = _related(create_server(falkordb_connection, graph.name), node_id="mid", direction="both", limit=2)
    assert "4 callers and callees" in text
    assert "walk stopped at limit=2 nodes each way -- raise `limit`" in text


def test_an_edge_type_the_graph_does_not_have_is_named_in_the_text(falkordb_connection, graph):
    _seed(graph)
    server = create_server(falkordb_connection, graph.name)
    assert "no CALL edges in this graph; it has: " in _related(server, node_id="target", edge_types=["CALL"])
    assert "edges in this graph" not in _related(server, node_id="target")


def test_hops_are_shown_when_the_walk_records_them(graph):
    _seed(graph)
    result = {
        "center": {"id": "target"}, "direction": "in", "edge_types": ["CALLS"], "max_depth": 3,
        "related": [{"id": "helper", "name": "helper", "hop": 1},
                    {"id": "cmd", "name": "cmd", "hop": 2, "via_dispatch": True}],
        "total": 2, "truncated": False,
    }
    text = compact.related(graph, result, direction="in", default_edges=False)
    assert "2 callers in 1 file; 1 direct, 1 up to 3 hops" in text
    assert "cmd [via interface] (hop 2)" in text
