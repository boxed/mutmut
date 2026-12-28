from typing import Final

from import_limit import limit

LIMIT: Final = limit()


def test_limit() -> None:
    assert limit() == LIMIT == 3
