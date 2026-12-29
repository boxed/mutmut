"""Mutmut stops when the tests use Hypothesis, unless ``allow_hypothesis`` is set.

The pytest plugin of Hypothesis marks its tests with ``hypothesis``. The tests here set that marker themselves, so they
don't need Hypothesis.
"""

import os
import subprocess
import sys

import pytest

ISOLATIONS = ["spawn"] if sys.platform == "win32" else ["fork", "forkserver", "spawn"]
MESSAGE = "Error: Mutmut stopped, because your tests use Hypothesis"
TEST_NAME = "tests/test_calc.py::TestDouble::test_property"


@pytest.fixture
def project(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "calc.py").write_text("def double(x):\n    return x * 2\n")
    (tmp_path / "tests" / "test_calc.py").write_text(
        "import pytest\n"
        "from calc import double\n"
        "\n"
        "def test_double():\n"
        "    assert double(3) == 6\n"
        "\n"
        "class TestDouble:\n"
        "    @pytest.mark.hypothesis\n"
        "    def test_property(self):\n"
        "        open('property_test_ran', 'w').close()\n"
        "        assert double(5) == 10\n"
    )
    return tmp_path


def _mutmut_run(project, *config):
    (project / "pyproject.toml").write_text("\n".join(["[tool.mutmut]", 'source_paths = ["src"]', *config, ""]))
    return subprocess.run(
        [sys.executable, "-m", "mutmut", "run", "--max-children", "1"],
        cwd=project,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        capture_output=True,
        encoding="utf-8",
        timeout=90,
    )


def _property_test_ran(project):
    return (project / "mutants" / "property_test_ran").exists()


def _assert_stopped(result):
    assert result.returncode == 1, result.stdout + result.stderr
    assert MESSAGE in result.stderr
    assert f"    {TEST_NAME}\n" in result.stderr
    assert "Traceback" not in result.stdout + result.stderr
    assert "Running mutation testing" not in result.stdout


def _assert_ran(result):
    assert result.returncode == 0, result.stdout + result.stderr
    assert "2/2  🎉 2" in result.stdout


@pytest.mark.parametrize("isolation", ISOLATIONS)
def test_stops_in_every_run_until_allowed(project, isolation):
    process_isolation = f'process_isolation = "{isolation}"'

    _assert_stopped(_mutmut_run(project, process_isolation))
    _assert_stopped(_mutmut_run(project, process_isolation))
    assert not _property_test_ran(project)
    _assert_ran(_mutmut_run(project, process_isolation, "allow_hypothesis = true"))
    assert _property_test_ran(project)
    # Now with the stats of the last run
    _assert_stopped(_mutmut_run(project, process_isolation))


def test_stops_when_the_stats_run_uses_xdist(project):
    stats_run_args = 'pytest_add_cli_args_stats_run = ["-n", "2"]'

    _assert_stopped(_mutmut_run(project, stats_run_args))
    assert not _property_test_ran(project)
    _assert_ran(_mutmut_run(project, stats_run_args, "allow_hypothesis = true"))


def test_runs_when_the_hypothesis_tests_are_left_out(project):
    _assert_ran(_mutmut_run(project, 'pytest_add_cli_args_test_selection = ["-m", "not hypothesis"]'))
    assert not _property_test_ran(project)


def test_stops_before_the_coverage_run(project):
    config = "mutate_only_covered_lines = true"

    _assert_stopped(_mutmut_run(project, config))
    assert not _property_test_ran(project)
    _assert_ran(_mutmut_run(project, config, "allow_hypothesis = true"))


@pytest.mark.parametrize(
    "config", ["", "mutate_only_covered_lines = true", 'pytest_add_cli_args_stats_run = ["-n", "2"]']
)
def test_a_test_file_that_cannot_be_imported_is_reported_first(project, config):
    broken = project / "tests" / "test_z_broken.py"  # collected after the Hypothesis test
    broken.write_text("import module_that_does_not_exist\n")

    result = _mutmut_run(project, config)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "module_that_does_not_exist" in result.stdout + result.stderr
    assert MESSAGE not in result.stderr

    broken.unlink()
    _assert_stopped(_mutmut_run(project, config))


def test_stops_when_pytest_continues_on_collection_errors(project):
    (project / "tests" / "test_broken.py").write_text("import module_that_does_not_exist\n")

    _assert_stopped(_mutmut_run(project, 'pytest_add_cli_args = ["--continue-on-collection-errors", "--maxfail=0"]'))
    assert not _property_test_ran(project)
