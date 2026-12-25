"""Mutant generation like in `mutmut run`, after an earlier run was stopped while it wrote the mutants."""

import os
import time
from pathlib import Path

import pytest

from mutmut.__main__ import MutantGenerationStats
from mutmut.__main__ import create_file_mutants
from mutmut.__main__ import create_mutants
from mutmut.configuration import reset_config
from mutmut.mutation.data import SourceFileMutationData
from mutmut.state import reset_state
from mutmut.utils.file_utils import copy_src_dir

SOURCE = Path("src/mymod.py")
MUTANTS = Path("mutants/src/mymod.py")
FOO, BAR = "mymod.x_foo__mutmut_1", "mymod.x_bar__mutmut_1"


@pytest.fixture(autouse=True)
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("pyproject.toml").write_text('[tool.mutmut]\nsource_paths = ["src"]\n')
    reset_config()
    reset_state()
    SOURCE.parent.mkdir()
    _write_source("def foo():\n    return 1\n", age=60)
    yield
    reset_config()
    reset_state()


def _write_source(code: str, age: int) -> None:
    SOURCE.write_text(code)
    _set_age(SOURCE, age)


def _set_age(path: Path, age: int) -> None:
    os.utime(path, (time.time() - age, time.time() - age))


def _generate() -> MutantGenerationStats:
    copy_src_dir()
    return create_mutants(max_children=1)


def _results() -> dict[str, int | None]:
    data = SourceFileMutationData(path=SOURCE)
    data.load()
    return data.exit_code_by_key


@pytest.mark.parametrize("results", ["", '{"exit_code_by_key": {"mymod.x_fo', None])
def test_unreadable_results(results):
    assert _generate() == MutantGenerationStats(mutated=1)
    meta_path = SourceFileMutationData(path=SOURCE).meta_path
    if results is None:
        meta_path.unlink()
    else:
        meta_path.write_text(results)

    assert _generate() == MutantGenerationStats(mutated=1)
    assert _results() == {FOO: None}
    assert _generate() == MutantGenerationStats(unmodified=1)


@pytest.mark.parametrize("stopped_in", ["write_all_mutants_to_file", "MutantLineSpans.save"])
def test_stopped_after_a_change_of_the_source(monkeypatch, stopped_in):
    """Results older than the mutants don't make them complete, but they are kept."""
    _generate()
    data = SourceFileMutationData(path=SOURCE)
    data.load()
    data.exit_code_by_key[FOO] = 1
    data.save()
    _set_age(MUTANTS, 40)
    _set_age(data.meta_path, 40)
    _write_source("def foo():\n    return 1\n\n\ndef bar():\n    return 2\n", age=20)

    def stop(*args, **kwargs):
        raise KeyboardInterrupt

    copy_src_dir()
    with monkeypatch.context() as m:
        m.setattr(f"mutmut.__main__.{stopped_in}", stop)
        with pytest.raises(KeyboardInterrupt):
            create_file_mutants(SOURCE)

    copy_src_dir()
    # the lines that tests cover are measured on this copy
    assert MUTANTS.read_text() == SOURCE.read_text()
    assert create_mutants(max_children=1) == MutantGenerationStats(mutated=1)
    assert "x_bar__mutmut_1" in MUTANTS.read_text()
    assert _results() == {FOO: 1, BAR: None}
    assert _generate() == MutantGenerationStats(unmodified=1)
