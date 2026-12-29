"""Stop the run when the tests use Hypothesis, unless ``allow_hypothesis`` is set."""

from __future__ import annotations

from typing import Any

import click
import pytest

from mutmut.configuration import config

_WORKER_OUTPUT = "mutmut_hypothesis_test"

_MESSAGE = """\
Mutmut stopped, because your tests use Hypothesis, for example:

    {test}

The results can be wrong. A @given method of a class fails when it runs again in the same process, and with
process_isolation = "fork" mutmut then reports mutants as killed that no test kills. The random examples of
Hypothesis can also kill a mutant in one run and not in the next.

To leave these tests out, add -m "not hypothesis" to pytest_add_cli_args_test_selection in your mutmut config.
To run them anyway, set allow_hypothesis = true there. If an earlier run used them, also delete the mutants
directory once.

Examples, and how to get reliable results with these tests: https://github.com/boxed/mutmut#hypothesis"""


class HypothesisCheck:
    """A pytest plugin that notes the first Hypothesis test, and then lets no test run."""

    def __init__(self) -> None:
        self.found: str | None = None

    # tryfirst: a pytest-xdist worker reports its tests in this hook, and must report none
    @pytest.hookimpl(tryfirst=True)
    def pytest_collection_finish(self, session: Any) -> None:
        if config().allow_hypothesis:
            return
        if session.testsfailed and not session.config.getoption("continue_on_collection_errors"):
            return  # A test file cannot be imported. Pytest runs no test then, and reports the error.
        # The pytest plugin of Hypothesis adds this marker to its tests.
        self.found = next((item.nodeid for item in session.items if item.get_closest_marker("hypothesis")), None)
        if self.found is not None:
            session.items.clear()
            if hasattr(session.config, "workeroutput"):
                session.config.workeroutput[_WORKER_OUTPUT] = self.found

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: Any) -> None:
        self.found = self.found or getattr(node, "workeroutput", {}).get(_WORKER_OUTPUT)

    def stop_if_found(self) -> None:
        if self.found is not None:
            raise click.ClickException(_MESSAGE.format(test=self.found))
