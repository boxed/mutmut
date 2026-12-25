from __future__ import annotations

import json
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
from mutmut.mutation.data import SourceFileMutationData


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

    A file whose mutants are not complete is copied again too, so that it is mutated again.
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
    if source_mtime > target_mtime:
        return False
    return not config().should_mutate(source_path) or _mutants_are_complete(source_path, target_mtime)


def _mutants_are_complete(source_path: Path, mutants_mtime: float) -> bool:
    """Whether the results, which are saved after the mutants, are there and not older.

    Otherwise an earlier run may have been stopped while it wrote one of the two files. This runs
    for every source file, so it reads only the end of the results: a JSON object that was cut off
    does not end with a brace, except by a rare coincidence.
    """
    try:
        with open(SourceFileMutationData(path=source_path).meta_path, "rb") as f:
            f.seek(-1, os.SEEK_END)  # an OSError if the file is empty
            return f.read() == b"}" and os.fstat(f.fileno()).st_mtime >= mutants_mtime
    except OSError:
        return False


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


def _package_dir(path: Path) -> Path | None:
    """The outermost package that the module at `path` is in, or None for a top-level module."""
    package = None
    for parent in path.parents:
        if not (parent / "__init__.py").is_file():
            break
        package = parent
    return package


def incomplete_packages_message() -> str | None:
    """Explain how to configure mutmut when `source_paths` names single modules of a package and
    other modules of that package are missing from the mutants directory. None if none are missing.

    Such a package can still work, e.g. when the tests import nothing but the named modules, so
    this is an explanation for a run that failed and not a check of the config."""
    mutants_dir = get_mutants_dir()
    source_paths: list[str] = []
    only_mutate: list[str] = []
    missing: list[str] = []
    for path in config().source_paths:
        package = _package_dir(path) if isfile(path) else None
        missing_from_package = (
            [p.as_posix() for p in sorted(package.rglob("*.py")) if not (mutants_dir / p).exists()] if package else []
        )
        missing += [p for p in missing_from_package if p not in missing]
        source_path = f"{package.as_posix()}/" if package and missing_from_package else path.as_posix()
        if source_path not in source_paths:
            source_paths.append(source_path)
        only_mutate.append(f"{path.as_posix()}/*" if isdir(path) else path.as_posix())

    if not missing:
        return None

    examples = ", ".join(missing[:3]) + (f" and {len(missing) - 3} more" if len(missing) > 3 else "")
    return (
        "source_paths names single files inside a package, and mutmut copies only what source_paths names.\n"
        f"The rest of the package is missing from {mutants_dir.as_posix()}/, so the tests may be unable to import it: {examples}\n"
        "To mutate only some files of a package, set source_paths to the package and list the files in only_mutate:\n"
        "\n"
        f"    source_paths = {json.dumps(source_paths)}\n"
        f"    only_mutate = {json.dumps(only_mutate)}\n"
        "\n"
        "(This is the pyproject.toml syntax. In setup.cfg, put each path on a line of its own.)"
    )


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
