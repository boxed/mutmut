import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import mutmut.utils.file_utils
from mutmut.utils.file_utils import copy_also_copy_files
from mutmut.utils.file_utils import copy_src_dir
from mutmut.utils.file_utils import walk_source_files


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = SimpleNamespace(also_copy=[Path("tests/")], source_paths=[Path("src")])
    monkeypatch.setattr(mutmut.utils.file_utils, "config", lambda: cfg)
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
    Path("mutants/src/data.json").write_text("written by a test")

    copy_src_dir()

    assert Path("mutants/src/mod.py").read_text() == "mutated code of x = 1\n"
    assert Path("mutants/src/data.json").read_text() == "written by a test"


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


def test_module_inside_a_package_copies_the_rest_of_the_package(project):
    """source_paths naming one module must still leave a package that can be imported."""
    Path("src/pkg").mkdir(parents=True)
    Path("src/pkg/__init__.py").write_text("from pkg.calc import add\nfrom pkg.text import shout\n")
    Path("src/pkg/calc.py").write_text("def add(a, b):\n    return a + b\n")
    Path("src/pkg/text.py").write_text("def shout(s):\n    return s.upper()\n")
    project.source_paths = [Path("src/pkg/calc.py")]

    copy_src_dir()

    assert Path("mutants/src/pkg/calc.py").read_text() == Path("src/pkg/calc.py").read_text()
    assert Path("mutants/src/pkg/__init__.py").read_text() == Path("src/pkg/__init__.py").read_text()
    assert Path("mutants/src/pkg/text.py").read_text() == Path("src/pkg/text.py").read_text()
    assert list(walk_source_files()) == [Path("src/pkg/calc.py")]


def test_nested_package_module_copies_the_outer_package(project):
    Path("src/pkg/sub").mkdir(parents=True)
    Path("src/pkg/__init__.py").write_text("")
    Path("src/pkg/other.py").write_text("x = 1\n")
    Path("src/pkg/sub/__init__.py").write_text("")
    Path("src/pkg/sub/mod.py").write_text("y = 2\n")
    project.source_paths = [Path("src/pkg/sub/mod.py")]

    copy_src_dir()

    assert Path("mutants/src/pkg/__init__.py").exists()
    assert Path("mutants/src/pkg/other.py").read_text() == "x = 1\n"
    assert Path("mutants/src/pkg/sub/__init__.py").exists()
    assert Path("mutants/src/pkg/sub/mod.py").read_text() == "y = 2\n"
    assert list(walk_source_files()) == [Path("src/pkg/sub/mod.py")]


def test_file_that_is_not_in_a_package_is_copied_alone(project):
    Path("foo.py").write_text("x = 1\n")
    Path("bar.py").write_text("y = 2\n")
    Path("src/loose").mkdir(parents=True)
    Path("src/loose/calc.py").write_text("z = 3\n")
    Path("src/loose/text.py").write_text("w = 4\n")
    project.source_paths = [Path("foo.py")]

    copy_src_dir()

    assert Path("mutants/foo.py").read_text() == "x = 1\n"
    assert not Path("mutants/bar.py").exists()

    project.source_paths = [Path("src/loose/calc.py")]
    copy_src_dir()

    assert Path("mutants/src/loose/calc.py").read_text() == "z = 3\n"
    assert not Path("mutants/src/loose/text.py").exists()


def test_deleted_package_sibling_is_removed_from_mutants(project):
    Path("src/pkg").mkdir(parents=True)
    Path("src/pkg/__init__.py").write_text("")
    Path("src/pkg/calc.py").write_text("x = 1\n")
    Path("src/pkg/text.py").write_text("y = 2\n")
    project.source_paths = [Path("src/pkg/calc.py")]
    copy_src_dir()
    Path("mutants/src/pkg/calc.py.meta").write_text("{}")

    Path("src/pkg/text.py").unlink()
    copy_src_dir()

    assert Path("mutants/src/pkg/calc.py").exists()
    assert Path("mutants/src/pkg/calc.py.meta").exists()
    assert Path("mutants/src/pkg/__init__.py").exists()
    assert not Path("mutants/src/pkg/text.py").exists()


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
    cfg = SimpleNamespace(also_copy=[Path("../shared")], source_paths=[Path("src")])
    monkeypatch.setattr(mutmut.utils.file_utils, "config", lambda: cfg)
    monkeypatch.setattr(mutmut.utils.file_utils, "get_mutants_dir", lambda: Path("mutants"))

    copy_also_copy_files()

    assert own_file.read_text() == "y = 2\n"
    assert (project_dir / "shared" / "helper.py").exists()
