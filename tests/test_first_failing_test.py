"""A mutant run stops at its first failing test. ``show`` and ``browse`` name it, and ``.meta`` keeps it."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from textual.app import App

import mutmut
from mutmut.__main__ import MutantResult
from mutmut.__main__ import PytestRunner
from mutmut.__main__ import SourceFileMutationData
from mutmut.__main__ import _register_mutant_result
from mutmut.__main__ import _run
from mutmut.__main__ import cli
from mutmut.runners.harness import first_failure_file
from mutmut.runners.harness import killers_dir
from mutmut.runners.harness import killers_file
from mutmut.runners.harness import read_killers
from mutmut.runners.harness import take_first_failure
from mutmut.ui.browse import run_result_browser


@pytest.fixture(autouse=True)
def reset_globals():
    yield
    mutmut._reset_globals()


def _setup(tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()  # mutmut's config discovery needs a source dir to exist
    (tmp_path / "mutants").mkdir()
    monkeypatch.chdir(tmp_path)
    mutmut._reset_globals()


def _report(nodeid):
    return SimpleNamespace(nodeid=nodeid, failed=True)


def _add_project(tmp_path, monkeypatch, *, process_isolation="fork", function="add"):
    """A project with one mutant, ``a + b`` -> ``a - b``, that only one of its two tests notices."""
    if process_isolation != "spawn" and sys.platform == "win32":
        pytest.skip("fork is not available on Windows")
    # in-process pytest runs stay in sys.modules, so no other test may use these module names
    package = "calc_" + tmp_path.name.removeprefix("test_")
    (tmp_path / "src" / package).mkdir(parents=True)
    (tmp_path / "src" / package / "__init__.py").write_text(f"def {function}(a, b):\n    return a + b\n")
    (tmp_path / "tests").mkdir()
    test_file = tmp_path / "tests" / f"test_{package}.py"
    test_file.write_text(
        "import pytest\n"
        f"from {package} import {function} as add\n"
        "\n"
        '@pytest.mark.parametrize("b", [2], ids=["small"])\n'
        "def test_add(b):\n"
        "    assert add(1, b) == 3\n"
        "\n"
        "def test_zero():\n"
        "    assert add(0, 0) == 0\n"
    )
    (tmp_path / "pyproject.toml").write_text(f'[tool.mutmut]\nprocess_isolation = "{process_isolation}"\n')
    monkeypatch.chdir(tmp_path)
    mutmut._reset_globals()
    return f"{package}.x_{function}__mutmut_1", test_file, f"tests/test_{package}.py::test_add[small]"


def _meta(name):
    data = SourceFileMutationData(path=Path("src") / name.split(".")[0] / "__init__.py")
    data.load()
    return data


def _show(mutant_name):
    result = CliRunner().invoke(cli, ["show", mutant_name], catch_exceptions=False)
    return [line for line in result.output.splitlines() if line.startswith("# ")]


def _run_again(monkeypatch, name, test_file, old, new):
    test_file.write_text(test_file.read_text().replace(old, new))
    monkeypatch.delitem(sys.modules, test_file.stem, raising=False)  # the edited file is imported again
    mutmut._reset_globals()
    _run([name], None)


@pytest.mark.parametrize(
    ("process_isolation", "mutants_per_worker"), [("fork", 1), ("forkserver", 1), ("spawn", 1), ("spawn", 2)]
)
def test_show_names_the_first_failing_test(tmp_path, monkeypatch, process_isolation, mutants_per_worker):
    name, test_file, killer = _add_project(tmp_path, monkeypatch, process_isolation=process_isolation)
    with (tmp_path / "pyproject.toml").open("a") as settings:
        settings.write(f"spawn_mutants_per_worker = {mutants_per_worker}\n")

    _run([name], None)

    assert _show(name) == [f"# {name}: killed", f"# first failing test: {killer}"]
    assert _meta(name).first_failing_test_by_key == {name: killer}
    # no file per mutant stays behind, and one test is not the list of every killer
    assert not first_failure_file(name).exists()
    assert not killers_dir().exists()

    _run_again(monkeypatch, name, test_file, "== 3", "is not None")

    assert _show(name) == [f"# {name}: survived"]
    assert _meta(name).first_failing_test_by_key == {}


def test_a_kill_without_a_failing_test_names_none(tmp_path, monkeypatch):
    """Neither the test of an earlier run nor one that an interrupted run left behind."""
    name, test_file, _ = _add_project(tmp_path, monkeypatch)
    _run([name], None)
    first_failure_file(name).write_text('"left::behind"')

    # the process ends with exit code 1 and pytest reports no failure
    _run_again(monkeypatch, name, test_file, "assert add(1, b) == 3", "add(1, b) == 3 or __import__('os')._exit(1)")

    assert _show(name) == [f"# {name}: killed"]
    assert _meta(name).first_failing_test_by_key == {}


def test_show_names_no_test_for_a_mutant_that_is_not_checked(tmp_path, monkeypatch):
    """A changed function resets the verdict, and the test recorded for the old mutant says nothing."""
    name, _, _ = _add_project(tmp_path, monkeypatch)
    _run([name], None)
    data = _meta(name)
    data.exit_code_by_key[name] = None
    data.save()

    assert _show(name) == [f"# {name}: not checked"]


def test_a_long_mutant_name_has_its_test_too(tmp_path, monkeypatch):
    name, _, killer = _add_project(tmp_path, monkeypatch, function="f" * 250)

    _run([name], None)

    assert _show(name) == [f"# {name}: killed", f"# first failing test: {killer}"]


def test_names_that_differ_only_in_case_do_not_share_a_file(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)

    assert first_failure_file("m.x_a__mutmut_1").name.lower() != first_failure_file("m.x_A__mutmut_1").name.lower()


def test_the_first_failure_is_kept_whole(tmp_path, monkeypatch):
    """Also when the project's arguments undo -x, and for a test ID that holds a line break."""

    def fake_execute_pytest(self, params, **kwargs):
        for plugin in kwargs["plugins"]:
            if hasattr(plugin, "pytest_runtest_logreport"):
                plugin.pytest_runtest_logreport(_report("tests/test_a.py::test_one[a\nb]"))
                plugin.pytest_runtest_logreport(_report("tests/test_a.py::test_two"))
        return 1

    monkeypatch.setattr(PytestRunner, "execute_pytest", fake_execute_pytest)
    _setup(tmp_path, monkeypatch)

    PytestRunner().run_tests(mutant_name="pkg.x_f__mutmut_1", tests=[])

    assert take_first_failure("pkg.x_f__mutmut_1") == "tests/test_a.py::test_one[a\nb]"
    assert take_first_failure("pkg.x_f__mutmut_1") is None


@pytest.mark.parametrize("error", [OSError("disk full"), RuntimeError("a mock the failing test left behind")])
def test_a_record_that_cannot_be_written_keeps_the_exit_code(tmp_path, monkeypatch, error):
    def fake_execute_pytest(self, params, **kwargs):
        for plugin in kwargs["plugins"]:
            if hasattr(plugin, "pytest_runtest_logreport"):
                plugin.pytest_runtest_logreport(_report("tests/test_a.py::test_one"))
        return 1

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(PytestRunner, "execute_pytest", fake_execute_pytest)
    _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(Path, "write_text", fail)

    assert PytestRunner().run_tests(mutant_name="pkg.x_f__mutmut_1", tests=[]) == 1


@pytest.mark.parametrize("exit_code, kept", [(1, True), (3, False), (36, False)])
def test_only_a_killed_mutant_keeps_its_test(tmp_path, monkeypatch, exit_code, kept):
    """A test can fail before pytest hits an internal error or the run times out."""
    _setup(tmp_path, monkeypatch)
    name = "mymod.x_foo__mutmut_1"
    data = SourceFileMutationData(path="mymod.py")
    data.exit_code_by_key = {name: None}
    first_failure_file(name).parent.mkdir()
    first_failure_file(name).write_text('"t.py::test_one"')

    _register_mutant_result(MutantResult(mutant_name=name, exit_code=exit_code, duration=1.0), {name: data})

    assert data.first_failing_test_by_key == ({name: "t.py::test_one"} if kept else {})
    assert not first_failure_file(name).exists()


def test_an_unreadable_record_is_no_record(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    name = "pkg.x_f__mutmut_1"
    killers_dir().mkdir()
    killers_file(name).write_bytes(b"\xff\xfe\n")
    first_failure_file(name).parent.mkdir()
    first_failure_file(name).write_text('"cut off')

    assert read_killers(name) is None
    assert take_first_failure(name) is None


_NAME = "test.x_foo__mutmut_1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exit_code, record, killers, drawn",
    [
        # brackets are no console markup: not a parameter ID, not a closing tag, not a type
        (1, {"first_failing_test_by_key": "t.py::test_add[small]"}, [], "first failing test: t.py::test_add[small]"),
        (1, {"first_failing_test_by_key": "t.py::test_add[/x]"}, [], "first failing test: t.py::test_add[/x]"),
        (1, {"first_failing_test_by_key": "t.py::test[a\nb]"}, [], "first failing test: t.py::test[a\\nb]"),
        (
            37,
            {"type_check_error_by_key": "expected list[str]"},
            [],
            "Caught by type checker (exit_code=37): expected list[str]",
        ),
        # the complete list of record_all_killers, cut off after five
        (1, {}, list("abcdefg"), "killed by: a, b, c, d, e, and 2 more"),
    ],
)
async def test_browse_shows_what_is_recorded(tmp_path, monkeypatch, exit_code, record, killers, drawn):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text('[tool.mutmut]\nsource_paths = ["test.py"]\n')
    (tmp_path / "test.py").write_text("def foo():\n    pass\n")
    (tmp_path / "mutants" / "killers").mkdir(parents=True)
    if killers:
        killers_file(_NAME).write_text("".join(f"{killer}\n" for killer in killers))
    data = SourceFileMutationData(path="test.py")
    data.exit_code_by_key = {_NAME: exit_code}
    for field, value in record.items():
        setattr(data, field, {_NAME: value})
    data.save()

    apps: list[App[None]] = []
    monkeypatch.setattr(App, "run", lambda self: apps.append(self))
    run_result_browser(show_killed=True)
    [app] = apps
    async with app.run_test(size=(300, 40)) as pilot:  # wide enough not to wrap
        await pilot.pause()
        app.query_one("#mutants").focus()
        await pilot.press("down", "up")
        await pilot.pause()

        description = app.query_one("#description")
        lines = "".join(part.text for y in range(description.size.height) for part in description.render_line(y))
        assert drawn in lines
