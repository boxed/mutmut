"""Utility functions for mutmut name formatting and key generation."""

import os
from pathlib import Path

from mutmut.mutation.trampoline_templates import CLASS_NAME_SEPARATOR


def make_mutant_key(func_name: str, class_name: str | None = None) -> str:
    """Create a consistent key for identifying a function/method for mutation tracking.

    :param func_name: The function or method name
    :param class_name: The containing class name, or None for top-level functions
    :return: A key string like "xǁMyClassǁmethod" for methods or "x_foo" for functions
    """
    if class_name:
        return f"x{CLASS_NAME_SEPARATOR}{class_name}{CLASS_NAME_SEPARATOR}{func_name}"
    else:
        return f"x_{func_name}"


def parse_mutant_key(key: str) -> tuple[str, str | None]:
    """Parse a mutant key back into function name and optional class name.

    :param key: A key string like "xǁMyClassǁmethod" or "x_foo"
    :return: A tuple of (func_name, class_name) where class_name is None for top-level functions
    """
    if CLASS_NAME_SEPARATOR in key:
        class_name = key[key.index(CLASS_NAME_SEPARATOR) + 1 : key.rindex(CLASS_NAME_SEPARATOR)]
        func_name = key[key.rindex(CLASS_NAME_SEPARATOR) + 1 :]
        return func_name, class_name
    else:
        assert key.startswith("x_"), f"Invalid key format: {key}"
        return key[2:], None


def is_mutated_method_name(name: str) -> bool:
    return name.startswith(("x_", "xǁ")) and "__mutmut" in name


def is_mutmut_generated_name(name: str) -> bool:
    """Return True if ``name`` is a module or class attribute that mutmut added to the mutated code.

    Mutated files define extra functions (``x_foo__mutmut_orig``, ``xǁClsǁmethod__mutmut_1``, ...)
    and the ``mutants_...`` dicts that map mutant names to them. Their names do not start with an
    underscore, so tests that inspect a module or class (``vars()``, ``dir()``, ``inspect.getmembers()``)
    see them as public attributes. Filter with this function to ignore them.
    """
    return is_mutated_method_name(name) or (name.startswith("mutants_x") and name.endswith("__mutmut"))


def strip_prefix(s: str, *, prefix: str, strict: bool = False) -> str:
    if s.startswith(prefix):
        return s[len(prefix) :]
    assert strict is False, f"String '{s}' does not start with prefix '{prefix}'"
    return s


def get_module_from_key(key: str) -> str:
    """Extract module name from a mangled function key like 'app.foo.x_bar'.

    The function name starts with 'x_' or 'xǁ', so we find that part
    and return everything before it as the module path.
    """
    parts = key.split(".")
    for i in range(len(parts) - 1, -1, -1):
        if parts[i].startswith("x_") or parts[i].startswith("xǁ"):
            return ".".join(parts[:i])
    return key.rsplit(".", 1)[0] if "." in key else key


def get_mutant_name(relative_source_path: Path, mutant_method_name: str) -> str:
    module_name = str(relative_source_path)[: -len(relative_source_path.suffix)].replace(os.sep, ".")
    module_name = strip_prefix(module_name, prefix="src.")

    # FYI, we currently use "mutant_name" inconsistently, for both the whole identifier including the path and only the mangled method name
    mutant_name = f"{module_name}.{mutant_method_name}"
    mutant_name = mutant_name.replace(".__init__.", ".")
    return mutant_name


def mangled_name_from_mutant_name(mutant_name: str) -> str:
    assert "__mutmut_" in mutant_name, mutant_name
    # the last one: the name of the function can contain the marker too, like `_mutmut_helper` -> `x__mutmut_helper`
    return mutant_name.rpartition("__mutmut_")[0]


def orig_function_and_class_names_from_key(mutant_name: str) -> tuple[str, str | None]:
    r = mangled_name_from_mutant_name(mutant_name)
    _, _, r = r.rpartition(".")
    class_name = None
    if CLASS_NAME_SEPARATOR in r:
        class_name = r[r.index(CLASS_NAME_SEPARATOR) + 1 : r.rindex(CLASS_NAME_SEPARATOR)]
        r = r[r.rindex(CLASS_NAME_SEPARATOR) + 1 :]
    else:
        assert r.startswith("x_"), r
        r = r[2:]
    return r, class_name
