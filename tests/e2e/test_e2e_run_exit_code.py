import shutil
import sys
from datetime import datetime

import mutmut
import mutmut.__main__
from mutmut.__main__ import _run
from tests.e2e.e2e_utils import E2E_PROJECTS
from tests.e2e.e2e_utils import change_cwd

SURVIVED = 2
SEGFAULT = 16


class _StoppedClock(datetime):
    """A clock that shows no time passing, like the one of Python before 3.13 on Windows over a short run."""

    @classmethod
    def now(cls, tz=None):
        return cls(2026, 1, 1, tzinfo=tz)


def _run_in(project_path, mutant_names=()):
    with change_cwd(project_path):
        mutmut._reset_globals()
        return _run(list(mutant_names), None)


def test_run_exit_code_of_my_lib(tmp_path, monkeypatch):
    project_path = tmp_path / "my_lib"
    shutil.copytree(E2E_PROJECTS / "my_lib", project_path, ignore=shutil.ignore_patterns("mutants"))

    # my_lib has survived and "no tests" mutants, and a segfault, which on Windows is killed (see test_e2e_my_lib)
    expected = SURVIVED if sys.platform == "win32" else SURVIVED | SEGFAULT
    assert _run_in(project_path) == expected

    # Nothing is left to test, so this run gives the code of the results kept from the run above. That
    # takes no measurable time, which made the mutations/second line divide by zero.
    with monkeypatch.context() as m:
        m.setattr(mutmut.__main__, "datetime", _StoppedClock)
        assert _run_in(project_path) == expected

    # Only the mutants named count
    assert _run_in(project_path, ["my_lib.x_hello__mutmut_*"]) == 0
    assert _run_in(project_path, ["my_lib.x_hello__mutmut_1", "my_lib.x_badly_tested__mutmut_*"]) == SURVIVED

    # Ctrl+C before the named mutants are tested again: their results from before are all killed, but the run is incomplete
    real_get_mutant_runner = mutmut.__main__.get_mutant_runner

    def get_mutant_runner_stopped_by_ctrl_c(max_children):
        runner = real_get_mutant_runner(max_children)

        def submit(*args, **kwargs):
            raise KeyboardInterrupt

        runner.submit = submit
        return runner

    monkeypatch.setattr(mutmut.__main__, "get_mutant_runner", get_mutant_runner_stopped_by_ctrl_c)
    assert _run_in(project_path, ["my_lib.x_hello__mutmut_*"]) == 1
