import json
import os
import sys

BENCH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bench")


def _module():
    sys.path.insert(0, BENCH)
    try:
        import real_suites
    finally:
        sys.path.remove(BENCH)
    return real_suites


def test_reads_ok_verbose_output():
    rs = _module()
    text = (
        "tests/test_a.py::test_one PASSED (3ms)\n"
        "tests/test_a.py::test_two[x-1] FAILED (1ms)\n"
        "tests/test_a.py::TestC::test_s SKIPPED (0ms)\n"
        "_____ tests/test_a.py::test_two[x-1] FAILED _____\n"
        "2 passed in 0.01s\n"
    )
    assert rs.read_ok_outcomes(text) == {
        "tests/test_a.py::test_one": "passed",
        "tests/test_a.py::test_two[x-1]": "failed",
        "tests/test_a.py::TestC::test_s": "skipped",
    }


def test_compare_outcomes_matches_by_id_and_by_function():
    rs = _module()
    pytest_side = {
        "t.py::a": "passed",
        "t.py::b": "passed",
        "t.py::c[<object at 0x7f00>]": "passed",
        "t.py::d[{1, 2}]": "passed",
        "skipped.py::<module>": "skipped",
    }
    ok_side = {
        "t.py::a": "passed",
        "t.py::b": "failed",
        "t.py::c[<object at 0x7f99>]": "passed",
        "t.py::d[{2, 1}]": "passed",
        "skipped.py::x": "skipped",
        "skipped.py::y": "skipped",
    }
    o = rs.compare_outcomes(pytest_side, ok_side)
    assert o["tests"] == 4
    assert o["same"] == 3
    assert o["different"] == 1
    assert o["differences"] == ["passed -> failed: t.py::b"]
    assert o["ids_matched_by_function"] == 1  # the set-order id; addresses are normalized away
    assert o["module_skip_files"] == 1
    assert o["unmatched"] == []


def test_reads_listings():
    rs = _module()
    pytest_text = (
        "tests/test_a.py::test_one\n"
        "tests/test_a.py::TestC::test_s[x-1]\n"
        "\n"
        "========== ERRORS ==========\n"
        "ERROR tests/test_b.py::test_x - boom\n"
        "2 tests collected, 1 error in 0.01s\n"
    )
    assert rs.read_pytest_ids(pytest_text) == ["tests/test_a.py::test_one", "tests/test_a.py::TestC::test_s[x-1]"]
    ok_text = "\n".join(json.dumps(e) for e in [
        {"event": "start"},
        {"event": "collected", "id": "tests/test_a.py::test_one"},
        {"event": "error", "id": "tests/test_b.py::test_x"},
        {"event": "finish"},
    ])
    assert rs.read_ok_listing(ok_text) == (["tests/test_a.py::test_one"], 1)


def test_compare_listings_matches_by_id_and_by_function():
    rs = _module()
    pt = ["t.py::a", "t.py::b[1]", "t.py::c[<object at 0x7f00>]", "t.py::d[{1, 2}]", "t.py::e"]
    ok = ["t.py::a", "t.py::b[2]", "t.py::c[<object at 0x7f99>]", "t.py::d[{2, 1}]", "t.py::f"]
    li = rs.compare_listings(pt, ok)
    assert li["pytest"] == li["ok"] == 5
    assert li["same"] == 4  # a and c by id; b and d by count per function
    assert li["ids_matched_by_function"] == 2
    assert li["unmatched"] == ["t.py::e: pytest 1, ok 0", "t.py::f: pytest 0, ok 1"]


def _results():
    machine = {"os": "Darwin 24.1", "cpu": "Apple M2", "cores": 8, "ram_gb": 16, "python": "3.13.1", "note": ""}
    ok = {"version": "0.2.0.dev0", "commit": "abcdef1234567", "dirty": False}

    def timing(s, first=None):
        return {"median": s, "runs": [s, s, s], "first_result": first, "summary": ""}

    def suite(name, title, timings):
        return {
            "name": name, "title": title, "url": f"https://github.com/x/{name}", "commit": "1234567890abcdef",
            "commit_date": "2026-12-20", "date": "2026-12-27T01:02:03+00:00",
            "versions": {name: "1.0", "pytest": "9.2.0", "pytest-xdist": "3.9.0"},
            "ok": ok, "machine": machine,
            "outcomes": {"pytest": {"passed": 10}, "ok": {"passed": 10}, "tests": 10, "same": 10, "different": 0,
                         "ids_matched_by_function": 0, "module_skip_files": 0, "differences": [], "unmatched": []},
            "timings": timings,
            "listing": {"pytest": 10, "ok": 10, "same": 10, "ids_matched_by_function": 0, "unmatched": [],
                        "ok_errors": 0},
        }

    return {"suites": {
        "flask": suite("flask", "Flask", {
            "pytest": timing(2.0), "pytest -n 4": timing(1.5), "ok -n 0": timing(1.0, 0.15),
            "ok -n 4": timing(0.5, 0.2), "pytest --collect-only": timing(0.42),
            "ok --collect-only": timing(0.31), "ok --collect-only, cached": timing(0.05)}),
        "httpx": suite("httpx", "httpx", {
            "pytest": timing(7.0), "ok -n 0": timing(5.0, 0.3), "pytest --collect-only": timing(0.7)}),
    }}


def test_renders_tables_with_versions_machine_and_date():
    rs = _module()
    full = rs.full_block(_results())
    assert "Apple M2, 8 cores, 16 GB RAM, Darwin 24.1, Python 3.13.1" in full
    assert "0.2.0.dev0, commit abcdef1" in full
    assert "| Flask | [1234567](https://github.com/x/flask/commit/1234567890abcdef) | 2026-12-27 01:02 UTC |" in full
    assert "pytest 9.2.0" in full
    assert "| Flask | 2.0s | 1.5s | 1.0s | 0.50s | 4.0x faster (`ok -n 4`) |" in full
    assert "| httpx | 7.0s | can't (fixed port) | 5.0s | can't (fixed port) | 1.4x faster (`ok -n 0`) |" in full
    assert "| Flask | 0.42s | 0.15s |" in full
    assert "| Flask | 10 | 10 | 10 | 0.42s | 0.31s | 0.05s |" in full
    assert "| httpx | 10 | 10 | 10 | 0.70s | - | - |" in full


def test_results_from_before_the_listing_check_render():
    rs = _module()
    results = _results()
    for s in results["suites"].values():
        del s["listing"]
    assert "### Listing tests" not in rs.full_block(results)
    short = rs.short_table(_results())
    assert short.startswith("8-core Darwin, Python 3.13.1, December 27 2026; median of 3 runs.")
    assert "| Flask | 10 | 10 | 2.0s | 1.5s | 1.0s | 0.50s |" in short


def test_outcomes_only_run_renders_without_timings():
    rs = _module()
    results = _results()
    results["suites"]["flask"]["timings"] = {}
    full = rs.full_block(results)
    assert "| Flask | - | - | - | - | - |" in full


def test_replaces_only_between_markers(tmp_path):
    rs = _module()
    doc = tmp_path / "doc.md"
    doc.write_text("before\n<!-- real-suites:table:start -->\nold\n<!-- real-suites:table:end -->\nafter\n")
    assert rs.replace_block(str(doc), "table", "new")
    assert doc.read_text() == "before\n<!-- real-suites:table:start -->\nnew\n<!-- real-suites:table:end -->\nafter\n"
    assert not rs.replace_block(str(doc), "results", "x")


def test_the_docs_have_the_markers_the_script_writes():
    rs = _module()
    assert "<!-- real-suites:results:start -->" in open(rs.DOC).read()
    for path in rs.SHORT_TABLE_FILES:
        assert "<!-- real-suites:table:start -->" in open(path).read(), path


def test_every_suite_is_pinned_to_a_full_commit():
    rs = _module()
    for name, spec in rs.SUITES.items():
        assert len(spec["commit"]) == 40, name
        json.dumps(spec)
