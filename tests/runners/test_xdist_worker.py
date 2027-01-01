"""Tests for the stats collector that runs in pytest-xdist workers."""

import importlib.util
import pathlib
from collections import defaultdict
from types import SimpleNamespace

import pytest

from mutmut.runners import xdist_worker
from mutmut.state import state


@pytest.fixture(autouse=True)
def fresh_state():
    saved_stats = state()._stats
    saved_dependencies = state().function_dependencies
    state()._stats = set()
    state().function_dependencies = defaultdict(set)
    yield
    state()._stats = saved_stats
    state().function_dependencies = saved_dependencies


def _collector(workeroutput):
    return xdist_worker.WorkerStatsCollector({xdist_worker.PREFIX: "mutants/"}, workeroutput)


def test_hits_go_to_the_test_that_made_them():
    workeroutput = {}
    collector = _collector(workeroutput)

    state()._stats.add("pkg.mod.x_import_time")
    collector.pytest_collection_finish(None)
    state()._stats.add("pkg.mod.x_table")
    collector.pytest_runtest_teardown(SimpleNamespace(nodeid="mutants/tests/test_mod.py::test_first"), None)
    state()._stats |= {"pkg.mod.x_table", "pkg.mod.x_chair"}
    collector.pytest_runtest_teardown(SimpleNamespace(nodeid="tests/test_mod.py::test_second"), None)
    state().function_dependencies["pkg.mod.x_chair"].add("pkg.mod.x_table")
    collector.pytest_sessionfinish(None)

    assert workeroutput == {
        "mutmut_tests_by_mangled_function_name": {
            "pkg.mod.x_table": ["tests/test_mod.py::test_first", "tests/test_mod.py::test_second"],
            "pkg.mod.x_chair": ["tests/test_mod.py::test_second"],
        },
        "mutmut_function_dependencies": {"pkg.mod.x_chair": ["pkg.mod.x_table"]},
        "mutmut_lines_by_function_and_test": {},
    }
    assert state()._stats == set()


class _PluginManager:
    def __init__(self):
        self.registered = []

    def register(self, plugin, name):
        self.registered.append((plugin, name))


def test_the_controller_registers_nothing():
    config = SimpleNamespace(pluginmanager=_PluginManager())
    xdist_worker.pytest_configure(config)
    assert config.pluginmanager.registered == []


def test_a_worker_of_another_run_registers_nothing():
    config = SimpleNamespace(pluginmanager=_PluginManager(), workerinput={}, workeroutput={})
    xdist_worker.pytest_configure(config)
    assert config.pluginmanager.registered == []


def test_a_worker_of_the_stats_run_loads_the_config_from_the_project_root(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(xdist_worker.configuration, "config", lambda: seen.append(pathlib.Path.cwd()))
    workerinput = {xdist_worker.PROJECT_ROOT: str(tmp_path), xdist_worker.PREFIX: "mutants/"}
    config = SimpleNamespace(pluginmanager=_PluginManager(), workerinput=workerinput, workeroutput={})

    xdist_worker.pytest_configure(config)

    assert seen == [tmp_path]
    (plugin, name), _ = config.pluginmanager.registered
    assert isinstance(plugin, xdist_worker.WorkerStatsCollector)
    assert name == "mutmut_worker_stats"


def test_a_worker_imports_the_mutated_code_first(tmp_path, monkeypatch):
    # The worker starts in the mutants directory, with pytest-xdist's frozen sys.path.
    (tmp_path / "src").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    monkeypatch.setattr(xdist_worker.sys, "path", ["/frozen"])

    xdist_worker.pytest_load_initial_conftests(None, None, [])

    assert xdist_worker.sys.path == [str((tmp_path / "src").resolve()), str(tmp_path.resolve()), "/frozen"]


def test_the_controller_keeps_its_sys_path(monkeypatch):
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    monkeypatch.setattr(xdist_worker.sys, "path", ["/frozen"])

    xdist_worker.pytest_load_initial_conftests(None, None, [])

    assert xdist_worker.sys.path == ["/frozen"]


def test_the_plugin_imports_with_pytest_6(monkeypatch):
    # Both are new in pytest 7.
    monkeypatch.delattr(pytest, "Config", raising=False)
    monkeypatch.delattr(pytest, "Parser", raising=False)
    spec = importlib.util.find_spec(xdist_worker.__name__)
    spec.loader.exec_module(importlib.util.module_from_spec(spec))
