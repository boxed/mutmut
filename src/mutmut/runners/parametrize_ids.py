"""Keep pytest's parametrized test IDs stable when mutmut collects the tests more than once in one process.

pytest escapes non-ASCII characters in parametrized test IDs, e.g. ``café`` becomes ``caf\\xe9``, and caches
the escaped IDs on the ``parametrize`` mark. A later collection in the same process escapes those cached
IDs again (``caf\\\\xe9``). The tests then have other node IDs than the stats run recorded, so pytest cannot
find the tests that mutmut passes to it, and reports a usage error (exit code 4).

Clearing the cached IDs before pytest resolves them makes it generate them from the original values again,
as a fresh process would. Only escaped IDs, which contain a backslash, change when they are escaped again,
so other cached IDs are kept. So are the IDs of a one-shot iterator, which cannot be read a second time.
Loaded with ``-p`` by ``PytestRunner.execute_pytest``, so it also runs in pytest-xdist workers.
"""

from collections.abc import Iterator
from typing import Any

import pytest


@pytest.hookimpl(tryfirst=True)
def pytest_generate_tests(metafunc: Any) -> None:
    for marker in metafunc.definition.iter_markers("parametrize"):
        source = getattr(marker, "_param_ids_from", None)
        if source is None:
            continue
        cached_ids = getattr(source, "_param_ids_generated", None)
        if cached_ids is None or not any("\\" in param_id for param_id in cached_ids):
            continue
        ids = source.kwargs.get("ids")
        if ids is None and "ids" not in source.kwargs and len(source.args) >= 4:
            ids = source.args[3]
        if isinstance(ids, Iterator):
            continue  # Its cached IDs are the only ones left.
        object.__setattr__(source, "_param_ids_generated", None)
