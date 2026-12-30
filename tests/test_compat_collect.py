"""ok --pytest-compat finds the tests pytest finds. Needs pytest installed."""

from unittest import mock

import ok
from ok.compat import iter_compat_batches

from helpers import run_ok, write
from test_compat import needs


def test_tests_defined_inside_blocks(tmp_path):
    needs("pytest")
    write(tmp_path, {"test_a.py": """
        import contextlib
        import sys

        if sys.version_info > (3,):
            def test_if(): pass
        else:
            def test_else(): pass

        try:
            def test_try(): pass
        except ImportError:
            def test_except(): pass
        else:
            def test_try_else(): pass
        finally:
            def test_finally(): pass

        try:
            raise ExceptionGroup("g", [ValueError()])
        except* ValueError:
            def test_except_star(): pass

        with contextlib.nullcontext():
            def test_with(): pass

        for _ in range(1):
            def test_for(): pass
        else:
            def test_for_else(): pass

        while True:
            def test_while(): pass
            break

        match 1:
            case 1:
                def test_case(): pass
    """})
    code, out = run_ok(tmp_path, "--pytest-compat", "-n0", "-v")
    assert code == 0, out
    for name in ("if", "try", "try_else", "finally", "except_star", "with", "for", "for_else", "while", "case"):
        assert f"test_a.py::test_{name} PASSED" in out, out
    assert "10 passed" in out, out  # not the branches that didn't run


def test_aliases_and_classes_pytest_leaves_out(tmp_path):
    needs("pytest")
    write(tmp_path, {
        "checks.py": "def test_imported(): pass\n",
        "test_a.py": """
            from checks import test_imported

            def helper(): pass

            test_alias = helper
            test_annotated: object = helper

            class TestInit:
                def __init__(self): pass
                def test_never(self): pass

            class TestOff:
                __test__ = False
                def test_never(self): pass

            def test_off(): pass
            test_off.__test__ = False
        """,
    })
    code, out = run_ok(tmp_path, "--pytest-compat", "-n0", "-v")
    assert code == 0, out
    for name in ("test_imported", "test_alias", "test_annotated"):
        assert f"test_a.py::{name} PASSED" in out, out
    assert "3 passed" in out, out


def test_syntax_error_is_one_failing_file(tmp_path):
    needs("pytest")
    write(tmp_path, {
        "test_bad.py": "def test_x(:\n",
        "test_good.py": "def test_y(): pass\n",
    })
    code, out = run_ok(tmp_path, "--pytest-compat", "-n0")
    assert code == 1, out
    assert "SyntaxError" in out, out
    assert "1 error, 1 passed" in out or "1 passed, 1 error" in out, out


def names(batches):
    return [i.name for work, _ in batches for i in (work if isinstance(work, list) else [work])]


def test_keyword_and_missing_paths(tmp_path):
    write(tmp_path, {
        "test_a.py": "def test_one(): pass\ndef test_two(): pass\n",
        "test_b.py": "def test_three(): pass\n",
    })
    assert names(iter_compat_batches([str(tmp_path)], "two", str(tmp_path))) == ["test_two"]
    with ok.raises(FileNotFoundError):
        list(iter_compat_batches([str(tmp_path / "gone")], None, str(tmp_path)))


def test_a_directory_that_cannot_be_read_is_skipped(tmp_path):
    # chmod wouldn't stop the read on Windows, or for root.
    write(tmp_path, {"test_a.py": "def test_a(): pass\n"})
    with mock.patch("os.scandir", side_effect=PermissionError):
        assert names(iter_compat_batches([str(tmp_path)], None, str(tmp_path))) == []


def test_a_link_back_up_the_tree_is_followed_once(tmp_path):
    write(tmp_path, {"sub/test_a.py": "def test_a(): pass\n"})
    try:
        (tmp_path / "sub" / "up").symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        ok.skip("this account can't make symlinks")
    assert names(iter_compat_batches([str(tmp_path)], None, str(tmp_path))) == ["test_a"]


def test_a_fixture_whose_scope_is_not_plain_text_keeps_its_file_together(tmp_path):
    write(tmp_path, {"test_a.py": """
        import pytest

        SCOPE = "module"

        @pytest.fixture(scope=SCOPE)
        def shared(): pass

        def test_a(shared): pass
        def test_b(shared): pass
    """})
    ((work, _),) = iter_compat_batches([str(tmp_path)], None, str(tmp_path))
    assert [i.name for i in work] == ["test_a", "test_b"]


def test_a_path_that_is_not_there(tmp_path):
    needs("pytest")
    code, out = run_ok(tmp_path, "--pytest-compat", "-n0", "missing_dir")
    assert code != 0, out
    assert "missing_dir" in out, out
