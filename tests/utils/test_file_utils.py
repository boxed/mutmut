import json
import os
import shutil
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

import mutmut.mutation.source_index
import mutmut.utils.file_utils
from mutmut.mutation.data import SourceFileMutationData
from mutmut.mutation.source_index import SourceIndex
from mutmut.mutation.source_index import SourceVersion
from mutmut.mutation.source_index import digest_of_file
from mutmut.mutation.source_index import digest_of_source
from mutmut.mutation.source_index import stat_of_source
from mutmut.mutation.source_index import target_path_identity
from mutmut.utils.file_utils import _also_copy_python_targets
from mutmut.utils.file_utils import copy_also_copy_files
from mutmut.utils.file_utils import copy_src_dir
from mutmut.utils.file_utils import partition_source_files
from mutmut.utils.file_utils import walk_mutatable_files


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = SimpleNamespace(
        also_copy=[Path("tests/")],
        source_paths=[Path("src")],
        check_only_ctime=False,
        mutate_only_covered_lines=False,
        config_fingerprint=lambda: {"mutant_generation": "test-fp"},
    )
    monkeypatch.setattr(mutmut.utils.file_utils, "config", lambda: cfg)
    monkeypatch.setattr(mutmut.mutation.source_index, "config", lambda: cfg)
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("def test_a(): pass\n")
    (tmp_path / "tests" / "test_b.py").write_text("def test_b(): pass\n")
    (tmp_path / "mutants").mkdir()
    return cfg


def test_deleted_test_file_is_removed_from_mutants(project):
    copy_also_copy_files()
    assert Path("mutants/tests/test_b.py").exists()

    Path("tests/test_b.py").unlink()
    copy_also_copy_files()

    assert Path("mutants/tests/test_a.py").exists()
    assert not Path("mutants/tests/test_b.py").exists()


def test_deleted_test_directory_is_removed_from_mutants(project):
    Path("tests/sub").mkdir()
    Path("tests/sub/test_c.py").write_text("def test_c(): pass\n")
    copy_also_copy_files()
    Path("mutants/tests/sub/__pycache__").mkdir()
    Path("mutants/tests/sub/__pycache__/test_c.cpython-313.pyc").write_bytes(b"")

    Path("tests/sub/test_c.py").unlink()
    Path("tests/sub").rmdir()
    copy_also_copy_files()

    assert not Path("mutants/tests/sub").exists()
    assert Path("mutants/tests/test_a.py").exists()


def test_deleted_also_copy_directory_is_removed_from_mutants(project):
    copy_also_copy_files()
    assert Path("mutants/tests/test_a.py").exists()

    shutil.rmtree("tests")
    Path("test").mkdir()
    Path("test/test_a.py").write_text("def test_a(): pass\n")
    project.also_copy = [Path("tests/"), Path("test/")]
    copy_also_copy_files()

    assert not Path("mutants/tests").exists()
    assert Path("mutants/test/test_a.py").exists()


def test_deleted_also_copy_file_is_removed_from_mutants(project):
    project.also_copy = [Path("conftest.py")]
    Path("conftest.py").write_text("")
    copy_also_copy_files()
    assert Path("mutants/conftest.py").exists()

    Path("conftest.py").unlink()
    copy_also_copy_files()

    assert not Path("mutants/conftest.py").exists()


def test_deleted_test_file_of_the_project_directory_is_removed_from_mutants(project):
    Path("test_calc.py").write_text("def test_add(): pass\n")
    Path("test_other.py").write_text("def test_other(): pass\n")
    project.also_copy = [Path("test_calc.py"), Path("test_other.py")]
    copy_also_copy_files()
    Path("mutants/mutmut-stats.json").write_text("{}")

    Path("test_calc.py").unlink()
    project.also_copy = [Path("test_other.py")]  # what `test*.py` of the default list now expands to
    copy_also_copy_files()

    assert sorted(p.name for p in Path("mutants").iterdir()) == ["mutmut-stats.json", "test_other.py"]


def test_missing_also_copy_path_outside_mutants_dir_removes_nothing(project):
    kept = Path("shared/own.py")
    kept.parent.mkdir()
    kept.write_text("y = 2\n")
    project.also_copy = [Path("../shared")]  # missing, and its place in the mutants directory is ./shared

    copy_also_copy_files()

    assert kept.read_text() == "y = 2\n"


def test_deleted_single_file_source_path_is_removed_from_mutants(project):
    project.source_paths = [Path("calc.py"), Path("other.py")]
    Path("calc.py").write_text("x = 1\n")
    Path("other.py").write_text("y = 2\n")
    copy_src_dir()
    for name in ["calc.py.meta", "other.py.meta", "other.py.spans"]:
        Path("mutants", name).write_text("{}")

    Path("other.py").unlink()
    copy_src_dir()

    assert sorted(p.name for p in Path("mutants").iterdir() if p.name != "mutmut-sources.json") == [
        "calc.py",
        "calc.py.meta",
    ]


def test_pycache_of_existing_directory_is_kept(project):
    copy_also_copy_files()
    cached = Path("mutants/tests/__pycache__/test_a.cpython-313-pytest-9.0.0.pyc")
    cached.parent.mkdir()
    cached.write_bytes(b"")

    copy_also_copy_files()

    assert cached.exists()


def test_also_copy_overlapping_a_source_path_keeps_mutmut_files(project):
    project.also_copy = [Path("src/")]
    Path("src").mkdir()
    Path("src/mod.py").write_text("x = 1\n")
    generated = Path("mutants/src/mod.py.meta")
    generated.parent.mkdir(parents=True)
    generated.write_text("{}")

    copy_also_copy_files()

    assert generated.exists()


def test_deleted_source_file_is_removed_from_mutants(project):
    Path("src/pkg").mkdir(parents=True)
    Path("src/a.py").write_text("x = 1\n")
    Path("src/b.py").write_text("y = 2\n")
    Path("src/pkg/c.py").write_text("z = 3\n")
    copy_src_dir()
    for name in ["a.py.meta", "b.py.meta", "b.py.spans", "pkg/c.py.meta"]:
        Path("mutants/src", name).write_text("{}")

    Path("src/b.py").unlink()
    Path("src/pkg/c.py").unlink()
    Path("src/pkg").rmdir()
    copy_src_dir()

    assert sorted(p.name for p in Path("mutants/src").iterdir()) == ["a.py", "a.py.meta"]


def set_mtime(path, seconds_after_now):
    timestamp = time.time() + seconds_after_now
    os.utime(path, (timestamp, timestamp))


def test_changed_source_file_is_copied_again(project):
    """Coverage for mutate_only_covered_lines is measured on the copy, so it must not be old mutated code."""
    Path("src").mkdir()
    Path("src/mod.py").write_text("x = 1\n")
    Path("src/data.json").write_text("[1]")
    copy_src_dir()
    Path("mutants/src/mod.py").write_text("mutated code of x = 1\n")

    Path("src/mod.py").write_text("x = 2\n")
    Path("src/data.json").write_text("[2]")
    set_mtime("src/mod.py", 10)
    set_mtime("src/data.json", 10)
    copy_src_dir()

    assert Path("mutants/src/mod.py").read_text() == "x = 2\n"
    assert Path("mutants/src/data.json").read_text() == "[2]"
    # as old as the source: the mark of a file that is not mutated yet
    assert os.path.getmtime("mutants/src/mod.py") == os.path.getmtime("src/mod.py")


def test_copy_newer_than_its_source_is_kept(project):
    """A file with mutants is newer than its source, and is only made again when the source changes."""
    Path("src").mkdir()
    Path("src/mod.py").write_text("x = 1\n")
    Path("src/data.json").write_text("[1]")
    copy_src_dir()
    Path("mutants/src/mod.py").write_text("mutated code of x = 1\n")
    set_mtime("mutants/src/mod.py", 10)
    source = Path("src/mod.py")
    index = SourceIndex.load()
    index.set(source, SourceVersion(digest_of_source(source.read_bytes()), stat_of_source(source)))
    index.save()
    Path("mutants/src/data.json").write_text("written by a test")

    copy_src_dir()

    assert Path("mutants/src/mod.py").read_text() == "mutated code of x = 1\n"
    assert Path("mutants/src/data.json").read_text() == "written by a test"


@pytest.mark.parametrize("seconds", [0, -10])
def test_changed_data_file_that_is_not_newer_than_its_copy_is_copied_again(project, seconds):
    Path("src").mkdir()
    Path("src/data.json").write_text("[1]")
    copy_src_dir()

    Path("src/data.json").write_text("[2]")
    mtime = os.stat("mutants/src/data.json").st_mtime_ns + seconds * 10**9
    os.utime("src/data.json", ns=(mtime, mtime))
    copy_src_dir()

    assert Path("mutants/src/data.json").read_text() == "[2]"

    # Only once: a checkout can write the same content to a new file.
    Path("mutants/src/data.json").write_text("written by a test")
    shutil.copy2("src/data.json", "new.json")
    os.replace("new.json", "src/data.json")
    copy_src_dir()

    assert Path("mutants/src/data.json").read_text() == "written by a test"


def test_digest_of_a_file_is_the_digest_of_its_content(tmp_path):
    content = bytes(2**20) + b"more than one block"
    (tmp_path / "data").write_bytes(content)

    assert digest_of_file(tmp_path / "data") == digest_of_source(content)


def test_changed_data_file_is_copied_again_when_the_mutants_directory_is_a_link(project, tmp_path_factory):
    Path("src").mkdir()
    Path("src/data.json").write_text("[1]")
    Path("mutants").rmdir()
    try:
        Path("mutants").symlink_to(tmp_path_factory.mktemp("elsewhere"))
    except OSError:
        pytest.skip("creating symlinks is not allowed here")
    copy_src_dir()

    Path("src/data.json").write_text("[2]")
    set_mtime("src/data.json", -10)
    copy_src_dir()

    assert Path("mutants/src/data.json").read_text() == "[2]"


def test_touched_data_file_replaces_what_a_test_wrote_to_the_copy(project):
    Path("src").mkdir()
    Path("src/data.json").write_text("[1]")
    copy_src_dir()
    Path("mutants/src/data.json").write_text("written by a test")

    set_mtime("src/data.json", 10)
    copy_src_dir()

    assert Path("mutants/src/data.json").read_text() == "[1]"


@pytest.mark.parametrize("link", [os.symlink, os.link])
def test_new_copy_of_a_data_file_replaces_a_link_that_a_test_left(project, link):
    Path("src").mkdir()
    Path("src/data.json").write_text("[1]")
    copy_src_dir()
    Path("mutants/src/data.json").unlink()
    Path("other.json").write_text("not to be changed")
    set_mtime("other.json", 10)
    try:
        link(Path("other.json").resolve(), "mutants/src/data.json")
    except OSError:
        pytest.skip("creating links is not allowed here")

    Path("src/data.json").write_text("[2]")
    copy_src_dir()

    assert Path("mutants/src/data.json").read_text() == "[2]"
    assert Path("other.json").read_text() == "not to be changed"


def test_file_behind_a_directory_link_in_the_mutants_directory_is_left_alone(project, tmp_path_factory):
    other = tmp_path_factory.mktemp("other") / "data.json"
    other.write_text("not to be changed")
    set_mtime(other, 10)
    Path("src/data").mkdir(parents=True)
    Path("src/data/data.json").write_text("[1]")
    Path("mutants/src").mkdir()
    try:
        Path("mutants/src/data").symlink_to(other.parent, target_is_directory=True)
    except OSError:
        pytest.skip("creating symlinks is not allowed here")

    copy_src_dir()

    assert other.read_text() == "not to be changed"


def test_directory_that_became_a_data_file_is_replaced(project):
    Path("src/data").mkdir(parents=True)
    Path("src/data/1.json").write_text("[1]")
    copy_src_dir()

    shutil.rmtree("src/data")
    Path("src/data").write_text("[2]")
    copy_src_dir()
    assert Path("mutants/src/data").read_text() == "[2]"


def test_changed_data_file_replaces_a_link_to_a_directory(project, tmp_path_factory):
    source = Path("src/data")
    source.parent.mkdir()
    source.write_text("old")
    copy_src_dir()
    target = Path("mutants/src/data")
    target.unlink()
    other = tmp_path_factory.mktemp("other")
    (other / "data").write_text("keep")
    try:
        target.symlink_to(other, target_is_directory=True)
    except OSError:
        pytest.skip("creating symlinks is not allowed here")

    source.write_text("new")
    set_mtime(source, -10)
    copy_src_dir()
    assert (other / "data").read_text() == "keep"
    assert target.read_text() == "new"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes on this platform")
def test_an_indexed_file_replaced_by_a_pipe_is_not_read(project, monkeypatch):
    source = Path("src/data")
    source.parent.mkdir()
    source.write_text("original")
    copy_src_dir()
    source.unlink()
    os.mkfifo(source)
    set_mtime(source, -10)

    def fail_if_read(path):
        pytest.fail(f"tried to read {path}")

    monkeypatch.setattr(mutmut.mutation.source_index, "digest_of_file", fail_if_read)
    monkeypatch.setattr(mutmut.utils.file_utils, "digest_of_file", fail_if_read)
    copy_src_dir()


def test_data_file_in_an_absolute_source_path_is_left_alone(project, tmp_path_factory):
    """Joined to the mutants directory, an absolute path is still the path of the source file."""
    data = tmp_path_factory.mktemp("outside") / "data.json"
    data.write_text("[1]")
    project.source_paths = [data.parent]

    copy_src_dir()

    assert data.read_text() == "[1]"


@pytest.fixture
def shared(project, tmp_path_factory):
    """A source path like "../shared". Joined to the mutants directory, it is a directory of the project itself."""
    path = Path("..", tmp_path_factory.mktemp("shared").name)
    (path / "data.json").write_text("[1]")
    project.source_paths = [path]
    return path


def test_newer_file_of_the_project_itself_is_left_alone(shared):
    Path(shared.name).mkdir()
    Path(shared.name, "data.json").write_text("not to be changed")
    set_mtime(Path(shared.name, "data.json"), 10)

    copy_src_dir()

    assert Path(shared.name, "data.json").read_text() == "not to be changed"


def test_read_only_file_of_the_project_itself_is_not_deleted(shared, monkeypatch):
    def refuse(source, target):
        raise PermissionError(target)

    Path(shared.name).mkdir()
    Path(shared.name, "data.json").write_text("not to be changed")
    set_mtime(Path(shared.name, "data.json"), -10)

    with monkeypatch.context() as patch, pytest.raises(PermissionError):
        patch.setattr(mutmut.utils.file_utils, "_copy_file", refuse)
        copy_src_dir()

    assert Path(shared.name, "data.json").read_text() == "not to be changed"


@pytest.mark.parametrize("restored", [False, True])
def test_data_file_is_copied_again_after_a_run_that_stopped_while_copying_it(project, monkeypatch, restored):
    def stop_halfway(source, target):
        target.write_text("[")
        raise KeyboardInterrupt

    Path("src").mkdir()
    Path("src/data.json").write_text("[1]")
    copy_src_dir()
    os.replace("src/data.json", "backup.json")
    Path("src/data.json").write_text("[2]")
    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(mutmut.utils.file_utils, "_copy_file", stop_halfway)
        copy_src_dir()

    if restored:
        os.replace("backup.json", "src/data.json")
    copy_src_dir()

    assert Path("mutants/src/data.json").read_text() == ("[1]" if restored else "[2]")


def test_data_file_that_changes_while_it_is_copied_is_copied_again(project, monkeypatch):
    def copy_and_edit(source, target):
        # The original has the same contents before and after the copy.
        source.write_text("[2]")
        shutil.copy2(source, target)
        source.write_text("[1]")
        mtime = target.stat().st_mtime_ns
        os.utime(source, ns=(mtime, mtime))

    project.check_only_ctime = True
    Path("src").mkdir()
    Path("src/data.json").write_text("[1]")
    with monkeypatch.context() as patch:
        patch.setattr(mutmut.utils.file_utils, "_copy_file", copy_and_edit)
        copy_src_dir()

    target = Path("mutants/src/data.json")
    assert target.read_text() == "[2]"
    copy_src_dir()

    assert target.read_text() == "[1]"


def test_python_copy_as_old_as_its_source_is_copied_again(project):
    """On a file system with a coarse clock, mutated code can be as old as its source."""
    Path("src").mkdir()
    Path("src/mod.py").write_text("x = 1\n")
    copy_src_dir()
    mtime = os.path.getmtime("src/mod.py")
    Path("mutants/src/mod.py").write_text("mutated code of x = 1\n")
    os.utime("mutants/src/mod.py", (mtime, mtime))

    copy_src_dir()

    assert Path("mutants/src/mod.py").read_text() == "x = 1\n"


def test_project_root_as_source_path_is_not_pruned(project):
    project.source_paths = [Path(".")]
    Path("mutants/mutmut-stats.json").write_text("{}")

    copy_src_dir()

    assert Path("mutants/mutmut-stats.json").exists()


def make_dangling_symlink(path):
    try:
        Path(path).symlink_to("missing-target")
    except OSError:
        pytest.skip("creating symlinks is not allowed here")


def test_dangling_symlink_in_also_copy_is_copied(project):
    Path("tests/fixtures").mkdir()
    make_dangling_symlink("tests/fixtures/broken-link")

    copy_also_copy_files()
    copy_also_copy_files()

    assert os.readlink("mutants/tests/fixtures/broken-link") == "missing-target"


def test_dangling_symlink_in_source_path_is_copied(project):
    Path("src").mkdir()
    Path("src/mod.py").write_text("x = 1\n")
    make_dangling_symlink("src/broken-link")

    copy_src_dir()

    assert os.readlink("mutants/src/broken-link") == "missing-target"
    assert Path("mutants/src/mod.py").read_text() == "x = 1\n"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes on this platform")
def test_named_pipe_is_not_copied(project):
    """A socket or a named pipe in the project, e.g. of a running service, cannot be copied like a file."""
    Path("src").mkdir()
    Path("src/mod.py").write_text("x = 1\n")
    os.mkfifo("src/pipe")
    Path("tests/test_mod.py").write_text("")
    os.mkfifo("tests/pipe")

    copy_src_dir()
    copy_also_copy_files()

    assert Path("mutants/src/mod.py").exists()
    assert Path("mutants/tests/test_mod.py").exists()
    assert not os.path.lexists("mutants/src/pipe")
    assert not os.path.lexists("mutants/tests/pipe")


def test_copy_outside_mutants_dir_is_not_pruned(tmp_path, monkeypatch):
    """`../shared` is copied to `mutants/../shared`, which is in the project, not in mutants/.

    The files there that are not in `../shared` are the project's own, so none may be removed."""
    project_dir = tmp_path / "project"
    (project_dir / "mutants").mkdir(parents=True)
    (tmp_path / "shared").mkdir()
    (tmp_path / "shared" / "helper.py").write_text("x = 1\n")
    (project_dir / "shared").mkdir()
    own_file = project_dir / "shared" / "own.py"
    own_file.write_text("y = 2\n")
    monkeypatch.chdir(project_dir)
    cfg = SimpleNamespace(
        also_copy=[Path("../shared")],
        source_paths=[Path("src")],
        check_only_ctime=False,
        mutate_only_covered_lines=False,
    )
    monkeypatch.setattr(mutmut.utils.file_utils, "config", lambda: cfg)
    monkeypatch.setattr(mutmut.mutation.source_index, "config", lambda: cfg)
    monkeypatch.setattr(mutmut.utils.file_utils, "get_mutants_dir", lambda: Path("mutants"))

    copy_also_copy_files()

    assert own_file.read_text() == "y = 2\n"
    assert (project_dir / "shared" / "helper.py").exists()


def _record_source_index(source: Path, *, generation_fingerprint: str | None = "test-fp") -> None:
    index = SourceIndex.load()
    index.set(
        source,
        SourceVersion(digest_of_source(source.read_bytes()), stat_of_source(source)),
        generation_fingerprint=generation_fingerprint,
    )
    index.save()


@pytest.mark.parametrize("seconds_after_copy", [0, 10], ids=["equal_mtime", "newer_source"])
def test_python_copy_with_matching_digest_is_reused(project, seconds_after_copy):
    Path("src").mkdir()
    source = Path("src/mod.py")
    source.write_text("x = 1\n")
    copy_src_dir()
    target = Path("mutants/src/mod.py")
    target.write_text("mutated code of x = 1\n")
    _record_source_index(source)
    target_mtime = os.path.getmtime(target)
    os.utime(source, (target_mtime + seconds_after_copy, target_mtime + seconds_after_copy))

    reusable = copy_src_dir()

    assert reusable == {source}
    assert target.read_text() == "mutated code of x = 1\n"


@pytest.mark.parametrize("seconds_after_copy", [-10, 0, 10], ids=["older_source", "equal_mtime", "newer_source"])
def test_mismatched_generation_fingerprint_recopies_python_source(project, seconds_after_copy):
    Path("src").mkdir()
    source = Path("src/mod.py")
    source.write_text("x = 1\n")
    copy_src_dir()
    target = Path("mutants/src/mod.py")
    target.write_text("mutated code of x = 1\n")
    target_mtime = os.path.getmtime(target)
    os.utime(source, (target_mtime + seconds_after_copy, target_mtime + seconds_after_copy))
    _record_source_index(source, generation_fingerprint="other-fp")

    reusable = copy_src_dir()

    reloaded = SourceIndex.load()
    assert reusable == set()
    assert target.read_text() == "x = 1\n"
    assert str(source) not in reloaded.version_by_source
    assert str(source) not in reloaded.generation_fingerprint_by_source


@pytest.mark.parametrize("seconds_after_copy", [0, 10], ids=["equal_mtime", "newer_source"])
def test_missing_generation_fingerprint_recopies_non_older_python_source(project, seconds_after_copy):
    Path("src").mkdir()
    source = Path("src/mod.py")
    source.write_text("x = 1\n")
    copy_src_dir()
    target = Path("mutants/src/mod.py")
    target.write_text("mutated code of x = 1\n")
    _record_source_index(source, generation_fingerprint=None)
    assert "generation_fingerprints" not in json.loads(Path("mutants/mutmut-sources.json").read_text())
    target_mtime = os.path.getmtime(target)
    os.utime(source, (target_mtime + seconds_after_copy, target_mtime + seconds_after_copy))

    reusable = copy_src_dir()

    assert reusable == set()
    assert target.read_text() == "x = 1\n"
    assert str(source) not in SourceIndex.load().version_by_source


def test_missing_generation_fingerprint_keeps_older_matching_python_source(project):
    Path("src").mkdir()
    source = Path("src/mod.py")
    source.write_text("x = 1\n")
    copy_src_dir()
    target = Path("mutants/src/mod.py")
    target.write_text("mutated code of x = 1\n")
    target_mtime = os.path.getmtime(target)
    os.utime(source, (target_mtime - 10, target_mtime - 10))
    _record_source_index(source, generation_fingerprint=None)

    reusable = copy_src_dir()

    reloaded = SourceIndex.load()
    assert reusable == {source}
    assert target.read_text() == "mutated code of x = 1\n"
    assert str(source) in reloaded.version_by_source
    assert reloaded.generation_fingerprint(source) is None


@pytest.mark.parametrize(
    "raw_fps",
    ["corrupt", {"src/mod.py": 123, "src/orphan.py": "test-fp"}],
    ids=["non_dict", "invalid_and_orphan_entries"],
)
def test_corrupt_generation_fingerprints_are_ignored_and_fall_back_to_mtime(project, raw_fps):
    Path("src").mkdir()
    source = Path("src/mod.py")
    source.write_text("x = 1\n")
    copy_src_dir()
    target = Path("mutants/src/mod.py")
    target.write_text("mutated code of x = 1\n")
    index_path = Path("mutants/mutmut-sources.json")
    payload = {
        "version": SourceIndex.format_version,
        "mutmut_version": mutmut.__version__,
        "sources": {str(source): [digest_of_source(source.read_bytes()), list(stat_of_source(source))]},
        "generation_fingerprints": raw_fps,
    }
    index_path.write_text(json.dumps(payload))
    loaded = SourceIndex.load()
    assert str(source) in loaded.version_by_source
    assert loaded.generation_fingerprint_by_source == {}

    target_mtime = os.path.getmtime(target)
    os.utime(source, (target_mtime + 10, target_mtime + 10))
    reusable = copy_src_dir()
    assert reusable == set()
    assert target.read_text() == "x = 1\n"


@pytest.mark.parametrize("recorded_fp", ["test-fp", None], ids=["with_fingerprint", "without_fingerprint"])
def test_is_unchanged_preserves_generation_fingerprint_and_does_not_fabricate_one(project, recorded_fp):
    Path("src").mkdir()
    source = Path("src/mod.py")
    source.write_text("x = 1\n")
    _record_source_index(source, generation_fingerprint=recorded_fp)
    initial_stat = stat_of_source(source)
    set_mtime(source, 10)
    updated_stat = stat_of_source(source)
    assert updated_stat != initial_stat

    index = SourceIndex.load()
    assert index.is_unchanged(source) is True
    index.save()

    reloaded = SourceIndex.load()
    assert reloaded.version_by_source[str(source)].stat == updated_stat
    assert reloaded.generation_fingerprint(source) == recorded_fp
    raw = json.loads(Path("mutants/mutmut-sources.json").read_text())
    if recorded_fp is None:
        assert "generation_fingerprints" not in raw
    else:
        assert raw["generation_fingerprints"] == {str(source): recorded_fp}


@pytest.mark.parametrize("seconds_after_copy", [0, 10], ids=["equal_mtime", "newer_source"])
def test_mutate_only_covered_lines_recopies_non_older_python_source(project, seconds_after_copy):
    project.mutate_only_covered_lines = True
    Path("src").mkdir()
    source = Path("src/mod.py")
    source.write_text("x = 1\n")
    copy_src_dir()
    target = Path("mutants/src/mod.py")
    target.write_text("mutated code of x = 1\n")
    _record_source_index(source)
    target_mtime = os.path.getmtime(target)
    os.utime(source, (target_mtime + seconds_after_copy, target_mtime + seconds_after_copy))

    reusable = copy_src_dir()

    assert reusable == set()
    assert target.read_text() == "x = 1\n"
    assert str(source) not in SourceIndex.load().version_by_source


@pytest.mark.parametrize("also_copy", [[Path("src/")], [Path("src/mod.py")]], ids=["directory", "single_file"])
def test_also_copy_overlapping_source_forgets_index_and_drops_from_reusable(project, also_copy):
    project.also_copy = also_copy
    Path("src").mkdir()
    source = Path("src/mod.py")
    source.write_text("x = 1\n")
    copy_src_dir()
    Path("mutants/src/mod.py").write_text("mutated code of x = 1\n")
    _record_source_index(source)
    reusable = copy_src_dir()
    assert reusable == {source}

    copy_also_copy_files(reusable=reusable)

    assert source not in reusable
    assert str(source) not in SourceIndex.load().version_by_source
    assert Path("mutants/src/mod.py").read_text() == "x = 1\n"


@pytest.mark.parametrize(
    "source_path",
    [Path("src/../src/pkg/mod.py"), Path("src/pkg/../pkg/mod.py")],
    ids=["parent_src", "parent_pkg"],
)
def test_also_copy_overlapping_dotdot_source_forgets_index_and_drops_from_reusable(project, source_path):
    project.source_paths = [source_path]
    project.also_copy = [Path("src/pkg/mod.py")]
    target_dir = Path("src/pkg")
    target_dir.mkdir(parents=True)
    real_source = target_dir / "mod.py"
    real_source.write_text("x = 1\n")
    copy_src_dir()
    Path("mutants/src/pkg/mod.py").write_text("mutated code of x = 1\n")
    _record_source_index(source_path)
    reusable = copy_src_dir()
    assert reusable == {source_path}

    copy_also_copy_files(reusable=reusable)

    assert source_path not in reusable
    assert str(source_path) not in SourceIndex.load().version_by_source
    assert Path("mutants/src/pkg/mod.py").read_text() == "x = 1\n"


@pytest.mark.skipif(os.name != "nt", reason="Windows case-insensitive path matching")
@pytest.mark.parametrize(
    "also_copy", [[Path("src/pkg/MOD.py")], [Path("src/pkg/mod.PY")]], ids=["upper_stem", "upper_ext"]
)
def test_also_copy_overlapping_source_different_case_windows(project, also_copy):
    project.source_paths = [Path("src/pkg")]
    project.also_copy = also_copy
    Path("src/pkg").mkdir(parents=True)
    source = Path("src/pkg/mod.py")
    source.write_text("x = 1\n")
    copy_src_dir()
    Path("mutants/src/pkg/mod.py").write_text("mutated code of x = 1\n")
    _record_source_index(source)
    reusable = copy_src_dir()
    assert reusable == {source}

    copy_also_copy_files(reusable=reusable)

    assert reusable == set()
    assert str(source) not in SourceIndex.load().version_by_source
    assert Path("mutants/src/pkg/mod.py").read_text() == "x = 1\n"


def test_copy_src_dir_dotdot_alias_forgets_previous_index_key(project):
    Path("src/pkg").mkdir(parents=True)
    canonical = Path("src/pkg/mod.py")
    alias = Path("src/../src/pkg/mod.py")
    canonical.write_text("x = 1\n")
    project.source_paths = [canonical]
    copy_src_dir()
    Path("mutants/src/pkg/mod.py").write_text("mutated code of x = 1\n")
    _record_source_index(canonical)

    project.source_paths = [alias]
    reusable = copy_src_dir()

    reloaded = SourceIndex.load()
    assert reusable == set()
    assert reloaded.version_by_source == {}
    assert reloaded.generation_fingerprint_by_source == {}
    assert Path("mutants/src/pkg/mod.py").read_text() == "x = 1\n"


@pytest.mark.skipif(os.name != "nt", reason="Windows case-insensitive path matching")
def test_copy_src_dir_case_alias_forgets_previous_index_key_windows(project):
    Path("src/pkg").mkdir(parents=True)
    canonical = Path("src/pkg/mod.py")
    alias = Path("SRC/pkg/mod.py")
    canonical.write_text("x = 1\n")
    project.source_paths = [canonical]
    copy_src_dir()
    Path("mutants/src/pkg/mod.py").write_text("mutated code of x = 1\n")
    _record_source_index(canonical)

    project.source_paths = [alias]
    reusable = copy_src_dir()

    reloaded = SourceIndex.load()
    assert reusable == set()
    assert reloaded.version_by_source == {}
    assert reloaded.generation_fingerprint_by_source == {}
    assert Path("mutants/src/pkg/mod.py").read_text() == "x = 1\n"


def test_copy_src_dir_duplicate_dotdot_alias_drops_matching_entry_from_reusable(project):
    Path("src/pkg").mkdir(parents=True)
    canonical = Path("src/pkg/mod.py")
    alias = Path("src/../src/pkg/mod.py")
    canonical.write_text("x = 1\n")
    project.source_paths = [canonical]
    copy_src_dir()
    Path("mutants/src/pkg/mod.py").write_text("mutated code of x = 1\n")
    _record_source_index(canonical)

    project.source_paths = [canonical, alias]
    reusable = copy_src_dir()

    assert reusable == set()
    assert SourceIndex.load().version_by_source == {}
    assert Path("mutants/src/pkg/mod.py").read_text() == "x = 1\n"


@pytest.mark.skipif(os.name != "nt", reason="Windows case-insensitive path matching")
def test_copy_src_dir_duplicate_case_alias_drops_matching_entry_from_reusable_windows(project):
    Path("src/pkg").mkdir(parents=True)
    canonical = Path("src/pkg/mod.py")
    alias = Path("SRC/pkg/mod.py")
    canonical.write_text("x = 1\n")
    project.source_paths = [canonical]
    copy_src_dir()
    Path("mutants/src/pkg/mod.py").write_text("mutated code of x = 1\n")
    _record_source_index(canonical)

    project.source_paths = [canonical, alias]
    reusable = copy_src_dir()

    assert reusable == set()
    assert SourceIndex.load().version_by_source == {}
    assert Path("mutants/src/pkg/mod.py").read_text() == "x = 1\n"


@pytest.mark.parametrize(
    "meta_content",
    [
        None,
        "{",
        '{"exit_code_by_key": {"x": []}, "durations_by_key": {}, "estimated_durations_by_key": {}}',
    ],
    ids=["missing", "truncated", "invalid_structure"],
)
def test_mutate_only_covered_lines_recopies_when_meta_unusable(project, meta_content):
    project.mutate_only_covered_lines = True
    Path("src").mkdir()
    source = Path("src/mod.py")
    source.write_text("x = 1\n")
    copy_src_dir()
    target = Path("mutants/src/mod.py")
    target.write_text("mutated code of x = 1\n")
    set_mtime(target, 10)
    _record_source_index(source)
    meta_path = Path("mutants/src/mod.py.meta")
    if meta_content is None:
        assert not meta_path.exists()
    else:
        meta_path.write_text(meta_content)

    reusable = copy_src_dir()

    assert reusable == set()
    assert target.read_text() == "x = 1\n"
    assert str(source) not in SourceIndex.load().version_by_source


@pytest.mark.parametrize("first_is_canonical", [True, False], ids=["canonical_first", "alias_first"])
def test_partition_source_files_prefers_path_without_dotdot(project, first_is_canonical):
    project.should_mutate = lambda _path: True
    Path("src/pkg").mkdir(parents=True)
    canonical = Path("src/pkg/alpha.py")
    alias = Path("src/pkg/../pkg/alpha.py")
    canonical.write_text("def alpha():\n    return 1\n")
    paths = [canonical, alias] if first_is_canonical else [alias, canonical]
    project.source_paths = paths

    mutatable, ignored = partition_source_files(paths)

    assert mutatable == [canonical]
    assert ignored == []
    assert list(walk_mutatable_files()) == [canonical]


@pytest.mark.skipif(os.name != "nt", reason="Windows case-insensitive path matching")
@pytest.mark.parametrize("first_is_canonical", [True, False], ids=["canonical_first", "alias_first"])
def test_partition_source_files_prefers_disk_case_windows(project, first_is_canonical):
    project.should_mutate = lambda _path: True
    Path("src/pkg").mkdir(parents=True)
    canonical = Path("src/pkg/alpha.py")
    alias = Path("src/PKG/alpha.py")
    canonical.write_text("def alpha():\n    return 1\n")
    paths = [canonical, alias] if first_is_canonical else [alias, canonical]
    project.source_paths = paths

    mutatable, ignored = partition_source_files(paths)

    assert mutatable == [canonical]
    assert ignored == []
    assert list(walk_mutatable_files()) == [canonical]


@pytest.mark.parametrize("first_is_canonical", [True, False], ids=["canonical_first", "alias_first"])
def test_partition_source_files_ignores_target_when_any_alias_ignored(project, first_is_canonical):
    Path("src/pkg").mkdir(parents=True)
    canonical = Path("src/pkg/alpha.py")
    alias = Path("src/pkg/../pkg/alpha.py")
    canonical.write_text("def alpha():\n    return 1\n")
    paths = [canonical, alias] if first_is_canonical else [alias, canonical]
    project.source_paths = paths
    project.should_mutate = lambda path: ".." not in path.parts

    mutatable, ignored = partition_source_files(paths)

    assert mutatable == []
    assert ignored == [alias]
    assert list(walk_mutatable_files()) == []


@pytest.mark.skipif(os.name != "nt", reason="Windows case-insensitive path matching")
@pytest.mark.parametrize("first_is_canonical", [True, False], ids=["canonical_first", "alias_first"])
def test_partition_source_files_ignores_target_when_case_alias_ignored_windows(project, first_is_canonical):
    Path("src/pkg").mkdir(parents=True)
    canonical = Path("src/pkg/alpha.py")
    alias = Path("src/PKG/alpha.py")
    canonical.write_text("def alpha():\n    return 1\n")
    paths = [canonical, alias] if first_is_canonical else [alias, canonical]
    project.source_paths = paths
    project.should_mutate = lambda path: "PKG" not in path.parts

    mutatable, ignored = partition_source_files(paths)

    assert mutatable == []
    assert ignored == [alias]
    assert list(walk_mutatable_files()) == []


@pytest.mark.skipif(os.name != "nt", reason="Windows case-insensitive path matching")
def test_partition_source_files_tie_keeps_first_entry_windows(project):
    project.should_mutate = lambda _path: True
    Path("src/pkg").mkdir(parents=True)
    canonical = Path("src/pkg/alpha.py")
    canonical.write_text("def alpha():\n    return 1\n")
    first = Path("src/PKG/alpha.py")
    second = Path("src/pkg/ALPHA.py")

    mutatable, ignored = partition_source_files([first, second])

    assert mutatable == [first]
    assert ignored == []


@pytest.mark.parametrize(
    "source_paths",
    [[Path("src/link/mod.py")], [Path("src/link")]],
    ids=["file_in_symlink_dir", "symlink_dir"],
)
def test_also_copy_overlapping_symlinked_dir_forgets_index_and_drops_from_reusable(project, source_paths):
    Path("real_pkg").mkdir()
    Path("real_pkg/mod.py").write_text("x = 1\n")
    Path("src").mkdir()
    try:
        Path("src/link").symlink_to(Path("../real_pkg"), target_is_directory=True)
    except OSError:
        pytest.skip("creating symlinks is not allowed here")

    project.source_paths = source_paths
    project.also_copy = [Path("src")]
    source = Path("src/link/mod.py")
    target = Path("mutants/src/link/mod.py")

    copy_src_dir()
    target.write_text("mutated code of x = 1\n")
    _record_source_index(source)

    reusable = copy_src_dir()
    assert reusable == {source}

    copy_also_copy_files(reusable=reusable)

    assert source not in reusable
    assert str(source) not in SourceIndex.load().version_by_source
    assert target.read_text() == "x = 1\n"


def test_also_copy_python_targets_follows_dir_symlinks_and_handles_dag(project, monkeypatch):
    class _FakeDirEntry:
        def __init__(self, name: str, *, is_dir: bool, is_symlink: bool = False) -> None:
            self.name = name
            self._is_dir = is_dir
            self._is_symlink = is_symlink

        def is_dir(self, *, follow_symlinks: bool = True) -> bool:
            if not follow_symlinks and self._is_symlink:
                return False
            return self._is_dir

    Path("src").mkdir()
    real_realpath = os.path.realpath
    real_scandir = os.scandir

    realpath_map = {
        Path("src"): str(Path("fake/src")),
        Path("src/link1"): str(Path("fake/real_shared")),
        Path("src/link2"): str(Path("fake/real_shared")),
        Path("src/pkg.py"): str(Path("fake/src/pkg.py")),
    }
    entries_by_dir = {
        Path("src"): [
            _FakeDirEntry("link1", is_dir=True, is_symlink=True),
            _FakeDirEntry("link2", is_dir=True, is_symlink=True),
            _FakeDirEntry("pkg.py", is_dir=True, is_symlink=False),
            _FakeDirEntry("notes.txt", is_dir=False),
        ],
        Path("src/link1"): [
            _FakeDirEntry("mod.py", is_dir=False),
            _FakeDirEntry("data.json", is_dir=False),
        ],
        Path("src/link2"): [
            _FakeDirEntry("mod.py", is_dir=False),
            _FakeDirEntry("data.json", is_dir=False),
        ],
        Path("src/pkg.py"): [
            _FakeDirEntry("sub.py", is_dir=False),
        ],
    }

    def fake_realpath(path, *, strict=False):
        if isinstance(path, (str, Path)) and Path(path) in realpath_map:
            return realpath_map[Path(path)]
        return real_realpath(path, strict=strict)

    def fake_scandir(path="."):
        if isinstance(path, (str, Path)) and Path(path) in entries_by_dir:
            return nullcontext(entries_by_dir[Path(path)])
        return real_scandir(path)

    monkeypatch.setattr(os.path, "realpath", fake_realpath)
    monkeypatch.setattr(os, "scandir", fake_scandir)

    dst = Path("mutants/src")
    targets = _also_copy_python_targets(Path("src"), dst)

    assert set(targets) == {
        target_path_identity(dst / "link1" / "mod.py"),
        target_path_identity(dst / "link2" / "mod.py"),
        target_path_identity(dst / "pkg.py" / "sub.py"),
    }
    assert len(targets) == 3


def test_also_copy_symlink_cycle_raises_before_overwriting_mutants_or_index(project, monkeypatch):
    Path("src/loop").mkdir(parents=True)
    source = Path("src/loop/mod.py")
    source.write_text("x = 1\n")
    project.source_paths = [source]
    project.also_copy = [Path("src")]

    copy_src_dir()
    target = Path("mutants/src/loop/mod.py")
    target.write_text("mutated code of x = 1\n")
    _record_source_index(source)
    reusable = copy_src_dir()
    assert reusable == {source}

    real_realpath = os.path.realpath
    copytree_calls = 0

    def fake_realpath(path, *, strict=False):
        if isinstance(path, (str, Path)) and Path(path) == Path("src/loop"):
            return real_realpath(Path("src"), strict=strict)
        return real_realpath(path, strict=strict)

    def fake_copytree(*args, **kwargs):
        nonlocal copytree_calls
        copytree_calls += 1

    monkeypatch.setattr(os.path, "realpath", fake_realpath)
    monkeypatch.setattr(shutil, "copytree", fake_copytree)

    with pytest.raises(ValueError, match="Symlink cycle"):
        copy_also_copy_files(reusable=reusable)

    assert copytree_calls == 0
    assert target.read_text() == "mutated code of x = 1\n"
    assert str(source) in SourceIndex.load().version_by_source
    assert reusable == {source}


def test_also_copy_scan_permission_error_raises_before_overwriting_mutants_or_index(project, monkeypatch):
    Path("src").mkdir()
    source = Path("src/mod.py")
    source.write_text("x = 1\n")
    project.source_paths = [source]
    project.also_copy = [Path("src")]

    copy_src_dir()
    target = Path("mutants/src/mod.py")
    target.write_text("mutated code of x = 1\n")
    _record_source_index(source)
    reusable = copy_src_dir()
    assert reusable == {source}

    real_scandir = os.scandir
    copytree_calls = 0

    def fake_scandir(path="."):
        if isinstance(path, (str, Path)) and Path(path) == Path("src"):
            raise PermissionError("access denied")
        return real_scandir(path)

    def fake_copytree(*args, **kwargs):
        nonlocal copytree_calls
        copytree_calls += 1

    monkeypatch.setattr(os, "scandir", fake_scandir)
    monkeypatch.setattr(shutil, "copytree", fake_copytree)

    with pytest.raises(PermissionError, match="access denied"):
        copy_also_copy_files(reusable=reusable)

    assert copytree_calls == 0
    assert target.read_text() == "mutated code of x = 1\n"
    assert str(source) in SourceIndex.load().version_by_source
    assert reusable == {source}


@pytest.mark.parametrize(
    "recorded_fp, copy_again, expected_verdicts, expected_in_index",
    [
        ("other-fp", False, {None}, False),
        (None, False, {0, 1}, False),
        ("test-fp", True, {0, 1}, False),
        ("test-fp", False, {0, 1}, True),
    ],
    ids=["mismatched_fp", "missing_fp", "matching_fp_forced_recopy", "matching_fp_reused"],
)
def test_copy_src_dir_resets_meta_verdicts_only_for_mismatched_fingerprint(
    project, recorded_fp, copy_again, expected_verdicts, expected_in_index
):
    Path("src").mkdir()
    source = Path("src/mod.py")
    source.write_text("def foo():\n    return 1 + 2\n")
    copy_src_dir()
    target = Path("mutants/src/mod.py")
    target.write_text("mutated code of x = 1\n")
    target_mtime = os.path.getmtime(target)
    os.utime(source, (target_mtime + 10, target_mtime + 10))
    _record_source_index(source, generation_fingerprint=recorded_fp)

    meta = SourceFileMutationData(path=source)
    meta.exit_code_by_key = {"src.mod.x_foo__mutmut_1": 1, "src.mod.x_foo__mutmut_2": 0}
    meta.save()

    copy_src_dir(copy_python_files_again=copy_again)

    reloaded_index = SourceIndex.load()
    reloaded_meta = SourceFileMutationData(path=source)
    assert reloaded_meta.load() is True
    assert (str(source) in reloaded_index.version_by_source) is expected_in_index
    assert set(reloaded_meta.exit_code_by_key.values()) == expected_verdicts


def test_copy_src_dir_propagates_meta_permission_error_before_forgetting_index(project, monkeypatch):
    Path("src").mkdir()
    source = Path("src/mod.py")
    source.write_text("def foo():\n    return 1 + 2\n")
    copy_src_dir()
    target = Path("mutants/src/mod.py")
    target.write_text("mutated code of x = 1\n")
    target_mtime = os.path.getmtime(target)
    os.utime(source, (target_mtime + 10, target_mtime + 10))
    _record_source_index(source, generation_fingerprint="other-fp")

    meta = SourceFileMutationData(path=source)
    meta.exit_code_by_key = {"src.mod.x_foo__mutmut_1": 1, "src.mod.x_foo__mutmut_2": 0}
    meta.save()

    real_open = open
    failed_once = False
    meta_resolved = meta.meta_path.resolve()

    def fail_once_on_meta_open(file, *args, **kwargs):
        nonlocal failed_once
        if not failed_once and isinstance(file, (str, os.PathLike)) and Path(file).resolve() == meta_resolved:
            failed_once = True
            raise PermissionError("temporary meta access denied")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr("builtins.open", fail_once_on_meta_open)

    with pytest.raises(PermissionError, match="temporary meta access denied"):
        copy_src_dir()

    assert failed_once is True
    index_after_error = SourceIndex.load()
    assert str(source) in index_after_error.version_by_source
    assert index_after_error.generation_fingerprint(source) == "other-fp"
    assert target.read_text() == "mutated code of x = 1\n"

    copy_src_dir()

    index_after_retry = SourceIndex.load()
    assert str(source) not in index_after_retry.version_by_source
    assert index_after_retry.generation_fingerprint(source) is None
    assert target.read_text() == "def foo():\n    return 1 + 2\n"
    reloaded_meta = SourceFileMutationData(path=source)
    assert reloaded_meta.load() is True
    assert reloaded_meta.exit_code_by_key == {"src.mod.x_foo__mutmut_1": None, "src.mod.x_foo__mutmut_2": None}
