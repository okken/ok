from unittest import mock

import ok
from ok.discover import Item, is_test_file, iter_batches, iter_items, iter_test_files, scan_file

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
    batches = [[i.name for i in w] if isinstance(w, list) else w.name for w, _ in iter_batches([str(tmp_path)], root=str(tmp_path))]
    assert batches == [
        ["test_c1", "test_c2"],
        ["test_m1", "test_m2"],
        "test_p1",
        "test_p2",
        "test_x1",
        "test_x2",
        ["test_s1", "test_s2"],
    ]


def _routed(tmp_path):
    out = {}
    for work, uses_resource in iter_batches([str(tmp_path)], root=str(tmp_path)):
        for item in work if isinstance(work, list) else [work]:
            out[item.name] = uses_resource
    return out


def test_tests_that_reach_a_resource_fixture_are_flagged_without_importing(tmp_path):
    write(tmp_path, {
        "conftest.py": """
            raise RuntimeError("discovery must not import this")
            import ok

            @ok.fixture(scope="session", resource="db")
            def db_conn():
                return 1

            @ok.fixture
            def user(db_conn):
                return 2

            @ok.fixture(name="api", resource=("api", "net"))
            def _api_client():
                return 3
        """,
        "test_a.py": """
            import ok
            from ok import resource
            NAME = "instrument"

            @ok.fixture
            def scope_free(): return 1

            def test_direct(db_conn): pass
            def test_through_another_fixture(user): pass
            def test_renamed(api): pass
            def test_plain(scope_free, tmp_path): pass
            def test_default_is_not_a_fixture(db_conn=None): pass

            @ok.resource("filesystem")
            def test_marked(): pass

            @resource(NAME)
            def test_marked_computed(): pass
        """,
        "local/conftest.py": """
            import ok

            @ok.fixture
            def user():  # overrides the root one, without the database
                return 0
        """,
        "local/test_b.py": "def test_local_user(user): pass\ndef test_local_db(db_conn): pass\n",
    })
    assert _routed(tmp_path) == {
        "test_direct": True,
        "test_through_another_fixture": True,
        "test_renamed": True,
        "test_plain": False,
        "test_default_is_not_a_fixture": False,
        "test_marked": True,
        "test_marked_computed": True,
        "test_local_user": False,
        "test_local_db": True,
    }


def test_a_kept_together_file_goes_to_the_resource_worker_whole(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.fixture(scope="module", resource="db")
        def db(): return 1

        def test_one(db): pass
        def test_two(): pass
    """})
    assert list((([i.name for i in w], r) for w, r in iter_batches([str(tmp_path)], root=str(tmp_path)))) == [
        (["test_one", "test_two"], True)
    ]


def test_a_fixtures_own_params_are_not_followed_as_fixtures(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.fixture(resource="lab")
        def channel():
            return 1

        @ok.fixture
        @ok.parametrize("channel", [1, 2])
        def reading(channel):
            return channel

        def test_reading(reading):
            pass

        def test_lab(channel):
            pass
    """})
    assert _routed(tmp_path) == {"test_reading": False, "test_lab": True}


def test_keyword_filters_batches_too(tmp_path):
    write(tmp_path, {"test_a.py": "def test_one(): pass\ndef test_two(): pass\n", "test_b.py": "def test_three(): pass\n"})
    batches = iter_batches([str(tmp_path)], keyword="two", root=str(tmp_path))
    assert [work.name for work, _ in batches] == ["test_two"]


def test_a_missing_path_is_an_error():
    with ok.raises(FileNotFoundError):
        list(iter_test_files(["no/such/place"]))


def test_a_directory_that_cannot_be_read_is_skipped(tmp_path):
    # chmod wouldn't stop the read on Windows, or for root.
    write(tmp_path, {"test_a.py": "def test_a(): pass\n"})
    with mock.patch("os.scandir", side_effect=PermissionError):
        assert list(iter_test_files([str(tmp_path)])) == []


def test_item_repr_shows_its_id():
    assert repr(Item("/x/test_a.py", "test_it", 3, "test_a.py")) == "Item('test_a.py::test_it')"


def test_a_resource_is_seen_past_unusual_signatures(tmp_path):
    # Discovery reads arguments from the source, with the executor's rules:
    # names given as a list, and defaults that reach into positional-only arguments.
    write(tmp_path, {
        "conftest.py": "import ok\n\n@ok.fixture(resource='db')\ndef db(): return 1\n",
        "test_a.py": """
            import ok

            @ok.fixture
            @ok.parametrize(["size"], [1])
            def table(size, db): return size

            def test_uses(table): pass

            def test_defaults(a=1, /, db=2): assert (a, db) == (1, 2)
        """,
    })
    routed = {work.name: uses for work, uses in iter_batches([str(tmp_path)], root=str(tmp_path))}
    assert routed == {"test_uses": True, "test_defaults": False}
