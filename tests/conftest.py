import os
from typing import Any

import pytest

import mutmut.configuration
import mutmut.mutation.trampoline


@pytest.fixture(autouse=True)
def reset_config():
    mutmut.configuration.reset_config()


@pytest.fixture(autouse=True)
def restore_mutant_under_test():
    """Restore the active mutant, the dependency tracking depth and their env vars after each test.

    set_mutant_under_test() and set_dependency_tracking_depth() write module globals and os.environ,
    so a test that calls them, directly or through mutmut, would otherwise change the next test.
    """
    trampoline = mutmut.mutation.trampoline
    saved_globals = {name: getattr(trampoline, name) for name in ("_mutant_under_test", "_dependency_tracking_depth")}
    saved_env = {
        key: os.environ.get(key) for key in ("MUTANT_UNDER_TEST", "MUTMUT_DEPENDENCY_DEPTH", "OS_ACTIVITY_MODE")
    }
    yield
    for name, value in saved_globals.items():
        setattr(trampoline, name, value)
    for key, env_value in saved_env.items():
        if env_value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = env_value


@pytest.fixture(name="patch_config")
def monkeypatch_config_get(monkeypatch):
    """Utility to overwrite values in the loaded Config and future instances.

    Mutates the singleton instance in place (rather than patching the ``config()``
    accessor) so the change is visible to every module that already imported
    ``config`` by reference (``from mutmut.configuration import config``). Values
    are also reapplied after ``reset_config()`` reloads the singleton.
    """
    overrides: dict[str, Any] = {}
    load_config = mutmut.configuration._load_config

    def load_config_with_overrides() -> mutmut.configuration.Config:
        cfg = load_config()
        for config_name, value in overrides.items():
            setattr(cfg, config_name, value)
        return cfg

    monkeypatch.setattr(mutmut.configuration, "_load_config", load_config_with_overrides)

    def patch_config(config_name: str, value: Any):
        cfg = mutmut.configuration.config()
        assert hasattr(cfg, config_name)
        overrides[config_name] = value
        monkeypatch.setattr(cfg, config_name, value)

    return patch_config
