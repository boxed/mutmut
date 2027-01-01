"""Tests for the modules of the source files that ``only_mutate`` excludes."""

from collections import defaultdict

import pytest

from mutmut.__main__ import _copied_function_keys
from mutmut.__main__ import _copied_modules
from mutmut.state import state


@pytest.fixture(autouse=True)
def reset_tests_by_mangled_function_name():
    saved = state().tests_by_mangled_function_name
    state().tests_by_mangled_function_name = defaultdict(set)
    yield
    state().tests_by_mangled_function_name = saved


def write_project(tmp_path, monkeypatch, files: dict[str, str]) -> None:
    """A project in which ``only_mutate`` keeps ``pkg/__init__.py`` and so excludes every other file."""
    monkeypatch.chdir(tmp_path)
    source_paths = sorted({name.split("/")[0] for name in files})
    (tmp_path / "pyproject.toml").write_text(
        f'[tool.mutmut]\nsource_paths = {source_paths}\nonly_mutate = ["pkg/__init__.py"]\n'.replace("'", '"'),
        encoding="utf-8",
    )
    for name, source in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")


def test_copied_modules(tmp_path, monkeypatch):
    write_project(
        tmp_path,
        monkeypatch,
        {
            "pkg/__init__.py": "def top(a):\n    return a + 1\n",
            "pkg/helpers.py": "def helper(a):\n    return a * 2\n",
            "pkg/sub/__init__.py": "",
        },
    )

    assert _copied_modules() == {"pkg.helpers", "pkg.sub"}


def test_copied_module_named_like_a_mutated_function(tmp_path, monkeypatch):
    # the names of mutated functions start with `x_`, as in the key `pkg.x_top`
    write_project(
        tmp_path,
        monkeypatch,
        {
            "pkg/__init__.py": "def top(a):\n    return a + 1\n",
            "pkg/x_helpers.py": "def helper(a):\n    return a * 2\n",
            "x_pkg/__init__.py": "",
            "x_pkg/mod.py": "def other(a):\n    return a * 3\n",
        },
    )

    assert _copied_modules() == {"pkg.x_helpers", "x_pkg", "x_pkg.mod"}


def test_functions_of_the_package_of_a_copied_module_are_not_copied(tmp_path, monkeypatch):
    write_project(
        tmp_path,
        monkeypatch,
        {
            "pkg/__init__.py": "def top(a):\n    return a + 1\n",
            "pkg/x_helpers.py": "def helper(a):\n    return a * 2\n",
        },
    )
    state().tests_by_mangled_function_name["pkg.x_top"].add("tests/test_pkg.py::test_top")
    state().tests_by_mangled_function_name["pkg.x_helpers.x_helper"].add("tests/test_pkg.py::test_top")

    assert _copied_function_keys() == {"pkg.x_helpers.x_helper"}
