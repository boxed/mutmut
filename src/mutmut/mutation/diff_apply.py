"""Read functions back out of generated mutant files, to diff them or apply them to disk."""

from __future__ import annotations

import codecs
import functools
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Sequence
from difflib import unified_diff
from pathlib import Path

import libcst as cst
from libcst.metadata import MetadataWrapper
from libcst.metadata import PositionProvider

from mutmut.configuration import get_mutants_dir
from mutmut.mutation.data import MutantLineSpans
from mutmut.mutation.data import SourceFileMutationData
from mutmut.mutation.data import SourceSpan
from mutmut.mutation.trampoline_templates import CLASS_NAME_SEPARATOR
from mutmut.utils.file_utils import walk_mutatable_files
from mutmut.utils.format_utils import mangled_name_from_mutant_name
from mutmut.utils.format_utils import orig_function_and_class_names_from_key


def read_mutants_module(path: Path | str) -> cst.Module:
    with open(get_mutants_dir() / path, encoding="utf-8") as f:
        return cst.parse_module(f.read())


def read_orig_module(path: Path | str) -> cst.Module:
    with open(path, encoding="utf-8") as f:
        return cst.parse_module(f.read())


def source_file_format(path: Path | str) -> tuple[str, str | None]:
    """The encoding and line ending to write a source file back with, so that they stay as they are.

    :return: A tuple of (encoding, newline). The newline is None, meaning the platform's own,
        if the file has no line ending or mixes several."""
    encoding = "utf-8-sig" if Path(path).read_bytes().startswith(codecs.BOM_UTF8) else "utf-8"
    with open(path, encoding=encoding) as f:
        f.read()
    return encoding, f.newlines if isinstance(f.newlines, str) else None


def functions_and_methods(
    body: Sequence[cst.CSTNode], class_name: str | None = None
) -> Iterator[tuple[str | None, cst.FunctionDef]]:
    """Yield each top-level function of `body`, and each method of its classes and of the classes nested in them.

    :return: Tuples of (class name, function), where the class name of a method of a nested class
        is joined by `CLASS_NAME_SEPARATOR` as in a mutant key (`OuterǁInner`)"""
    for child in body:
        if isinstance(child, cst.FunctionDef):
            yield class_name, child
        elif isinstance(child, cst.ClassDef) and isinstance(child.body, cst.IndentedBlock):
            name = child.name.value if class_name is None else f"{class_name}{CLASS_NAME_SEPARATOR}{child.name.value}"
            yield from functions_and_methods(child.body.body, name)


def find_top_level_function_or_method(module: cst.Module, name: str) -> cst.FunctionDef | None:
    name = name.split(".")[-1]
    for _, function in functions_and_methods(module.body):
        if function.name.value == name:
            return function

    return None


def find_function(
    module: cst.Module, name: str, class_name: str | None, source_span: SourceSpan | None = None
) -> cst.FunctionDef | None:
    """Find the top-level function `name`, or the method `name` of the class `class_name`.

    `class_name` of a nested class is joined by `CLASS_NAME_SEPARATOR` as in a mutant key (`OuterǁInner`).

    A name can be defined more than once in the same scope, most commonly by `@overload` stubs
    followed by the implementation.

    :param source_span: Where the mutant is in the source file. If given, the definition that
        contains it is returned. Otherwise, or if no definition contains it, the first one is."""
    definitions = [
        function
        for function_class_name, function in functions_and_methods(module.body)
        if function_class_name == class_name and function.name.value == name
    ]

    if source_span is not None and len(definitions) > 1:
        # skip the copy, so that the positions are of the nodes in `module`
        positions = MetadataWrapper(module, unsafe_skip_copy=True).resolve(PositionProvider)
        for definition in definitions:
            position = positions[definition]
            span = SourceSpan(position.start.line, position.start.column, position.end.line, position.end.column)
            if span.contains(source_span):
                return definition

    return definitions[0] if definitions else None


def read_original_function(module: cst.Module, mutant_name: str) -> cst.FunctionDef:
    orig_function_name, _ = orig_function_and_class_names_from_key(mutant_name)
    orig_name = mangled_name_from_mutant_name(mutant_name) + "__mutmut_orig"

    result = find_top_level_function_or_method(module, orig_name)
    if not result:
        raise FileNotFoundError(f'Could not find original function "{orig_function_name}"')
    return result.with_changes(name=cst.Name(orig_function_name))


def read_mutant_function(module: cst.Module, mutant_name: str) -> cst.FunctionDef:
    orig_function_name, _ = orig_function_and_class_names_from_key(mutant_name)

    result = find_top_level_function_or_method(module, mutant_name)
    if not result:
        raise FileNotFoundError(f'Could not find original function "{orig_function_name}"')
    return result.with_changes(name=cst.Name(orig_function_name))


def find_mutant(mutant_name: str) -> SourceFileMutationData:
    for path in walk_mutatable_files():
        m = SourceFileMutationData(path=path)
        m.load()
        if mutant_name in m.exit_code_by_key:
            return m

    raise FileNotFoundError(f"Could not find mutant {mutant_name}")


def generated_function_names(mutant_name: str) -> tuple[str, str]:
    """Get the names of the generated original and mutated function for a mutant.

    :return: A tuple of (name of the unmutated copy, name of the mutant)."""
    generated_mutant_name = mutant_name.rpartition(".")[-1]
    return mangled_name_from_mutant_name(generated_mutant_name) + "__mutmut_orig", generated_mutant_name


def read_functions_from_index(mutant_name: str, path: Path | str) -> tuple[cst.FunctionDef, cst.FunctionDef] | None:
    """Read the unmutated copy and the mutant of a function from a mutated file, using the line span index.

    Only the lines of those two functions are parsed, instead of the whole mutated file.

    Both functions are named after the function they were generated from, so that a diff of the
    two shows only the mutation.

    :return: A tuple of (unmutated function, mutated function), or None if there is no usable index."""
    line_spans = MutantLineSpans.load(path)
    if line_spans is None:
        return None

    try:
        sources = line_spans.read_function_sources(generated_function_names(mutant_name))
    except (KeyError, ValueError):
        # the index is incomplete or malformed, so fall back to parsing the file
        return None

    return function_pair_from_sources(mutant_name, *sources)


def function_pair_from_sources(
    mutant_name: str,
    orig_source: str,
    mutant_source: str,
    *,
    parse: Callable[..., cst.FunctionDef | None] | None = None,
) -> tuple[cst.FunctionDef, cst.FunctionDef] | None:
    """Parse the unmutated copy and the mutant of a function, read out of a mutated file with the line span index.

    :param parse: Used instead of `parse_generated_function`, e.g. to cache the parse of an unmutated
        copy that many mutants share.
    :return: A tuple of (unmutated function, mutated function), both named after the function they
        were generated from, or None if the sources are not the functions the index promised."""
    parse = parse or parse_generated_function
    orig_name, generated_mutant_name = generated_function_names(mutant_name)
    orig_function_name, class_name = orig_function_and_class_names_from_key(mutant_name)
    orig_function = parse(orig_source, name=orig_name, is_method=class_name is not None)
    mutant_function = parse(mutant_source, name=generated_mutant_name, is_method=class_name is not None)
    if orig_function is None or mutant_function is None:
        # the index does not match the mutated file, so fall back to parsing the file
        return None

    return (
        orig_function.with_changes(name=cst.Name(orig_function_name)),
        mutant_function.with_changes(name=cst.Name(orig_function_name)),
    )


def parse_generated_function(source: str, *, name: str, is_method: bool) -> cst.FunctionDef | None:
    """Parse a function that was read out of a mutated file by itself.

    :param source: The source of the function, still indented as it was in the file.
    :param is_method: Whether the function is a method, and therefore indented.
    :return: The function, or None if `source` does not contain a function called `name`."""
    if is_method:
        # the source is indented as a class body, so it needs a class to live in to parse
        source = "class _:\n" + source

    try:
        module = cst.parse_module(source)
    except cst.ParserSyntaxError:
        # the index points at lines that are not a function, so it must be out of date
        return None

    function = find_top_level_function_or_method(module, name)
    if function is None:
        return None

    # comments and blank lines above the function became the module header when parsing it on its
    # own, but they belong to the function
    return function.with_changes(leading_lines=[*module.header, *function.leading_lines])


def get_diff_for_mutant(
    mutant_name: str,
    source: str | None = None,
    path: Path | str | None = None,
) -> str:
    if path is None:
        path = find_mutant(mutant_name).path

    functions = None if source is not None else read_functions_from_index(mutant_name, path)
    if functions is None:
        module = read_mutants_module(path) if source is None else cst.parse_module(source)
        functions = (read_original_function(module, mutant_name), read_mutant_function(module, mutant_name))

    return diff_functions(*functions, path=path)


def diff_functions(orig: cst.FunctionDef, mutant: cst.FunctionDef, *, path: Path | str) -> str:
    orig_code, mutant_code = (cst.Module([function]).code.strip() for function in (orig, mutant))

    path_str = str(path)
    return "\n".join(
        [
            line
            for line in unified_diff(
                orig_code.split("\n"), mutant_code.split("\n"), fromfile=path_str, tofile=path_str, lineterm=""
            )
        ]
    )


def get_diffs_for_mutants(mutant_names: Sequence[str], path: Path | str) -> dict[str, str | Exception]:
    """Get the diffs of many mutants of one source file, reading the mutated file only once.

    Calling `get_diff_for_mutant` for each mutant loads the line span index and reads the
    mutated file again for every mutant, which is slow for a file with many mutants.

    :return: The diff of each mutant, or the error that kept it from being read."""
    result: dict[str, str | Exception] = {}
    remaining = list(dict.fromkeys(mutant_names))

    line_spans = MutantLineSpans.load(path)
    if line_spans is not None:
        names_by_mutant = {name: generated_function_names(name) for name in remaining}
        # functions missing from an incomplete index fall back to parsing the file, the others don't
        function_names = [
            name
            for name in dict.fromkeys(n for names in names_by_mutant.values() for n in names)
            if name in line_spans.span_by_function_name
        ]
        try:
            sources = dict(zip(function_names, line_spans.read_function_sources(function_names), strict=True))
        except (ValueError, OSError):
            # the index is malformed, or the mutated file can't be read: the fallback below says which
            sources = {}

        # mutants of the same function share its unmutated copy, so parse that only once
        parse = functools.cache(parse_generated_function)
        for mutant_name, (orig_name, generated_mutant_name) in names_by_mutant.items():
            if orig_name not in sources or generated_mutant_name not in sources:
                continue
            functions = function_pair_from_sources(
                mutant_name, sources[orig_name], sources[generated_mutant_name], parse=parse
            )
            if functions is not None:
                result[mutant_name] = diff_functions(*functions, path=path)
        remaining = [name for name in remaining if name not in result]

    if remaining:
        try:
            module = read_mutants_module(path)
        except (OSError, UnicodeDecodeError, cst.ParserSyntaxError) as e:
            result.update(dict.fromkeys(remaining, e))
            return result
        for mutant_name in remaining:
            try:
                result[mutant_name] = diff_functions(
                    read_original_function(module, mutant_name), read_mutant_function(module, mutant_name), path=path
                )
            except FileNotFoundError as e:
                result[mutant_name] = e

    return result


def apply_mutant(mutant_name: str) -> None:
    mutation_data = find_mutant(mutant_name)
    path = mutation_data.path

    orig_function_name, class_name = orig_function_and_class_names_from_key(mutant_name)
    orig_function_name = orig_function_name.rpartition(".")[-1]

    orig_module = read_orig_module(path)
    encoding, newline = source_file_format(path)

    original_function = find_function(
        orig_module, orig_function_name, class_name, mutation_data.source_span_by_key.get(mutant_name)
    )
    if not original_function:
        raise FileNotFoundError(f"Could not apply mutant {mutant_name}")

    functions_from_index = read_functions_from_index(mutant_name, path)
    if functions_from_index is not None:
        _, mutant_function = functions_from_index
    else:
        mutant_function = read_mutant_function(read_mutants_module(path), mutant_name)
    mutant_function = mutant_function.with_changes(
        name=original_function.name,
        leading_lines=original_function.leading_lines,
        decorators=original_function.decorators,
        lines_after_decorators=original_function.lines_after_decorators,
    )

    new_module: cst.Module = orig_module.deep_replace(original_function, mutant_function)  # type: ignore[arg-type]

    with open(path, "w", encoding=encoding, newline=newline) as f:
        f.write(new_module.code)
