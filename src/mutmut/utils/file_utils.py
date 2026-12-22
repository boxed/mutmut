from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from os import walk
from os.path import isdir
from os.path import isfile
from pathlib import Path

from mutmut.configuration import config
from mutmut.configuration import get_mutants_dir


@contextmanager
def change_cwd(path: Path | str) -> Iterator[None]:
    old_cwd = Path(os.getcwd()).resolve()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(old_cwd)


def walk_all_files() -> Iterator[tuple[str, str]]:
    for path in config().source_paths:
        if not isdir(path):
            if isfile(path):
                yield "", str(path)
                continue
        for root, dirs, files in walk(path):
            for filename in files:
                yield root, filename


def walk_source_files() -> Iterator[Path]:
    for root, filename in walk_all_files():
        if filename.endswith(".py"):
            yield Path(root) / filename


def walk_mutatable_files() -> Iterator[Path]:
    cfg = config()
    for path in walk_source_files():
        if cfg.should_mutate(path):
            yield path


def _copy_file(source: str | Path, destination: str | Path) -> None:
    if os.path.islink(source) and not os.path.exists(source):
        if os.path.lexists(destination):
            os.unlink(destination)
        os.symlink(os.readlink(source), destination)
    elif isfile(source):
        shutil.copy2(source, destination)
    # Anything else is a socket, a named pipe or a device, e.g. the socket of a running
    # service in the project. Such a file cannot be copied, and reading one can block.


def _copy_is_up_to_date(source_path: Path, target_path: Path) -> bool:
    """Whether the copy of a source file in the mutants directory can stay as it is.

    A copy is as old as its source, and a file with mutants is newer. When the source is the
    newer one it changed, and it is copied again: a data file would otherwise stay as it was
    in the first run, and the old mutated code of a Python file would be what
    ``mutate_only_covered_lines`` measures coverage on, with lines that are not those of the
    source. A Python file as old as its source may also be mutated code, written in the same
    tick of a coarse file system clock, so it is copied again as well.
    """
    if not target_path.exists():
        return False
    try:
        source_mtime = os.path.getmtime(source_path)
        target_mtime = os.path.getmtime(target_path)
    except OSError:
        return False
    if source_mtime == target_mtime:
        return source_path.suffix != ".py"
    return source_mtime < target_mtime


def copy_src_dir(*, copy_python_files_again: bool = False) -> None:
    """Copy the source files to the mutants directory, except those whose copy is up to date.

    With `copy_python_files_again`, every Python file is copied again, like a changed one, so that
    it is mutated again. Mutmut does this after a change of the config that filters mutants."""
    mutants_dir = get_mutants_dir()
    for root, name in walk_all_files():
        source_path = Path(root) / name
        target_path = mutants_dir / root / name

        if _copy_is_up_to_date(source_path, target_path) and not (
            copy_python_files_again and source_path.suffix == ".py"
        ):
            continue

        if isdir(source_path):
            shutil.copytree(source_path, target_path, copy_function=_copy_file)
        else:
            target_path.parent.mkdir(exist_ok=True, parents=True)
            # copy mtime, so we later know that when source_mtime == target_mtime, the file is not (yet) mutated.
            _copy_file(source_path, target_path)

    for path in config().source_paths:
        if isdir(path):
            remove_files_missing_from_source(path, mutants_dir / path)

    # A source path that is one module of a package otherwise copies only that
    # module, so `import pkg` finds a package with no `__init__.py`. Copy the
    # rest of the package unchanged. Mutation still walks only source_paths.
    _copy_enclosing_packages(mutants_dir)


def _enclosing_package(path: Path) -> Path | None:
    """Outermost package directory that contains `path`, or None.

    A module is inside a package when its parent directory has `__init__.py`.
    Nested packages count: walk up while each directory has one. The project
    root is not copied as a package, even when it has `__init__.py`.
    """
    if path.suffix != ".py" or not path.is_file():
        return None
    directory = path.parent
    package: Path | None = None
    project_root = Path(".").resolve()
    while (directory / "__init__.py").is_file():
        if directory.resolve() == project_root:
            break
        package = directory
        parent = directory.parent
        if parent == directory:
            break
        directory = parent
    return package


def _copy_enclosing_packages(mutants_dir: Path) -> None:
    targets = {Path(path).resolve() for path in config().source_paths if Path(path).is_file()}
    packages: list[Path] = []
    for path in config().source_paths:
        package = _enclosing_package(Path(path))
        if package is not None and package not in packages:
            packages.append(package)
    for package in packages:
        for root, dirs, files in walk(package):
            dirs[:] = [directory for directory in dirs if directory != "__pycache__"]
            for name in files:
                source_path = Path(root) / name
                # The listed module is copied, and later mutated, by the main loop.
                if source_path.resolve() in targets:
                    continue
                target_path = mutants_dir / source_path
                if _copy_is_up_to_date(source_path, target_path):
                    continue
                target_path.parent.mkdir(exist_ok=True, parents=True)
                _copy_file(source_path, target_path)
        remove_files_missing_from_source(package, mutants_dir / package)


def copy_also_copy_files() -> None:
    assert isinstance(config().also_copy, list)
    mutants_dir = get_mutants_dir()
    for path in config().also_copy:
        print("     also copying", path)
        path = Path(path)
        destination = mutants_dir / path
        if not path.exists():
            continue
        if path.is_file():
            destination.parent.mkdir(exist_ok=True, parents=True)
            shutil.copy2(path, destination)
        else:
            shutil.copytree(path, destination, copy_function=_copy_file, dirs_exist_ok=True)
            remove_files_missing_from_source(path, destination)


def remove_files_missing_from_source(source: Path, destination: Path) -> None:
    if get_mutants_dir().resolve() not in destination.resolve().parents:
        return
    for root, dirs, files in walk(destination, topdown=False):
        root_path = Path(root)
        if "__pycache__" in root_path.relative_to(destination).parts:
            continue
        relative_root = root_path.relative_to(destination)
        for name in files:
            owner = name.rpartition(".")[0] if name.endswith((".meta", ".spans")) else name
            if not any(os.path.lexists(source / relative_root / n) for n in (name, owner)):
                (root_path / name).unlink()
        for name in dirs:
            copied_dir = root_path / name
            if name != "__pycache__" and not (source / relative_root / name).exists():
                shutil.rmtree(copied_dir)


SOURCE_CODE_PATHS = [Path("."), Path("src"), Path("source")]


def mutated_source_paths(mutants_dir: Path) -> list[Path]:
    """The directories under ``mutants_dir`` that the mutated source code is imported from."""
    return [(mutants_dir / path).resolve() for path in SOURCE_CODE_PATHS if (mutants_dir / path).exists()]


def setup_source_paths() -> None:
    # ensure that the mutated source code can be imported by the tests
    for mutated_path in mutated_source_paths(get_mutants_dir()):
        sys.path.insert(0, str(mutated_path))

    # ensure that the original code CANNOT be imported by the tests
    for path in SOURCE_CODE_PATHS:
        for i in range(len(sys.path)):
            while i < len(sys.path) and Path(sys.path[i]).resolve() == path.resolve():
                del sys.path[i]
