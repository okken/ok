"""Marks defined once and shared: ok finds them without importing anything."""
import importlib.util

import ok
from ok.compat import iter_compat_batches
from ok.discover import iter_batches

from helpers import run_ok, write

MARK = "raise RuntimeError('must not be imported')\nimport ok\nworkdir = ok.resource('workdir')\n"


def lane(batches):
    """Names of the tests sent to the worker that runs resource tests."""
    return {i.name for work, uses in batches if uses for i in (work if isinstance(work, list) else [work])}


@ok.parametrize("lines, mark", [
    ok.param("import ok\nworkdir = ok.resource('workdir')", "workdir", id="same file"),
    ok.param("from marks import workdir", "workdir", id="from import"),
    ok.param("from marks import workdir as wd", "wd", id="renamed"),
    ok.param("import marks", "marks.workdir", id="module"),
    ok.param("import marks as m", "m.workdir", id="module renamed"),
    ok.param("from marks import *", "workdir", id="star"),
    ok.param("from marks import workdir\nmine = workdir", "mine", id="assigned again"),
    ok.param("from pkg import workdir", "workdir", id="through a package"),
    ok.param("from pkg import inner", "inner.workdir", id="submodule"),
    ok.param("import pkg.inner", "pkg.inner.workdir", id="dotted"),
    ok.param("try:\n    from marks import workdir\nexcept ImportError:\n    workdir = None", "workdir", id="try"),
])
def test_shared_resource_mark_is_found(tmp_path, lines, mark):
    write(tmp_path, {
        "marks.py": MARK,
        "pkg/__init__.py": "from .inner import workdir\n",
        "pkg/inner.py": MARK,
    })
    (tmp_path / "test_a.py").write_text(
        f"{lines}\n\n@{mark}\ndef test_shared(): pass\n\ndef test_plain(): pass\n"
    )
    assert lane(iter_batches([str(tmp_path)], root=str(tmp_path))) == {"test_shared"}


@ok.parametrize("lines, mark", [
    ok.param("import ok\nslow = ok.xfail('later')", "slow", id="another mark"),
    ok.param("from functools import cache", "cache", id="standard library"),
    ok.param("from broken import workdir", "workdir", id="file with a syntax error"),
    ok.param("from loop_a import workdir", "workdir", id="circular import"),
    ok.param("def deco(f): return f", "deco", id="plain function"),
    ok.param("", "nowhere", id="undefined"),
])
def test_other_decorators_are_left_alone(tmp_path, lines, mark):
    write(tmp_path, {
        "broken.py": "def (:\n",
        "loop_a.py": "from loop_b import workdir\n",
        "loop_b.py": "from loop_a import workdir\n",
    })
    (tmp_path / "test_a.py").write_text(f"{lines}\n\n@{mark}\ndef test_it(): pass\n")
    assert lane(iter_batches([str(tmp_path)], root=str(tmp_path))) == set()


def test_shared_mark_runs_on_one_worker(tmp_path):
    body = """
        import os
        from pathlib import Path
        from marks import workdir

        @workdir
        def test_it():
            with open(Path(__file__).parent / "pids.txt", "a") as f:
                f.write(f"{os.getpid()}\\n")
    """
    write(tmp_path, {
        "marks.py": "import ok\nworkdir = ok.resource('workdir')\n",
        **{f"test_{i}.py": body for i in range(6)},
    })
    code, out = run_ok(tmp_path, "-n4")
    assert code == 0, out
    pids = (tmp_path / "pids.txt").read_text().split()
    assert len(pids) == 6
    assert len(set(pids)) == 1


COMPAT = {
    "pyproject.toml": "[tool.pytest.ini_options]\npythonpath = ['lib']\n",
    "lib/libmarks.py": "import pytest\nfrom_lib = pytest.mark.xdist_group(name='lib')\n",
    "tests/__init__.py": "",
    "tests/utils.py": "import pytest\nlock = pytest.mark.xdist_group('workdir')\n",
    "tests/test_functions.py": """
        import pytest
        from libmarks import from_lib
        from tests.utils import lock

        @lock
        def test_shared(): pass

        @from_lib
        def test_pythonpath(): pass

        @pytest.mark.xdist_group("a")
        @pytest.mark.parametrize("x", [1, 2])
        def test_direct(x): pass

        @pytest.mark.parametrize("x", [1, 2])
        def test_plain(x): pass
    """,
    "tests/test_module.py": """
        import pytest
        from .utils import lock

        pytestmark = [pytest.mark.filterwarnings("error"), lock]

        def test_module_mark(): pass
    """,
    "tests/test_shared_list.py": """
        import pytest
        from .utils import lock

        both = [pytest.mark.filterwarnings("error"), lock]
        pytestmark = both

        def test_list_mark(): pass
    """,
    "tests/test_no_name.py": """
        import pytest

        @pytest.mark.xdist_group
        def test_bare(): pass

        @pytest.mark.xdist_group()
        def test_called(): pass
    """,
    "tests/test_classes.py": """
        from .utils import lock

        @lock
        class TestMarked:
            def test_m(self): pass

        class TestAttribute:
            pytestmark = lock
            def test_m(self): pass

        class TestMethod:
            @lock
            def test_m(self): pass

        class TestPlain:
            def test_m(self): pass
    """,
}


def test_xdist_group_is_found(tmp_path):
    write(tmp_path, COMPAT)
    assert lane(iter_compat_batches([str(tmp_path)], root=str(tmp_path))) == {
        "test_shared", "test_pythonpath", "test_direct", "test_module_mark",
        "test_list_mark", "test_bare", "test_called",
        "TestMarked", "TestAttribute", "TestMethod",
    }


def test_xdist_group_suite_passes(tmp_path):
    # Each file makes and removes the same directory in a module fixture, as FastAPI's tests do.
    if importlib.util.find_spec("pytest") is None:
        ok.skip("pytest is not installed")
    body = """
        import time
        from pathlib import Path
        import pytest
        from tests.utils import lock

        SHARED = Path(__file__).parent / "shared"

        @pytest.fixture(scope="module")
        def shared():
            SHARED.mkdir()
            yield SHARED
            SHARED.rmdir()

        @lock
        def test_it(shared):
            time.sleep(0.02)
            assert shared.is_dir()
    """
    write(tmp_path, {**COMPAT, **{f"tests/test_dir_{i}.py": body for i in range(6)}})
    code, out = run_ok(tmp_path, "--pytest-compat", "-n4")
    assert code == 0, out


@ok.parametrize("lines, mark, found", [
    ok.param("workdir: object = ok.resource('workdir')", "workdir", True, id="annotated"),
    ok.param("workdir: object\nworkdir = ok.resource('workdir')", "workdir", True, id="annotation alone"),
    ok.param("if True:\n    workdir = ok.resource('workdir')\nelse:\n    workdir = None", "workdir", True, id="if"),
    ok.param("a, b = 1, 2\nworkdir = ok.resource('workdir')", "workdir", True, id="after unpacking"),
    ok.param("from marks import *\nfrom empty import *", "workdir", True, id="second star has none"),
    ok.param("a, workdir = 1, ok.resource('workdir')", "workdir", False, id="unpacked"),
])
def test_marks_assigned_in_other_ways(tmp_path, lines, mark, found):
    write(tmp_path, {"marks.py": MARK, "empty.py": ""})
    (tmp_path / "test_a.py").write_text(f"import ok\n{lines}\n\n@{mark}\ndef test_it(): pass\n")
    assert lane(iter_batches([str(tmp_path)], root=str(tmp_path))) == ({"test_it"} if found else set())


def test_marks_from_a_package_further_up(tmp_path):
    write(tmp_path, {
        "pkg/__init__.py": MARK,
        "pkg/marks.py": MARK,
        "pkg/sub/__init__.py": "",
        "pkg/sub/test_a.py": "from ..marks import workdir\n\n@workdir\ndef test_module(): pass\n",
        "pkg/test_b.py": "from . import workdir\n\n@workdir\ndef test_package(): pass\n",
    })
    assert lane(iter_batches([str(tmp_path)], root=str(tmp_path))) == {"test_module", "test_package"}
