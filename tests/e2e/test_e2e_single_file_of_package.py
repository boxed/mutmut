import os
import subprocess
import sys

import pytest


@pytest.fixture
def project(tmp_path):
    package = tmp_path / "src" / "pkg"
    package.mkdir(parents=True)
    (tmp_path / "tests").mkdir()
    (package / "__init__.py").write_text("from pkg.calc import add\nfrom pkg.text import shout\n")
    (package / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (package / "text.py").write_text("def shout(s):\n    return s.upper()\n")
    (tmp_path / "tests" / "test_pkg.py").write_text("import pkg\n\ndef test_add():\n    assert pkg.add(2, 3) == 5\n")
    return tmp_path


def _mutmut_run(project, config):
    (project / "pyproject.toml").write_text(f"[tool.mutmut]\n{config}\n")
    return subprocess.run(
        [sys.executable, "-m", "mutmut", "run", "--max-children", "1"],
        cwd=project,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        capture_output=True,
        encoding="utf-8",
        timeout=90,
    )


def test_failure_explains_only_mutate_and_the_suggested_config_works(project):
    result = _mutmut_run(project, 'source_paths = ["src/pkg/calc.py"]')

    assert result.returncode == 1
    assert "import it: src/pkg/__init__.py, src/pkg/text.py\n" in result.stdout
    suggested = [line.strip() for line in result.stdout.splitlines() if line.startswith("    source_paths = ")]
    suggested += [line.strip() for line in result.stdout.splitlines() if line.startswith("    only_mutate = ")]
    assert suggested == ['source_paths = ["src/pkg/"]', 'only_mutate = ["src/pkg/calc.py"]']

    result = _mutmut_run(project, "\n".join(suggested))

    assert result.returncode == 0, result.stdout + result.stderr
    assert "1/1  🎉 1" in result.stdout
    assert not (project / "mutants" / "src" / "pkg" / "text.py.meta").exists()


def test_single_file_that_works_without_the_rest_of_the_package_still_runs(project):
    (project / "src" / "pkg" / "__init__.py").write_text("")
    (project / "tests" / "test_pkg.py").write_text(
        "from pkg.calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n"
    )

    result = _mutmut_run(project, 'source_paths = ["src/pkg/calc.py"]')

    assert result.returncode == 0, result.stdout + result.stderr
    assert "1/1  🎉 1" in result.stdout
    assert "only_mutate" not in result.stdout


def test_failure_of_a_complete_package_does_not_mention_only_mutate(project):
    (project / "tests" / "test_pkg.py").write_text("def test_fails():\n    assert False\n")

    result = _mutmut_run(project, 'source_paths = ["src/pkg/calc.py"]\nalso_copy = ["src/pkg"]')

    assert result.returncode == 1
    assert "failed to collect stats" in result.stdout
    assert "only_mutate" not in result.stdout
