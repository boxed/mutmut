import os
import signal

import pytest

from mutmut.__main__ import _stop_on_termination_signals

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Windows has no SIGHUP")


@pytest.fixture
def restore_handlers():
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGHUP)}
    yield
    for sig, handler in saved.items():
        signal.signal(sig, handler)


@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
def test_termination_signals_stop_the_workers_like_ctrl_c(name, restore_handlers):
    """Workers lead their own process groups, so mutmut has to stop them itself when its group is signalled."""
    sig = getattr(signal, name)
    signal.signal(sig, signal.SIG_DFL)
    previous = _stop_on_termination_signals()
    assert previous[sig] is signal.SIG_DFL
    with pytest.raises(KeyboardInterrupt):
        os.kill(os.getpid(), sig)


def test_handlers_already_chosen_are_left_alone(restore_handlers):
    """nohup sets SIGHUP to SIG_IGN, and the run must keep ignoring it."""
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    assert signal.SIGHUP not in _stop_on_termination_signals()
    assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
