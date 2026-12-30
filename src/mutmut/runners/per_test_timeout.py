"""Per-test call timeout plugin for mutant test runs.

Each mutant's outer wall-clock and CPU limits sum the durations of every test
that reaches the mutant. Because tests run fastest first with ``-x``, a mutant
that loops forever usually hangs in the first fast test and would otherwise hold
its worker for the budget of the entire test list.

This plugin enforces ``(duration + timeout_constant) * timeout_multiplier`` on
each individual test call using the duration recorded during stats collection.
The outer limits continue to guard setup, teardown, collection, and tests with
no recorded duration.
"""

from __future__ import annotations

import _thread
import os
import threading
import time
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Mapping
from typing import Any

import pytest

from mutmut.configuration import config
from mutmut.utils.format_utils import strip_prefix

# Reported for a mutant whose worker exited because it ran too long ("timeout").
TIMEOUT_EXIT_CODE = 36


def _monotonic(clock: Callable[[], float] = time.monotonic) -> float:
    """Return real monotonic time even when tests patch ``time.monotonic``."""
    return clock()


class PerTestTimeout:
    """Ends the worker process if a single test call exceeds its own time budget."""

    def __init__(self, prefix: str, durations: Mapping[str, float]) -> None:
        self._prefix = prefix
        self._durations = durations
        cfg = config()
        self._timeout_constant = cfg.timeout_constant
        self._timeout_multiplier = cfg.timeout_multiplier
        self._lock = threading.Condition()
        self._deadline: float | None = None
        self._stopped = False
        # Start before any conftest runs, so gevent cannot monkey-patch this into a greenlet.
        # Not a threading.Thread: a test that checks threading.active_count() or enumerate() for
        # leaked threads would find it and fail, which would count as a kill of every mutant.
        _thread.start_new_thread(self._watch, ())

    def _watch(self) -> None:
        with self._lock:
            while not self._stopped:
                if self._deadline is None:
                    self._lock.wait()
                    continue
                remaining = self._deadline - _monotonic()
                if remaining <= 0:
                    os._exit(TIMEOUT_EXIT_CODE)
                self._lock.wait(timeout=remaining)

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            self._deadline = None
            self._lock.notify()

    # An old-style hookwrapper: wrapper=True requires pluggy 1.2+, while mutmut supports older pytest.
    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_call(self, item: Any) -> Generator[None, Any, None]:
        nodeid = strip_prefix(item.nodeid, prefix=self._prefix)
        duration = self._durations.get(nodeid)
        if duration is None:
            duration = self._durations.get(item.nodeid)
        if duration is None:
            yield
            return
        limit = (duration + self._timeout_constant) * self._timeout_multiplier
        with self._lock:
            self._deadline = _monotonic() + limit
            self._lock.notify()
        try:
            yield
        finally:
            with self._lock:
                self._deadline = None
                self._lock.notify()
