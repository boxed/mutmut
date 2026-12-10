import os

import pytest
from inline_snapshot import snapshot

from tests.e2e.e2e_utils import run_mutmut_on_project


def test_forkserver_result_snapshot():
    """The forkserver_basic project sets ``process_isolation = "forkserver"``."""
    assert run_mutmut_on_project("forkserver_basic") == snapshot(
        {
            "mutants/src/fs_calc/__init__.py.meta": {
                "fs_calc.x_add__mutmut_1": 1,
                "fs_calc.x_sub__mutmut_1": 1,
                "fs_calc.x_mul__mutmut_1": 1,
                "fs_calc.x_untested__mutmut_1": 33,
                "fs_calc.x_untested__mutmut_2": 33,
            }
        }
    )


def test_forkserver_without_warmup_kills_a_mutant_that_breaks_a_test_module_import():
    """The worker imports the test module with the mutant active, so the failed import is the kill."""
    assert run_mutmut_on_project("forkserver_import_failure") == snapshot(
        {
            "mutants/src/import_limit.py.meta": {
                "import_limit.x_limit__mutmut_1": 1,
                "import_limit.x_limit__mutmut_2": 1,
            }
        }
    )


@pytest.mark.skipif(os.name == "nt", reason="spawn runs the forced-fail check before it reaches any mutant")
def test_forkserver_without_warmup_kills_a_mutant_that_breaks_a_conftest_import():
    """pytest loads the conftest before a session exists, so the plugin catches that failure on startup."""
    assert run_mutmut_on_project("forkserver_conftest_import_failure") == snapshot(
        {
            "mutants/src/conftest_limit.py.meta": {
                "conftest_limit.x_limit__mutmut_1": 1,
                "conftest_limit.x_limit__mutmut_2": 1,
            }
        }
    )
