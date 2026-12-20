import ok


def test_passes():
    assert 1 + 1 == 2


def test_fails():
    expected = 4
    actual = 2 + 1
    print("this output is shown because the test failed")
    assert actual == expected


def test_skipped():
    ok.skip("not ready yet")


def test_uses_conftest_fixture(user):
    assert user == "alice"


def test_tmp_path(tmp_path):
    f = tmp_path / "hello.txt"
    f.write_text("hi")
    assert f.read_text() == "hi"


async def test_async():
    import asyncio

    await asyncio.sleep(0)
