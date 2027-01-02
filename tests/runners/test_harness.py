"""Tests for the incremental-stats bookkeeping in ``ListAllTestsResult``."""

import json
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from mutmut.runners.harness import BadTestExecutionCommandsException
from mutmut.runners.harness import ListAllTestsResult
from mutmut.runners.harness import PytestRunner
from mutmut.runners.import_failure import ImportFailureCollector
from mutmut.state import state

STATS_FILE = Path("mutants/mutmut-stats.json")


@pytest.fixture(autouse=True)
def isolated_stats(tmp_path, monkeypatch):
    # save_stats() writes mutants/mutmut-stats.json relative to the cwd, and it
    # loads the config on the way, which needs a guessable source dir to exist.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "mutants").mkdir()
    (tmp_path / "src").mkdir()
    saved_tests = state().tests_by_mangled_function_name
    saved_durations = state().duration_by_test
    state().tests_by_mangled_function_name = defaultdict(set)
    state().duration_by_test = defaultdict(float)
    yield
    state().tests_by_mangled_function_name = saved_tests
    state().duration_by_test = saved_durations


class TestClearOutObsoleteTestNames:
    def test_obsolete_test_names_are_dropped_and_persisted(self, capsys):
        state().tests_by_mangled_function_name["pkg.foo.x_add"] |= {
            "tests/test_foo.py::test_add",
            "tests/test_gone.py::test_add",
        }
        state().tests_by_mangled_function_name["pkg.foo.x_sub"].add("tests/test_gone.py::test_sub")

        ListAllTestsResult(ids={"tests/test_foo.py::test_add"}).clear_out_obsolete_test_names()

        assert dict(state().tests_by_mangled_function_name) == {
            "pkg.foo.x_add": {"tests/test_foo.py::test_add"},
            "pkg.foo.x_sub": set(),
        }
        assert "Removed 2 obsolete test names" in capsys.readouterr().out
        on_disk = json.loads(STATS_FILE.read_text())
        assert on_disk["tests_by_mangled_function_name"] == {
            "pkg.foo.x_add": ["tests/test_foo.py::test_add"],
            "pkg.foo.x_sub": [],
        }

    def test_obsolete_test_durations_are_dropped_and_persisted(self, capsys):
        state().tests_by_mangled_function_name["pkg.foo.x_add"].add("tests/test_foo.py::test_add")
        state().duration_by_test["tests/test_foo.py::test_add"] = 0.1
        state().duration_by_test["tests/test_gone.py::test_add"] = 0.2

        ListAllTestsResult(ids={"tests/test_foo.py::test_add"}).clear_out_obsolete_test_names()

        assert dict(state().duration_by_test) == {"tests/test_foo.py::test_add": 0.1}
        assert "Removed 1 obsolete test names" in capsys.readouterr().out
        on_disk = json.loads(STATS_FILE.read_text())
        assert on_disk["duration_by_test"] == {"tests/test_foo.py::test_add": 0.1}

    def test_nothing_obsolete_leaves_stats_file_untouched(self, capsys):
        state().tests_by_mangled_function_name["pkg.foo.x_add"].add("tests/test_foo.py::test_add")

        ListAllTestsResult(ids={"tests/test_foo.py::test_add"}).clear_out_obsolete_test_names()

        assert dict(state().tests_by_mangled_function_name) == {"pkg.foo.x_add": {"tests/test_foo.py::test_add"}}
        assert capsys.readouterr().out == ""
        assert not STATS_FILE.exists()


class TestStatsCollectorCollectionHits:
    def test_hits_recorded_during_collection_are_not_credited_to_the_first_test(self, monkeypatch):
        captured = []

        def fake_execute_pytest(self, params, **kwargs):
            captured.extend(kwargs["plugins"])
            return 0

        monkeypatch.setattr(PytestRunner, "execute_pytest", fake_execute_pytest)
        state()._stats.clear()

        PytestRunner().run_stats(tests=[])
        collector, _ = captured

        # Importing a module during collection calls a trampolined function.
        state()._stats.add("pkg.mod.x_table")
        collector.pytest_collection_finish(None)

        # Only hits recorded while the test runs belong to it.
        item = SimpleNamespace(nodeid="tests/test_mod.py::test_first")
        collector.pytest_runtest_logstart(item.nodeid, location=None)
        state()._stats.add("pkg.mod.x_double")
        collector.pytest_runtest_teardown(item, None)

        assert dict(state().tests_by_mangled_function_name) == {
            "pkg.mod.x_double": {"tests/test_mod.py::test_first"},
        }
        assert state()._stats == set()


class TestPreloadModuleNames:
    @staticmethod
    def _config(preload_modules, preload_modules_file):
        from types import SimpleNamespace

        return SimpleNamespace(preload_modules=preload_modules, preload_modules_file=preload_modules_file)

    def test_list_only(self):
        from mutmut.runners.harness import _preload_module_names

        assert _preload_module_names(self._config(["json", "decimal"], None)) == ["json", "decimal"]

    def test_file_only_skips_blank_lines_and_comments(self, tmp_path):
        from mutmut.runners.harness import _preload_module_names

        preload = tmp_path / "preload.txt"
        preload.write_text("# heavy imports\njson\n\n  decimal  \n")
        assert _preload_module_names(self._config([], str(preload))) == ["json", "decimal"]

    def test_list_comes_before_file(self, tmp_path):
        from mutmut.runners.harness import _preload_module_names

        preload = tmp_path / "preload.txt"
        preload.write_text("decimal\n")
        assert _preload_module_names(self._config(["json"], str(preload))) == ["json", "decimal"]

    def test_nothing_configured(self):
        from mutmut.runners.harness import _preload_module_names

        assert _preload_module_names(self._config([], None)) == []


def test_import_warmup_imports_listed_modules_and_skips_failures(patch_config, monkeypatch):
    from mutmut.configuration import ForkServerWarmup
    from mutmut.runners import harness

    imported = []

    def fake_import(name):
        imported.append(name)
        if name == "missing_module":
            raise ImportError(name)

    patch_config("forkserver_warmup", ForkServerWarmup.IMPORT)
    patch_config("preload_modules", ["json", "missing_module", "decimal"])
    patch_config("preload_modules_file", None)
    monkeypatch.setattr(harness.importlib, "import_module", fake_import)
    harness.PytestRunner().warm_up()
    assert imported == ["json", "missing_module", "decimal"]


def test_only_the_clean_run_gets_the_clean_run_args(patch_config, monkeypatch):
    calls = []

    def fake_execute_pytest(self, params, **kwargs):
        calls.append(params)
        return 0

    patch_config("pytest_add_cli_args_clean_run", ["-n", "auto"])
    monkeypatch.setattr(PytestRunner, "execute_pytest", fake_execute_pytest)
    runner = PytestRunner()

    runner.run_clean_tests(tests=["tests/test_mod.py::test_first"])
    runner.run_tests(mutant_name="pkg.mod.x_table__mutmut_1", tests=["tests/test_mod.py::test_first"])
    runner.run_stats(tests=["tests/test_mod.py::test_first"])

    clean, mutant, stats = calls
    assert clean[-4:] == ["-p", "mutmut.runners.xdist_worker", "-n", "auto"]
    assert "-n" not in mutant
    assert "-n" not in stats


class TestImportFailureHandling:
    @staticmethod
    def _execute(monkeypatch, *, exit_code=0, mark_failure=False, raise_usage_error=False):
        def fake_execute_pytest(self, params, **kwargs):
            if mark_failure:
                (collector,) = [p for p in kwargs["plugins"] if isinstance(p, ImportFailureCollector)]
                collector.import_failed = True
            if raise_usage_error:
                raise BadTestExecutionCommandsException(params)
            return exit_code

        monkeypatch.setattr(PytestRunner, "execute_pytest", fake_execute_pytest)

    def test_mutant_run_gets_an_import_failure_collector(self, monkeypatch):
        captured = {}

        def fake_execute_pytest(self, params, **kwargs):
            captured["plugins"] = kwargs["plugins"]
            return 0

        monkeypatch.setattr(PytestRunner, "execute_pytest", fake_execute_pytest)

        assert PytestRunner().run_tests(mutant_name="pkg.mod.x_table__mutmut_1", tests=[]) == 0

        assert any(isinstance(plugin, ImportFailureCollector) for plugin in captured["plugins"])

    def test_usage_error_with_an_import_failure_is_a_kill(self, monkeypatch):
        self._execute(monkeypatch, mark_failure=True, raise_usage_error=True)

        assert PytestRunner().run_tests(mutant_name="pkg.mod.x_table__mutmut_1", tests=[]) == 1

    def test_collection_interrupt_with_an_import_failure_is_a_kill(self, monkeypatch):
        self._execute(monkeypatch, exit_code=2, mark_failure=True)

        assert PytestRunner().run_tests(mutant_name="pkg.mod.x_table__mutmut_1", tests=[]) == 1

    def test_usage_error_without_an_import_failure_stays_suspicious(self, monkeypatch):
        self._execute(monkeypatch, raise_usage_error=True)

        with pytest.raises(BadTestExecutionCommandsException):
            PytestRunner().run_tests(mutant_name="pkg.mod.x_table__mutmut_1", tests=[])


class TestStatsRunUnderXdist:
    @staticmethod
    def _run_stats(patch_config, monkeypatch, stats_run_args):
        captured = {}

        def fake_execute_pytest(self, params, **kwargs):
            captured["params"] = params
            captured["collector"], _ = kwargs["plugins"]
            return 0

        patch_config("pytest_add_cli_args_stats_run", stats_run_args)
        monkeypatch.setattr(PytestRunner, "execute_pytest", fake_execute_pytest)
        PytestRunner().run_stats(tests=[])
        return captured["params"], captured["collector"]

    def test_stats_run_args_load_the_worker_plugin(self, patch_config, monkeypatch):
        params, _ = self._run_stats(patch_config, monkeypatch, ["-n", "auto"])
        assert params[-4:] == ["-p", "mutmut.runners.xdist_worker", "-n", "auto"]

    def test_no_stats_run_args_leave_the_run_as_it_was(self, patch_config, monkeypatch):
        params, _ = self._run_stats(patch_config, monkeypatch, [])
        assert "mutmut.runners.xdist_worker" not in params

    def test_workers_get_the_project_root_and_prefix(self, patch_config, monkeypatch, tmp_path):
        _, collector = self._run_stats(patch_config, monkeypatch, ["-n", "auto"])
        node = SimpleNamespace(workerinput={})
        collector.pytest_configure_node(node)
        assert node.workerinput == {"mutmut_project_root": str(tmp_path), "mutmut_prefix": "mutants/"}

    def test_hits_from_the_workers_are_merged(self, patch_config, monkeypatch):
        _, collector = self._run_stats(patch_config, monkeypatch, ["-n", "auto"])
        state().tests_by_mangled_function_name["pkg.mod.x_table"].add("tests/test_mod.py::test_first")
        for output in (
            {"mutmut_tests_by_mangled_function_name": {"pkg.mod.x_table": ["tests/test_mod.py::test_second"]}},
            {
                "mutmut_tests_by_mangled_function_name": {"pkg.mod.x_chair": ["tests/test_mod.py::test_third"]},
                "mutmut_function_dependencies": {"pkg.mod.x_chair": ["pkg.mod.x_table"]},
            },
            {},  # a worker that went down before it finished
        ):
            collector.pytest_testnodedown(SimpleNamespace(workeroutput=output), None)

        assert dict(state().tests_by_mangled_function_name) == {
            "pkg.mod.x_table": {"tests/test_mod.py::test_first", "tests/test_mod.py::test_second"},
            "pkg.mod.x_chair": {"tests/test_mod.py::test_third"},
        }
        assert state().function_dependencies["pkg.mod.x_chair"] == {"pkg.mod.x_table"}

    def test_durations_come_from_the_reports_of_the_workers(self, patch_config, monkeypatch):
        _, collector = self._run_stats(patch_config, monkeypatch, ["-n", "auto"])
        nodeid = "tests/test_mod.py::test_first"
        collector.pytest_runtest_logstart(nodeid, None)
        for when, duration in (("setup", 1.0), ("call", 0.25), ("teardown", 2.0)):
            report = SimpleNamespace(node=object(), when=when, nodeid=nodeid, duration=duration)
            collector.pytest_runtest_logreport(report)
        # Without xdist, makereport already counted the call, so a report without a node adds nothing.
        collector.pytest_runtest_logreport(SimpleNamespace(when="call", nodeid=nodeid, duration=4.0))

        assert state().duration_by_test[nodeid] == 0.25


class TestRepeatedCollection:
    @staticmethod
    def _collect_twice(patch_config, tmp_path, monkeypatch, filename, test_source):
        (tmp_path / "pyproject.toml").write_text(
            '[tool.pytest.ini_options]\nasyncio_default_fixture_loop_scope = "function"\n',
            encoding="utf-8",
        )
        (tmp_path / filename).write_text(test_source, encoding="utf-8")
        patch_config("pytest_add_cli_args", [])
        patch_config("pytest_add_cli_args_test_selection", [])
        patch_config("pytest_add_cli_args_clean_run", [])
        patch_config("pytest_add_cli_args_stats_run", [])

        nodeids = []

        class Collector:
            def pytest_collection_modifyitems(self, items):
                nodeids.append([item.nodeid for item in items])

        monkeypatch.chdir(tmp_path)
        runner = PytestRunner()
        for _ in range(2):
            assert runner.execute_pytest(["--collect-only", "-q", filename], plugins=[Collector()]) == 0
        return nodeids

    def test_parametrized_ids_are_the_same_when_pytest_collects_twice(self, patch_config, tmp_path, monkeypatch):
        nodeids = self._collect_twice(
            patch_config,
            tmp_path,
            monkeypatch,
            "test_unicode_ids.py",
            "import pytest\n@pytest.mark.parametrize('label', ['café'], ids=str)\ndef test_label(label): pass\n",
        )

        assert nodeids == [["test_unicode_ids.py::test_label[caf\\xe9]"]] * 2

    def test_ids_from_an_iterator_are_kept_when_pytest_collects_twice(self, patch_config, tmp_path, monkeypatch):
        nodeids = self._collect_twice(
            patch_config,
            tmp_path,
            monkeypatch,
            "test_iterator_ids.py",
            "import pytest\n"
            "@pytest.mark.parametrize('value', [10, 20], ids=(name for name in ['a', 'b']))\n"
            "def test_value(value): pass\n",
        )

        assert nodeids == [["test_iterator_ids.py::test_value[a]", "test_iterator_ids.py::test_value[b]"]] * 2
