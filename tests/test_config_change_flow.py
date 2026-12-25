"""Mutant generation like in `mutmut run`: changes to the source or config between runs."""

import os
import time
from pathlib import Path

import pytest

from mutmut.__main__ import MutantGenerationStats
from mutmut.__main__ import _mutant_filters_changed
from mutmut.__main__ import create_mutants
from mutmut.configuration import config
from mutmut.configuration import reset_config
from mutmut.mutation.data import MutantLineSpans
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
def test_unchanged_config_keeps_the_mutants(monkeypatch):
    assert _generate() == (MutantGenerationStats(mutated=1), 3)

    def unexpected_check(*args):
        pytest.fail("The default reuse path must not read the index or hash the source")

    monkeypatch.setattr(MutantLineSpans, "load", unexpected_check)
    monkeypatch.setattr(MutantLineSpans, "digest", unexpected_check)
    assert _generate() == (MutantGenerationStats(unmodified=1), 3)


@pytest.mark.usefixtures("project")
@pytest.mark.parametrize("initial", ["", "verify_source_contents = true"])
def test_verify_source_contents_detects_a_same_size_edit_with_restored_mtime(initial):
    verify = "verify_source_contents = true"
    assert _generate(initial) == (MutantGenerationStats(mutated=1), 3)
    assert _generate(initial) == (MutantGenerationStats(unmodified=1), 3)
    before = SOURCE.stat()
    SOURCE.write_text("def foo():\n    return 10000\n")
    os.utime(SOURCE, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert SOURCE.stat().st_size == before.st_size
    assert _generate(verify) == (MutantGenerationStats(mutated=1), 1)
    assert _generate(verify) == (MutantGenerationStats(unmodified=1), 1)


@pytest.mark.usefixtures("project")
@pytest.mark.parametrize("force_copy_with_check_off", [False, True])
def test_restored_source_after_interrupted_copy_regenerates_the_mutants(force_copy_with_check_off):
    verify = "verify_source_contents = true"
    original = SOURCE.read_bytes()
    before = SOURCE.stat()
    assert _generate(verify) == (MutantGenerationStats(mutated=1), 3)
    index = MutantLineSpans.load(SOURCE)
    assert index is not None
    generated = index.mutants_path.read_bytes()

    # The copy is newer than the original but older than the original's index.
    SOURCE.write_text("def foo():\n    return 10000\n")
    os.utime(SOURCE, (before.st_mtime + 30,) * 2)
    assert SOURCE.stat().st_size == before.st_size
    assert before.st_mtime < SOURCE.stat().st_mtime < index.index_path.stat().st_mtime
    config().verify_source_contents = not force_copy_with_check_off
    copy_src_dir(copy_python_files_again=force_copy_with_check_off)  # interrupted before generation
    assert index.mutants_path.read_bytes() == SOURCE.read_bytes()

    SOURCE.write_bytes(original)
    os.utime(SOURCE, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert _generate(verify) == (MutantGenerationStats(mutated=1), 3)
    assert index.mutants_path.read_bytes() == generated
    assert _generate(verify) == (MutantGenerationStats(unmodified=1), 3)


@pytest.mark.usefixtures("project")
@pytest.mark.parametrize("damage", ["missing", "truncated", "stale"])
def test_verification_does_not_trust_an_unusable_index(damage):
    verify = "verify_source_contents = true"
    assert _generate(verify) == (MutantGenerationStats(mutated=1), 3)
    index = MutantLineSpans.load(SOURCE)
    assert index is not None
    if damage == "missing":
        index.index_path.unlink()
    elif damage == "truncated":
        index.index_path.write_text("{")
    else:
        os.utime(index.index_path, (time.time() - 10,) * 2)
    assert _generate(verify) == (MutantGenerationStats(mutated=1), 3)
    assert _generate(verify) == (MutantGenerationStats(unmodified=1), 3)


@pytest.mark.usefixtures("project")
def test_enabling_source_verification_regenerates_once_and_disabling_it_keeps_the_mutants():
    verify = "verify_source_contents = true"
    assert _generate() == (MutantGenerationStats(mutated=1), 3)
    assert _generate(verify) == (MutantGenerationStats(mutated=1), 3)
    assert _generate(verify) == (MutantGenerationStats(unmodified=1), 3)
    assert _generate() == (MutantGenerationStats(unmodified=1), 3)

    # Regenerating with the check off must discard the previous digest.
    before = SOURCE.stat()
    SOURCE.write_text("def foo():\n    return 10000\n")
    os.utime(SOURCE, (time.time() + 10,) * 2)
    assert _generate() == (MutantGenerationStats(mutated=1), 1)
    SOURCE.write_text("def foo():\n    return 1 + 2\n")
    os.utime(SOURCE, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert _generate(verify) == (MutantGenerationStats(mutated=1), 3)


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
