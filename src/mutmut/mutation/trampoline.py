import inspect
import os
from collections.abc import Callable
from functools import wraps
from typing import Annotated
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

TReturn = TypeVar("TReturn")
MutantDict = Annotated[dict[str, Callable[..., TReturn]], "Mutant"]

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
    _mutant_under_test = name
    os.environ["MUTANT_UNDER_TEST"] = name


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

        # The value of the active mutant last seen, and the function a call goes to for it: the
        # active mutant if it is one of this function's, else the original; None for "fail" and
        # "stats". It is looked up again only when the active mutant changes: a trampoline runs on
        # every call of a mutated function, so splitting the mutant name on every call is
        # measurable. One tuple, so that a thread never sees the function of another mutant.
        resolved: tuple[object, Callable[..., Any] | None] = (_UNRESOLVED, None)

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

        def trampoline(*args: P.args, **kwargs: P.kwargs) -> R:
            nonlocal orig_qual_name, tracked_by, resolved
            # Read the module globals directly: a function call per trampoline call is measurable.
            mutant_under_test = _mutant_under_test
            resolved_for, target = resolved
            if mutant_under_test is not resolved_for:
                if "_mutmut_orig" not in mutants_dict:
                    # The mutants dict is only filled after the class body has run, so a method
                    # called from the class body itself, for example ``CONST = compute(21)``, has
                    # no entry yet. Call the undecorated function, and do not keep it in
                    # ``resolved``: once the dict is filled, calls have to reach the mutant.
                    return decorated_func(*args, **kwargs)
                target = find_target(mutant_under_test)
                resolved = (mutant_under_test, target)

            if target is not None:
                if is_classmethod:
                    # for @classmethod, the first arg is cls. Getting the method from cls binds it
                    # to the subclass, even if it's declared on the parent class. Inlined
                    # get_class_attribute(), which costs a call.
                    cls = args[0]
                    name = target.__name__
                    func = type.__getattribute__(cls, name) if isinstance(cls, type) else getattr(cls, name)
                    return func(*args[1:], **kwargs)
                return target(*args, **kwargs)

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

        # ensure that inspect calls still produce the same result for the trampoline
        # @wraps sadly does not preserve this, so we do all cases manually here
        if inspect.isgeneratorfunction(decorated_func):

            @wraps(decorated_func)
            def _trampoline_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:  # type: ignore
                # ``return`` the delegation result so a generator's StopIteration value
                # (``return`` inside the generator) is forwarded to the caller's
                # ``yield from``, matching the PEP 380 expansion.
                return (yield from trampoline(*args, **kwargs))  # type: ignore
        elif inspect.iscoroutinefunction(decorated_func):

            @wraps(decorated_func)
            async def _trampoline_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:  # type: ignore
                return await trampoline(*args, **kwargs)  # type: ignore
        elif inspect.isasyncgenfunction(decorated_func):

            @wraps(decorated_func)
            async def _trampoline_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:  # type: ignore
                # Forward the full async-generator protocol (asend/athrow/aclose) to the inner
                # generator. A bare ``async for`` only forwards iteration, so aclose()/athrow()
                # would hit this wrapper instead of the wrapped generator -- breaking deterministic
                # cleanup (``finally:`` / ``except GeneratorExit:`` running synchronously on close)
                # and exception injection. This mirrors the PEP 380 ``yield from`` expansion,
                # adapted for the async-generator protocol. See
                # https://github.com/boxed/mutmut/issues/525.
                gen = trampoline(*args, **kwargs)  # type: ignore
                try:
                    yielded = await gen.asend(None)  # type: ignore
                    while True:
                        try:
                            sent = yield yielded
                        except GeneratorExit:
                            # caller closed us -> close the inner generator and propagate
                            await gen.aclose()  # type: ignore
                            raise
                        except BaseException as exc:
                            # caller threw into us -> forward the exception into the inner generator
                            yielded = await gen.athrow(exc)  # type: ignore
                        else:
                            # normal resume (__anext__ / asend) -> forward the sent value
                            yielded = await gen.asend(sent)  # type: ignore
                except StopAsyncIteration:
                    return
                finally:
                    await gen.aclose()  # type: ignore
        else:
            # A synchronous function needs no second frame: the trampoline itself takes the
            # function's name, docstring, ``__wrapped__`` and so its signature.
            _trampoline_wrapper = wraps(decorated_func)(trampoline)  # type: ignore[assignment]

        # ``wraps`` copies neither of these, and code that reads a function's defaults from the
        # function, not from ``inspect.signature``, would get None for every mutated function.
        # The wrapper takes ``*args, **kwargs``, so the defaults do not change how it is called.
        _trampoline_wrapper.__defaults__ = decorated_func.__defaults__  # type: ignore
        _trampoline_wrapper.__kwdefaults__ = decorated_func.__kwdefaults__  # type: ignore

        return _trampoline_wrapper  # type: ignore

    return mutmut_mutated
