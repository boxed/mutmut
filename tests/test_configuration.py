import subprocess
import sys
from pathlib import Path

import pytest

from mutmut.configuration import Config
from mutmut.configuration import ForkServerWarmup
from mutmut.configuration import ProcessIsolation
from mutmut.configuration import _config_reader
from mutmut.configuration import _guess_source_paths
from mutmut.configuration import _load_config
from mutmut.configuration import config
from mutmut.configuration import get_mutants_dir
from mutmut.configuration import reset_config


@pytest.fixture(autouse=True)
def reset_config_singleton():
    """Reset config singleton before and after each test."""
    reset_config()
    yield
    reset_config()


@pytest.fixture
def in_tmp_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Change to a temporary directory for the duration of the test."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


class TestConfigSingleton:
    def test_get_loads_config(self, in_tmp_dir: Path):
        (in_tmp_dir / "src").mkdir()
        cfg = config()
        assert cfg is not None
        assert isinstance(cfg, Config)

    def test_get_returns_same_instance(self, in_tmp_dir: Path):
        (in_tmp_dir / "src").mkdir()
        config1 = config()
        config2 = config()
        assert config1 is config2

    def test_reset_clears_singleton(self, in_tmp_dir: Path):
        (in_tmp_dir / "src").mkdir()
        config1 = config()
        reset_config()
        config2 = config()
        assert config1 is not config2

    def test_patch_config_survives_reset(self, in_tmp_dir: Path, patch_config):
        (in_tmp_dir / "src").mkdir()
        command = ["mypy", "src", "--output", "json"]
        patch_config("type_check_command", command)

        reset_config()

        assert config().type_check_command == command


class TestProcessIsolationConfig:
    def _write_pyproject(self, in_tmp_dir: Path, body: str) -> None:
        (in_tmp_dir / "src").mkdir()
        (in_tmp_dir / "pyproject.toml").write_text(f"[tool.mutmut]\n{body}\n")

    def test_defaults(self, in_tmp_dir: Path):
        self._write_pyproject(in_tmp_dir, "")
        cfg = config()
        expected = ProcessIsolation.SPAWN if sys.platform == "win32" else ProcessIsolation.FORK
        assert cfg.process_isolation == expected
        assert cfg.forkserver_warmup == ForkServerWarmup.COLLECT
        assert cfg.max_forkserver_restarts == 3
        assert cfg.preload_modules == []
        assert cfg.preload_modules_file is None

    def test_preload_modules_list(self, in_tmp_dir: Path):
        self._write_pyproject(in_tmp_dir, 'preload_modules = ["json", "decimal"]')
        assert config().preload_modules == ["json", "decimal"]

    @pytest.mark.skipif(sys.platform == "win32", reason="Forking not supported on Windows")
    def test_forkserver_selected(self, in_tmp_dir: Path):
        self._write_pyproject(in_tmp_dir, 'process_isolation = "forkserver"')
        assert config().process_isolation == ProcessIsolation.FORKSERVER

    def test_spawn_selected(self, in_tmp_dir: Path):
        self._write_pyproject(in_tmp_dir, 'process_isolation = "spawn"')
        assert config().process_isolation == ProcessIsolation.SPAWN

    @pytest.mark.skipif(sys.platform != "win32", reason="Only Windows lacks os.fork")
    @pytest.mark.parametrize("isolation", ["fork", "forkserver"])
    def test_forking_isolation_falls_back_to_spawn_on_windows(self, in_tmp_dir: Path, isolation: str):
        self._write_pyproject(in_tmp_dir, f'process_isolation = "{isolation}"')
        with pytest.warns(UserWarning, match="needs os.fork"):
            assert _load_config().process_isolation == ProcessIsolation.SPAWN

    def test_invalid_process_isolation_raises(self, in_tmp_dir: Path):
        self._write_pyproject(in_tmp_dir, 'process_isolation = "bogus"')
        with pytest.raises(ValueError, match="Invalid process_isolation value"):
            _load_config()

    def test_invalid_forkserver_warmup_raises(self, in_tmp_dir: Path):
        self._write_pyproject(in_tmp_dir, 'forkserver_warmup = "bogus"')
        with pytest.raises(ValueError, match="Invalid forkserver_warmup value"):
            _load_config()


class TestShouldMutateFile:
    @staticmethod
    def _get_config(only_mutate: list[str], do_not_mutate: list[str]) -> Config:
        # only the "only_mutate" and "do_not_mutate" configs are important for these tests
        return Config(
            only_mutate=only_mutate,
            do_not_mutate=do_not_mutate,
            do_not_mutate_patterns=[],
            also_copy=[],
            max_stack_depth=-1,
            debug=False,
            source_paths=[],
            resolved_mutated_source_paths=[],
            pytest_add_cli_args=[],
            pytest_add_cli_args_test_selection=[],
            mutate_only_covered_lines=False,
            timeout_multiplier=15.0,
            timeout_constant=1.0,
            type_check_command=[],
            track_dependencies=True,
            dependency_tracking_depth=-1,
            cache_invalidation_files=[],
            cache_invalidation_exclude=[],
            on_dependency_change="warn",
            use_git_change_detection=True,
            process_isolation=ProcessIsolation.FORK,
            forkserver_warmup=ForkServerWarmup.COLLECT,
            max_forkserver_restarts=3,
            preload_modules_file=None,
            log_to_file=False,
            log_file_path="mutants/mutmut-debug.log",
        )

    def test_ignores_non_python_files(self):
        config = self._get_config(
            only_mutate=[],
            do_not_mutate=[],
        )
        assert config.should_mutate("foo.txt") is False
        assert config.should_mutate("foo.js") is False
        assert config.should_mutate("foo") is False

    def test_includes_python_files(self):
        config = self._get_config(
            only_mutate=[],
            do_not_mutate=[],
        )
        assert config.should_mutate("foo.py") is True
        assert config.should_mutate("src/foo.py") is True

    def test_respects_do_not_mutate_exact_match(self):
        config = self._get_config(
            only_mutate=[],
            do_not_mutate=["foo.py"],
        )
        assert config.should_mutate("foo.py") is False
        assert config.should_mutate("bar.py") is True

    def test_respects_do_not_mutate_glob_pattern(self):
        config = self._get_config(
            only_mutate=[],
            do_not_mutate=["**/test_*.py", "src/ignore_*.py"],
        )
        assert config.should_mutate("tests/test_foo.py") is False
        assert config.should_mutate("src/ignore_me.py") is False
        assert config.should_mutate("src/keep_me.py") is True

    def test_respects_only_mutate(self):
        config = self._get_config(
            # without a glob, the `src/` is pointless
            only_mutate=["src/", "foo/*"],
            do_not_mutate=[],
        )
        assert config.should_mutate("tests/test_foo.py") is False
        assert config.should_mutate("src/main.py") is False
        assert config.should_mutate("foo/main.py") is True
        assert config.should_mutate("foo/nested/main.py") is True

    def test_respects_only_mutate_with_do_not_mutate(self):
        config = self._get_config(
            only_mutate=["src/api/*"],
            do_not_mutate=["src/api/models/*"],
        )
        # matched by only_mutate
        assert config.should_mutate("src/api/endpoints/user.py") is True
        # matched by only_mutate but excluded by do_not_mutate
        assert config.should_mutate("src/api/models/user.py") is False
        # not matched by only_mutate
        assert config.should_mutate("src/services/user.py") is False

    def test_accepts_path_objects(self):
        config = self._get_config(
            only_mutate=[],
            do_not_mutate=["foo.py"],
        )
        assert config.should_mutate(Path("foo.py")) is False
        assert config.should_mutate(Path("bar.py")) is True


class TestConfigReaderPyprojectToml:
    def test_reads_from_pyproject_toml(self, in_tmp_dir: Path):
        (in_tmp_dir / "pyproject.toml").write_text("""
[tool.mutmut]
debug = true
max_stack_depth = 10
source_paths = ["src", "lib"]
do_not_mutate = ["**/migrations/*"]
""")
        reader = _config_reader()
        assert reader("debug", False) is True
        assert reader("max_stack_depth", -1) == 10
        assert reader("source_paths", []) == ["src", "lib"]
        assert reader("do_not_mutate", []) == ["**/migrations/*"]

    def test_wraps_bare_string_for_list_option(self, in_tmp_dir: Path):
        (in_tmp_dir / "pyproject.toml").write_text("""
[tool.mutmut]
source_paths = "src"
""")
        reader = _config_reader()
        assert reader("source_paths", []) == ["src"]

    def test_returns_default_for_missing_key(self, in_tmp_dir: Path):
        (in_tmp_dir / "pyproject.toml").write_text("""
[tool.mutmut]
debug = true
""")
        reader = _config_reader()
        assert reader("nonexistent", "default_value") == "default_value"
        assert reader("max_stack_depth", -1) == -1

    def test_handles_missing_mutmut_section(self, in_tmp_dir: Path):
        (in_tmp_dir / "pyproject.toml").write_text("""
[tool.other]
foo = "bar"
""")
        # Should fall through to setup.cfg reader
        reader = _config_reader()
        assert reader("debug", False) is False


class TestConfigReaderSetupCfg:
    def test_reads_from_setup_cfg(self, in_tmp_dir: Path):
        (in_tmp_dir / "setup.cfg").write_text("""
[mutmut]
debug = true
max_stack_depth = 5
source_paths = src
""")
        reader = _config_reader()
        assert reader("debug", False) is True
        assert reader("max_stack_depth", -1) == 5
        assert reader("source_paths", []) == ["src"]

    def test_parses_multiline_list(self, in_tmp_dir: Path):
        (in_tmp_dir / "setup.cfg").write_text("""
[mutmut]
do_not_mutate =
    **/migrations/*
    **/test_*.py
    src/generated.py
""")
        reader = _config_reader()
        assert reader("do_not_mutate", []) == [
            "**/migrations/*",
            "**/test_*.py",
            "src/generated.py",
        ]

    def test_parses_bool_values(self, in_tmp_dir: Path):
        (in_tmp_dir / "setup.cfg").write_text("""
[mutmut]
debug = true
""")
        reader = _config_reader()
        assert reader("debug", False) is True

        (in_tmp_dir / "setup.cfg").write_text("""
[mutmut]
debug = 1
""")
        reader = _config_reader()
        assert reader("debug", False) is True

        (in_tmp_dir / "setup.cfg").write_text("""
[mutmut]
debug = false
""")
        reader = _config_reader()
        assert reader("debug", False) is False

    def test_parses_int_values(self, in_tmp_dir: Path):
        (in_tmp_dir / "setup.cfg").write_text("""
[mutmut]
max_stack_depth = 42
""")
        reader = _config_reader()
        assert reader("max_stack_depth", -1) == 42

    def test_returns_default_for_missing_section(self, in_tmp_dir: Path):
        (in_tmp_dir / "setup.cfg").write_text("""
[other]
foo = bar
""")
        reader = _config_reader()
        assert reader("debug", False) is False

    def test_returns_default_for_missing_key(self, in_tmp_dir: Path):
        (in_tmp_dir / "setup.cfg").write_text("""
[mutmut]
debug = true
""")
        reader = _config_reader()
        assert reader("nonexistent", "default") == "default"


class TestConfigReaderPriority:
    def test_pyproject_toml_takes_precedence(self, in_tmp_dir: Path):
        (in_tmp_dir / "pyproject.toml").write_text("""
[tool.mutmut]
debug = true
""")
        (in_tmp_dir / "setup.cfg").write_text("""
[mutmut]
debug = false
""")
        reader = _config_reader()
        assert reader("debug", False) is True


class TestGuessPathsToMutate:
    def test_guesses_lib_directory(self, in_tmp_dir: Path):
        (in_tmp_dir / "lib").mkdir()
        assert _guess_source_paths() == ["lib"]

    def test_guesses_src_directory(self, in_tmp_dir: Path):
        (in_tmp_dir / "src").mkdir()
        assert _guess_source_paths() == ["src"]

    def test_prefers_lib_over_src(self, in_tmp_dir: Path):
        (in_tmp_dir / "lib").mkdir()
        (in_tmp_dir / "src").mkdir()
        assert _guess_source_paths() == ["lib"]

    def test_guesses_directory_matching_cwd_name(self, in_tmp_dir: Path):
        # tmp_path has a random name, create a subdir matching it
        dir_name = in_tmp_dir.name
        (in_tmp_dir / dir_name).mkdir()
        assert _guess_source_paths() == [dir_name]

    def test_guesses_py_file_matching_cwd_name(self, in_tmp_dir: Path):
        dir_name = in_tmp_dir.name
        (in_tmp_dir / f"{dir_name}.py").touch()
        assert _guess_source_paths() == [f"{dir_name}.py"]

    def test_raises_when_cannot_guess(self, in_tmp_dir: Path):
        with pytest.raises(FileNotFoundError, match="Could not figure out"):
            _guess_source_paths()


class TestLoadConfig:
    def test_loads_all_config_values(self, in_tmp_dir: Path):
        (in_tmp_dir / "pyproject.toml").write_text(r"""
[tool.mutmut]
debug = true
max_stack_depth = 10
source_paths = ["src"]
only_mutate=["**/foo.py"]
do_not_mutate = ["**/test_*.py"]
do_not_mutate_patterns = ['logger\.\w+\(']
do_not_mutate_node_patterns = ['\bhelp=']
pytest_add_cli_args = ["-x", "--tb=short"]
pytest_add_cli_args_test_selection = ["--no-header"]
pytest_add_cli_args_clean_run = ["-n", "auto"]
also_copy = ["fixtures"]
mutate_only_covered_lines = true
confirm_survivors = true
test_import_time_mutants = true
type_check_command = ["mypy", "--strict"]
disable_mutation_types = ["string.lower", "string.upper"]
timeout_multiplier = 5.0
timeout_constant = 0.5
""")
        (in_tmp_dir / "src").mkdir()

        config = _load_config()

        assert config.debug is True
        assert config.max_stack_depth == 10
        assert config.source_paths == [Path("src")]
        assert config.only_mutate == ["**/foo.py"]
        assert config.do_not_mutate == ["**/test_*.py"]
        assert config.do_not_mutate_patterns == [r"logger\.\w+\("]
        assert config.do_not_mutate_node_patterns == [r"\bhelp="]
        assert config.pytest_add_cli_args == ["-x", "--tb=short"]
        assert config.pytest_add_cli_args_test_selection == ["--no-header"]
        assert config.pytest_add_cli_args_clean_run == ["-n", "auto"]
        assert Path("fixtures") in config.also_copy
        assert config.mutate_only_covered_lines is True
        assert config.confirm_survivors is True
        assert config.test_import_time_mutants is True
        assert config.type_check_command == ["mypy", "--strict"]
        assert config.disable_mutation_types == ["string.lower", "string.upper"]
        assert config.timeout_multiplier == 5.0
        assert config.timeout_constant == 0.5

    def test_uses_defaults_when_no_config(self, in_tmp_dir: Path):
        (in_tmp_dir / "src").mkdir()

        config = _load_config()

        assert config.debug is False
        assert config.max_stack_depth == -1
        assert config.source_paths == [Path("src")]
        assert config.only_mutate == []
        assert config.do_not_mutate == []
        assert config.mutate_only_covered_lines is False
        assert config.confirm_survivors is False
        assert config.test_import_time_mutants is False
        assert config.timeout_multiplier == 15.0
        assert config.timeout_constant == 1.0
        assert config.type_check_command == []
        assert config.disable_mutation_types == []
        assert config.do_not_mutate_node_patterns == []
        assert config.allow_hypothesis is False
        assert config.track_dependencies is True
        assert config.dependency_tracking_depth == -1

    @pytest.mark.parametrize("value", ["0", "true", '"many"'])
    def test_rejects_invalid_spawn_mutants_per_worker(self, in_tmp_dir: Path, value: str):
        (in_tmp_dir / "src").mkdir()
        (in_tmp_dir / "pyproject.toml").write_text(f"[tool.mutmut]\nspawn_mutants_per_worker = {value}\n")
        with pytest.raises(ValueError, match="Invalid spawn_mutants_per_worker value"):
            _load_config()

    def test_rejects_unknown_mutation_type(self, in_tmp_dir: Path):
        (in_tmp_dir / "pyproject.toml").write_text("""
[tool.mutmut]
source_paths = ["src"]
disable_mutation_types = ["string.typo"]
""")
        (in_tmp_dir / "src").mkdir()

        with pytest.raises(ValueError, match=r"Unknown mutation type\(s\): string\.typo"):
            _load_config()

    def test_mutant_processes_do_not_import_libcst(self, in_tmp_dir: Path):
        """Under process_isolation = "spawn" every mutant starts a new process, which imports these modules."""
        (in_tmp_dir / "src").mkdir()
        code = (
            "import sys, mutmut.mutation.trampoline, mutmut.workers.spawn_worker, mutmut.configuration as c;"
            " c.config(); print(sorted(m for m in sys.modules if m.split('.')[0] == 'libcst'))"
        )
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
        assert result.stdout.strip() == "[]"

    def test_also_copy_includes_defaults(self, in_tmp_dir: Path):
        (in_tmp_dir / "src").mkdir()

        config = _load_config()

        assert Path("tests/") in config.also_copy
        assert Path("test/") in config.also_copy
        assert Path("setup.cfg") in config.also_copy
        assert Path("pyproject.toml") in config.also_copy
        assert Path("pytest.ini") in config.also_copy
        assert Path(".pytest.ini") in config.also_copy
        assert Path("pytest.toml") in config.also_copy
        assert Path(".pytest.toml") in config.also_copy
        assert Path("tox.ini") in config.also_copy
        assert Path("conftest.py") in config.also_copy
        assert Path("uv.lock") in config.also_copy
        assert Path("poetry.lock") in config.also_copy
        assert Path("Pipfile.lock") in config.also_copy
        assert Path("pdm.lock") in config.also_copy
        assert Path("manage.py") in config.also_copy
        assert Path("pyrefly.toml") in config.also_copy

    @pytest.mark.parametrize(
        "name, content",
        [
            ("pytest.ini", ""),
            (".pytest.ini", ""),
            ("pytest.toml", ""),
            ("tox.ini", "[pytest]\n"),
            ("setup.cfg", "[tool:pytest]\n"),
            ("pyproject.toml", "[tool.pytest.ini_options]\n"),
        ],
        ids=["pytest.ini", ".pytest.ini", "pytest.toml", "tox.ini", "setup.cfg", "pyproject.toml"],
    )
    def test_conftest_is_not_copied_when_pytest_takes_its_config_from_above(
        self, in_tmp_dir: Path, monkeypatch: pytest.MonkeyPatch, name: str, content: str
    ):
        """pytest then loads the conftest.py of the project directory, and would load the copy as well."""
        (in_tmp_dir / name).write_text(content)
        project = in_tmp_dir / "packages" / "project"
        (project / "src").mkdir(parents=True)
        monkeypatch.chdir(project)

        assert Path("conftest.py") not in _load_config().also_copy

    @pytest.mark.parametrize(
        "name, content",
        [
            ("tox.ini", "[tox]\n"),
            ("setup.cfg", "[metadata]\n"),
            ("pyproject.toml", "[tool.ruff]\n"),
            ("pyproject.toml", "not toml ["),
        ],
        ids=["tox.ini", "setup.cfg", "pyproject.toml", "pyproject.toml that cannot be read"],
    )
    def test_conftest_is_copied_when_the_file_above_does_not_configure_pytest(
        self, in_tmp_dir: Path, monkeypatch: pytest.MonkeyPatch, name: str, content: str
    ):
        (in_tmp_dir / name).write_text(content)
        project = in_tmp_dir / "packages" / "project"
        (project / "src").mkdir(parents=True)
        monkeypatch.chdir(project)

        assert Path("conftest.py") in _load_config().also_copy

    def test_conftest_is_copied_when_the_project_has_a_pytest_config_of_its_own(
        self, in_tmp_dir: Path, monkeypatch: pytest.MonkeyPatch
    ):
        (in_tmp_dir / "pytest.ini").write_text("")
        project = in_tmp_dir / "packages" / "project"
        (project / "src").mkdir(parents=True)
        (project / "tox.ini").write_text("[pytest]\n")
        monkeypatch.chdir(project)

        assert Path("conftest.py") in _load_config().also_copy


class TestMutantsDirConfig:
    def test_defaults_to_mutants(self, in_tmp_dir: Path):
        (in_tmp_dir / "src").mkdir()
        cfg = _load_config()
        assert cfg.mutants_dir == Path("mutants")
        assert cfg.log_file_path == str(Path("mutants") / "mutmut-debug.log")
        assert cfg.resolved_mutated_source_paths == [(in_tmp_dir / "mutants" / "src").resolve()]

    def test_relative_mutants_dir_from_pyproject(self, in_tmp_dir: Path):
        (in_tmp_dir / "src").mkdir()
        (in_tmp_dir / "pyproject.toml").write_text('[tool.mutmut]\nmutants_dir = ".cache/mutmut"\n')
        cfg = _load_config()
        assert cfg.mutants_dir == Path(".cache/mutmut")
        assert cfg.log_file_path == str(Path(".cache/mutmut") / "mutmut-debug.log")
        assert cfg.resolved_mutated_source_paths == [(in_tmp_dir / ".cache/mutmut/src").resolve()]

    def test_absolute_mutants_dir_from_setup_cfg(self, in_tmp_dir: Path, tmp_path_factory: pytest.TempPathFactory):
        out_dir = tmp_path_factory.mktemp("external_mutants")
        (in_tmp_dir / "src").mkdir()
        (in_tmp_dir / "setup.cfg").write_text(f"[mutmut]\nmutants_dir = {out_dir}\n")
        cfg = _load_config()
        assert cfg.mutants_dir == out_dir
        assert cfg.log_file_path == str(out_dir / "mutmut-debug.log")
        assert cfg.resolved_mutated_source_paths == [(out_dir / "src").resolve()]

    def test_explicit_log_file_path_overrides_mutants_dir_default(self, in_tmp_dir: Path):
        (in_tmp_dir / "src").mkdir()
        (in_tmp_dir / "pyproject.toml").write_text(
            '[tool.mutmut]\nmutants_dir = "build/mutants"\nlog_file_path = "custom.log"\n'
        )
        cfg = _load_config()
        assert cfg.mutants_dir == Path("build/mutants")
        assert cfg.log_file_path == "custom.log"

    @pytest.mark.parametrize("bad_value", ["", "   ", ".", "./", "..", "../..", "/"])
    def test_rejects_empty_root_or_ancestor_mutants_dir(self, in_tmp_dir: Path, bad_value: str):
        (in_tmp_dir / "src").mkdir()
        (in_tmp_dir / "pyproject.toml").write_text(f'[tool.mutmut]\nmutants_dir = "{bad_value}"\n')
        with pytest.raises(ValueError, match="Invalid mutants_dir value"):
            _load_config()

    @pytest.mark.parametrize("toml_literal", ["123", '["mutants"]'])
    def test_rejects_non_string_mutants_dir(self, in_tmp_dir: Path, toml_literal: str):
        (in_tmp_dir / "src").mkdir()
        (in_tmp_dir / "pyproject.toml").write_text(f"[tool.mutmut]\nmutants_dir = {toml_literal}\n")
        with pytest.raises(ValueError, match="Invalid mutants_dir value"):
            _load_config()

    @pytest.mark.parametrize(
        ("source_paths", "mutants_dir", "extra_config"),
        [
            ('["src"]', "src", ""),
            ('["src"]', "src/mutants", ""),
            ('["src/pkg"]', "src", ""),
            ('["src"]', "tests", ""),
            ('["src"]', "tests/mutants", ""),
            ('["src"]', "fixtures/mutants", 'also_copy = ["fixtures"]\n'),
            ('["src"]', "fixtures", 'also_copy = ["fixtures/data"]\n'),
        ],
    )
    def test_rejects_mutants_dir_overlapping_source_or_also_copy(
        self, in_tmp_dir: Path, source_paths: str, mutants_dir: str, extra_config: str
    ):
        (in_tmp_dir / "src" / "pkg").mkdir(parents=True)
        (in_tmp_dir / "pyproject.toml").write_text(
            f'[tool.mutmut]\nsource_paths = {source_paths}\nmutants_dir = "{mutants_dir}"\n{extra_config}'
        )
        with pytest.raises(ValueError, match="Invalid mutants_dir value"):
            _load_config()

    def test_allows_mutants_dir_sharing_name_prefix_with_source_path(self, in_tmp_dir: Path):
        (in_tmp_dir / "src").mkdir()
        (in_tmp_dir / "pyproject.toml").write_text(
            '[tool.mutmut]\nsource_paths = ["src"]\nmutants_dir = "src_mutants"\n'
        )
        assert _load_config().mutants_dir == Path("src_mutants")

    def test_get_mutants_dir_works_without_source_paths(self, in_tmp_dir: Path):
        assert get_mutants_dir() == Path("mutants")
        (in_tmp_dir / "pyproject.toml").write_text('[tool.mutmut]\nmutants_dir = "alt_mutants"\n')
        assert get_mutants_dir() == Path("alt_mutants")

    def test_get_mutants_dir_reads_loaded_config(self, in_tmp_dir: Path, patch_config):
        (in_tmp_dir / "src").mkdir()
        patch_config("mutants_dir", Path("patched_mutants"))
        assert get_mutants_dir() == Path("patched_mutants")
