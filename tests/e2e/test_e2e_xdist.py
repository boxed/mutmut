import shutil
from pathlib import Path

import mutmut
from mutmut.__main__ import _run
from tests.e2e.e2e_utils import E2E_PROJECTS
from tests.e2e.e2e_utils import change_cwd
from tests.e2e.e2e_utils import read_all_stats_for_project
from tests.e2e.e2e_utils import read_json_file

XDIST = """pytest_add_cli_args_clean_run = ["-n", "2"]
pytest_add_cli_args_stats_run = ["-n", "2"]
"""


def _run_my_lib(project_path: Path, extra_config: str) -> tuple[dict, dict]:
    shutil.copytree(E2E_PROJECTS / "my_lib", project_path, ignore=shutil.ignore_patterns("mutants"))
    pyproject = project_path / "pyproject.toml"
    pyproject.write_text(pyproject.read_text().replace("[tool.mutmut]\n", "[tool.mutmut]\n" + extra_config))

    with change_cwd(project_path):
        mutmut._reset_globals()
        _run([], None)

    stats = read_json_file(project_path / "mutants" / "mutmut-stats.json")
    tests_by_function = {function: sorted(tests) for function, tests in stats["tests_by_mangled_function_name"].items()}
    return read_all_stats_for_project(project_path), tests_by_function


def test_stats_and_results_under_xdist_equal_the_serial_run(tmp_path):
    serial_results, serial_tests = _run_my_lib(tmp_path / "serial", "")
    xdist_results, xdist_tests = _run_my_lib(tmp_path / "xdist", XDIST)

    assert xdist_tests == serial_tests
    assert xdist_results == serial_results
