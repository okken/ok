"""Which tests run when no path is given."""
import ok

from helpers import run_ok, write

TEST = "def test_it(): pass\n"


def listed(directory, *args):
    """The ids ok lists, with / between directories (ok writes \\ on Windows)."""
    code, out = run_ok(directory, "--collect-only", *args)
    assert code == 0, out
    return sorted(line.replace("\\", "/") for line in out.splitlines() if "::" in line)


def test_tests_directory_is_the_default(tmp_path):
    write(tmp_path, {"tests/test_a.py": TEST, "docs/test_b.py": TEST})
    assert listed(tmp_path) == ["tests/test_a.py::test_it"]


def test_a_run_uses_the_same_default(tmp_path):
    write(tmp_path, {"tests/test_a.py": TEST, "docs/test_b.py": "def test_b(): assert False\n"})
    code, out = run_ok(tmp_path, "-n", "0")
    assert code == 0, out
    assert "1 passed" in out, out


def test_dot_still_means_everything(tmp_path):
    write(tmp_path, {"tests/test_a.py": TEST, "docs/test_b.py": TEST})
    assert listed(tmp_path, ".") == ["docs/test_b.py::test_it", "tests/test_a.py::test_it"]


@ok.parametrize("files", [
    ok.param({}, id="no tests entry"),
    ok.param({"tests": "a file, not a directory\n"}, id="tests is a file"),
])
def test_without_a_tests_directory_everything_runs(tmp_path, files):
    write(tmp_path, {"test_a.py": TEST, "sub/test_b.py": TEST, **files})
    assert listed(tmp_path) == ["sub/test_b.py::test_it", "test_a.py::test_it"]


def test_conftest_above_tests_still_applies(tmp_path):
    write(tmp_path, {
        "conftest.py": """
            import ok

            @ok.startup
            def ready():
                return 41

            @ok.fixture
            def answer(ready):
                return ready + 1
        """,
        "tests/test_a.py": "def test_answer(answer): assert answer == 42\n",
    })
    code, out = run_ok(tmp_path, "-n", "0")
    assert code == 0, out
    assert "1 passed" in out, out
