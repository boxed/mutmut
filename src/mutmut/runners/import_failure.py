"""Detect import failures during a mutant's test run.

Under ``fork`` the worker inherits the test modules from the parent, so a mutant that
breaks a module-level call is caught by the test itself. Under ``spawn`` and
``forkserver`` without collection warmup the worker imports the test module (or a
``conftest.py``) with the mutant active. If that import raises, pytest exits with a
usage error and mutmut reports the mutant as suspicious. The import failure is the
kill, so this plugin records it for ``PytestRunner.run_tests``.
"""

from __future__ import annotations

from collections.abc import Generator
from typing import Any

import pytest
from _pytest.config import ConftestImportFailure


class ImportFailureCollector:
    def __init__(self) -> None:
        self.import_failed = False

    def pytest_collectreport(self, report: Any) -> None:
        if report.failed:
            self.import_failed = True

    @pytest.hookimpl(wrapper=True)
    def pytest_load_initial_conftests(
        self, early_config: Any, args: Any, parser: Any
    ) -> Generator[None, object, object]:
        try:
            return (yield)
        except ConftestImportFailure:
            self.import_failed = True
            raise
