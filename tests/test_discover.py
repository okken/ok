from ok.discover import is_test_file, iter_batches, iter_items, scan_file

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


def test_batches_keep_a_file_together_only_when_it_may_use_a_module_fixture(tmp_path):
    write(tmp_path, {
        "test_plain.py": "def test_p1(): pass\ndef test_p2(): pass\n",
        "test_mod.py": """
            import ok

            @ok.fixture(scope="module")
            def db():
                return 1

            def test_m1(db): pass
            def test_m2(db): pass
        """,
        "test_computed.py": """
            from ok import fixture
            SCOPE = "module"

            @fixture(scope=SCOPE)
            def thing():
                return 1

            def test_c1(thing): pass
            def test_c2(thing): pass
        """,
        "sub/conftest.py": """
            import ok

            @ok.fixture(scope="module")
            def shared():
                return 1
        """,
        "sub/test_sub.py": "def test_s1(shared): pass\ndef test_s2(shared): pass\n",
        "test_session.py": """
            import ok

            @ok.fixture(scope="session")
            def big():
                return 1

            def test_x1(big): pass
            def test_x2(big): pass
        """,
    })
    batches = [[i.name for i in w] if isinstance(w, list) else w.name for w in iter_batches([str(tmp_path)], root=str(tmp_path))]
    assert batches == [
        ["test_c1", "test_c2"],
        ["test_m1", "test_m2"],
        "test_p1",
        "test_p2",
        "test_x1",
        "test_x2",
        ["test_s1", "test_s2"],
    ]
