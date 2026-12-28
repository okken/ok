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


@ok.fixture
@ok.parametrize("base", [10, 16])
def number_base(base):
    # Fixtures can be parametrized too; every test using one runs once per value.
    return base


def test_int_round_trip(number_base):
    assert int(format(255, "x" if number_base == 16 else "d"), number_base) == 255
