"""Mutants that share a worker process must get the verdicts they get in a process of their own."""

import subprocess
import sys

from tests.e2e.e2e_utils import read_all_stats_for_project

# Some mutants of the functions that set a level leave a 2 behind. That opens a branch no test
# reaches otherwise, where mutants would be reported as killed that survive in a process of their own.
SOURCE = """
import functools
import logging

level = 1
log = logging.getLogger("leaky.levels")
logging.getLogger("leaky").addHandler(logging.StreamHandler())


class Settings:
    level = 1


def set_levels(new):
    global level
    level = new
    Settings.level = new + 0
    logging.getLogger("leaky").setLevel(logging.DEBUG)
    logging.getLogger("leaky").handlers[0].setLevel(2)


def base_level():
    return 1


@functools.cache
def cached_level(key):
    return base_level()


def by_global(x):
    return x + 100 if level == 2 else x


def by_class(x):
    return x + 100 if Settings.level == 2 else x


def by_cache(x):
    return x + 100 if cached_level("key") == 2 else x


def by_log_level(x):
    log.debug("got %s", x)
    return x


def by_handler_level(x):
    return x + 100 if log.parent.handlers[0].level == 2 else x


def is_big(n):
    return n > 10


def called_by_the_test_module():
    return 5


def read_by_a_test_instance():
    return 1
"""

TESTS = """
import time

import pytest

from leaky import levels


def test_only_calls_what_sets_a_level():
    levels.set_levels(1)
    levels.cached_level("key")


@pytest.mark.parametrize(
    "read",
    [levels.by_global, levels.by_class, levels.by_cache, levels.by_log_level, levels.by_handler_level],
)
def test_read(read):
    time.sleep(0.02)  # So that these run after the test above.
    assert read(1) in (1, 101)


EXPECTED = levels.called_by_the_test_module()


def test_expects_what_the_module_got_on_import():
    assert levels.called_by_the_test_module() == EXPECTED


class TestInstance:
    runs = 0

    def test_passes_on_the_first_run_of_an_instance(self):
        self.runs += 1
        assert levels.read_by_a_test_instance() == 1 or self.runs == 1


def test_is_big():
    assert levels.is_big(11)
    assert not levels.is_big(10)
"""


def _verdicts(project_path, mutants_per_worker):
    for file, text in {
        "leaky/__init__.py": "",
        "leaky/levels.py": SOURCE,
        "tests/test_levels.py": TESTS,
        "pyproject.toml": "[tool.mutmut]\n"
        'source_paths = ["leaky"]\n'
        'process_isolation = "spawn"\n'
        f"spawn_mutants_per_worker = {mutants_per_worker}\n",
    }.items():
        path = project_path / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    # Not _run(), since both runs would import the package into this process.
    subprocess.run([sys.executable, "-m", "mutmut", "run", "--max-children", "4"], cwd=project_path, check=True)
    return read_all_stats_for_project(project_path)


def test_sharing_a_process_changes_no_verdict(tmp_path):
    alone = _verdicts(tmp_path / "alone", mutants_per_worker=1)
    shared = _verdicts(tmp_path / "shared", mutants_per_worker=100)

    assert shared == alone
    assert {0, 1} <= set(alone["mutants/leaky/levels.py.meta"].values())
