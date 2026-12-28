"""Tests for safe_setproctitle module."""

import os
import platform

import pytest

from mutmut.utils.safe_setproctitle import safe_setproctitle

# Only run this test on macOS
IS_MACOS = platform.system() == "Darwin"


@pytest.mark.skipif(not IS_MACOS, reason="safe_setproctitle workaround only applies to macOS")
def test_safe_setproctitle_does_not_crash_after_fork():
    """Verify our safe_setproctitle wrapper doesn't crash after fork."""
    pid = os.fork()

    if pid == 0:
        # Child process - use our safe wrapper
        try:
            safe_setproctitle("test title")
            os._exit(0)  # Success
        except Exception:
            os._exit(1)  # Failed with exception
    else:
        # Parent process
        _, status = os.waitpid(pid, 0)

        if os.WIFSIGNALED(status):
            exit_signal = os.WTERMSIG(status)
            pytest.fail(f"safe_setproctitle crashed with signal {exit_signal}! The workaround is not working.")
        else:
            exit_code = os.WEXITSTATUS(status)
            assert exit_code == 0, f"safe_setproctitle failed with exit code {exit_code}"
