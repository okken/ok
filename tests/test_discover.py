from ok.discover import is_test_file, iter_items, scan_file

from helpers import write


def test_test_file_names():
    assert is_test_file("test_a.py")
    assert is_test_file("a_test.py")
    assert not is_test_file("a.py")
    assert not is_test_file("test_a.txt")


def test_scan_finds_top_level_tests_without_importing(tmp_path):
    write(tmp_path, {"test_x.py": """
        raise RuntimeError("discovery must not import this")

        def test_one():
            pass

        async def test_two():
            pass

        def helper():
            pass

        class TestNotYet:
            def test_method(self):
                pass
    """})
    assert [name for name, _ in scan_file(str(tmp_path / "test_x.py"))] == ["test_one", "test_two"]


def test_walk_is_sorted_and_skips_hidden_and_venv(tmp_path):
    write(tmp_path, {
        "test_b.py": "def test_b(): pass\n",
        "test_a.py": "def test_a(): pass\n",
        "sub/test_c.py": "def test_c(): pass\n",
        ".hidden/test_h.py": "def test_h(): pass\n",
        "venv/test_v.py": "def test_v(): pass\n",
    })
    names = [i.name for i in iter_items([str(tmp_path)], root=str(tmp_path))]
    assert names == ["test_a", "test_b", "test_c"]


def test_discovery_is_lazy(tmp_path):
    write(tmp_path, {"test_a.py": "def test_a(): pass\n", "sub/test_b.py": "def test_b(): pass\n"})
    items = iter_items([str(tmp_path)], root=str(tmp_path))
    first = next(items)
    assert first.nodeid == "test_a.py::test_a"
    # A file added to a directory the walk hasn't reached yet is still found:
    # nothing was listed up front.
    write(tmp_path, {"sub/test_c.py": "def test_c(): pass\n"})
    assert [i.name for i in items] == ["test_b", "test_c"]


def test_keyword_filter(tmp_path):
    write(tmp_path, {"test_a.py": "def test_apple(): pass\ndef test_banana(): pass\n"})
    names = [i.name for i in iter_items([str(tmp_path)], keyword="ban", root=str(tmp_path))]
    assert names == ["test_banana"]
