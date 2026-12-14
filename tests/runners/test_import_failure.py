from pathlib import Path
from types import SimpleNamespace

import pytest
from _pytest.config import ConftestImportFailure

from mutmut.runners.import_failure import ImportFailureCollector


def test_failed_collection_marks_an_import_failure():
    collector = ImportFailureCollector()

    collector.pytest_collectreport(SimpleNamespace(failed=True))
    assert collector.import_failed


def test_successful_collection_does_not_mark_an_import_failure():
    collector = ImportFailureCollector()

    collector.pytest_collectreport(SimpleNamespace(failed=False))
    assert not collector.import_failed


def test_conftest_import_failure_is_noted():
    collector = ImportFailureCollector()
    hook = collector.pytest_load_initial_conftests(None, None, None)
    next(hook)

    failure = ConftestImportFailure(Path("tests/conftest.py"), cause=TypeError("boom"))
    with pytest.raises(StopIteration):
        hook.send(SimpleNamespace(excinfo=(ConftestImportFailure, failure, None)))

    assert collector.import_failed


def test_other_errors_while_loading_conftests_are_not_an_import_failure():
    collector = ImportFailureCollector()
    hook = collector.pytest_load_initial_conftests(None, None, None)
    next(hook)

    with pytest.raises(StopIteration):
        hook.send(SimpleNamespace(excinfo=(ValueError, ValueError("bad option"), None)))

    assert not collector.import_failed


def test_successful_conftest_load_does_not_mark_an_import_failure():
    collector = ImportFailureCollector()
    hook = collector.pytest_load_initial_conftests(None, None, None)
    next(hook)

    with pytest.raises(StopIteration):
        hook.send(SimpleNamespace(excinfo=None))

    assert not collector.import_failed
