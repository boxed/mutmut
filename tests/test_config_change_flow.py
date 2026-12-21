"""Mutant generation like in `mutmut run`: changing the source or the config between two runs."""

import json
import os
import time
from pathlib import Path

import pytest

from mutmut.__main__ import MutantGenerationStats
from mutmut.__main__ import _mutant_filters_changed
from mutmut.__main__ import create_mutants
from mutmut.configuration import reset_config
from mutmut.mutation.data import SourceFileMutationData
from mutmut.state import reset_state
from mutmut.stats import save_stats
from mutmut.utils.file_utils import copy_src_dir

SOURCE = Path("src/mymod.py")


@pytest.fixture(autouse=True)
def fresh_state():
    reset_state()
    yield
    reset_state()


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    SOURCE.parent.mkdir()
    SOURCE.write_text("def foo():\n    return 1 + 2\n")
    # older than the mutants on any file system
    a_minute_ago = time.time() - 60
    os.utime(SOURCE, (a_minute_ago, a_minute_ago))


def _generate(config: str = "") -> tuple[MutantGenerationStats, int]:
    """Generate the mutants and save the stats, like `mutmut run`. Return what was done and the number of mutants."""
    Path("pyproject.toml").write_text(f'[tool.mutmut]\nsource_paths = ["src"]\n{config}\n')
    reset_config()
    copy_src_dir(copy_python_files_again=_mutant_filters_changed())
    stats = create_mutants(max_children=1)
    save_stats()

    data = SourceFileMutationData(path=SOURCE)
    data.load()
    return stats, len(data.exit_code_by_key)


@pytest.mark.usefixtures("project")
def test_same_size_edit_with_restored_mtime_regenerates_mutants():
    assert _generate() == (MutantGenerationStats(mutated=1), 3)
    before = SOURCE.stat()
    SOURCE.write_text("def foo():\n    return 10000\n")
    os.utime(SOURCE, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert SOURCE.stat().st_size == before.st_size
    assert _generate() == (MutantGenerationStats(mutated=1), 1)
    assert _generate() == (MutantGenerationStats(unmodified=1), 1)


@pytest.mark.usefixtures("project")
def test_metadata_without_source_digest_regenerates_mutants_once():
    assert _generate() == (MutantGenerationStats(mutated=1), 3)
    path = SourceFileMutationData(path=SOURCE).meta_path
    meta = json.loads(path.read_text(encoding="utf-8"))
    meta.pop("source_digest", None)
    path.write_text(json.dumps(meta), encoding="utf-8")
    assert _generate() == (MutantGenerationStats(mutated=1), 3)
    assert _generate() == (MutantGenerationStats(unmodified=1), 3)


@pytest.mark.usefixtures("project")
def test_unchanged_config_keeps_the_mutants():
    assert _generate() == (MutantGenerationStats(mutated=1), 3)
    assert _generate() == (MutantGenerationStats(unmodified=1), 3)


@pytest.mark.usefixtures("project")
@pytest.mark.parametrize(
    "config, mutants",
    [
        ('disable_mutation_types = ["number"]', 1),
        ("do_not_mutate_patterns = ['2']", 0),
        ("do_not_mutate_node_patterns = ['2']", 2),
    ],
)
def test_changed_config_regenerates_the_mutants_of_unchanged_files(config, mutants):
    assert _generate() == (MutantGenerationStats(mutated=1), 3)
    assert _generate(config) == (MutantGenerationStats(mutated=1), mutants)
    assert _generate(config) == (MutantGenerationStats(unmodified=1), mutants)
    assert _generate() == (MutantGenerationStats(mutated=1), 3)


@pytest.mark.usefixtures("project")
def test_pattern_moved_to_the_other_option_regenerates_the_mutants():
    assert _generate("do_not_mutate_patterns = ['2']") == (MutantGenerationStats(mutated=1), 0)
    assert _generate("do_not_mutate_node_patterns = ['2']") == (MutantGenerationStats(mutated=1), 2)
