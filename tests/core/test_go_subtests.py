"""go_subtests: Go subtests' coverage apart, and the `go test` arguments that run a selection."""

from __future__ import annotations

from auryn.core import go_subtests, test_impact


def test_go_subtest_ids_are_cases_of_their_test():
    assert test_impact.bare_id("svc/x::TestSuite/TestMethod/case_1") == "svc/x::TestSuite"
    assert test_impact._case_of("svc/x::TestSuite/TestMethod/case_1") == "TestMethod/case_1"
    assert test_impact.with_case("svc/x::TestSuite", "TestMethod/case_1") == "svc/x::TestSuite/TestMethod/case_1"
    assert test_impact._split_runner_id(".::TestSuite/m") == (".", ["TestSuite"])
    # other runners' ids are left alone
    assert test_impact.bare_id("tests/test_x.py::TestA[a/b]") == "tests/test_x.py::TestA"
    assert test_impact.with_case("tests/test_x.py::test_a", "1") == "tests/test_x.py::test_a[1]"
    assert test_impact._case_of("src/lib.rs::tests::Test/x") is None
    assert not test_impact.is_go_test_id("t.py::TestA") and test_impact.is_go_test_id(".::TestA")


def test_run_args_run_a_test_whole_or_by_its_subtests():
    rec = {"p::TestS": ["A", "A/a1", "A/a2", "B", "C"]}
    # by subtests: the recorded ones left out are skipped, so one no recording saw still runs
    assert go_subtests.run_args(["p::TestS/A/a1"], rec) == [
        ["./p", "-run", "^(TestS)$", "-skip", "^TestS$/^A$/^a2$|^TestS$/^B$|^TestS$/^C$"]]
    # a subtest selected runs its descendants; one selected whole too runs whole
    assert go_subtests.run_args(["p::TestS/A", "p::TestS/B"], rec)[0][-1] == "^TestS$/^C$"
    assert go_subtests.run_args(["p::TestS/A", "p::TestS"], rec) == [["./p", "-run", "^(TestS)$"]]
    # one package an invocation; the module's root is `.`; names are matched literally
    assert go_subtests.run_args([".::TestX", "a/b::TestY", ".::TestZ"], {}) == [
        [".", "-run", "^(TestX|TestZ)$"], ["./a/b", "-run", "^(TestY)$"]]
    assert go_subtests.run_args(["p::TestS/x"], {"p::TestS": ["x", "a+b(1)|[2]#01"]})[0][-1] == \
        "^TestS$/^a\\+b\\(1\\)\\|\\[2\\]#01$"
    # past the size limit, more invocations
    many = [f"p::Test{i}" for i in range(50)]
    assert len(go_subtests.run_args(many, {}, limit=100)) > 1
    assert sorted(t for args in go_subtests.run_args(many, {}, limit=100) for t in args[2][2:-2].split("|")) == \
        sorted(f"Test{i}" for i in range(50))


def test_first_level_subtests_are_read_off_the_run():
    out = ("=== RUN   TestS\n=== RUN   TestS/A\n=== RUN   TestS/A/x\n=== PAUSE TestS/A/x\n=== RUN   TestS/b_c#01\n"
           "=== RUN   TestSuite2/Z\n=== CONT  TestS/A/x\n")
    assert go_subtests.first_level(out, "TestS") == ["A", "b_c#01"]
    assert go_subtests.ran(out, "TestS", "A") and not go_subtests.ran(out, "TestS", "B")
    assert go_subtests.run_pattern("TestS", "b_c#01") == "^TestS$/^b_c#01$"
