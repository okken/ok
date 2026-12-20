import ok


@ok.fixture
def doubled(n):
    # Fixtures can use parametrized values.
    return n * 2


@ok.parametrize("n", [1, 2, 3])
def test_double(n, doubled):
    assert doubled == n + n


@ok.parametrize("a, b, total", [(1, 2, 3), (2, 2, 4)], ids=["small", "even"])
def test_add(a, b, total):
    assert a + b == total
