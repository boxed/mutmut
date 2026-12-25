CLASS_NAME_SEPARATOR = "ǁ"

GENERATED_MARKER = "# type: ignore # mutmut generated"


def _mark_generated(code: str) -> str:
    """Append the generated marker comment to every code line in a block."""
    lines = []
    for line in code.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            line = f"{line} {GENERATED_MARKER}"
        lines.append(line)
    return "\n".join(lines)


def mangle_function_name(*, name: str, class_name: str | None) -> str:
    """Mangle the name of a function, or of a method of `class_name`.

    `class_name` of a method of a nested class is dotted (`Outer.Inner`), and the mangled name
    separates each class with `CLASS_NAME_SEPARATOR` (`xǁOuterǁInnerǁmethod`)."""
    assert CLASS_NAME_SEPARATOR not in name
    if class_name:
        assert CLASS_NAME_SEPARATOR not in class_name
        prefix = f"x{CLASS_NAME_SEPARATOR}{class_name.replace('.', CLASS_NAME_SEPARATOR)}{CLASS_NAME_SEPARATOR}"
    else:
        prefix = "x_"
    return f"{prefix}{name}"


def build_mutants_dict_and_name(
    *,
    mangled_name: str,
    mutants: list[str],
    mutants_dict_name: str,
    class_name: str | None,
) -> str:
    """Fills the mutants dictionary with the mutant name -> method mappings

    :param mangled_name: The mangled function name
    :param mutants: List of mutant function names (mangled)
    :param mutants_dict_name: Variable name of the dictionary containing the mutants
    :return: String containing the mutants dict assignments
    """

    def create_reference(name: str) -> str:
        if not class_name:
            return name
        # not ``Class.name``: a metaclass can refuse to give out names it does not know
        return f"_mutmut_get_class_attribute({class_name}, {name!r})"

    lines = [f"{mutants_dict_name}['{mutant_name}'] = {create_reference(mutant_name)}" for mutant_name in mutants]
    # The original comes last: the trampoline takes it as the sign that the dict is complete, and
    # from then on keeps the function it finds for the active mutant.
    lines.append(f"{mutants_dict_name}['_mutmut_orig'] = {create_reference(mangled_name + '_orig')}")

    return _mark_generated("\n".join(lines))


# noinspection PyUnresolvedReferences
# language=python
trampoline_imports = """
from mutmut.mutation.trampoline import wrap_in_trampoline as _mutmut_mutated, MutantDict
from mutmut.mutation.trampoline import get_class_attribute as _mutmut_get_class_attribute
"""
