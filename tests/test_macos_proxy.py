import os
import subprocess
import sys
import urllib.request

import pytest

import mutmut
from mutmut.__main__ import _disable_macos_logging_in_forkserver_mode
from mutmut.__main__ import _pin_macos_proxy_settings


def test_macos_proxy_lookups_are_answered_from_one_pre_fork_query(monkeypatch):
    calls = []
    settings = {"exclude_simple": False, "exceptions": ["*.local", "169.254/16"]}
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        urllib.request, "_get_proxies", lambda: calls.append("proxies") or {"http": "http://proxy:3128"}, raising=False
    )
    monkeypatch.setattr(
        urllib.request, "_get_proxy_settings", lambda: calls.append("settings") or settings, raising=False
    )

    _pin_macos_proxy_settings()
    for _ in range(3):  # what forked children call; none may reach SystemConfiguration again
        assert urllib.request._get_proxies() == {"http": "http://proxy:3128"}
        cached = urllib.request._get_proxy_settings()
        assert urllib.request._proxy_bypass_macosx_sysconf("build.local", cached)
        assert urllib.request._proxy_bypass_macosx_sysconf("169.254.1.2", cached)
        assert not urllib.request._proxy_bypass_macosx_sysconf("example.com", cached)
    assert calls == ["proxies", "settings"]


def test_other_platforms_are_left_alone(monkeypatch):
    sentinel = object()
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(urllib.request, "_get_proxies", sentinel, raising=False)
    _pin_macos_proxy_settings()
    assert urllib.request._get_proxies is sentinel


@pytest.mark.parametrize(
    "platform, isolation, before, after",
    [
        ("darwin", "forkserver", None, "disable"),
        ("darwin", "forkserver", "default", "default"),  # set by the user
        ("darwin", "fork", None, None),
        ("darwin", "spawn", None, None),
        ("linux", "forkserver", None, None),
    ],
)
def test_macos_logging_is_only_disabled_for_forkserver(tmp_path, monkeypatch, platform, isolation, before, after):
    (tmp_path / "src").mkdir()
    (tmp_path / "pyproject.toml").write_text(f'[tool.mutmut]\nprocess_isolation = "{isolation}"\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OS_ACTIVITY_MODE", raising=False)
    if before is not None:
        monkeypatch.setenv("OS_ACTIVITY_MODE", before)
    mutmut._reset_globals()
    try:
        monkeypatch.setattr(sys, "platform", platform)
        _disable_macos_logging_in_forkserver_mode()
    finally:
        mutmut._reset_globals()
    assert os.environ.get("OS_ACTIVITY_MODE") == after


@pytest.mark.skipif(sys.platform != "darwin", reason="only for macOS")
def test_tests_run_without_macos_logging_in_forkserver_mode(tmp_path):
    (tmp_path / "src/quiet_app").mkdir(parents=True)
    (tmp_path / "src/quiet_app/__init__.py").write_text("def one():\n    return 1\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_quiet_app.py").write_text(
        "import os\n\nfrom quiet_app import one\n\n\n"
        "def test_one():\n    assert os.environ['OS_ACTIVITY_MODE'] == 'disable'\n    assert one() == 1\n"
    )
    (tmp_path / "pyproject.toml").write_text(
        '[tool.mutmut]\nsource_paths = ["src/"]\nprocess_isolation = "forkserver"\n'
    )
    env = {key: value for key, value in os.environ.items() if key not in ("MUTANT_UNDER_TEST", "OS_ACTIVITY_MODE")}
    result = subprocess.run(
        [sys.executable, "-m", "mutmut", "run", "--exit-code"], cwd=tmp_path, env=env, capture_output=True, timeout=60
    )
    assert result.returncode == 0, result.stdout + result.stderr
