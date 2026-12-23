"""Pass hits from a test's fork children back to the pytest process."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from tempfile import TemporaryFile
from typing import BinaryIO

from mutmut.state import state


class ForkHits:
    file: BinaryIO | None = None
    error: OSError | None = None
    sent: set[tuple[str, str | None]]

    def record(self, name: str, caller: str | None) -> None:
        if self.file is None or (name, caller) in self.sent:
            return
        # One unbuffered append per distinct edge, even if the child uses os._exit().
        # A pipe could fill up while the parent waits for the child.
        record = (json.dumps((name, caller)) + "\n").encode()
        if os.write(self.file.fileno(), record) != len(record):
            raise OSError("Incomplete fork stats record")
        self.sent.add((name, caller))


_active: ForkHits | None = None
child: ForkHits | None = None


def _before_fork() -> None:
    # Only pay for a file when a test actually forks. Siblings inherit the same file.
    if _active is not None and _active.file is None:
        try:
            _active.file = TemporaryFile(mode="a+b")
        except OSError as error:
            # Exceptions in at-fork callbacks are otherwise ignored.
            _active.error = error


def _after_fork() -> None:
    global child
    if _active is not None:
        _active.sent = set()
        child = _active


if hasattr(os, "register_at_fork"):
    os.register_at_fork(before=_before_fork, after_in_child=_after_fork)


@contextmanager
def collect_fork_hits() -> Iterator[None]:
    """A private file per test keeps late writes out of the next test's stats."""
    global _active, child
    previous = _active, child
    hits = _active = ForkHits()
    try:
        yield
    finally:
        _active, child = previous
        if hits.file is not None:
            hits.file.close()


def merge_fork_hits(test_name: str, lines_by_function_and_test: dict[str, dict[str, set[int]]]) -> None:
    if _active is None:
        return
    if _active.error is not None:
        raise _active.error
    if _active.file is None:
        return
    _active.file.seek(0)
    for record in _active.file:
        name, caller = json.loads(record)
        state()._stats.add(name)
        if caller is not None:
            state().function_dependencies[name].add(caller)
    # A function already on the stack at fork can run new lines in the child
    # without entering another trampoline. Keep every call by this test, but
    # never use its parent-only line data to exclude it from a mutant.
    for name in state()._stats:
        lines_by_function_and_test.get(name, {}).pop(test_name, None)
