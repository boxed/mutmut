import inspect
import os
import sys
from collections.abc import Callable
from functools import cache
from functools import wraps
from types import CellType
from types import CodeType
from types import FunctionType
from typing import Any
from typing import ParamSpec
from typing import TypeVar

from mutmut import reachability
from mutmut.core import MutmutProgrammaticFailException
from mutmut.core import get_call_context
from mutmut.core import reset_call_context
from mutmut.core import set_call_context
from mutmut.reachability import track_function_lines
from mutmut.stats import record_trampoline_hit
from mutmut.utils.format_utils import mangled_name_from_mutant_name


class MutantDict(dict[str, Callable[..., Any]]):
    """The mutants of one function by name, and the original as ``_mutmut_orig``.

    Generated code fills it after the definition of the function or its class. The original is
    added last, and then ``on_complete`` is called.
    """

    on_complete: Callable[[], None] | None = None

    def __setitem__(self, name: str, function: Callable[..., Any]) -> None:
        super().__setitem__(name, function)
        if name == "_mutmut_orig" and self.on_complete is not None:
            self.on_complete()


# mypy: disable-error-code="no-any-return, unused-ignore"


# properly typed decorator
P = ParamSpec("P")
R = TypeVar("R")

# mutant dict only contains some callable. maybe could be typed better, but likely not necessary.
F = TypeVar("F", bound=Callable[..., Any])


# The active mutant, "" for none. The trampoline reads it on every call of a mutated
# function, so it lives in a module global: a lookup in os.environ costs about ten times as
# much. A process that mutmut does not set up itself, such as a pytest-xdist worker or a
# subprocess that a test starts, inherits it through MUTANT_UNDER_TEST, read once here.
# Tests that scrub os.environ (``patch.dict(..., clear=True)``) cannot disable it. See #511.
_mutant_under_test: str = os.environ.get("MUTANT_UNDER_TEST", "")


def set_mutant_under_test(name: str) -> None:
    """Make ``name`` the active mutant of this process and of the processes it starts.

    ``MUTANT_UNDER_TEST`` is written as well, so a process started afterwards imports
    the same value. Changing the env var alone does not change the active mutant.
    """
    global _mutant_under_test
    previous = _mutant_under_test
    _mutant_under_test = name
    os.environ["MUTANT_UNDER_TEST"] = name
    for mutant in (previous, name):
        for update_defaults in _update_defaults.get(mutant.rpartition("__mutmut_")[0], ()):
            update_defaults()


# By the name of a mutated function (that of its mutants without the ``__mutmut_1``), what gives its
# wrapper the defaults of the active mutant. There are several if a module defines the function twice
# or is reloaded: code may still hold the earlier one.
_update_defaults: dict[str, list[Callable[[], None]]] = {}


def get_mutant_under_test() -> str:
    """Return the active mutant name, "" for none."""
    return _mutant_under_test


# The dependency tracking depth of the stats run, -1 for no limit. A module global for the
# same reasons as ``_mutant_under_test``.
_dependency_tracking_depth: int = int(os.environ.get("MUTMUT_DEPENDENCY_DEPTH", "-1"))


def set_dependency_tracking_depth(depth: int) -> None:
    """Set the dependency tracking depth of the stats run in this process and the processes it starts."""
    global _dependency_tracking_depth
    _dependency_tracking_depth = depth
    os.environ["MUTMUT_DEPENDENCY_DEPTH"] = str(depth)


def get_dependency_tracking_depth() -> int:
    """Return the dependency tracking depth of the stats run, -1 for no limit."""
    return _dependency_tracking_depth


def get_class_attribute(owner: Any, name: str) -> Any:
    """Return ``owner.name`` without calling a ``__getattribute__`` of the metaclass.

    Mutated code reads its generated methods from the class. A metaclass can override
    ``__getattribute__`` to refuse names it does not know, e.g. to deprecate a class, which
    would make the mutated module fail to import. ``type.__getattribute__`` is what
    ``owner.name`` runs for any metaclass that does not override it. A class decorator can
    replace the class with another object; that object is read normally.
    """
    if isinstance(owner, type):
        return type.__getattribute__(owner, name)
    return getattr(owner, name)


# The mutant a trampoline has seen before its first call: no mutant name is this object.
_UNRESOLVED = object()


class _Dispatch:
    """What the wrapper of a mutated function needs to call the right function."""

    __slots__ = ("resolved", "resolve", "trampoline")

    def __init__(
        self, resolve: Callable[[], tuple[object, Callable[..., Any] | None]], trampoline: Callable[..., Any]
    ) -> None:
        # The value of the active mutant last seen, and the function a call goes to for it: the
        # active mutant if it is one of this function's, else the original; None for "fail" and
        # "stats". It is looked up again only when the active mutant changes: a trampoline runs on
        # every call of a mutated function, so splitting the mutant name on every call is
        # measurable. One tuple, so that a thread never sees the function of another mutant.
        self.resolved: tuple[object, Callable[..., Any] | None] = (_UNRESOLVED, None)
        self.resolve = resolve
        self.trampoline = trampoline


# The bodies of the wrappers. The names in them are free variables of the wrapper, see _wrapper_like(),
# with a prefix that keeps them apart from the parameters of the function.

# A synchronous function calls the mutant from the wrapper itself: a second frame per call is measurable.
_SYNC_BODY = """
    _mutmut_target = _mutmut_dispatch.resolved
    if _mutmut_target[0] is not _mutmut_module._mutant_under_test:
        _mutmut_target = _mutmut_dispatch.resolve()
    _mutmut_target = _mutmut_target[1]
    if _mutmut_target is not None:
        return {call_target}
    return _mutmut_dispatch.trampoline({arguments})
"""

# ``return`` the delegation result so a generator's StopIteration value (``return`` inside the
# generator) is forwarded to the caller's ``yield from``, matching the PEP 380 expansion.
_GENERATOR_BODY = """
    return (yield from _mutmut_dispatch.trampoline({arguments}))
"""

_COROUTINE_BODY = """
    return await _mutmut_dispatch.trampoline({arguments})
"""

# Forward the full async-generator protocol (asend/athrow/aclose) to the inner generator. A bare
# ``async for`` only forwards iteration, so aclose()/athrow() would hit this wrapper instead of the
# wrapped generator -- breaking deterministic cleanup (``finally:`` / ``except GeneratorExit:``
# running synchronously on close) and exception injection. This mirrors the PEP 380 ``yield from``
# expansion, adapted for the async-generator protocol. See https://github.com/boxed/mutmut/issues/525.
_ASYNC_GENERATOR_BODY = """
    _mutmut_gen = _mutmut_dispatch.trampoline({arguments})
    try:
        _mutmut_yielded = await _mutmut_gen.asend(None)
        while True:
            try:
                _mutmut_sent = yield _mutmut_yielded
            except _mutmut_GeneratorExit:
                # caller closed us -> close the inner generator and propagate
                await _mutmut_gen.aclose()
                raise
            except _mutmut_BaseException as _mutmut_exc:
                # caller threw into us -> forward the exception into the inner generator
                _mutmut_yielded = await _mutmut_gen.athrow(_mutmut_exc)
            else:
                # normal resume (__anext__ / asend) -> forward the sent value
                _mutmut_yielded = await _mutmut_gen.asend(_mutmut_sent)
    except _mutmut_StopAsyncIteration:
        return
    finally:
        await _mutmut_gen.aclose()
"""

_CODE_FLAGS_OF_SIGNATURE = inspect.CO_VARARGS | inspect.CO_VARKEYWORDS


@cache
def _wrapper_code(
    body: str,
    is_classmethod: bool,
    names: tuple[str, ...],
    positional_only_count: int,
    positional_count: int,
    keyword_only_count: int,
    flags: int,
) -> CodeType:
    """Compile a wrapper with these parameters, which hands all of them on.

    Many functions have the same parameters, and compiling is slow, so they share the code. That
    is why it has no defaults and no annotations. ``names`` is in the order of ``co_varnames``.
    """
    positional = names[:positional_count]
    keyword_only = names[positional_count : positional_count + keyword_only_count]
    rest = list(names[positional_count + keyword_only_count :])

    parameters = list(positional)
    arguments = list(positional)
    if positional_only_count:
        parameters.insert(positional_only_count, "/")
    if flags & inspect.CO_VARARGS:
        parameters.append(f"*{rest[0]}")
        arguments.append(f"*{rest.pop(0)}")
    elif keyword_only:
        parameters.append("*")
    parameters += keyword_only
    arguments += [f"{name}={name}" for name in keyword_only]
    if flags & inspect.CO_VARKEYWORDS:
        parameters.append(f"**{rest[0]}")
        arguments.append(f"**{rest[0]}")

    call_target = f"_mutmut_target({', '.join(arguments)})"
    if is_classmethod and arguments:
        # for @classmethod, the first arg is cls. Getting the method from cls binds it
        # to the subclass, even if it's declared on the parent class.
        cls, *others = arguments
        if cls.startswith("*"):  # def method(*args)
            others.insert(0, f"{cls}[1:]")
            cls = f"{cls[1:]}[0]"
        call_target = f"_mutmut_module.get_class_attribute({cls}, _mutmut_target.__name__)({', '.join(others)})"
    free_variables = ", ".join(f"_mutmut_{name}" for name in _FREE_VARIABLES)
    prefix = "async " if body in (_COROUTINE_BODY, _ASYNC_GENERATOR_BODY) else ""
    source = (
        f"def factory(_mutmut_dispatch, {free_variables}):\n"
        f"  {prefix}def wrapper({', '.join(parameters)}):"
        + body.format(arguments=", ".join(arguments), call_target=call_target)
    )
    code = compile(source, __file__, "exec", dont_inherit=True)
    for _ in ("factory", "wrapper"):
        code = next(const for const in code.co_consts if isinstance(const, CodeType))
    # The code has the file name of this file, so that its frames count as mutmut's. A line number
    # beyond the end of the file keeps tracebacks from showing an unrelated line of it.
    return code.replace(co_firstlineno=1_000_000)


# The wrapper has the globals of the user's module, so it gets everything else it uses as free variables.
_FREE_VARIABLES: dict[str, Any] = {
    "module": sys.modules[__name__],
    "GeneratorExit": GeneratorExit,
    "BaseException": BaseException,
    "StopAsyncIteration": StopAsyncIteration,
}


def _wrapper_like(function: Any, is_classmethod: bool, dispatch: _Dispatch) -> Any:
    """Return a function that calls the active mutant and looks like ``function`` to code that inspects it.

    It has the same parameters. With ``*args, **kwargs`` instead, ``inspect.getfullargspec`` and
    ``inspect.signature(..., follow_wrapped=False)`` would not give the signature. See #691.
    """
    if inspect.isgeneratorfunction(function):
        body = _GENERATOR_BODY
    elif inspect.iscoroutinefunction(function):
        body = _COROUTINE_BODY
    elif inspect.isasyncgenfunction(function):
        body = _ASYNC_GENERATOR_BODY
    else:
        body = _SYNC_BODY
    code = function.__code__
    flags = code.co_flags & _CODE_FLAGS_OF_SIGNATURE
    parameter_count = code.co_argcount + code.co_kwonlyargcount + flags.bit_count()
    wrapper_code = _wrapper_code(
        body,
        is_classmethod,
        code.co_varnames[:parameter_count],
        code.co_posonlyargcount,
        code.co_argcount,
        code.co_kwonlyargcount,
        flags,
    ).replace(co_name=code.co_name)
    if sys.version_info >= (3, 11):
        wrapper_code = wrapper_code.replace(co_qualname=code.co_qualname)
    values = {"dispatch": dispatch, **_FREE_VARIABLES}
    closure = tuple(CellType(values[name.removeprefix("_mutmut_")]) for name in wrapper_code.co_freevars)
    wrapper = FunctionType(wrapper_code, function.__globals__, function.__name__, function.__defaults__, closure)
    wrapper.__kwdefaults__ = function.__kwdefaults__
    return wraps(function)(wrapper)


def wrap_in_trampoline(
    mutants_dict: dict[str, F], is_classmethod: bool = False
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    def mutmut_mutated(decorated_func: Callable[P, R]) -> Callable[P, R]:
        """Wrap the ``decorated_func`` in a trampoline.
        The trampoline forwards calls based on the active mutant
        (see ``set_mutant_under_test``), either to a copy of the original method,
        or to the currently active mutated method.
        """
        module = decorated_func.__module__

        # The qualified name of the original function, built on the first call in the stats run.
        # It cannot be built here: the mutants dict is filled after the function is defined.
        orig_qual_name: str | None = None
        # The line recorder that the original function was last handed to.
        tracked_by: object = None

        def find_target(mutant_under_test: str) -> Callable[..., Any] | None:
            if mutant_under_test in ("fail", "stats"):
                return None
            # orig_func is the non-mutated implementation.
            # we do not use `decorated_func` directly,
            # because using the func via SomeClass.foo makes it easier for classmethod wrapping
            orig_func = mutants_dict["_mutmut_orig"]
            # mutant under test is {module}.{mutant_name}
            mutant_module, _, mutant_name = mutant_under_test.rpartition(".")
            if mutant_module != module:
                # no mutant or a mutant of another module is active -> call original function
                return orig_func
            return mutants_dict.get(mutant_name, orig_func)

        def resolve() -> tuple[object, Callable[..., Any] | None]:
            mutant_under_test = _mutant_under_test
            if "_mutmut_orig" not in mutants_dict:
                # Do not keep this in ``resolved``: once the dict is filled, calls have to reach the mutant.
                return (mutant_under_test, None)
            dispatch.resolved = resolved = (mutant_under_test, find_target(mutant_under_test))
            return resolved

        def trampoline(*args: P.args, **kwargs: P.kwargs) -> R:
            nonlocal orig_qual_name, tracked_by
            # Read the module globals directly: a function call per trampoline call is measurable.
            mutant_under_test, target = dispatch.resolved
            if mutant_under_test is not _mutant_under_test:
                mutant_under_test, target = resolve()

            if target is not None:
                if is_classmethod:
                    # for @classmethod, the first arg is cls. Getting the method from cls binds it
                    # to the subclass, even if it's declared on the parent class.
                    return get_class_attribute(args[0], target.__name__)(*args[1:], **kwargs)
                return target(*args, **kwargs)

            if "_mutmut_orig" not in mutants_dict:
                # The mutants dict is only filled after the class body has run, so a method
                # called from the class body itself, for example ``CONST = compute(21)``, has
                # no entry yet. Call the undecorated function.
                return decorated_func(*args, **kwargs)

            if mutant_under_test == "fail":
                raise MutmutProgrammaticFailException(
                    "Verifying setup. At least one test should fail if mutations cause errors."
                )

            # the stats run
            orig_func = mutants_dict["_mutmut_orig"]
            call_args: tuple[Any, ...] = args
            if is_classmethod:
                call_args = args[1:]
                orig_func = get_class_attribute(args[0], orig_func.__name__)
            if orig_qual_name is None:
                orig = mutants_dict["_mutmut_orig"]
                orig_qual_name = f"{orig.__module__}.{mangled_name_from_mutant_name(orig.__name__)}"
            line_recorder = reachability._line_recorder
            if line_recorder is not tracked_by:
                tracked_by = line_recorder
                if line_recorder is not None:
                    track_function_lines(orig_qual_name, mutants_dict["_mutmut_orig"])
            caller_name, depth = get_call_context()
            max_depth = _dependency_tracking_depth
            if max_depth == -1 or depth < max_depth:
                record_trampoline_hit(orig_qual_name, caller=caller_name)
                token = set_call_context((orig_qual_name, depth + 1))
                try:
                    return orig_func(*call_args, **kwargs)
                finally:
                    reset_call_context(token)
            return orig_func(*call_args, **kwargs)

        dispatch = _Dispatch(resolve, trampoline)
        wrapper = _wrapper_like(decorated_func, is_classmethod, dispatch)

        def update_defaults() -> None:
            # The wrapper hands on every argument, so the mutant never uses its own defaults. A mutant
            # that changes a default only has an effect if the wrapper has the default of the mutant.
            # inspect.signature() follows __wrapped__, which has to show the same defaults.
            source: Any = decorated_func
            target = find_target(_mutant_under_test)
            if target is not None and target is not mutants_dict["_mutmut_orig"]:
                source = getattr(target, "__func__", target)  # of a classmethod, which is bound
            wrapper.__defaults__ = source.__defaults__
            wrapper.__kwdefaults__ = source.__kwdefaults__
            wrapper.__wrapped__ = source

        def on_complete() -> None:
            # The first name is that of a mutant, if there is one: the original comes last.
            function_name, separator, _ = next(iter(mutants_dict)).rpartition("__mutmut_")
            if separator:
                _update_defaults.setdefault(f"{module}.{function_name}", []).append(update_defaults)
                # The module may be imported while the mutant is active.
                update_defaults()

        if isinstance(mutants_dict, MutantDict):
            mutants_dict.on_complete = on_complete

        return wrapper  # type: ignore

    return mutmut_mutated
