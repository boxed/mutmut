from conftest_limit import limit


def test_limit() -> None:
    assert limit() == 3
