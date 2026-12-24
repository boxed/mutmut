"""Safe wrapper for setproctitle that handles fork-unsafe behavior on macOS.

setproctitle uses CoreFoundation APIs on macOS which aren't fork-safe.
Calling setproctitle after fork() causes segfaults in the child process.

This module provides a safe_setproctitle() function that:
- Works normally on Linux
- Is a no-op on macOS to avoid crashes after fork()

Related: https://github.com/boxed/mutmut/pull/450#issuecomment-4002571055
"""

from mutmut.configuration import config


def safe_setproctitle(title: str) -> None:
    """Set the process title, unless disabled by the configuration."""
    if not config().use_setproctitle:
        return
    from setproctitle import setproctitle

    setproctitle(title)
