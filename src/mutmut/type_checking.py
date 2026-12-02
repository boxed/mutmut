import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from typing import cast


@dataclass
class TypeCheckingError:
    file_path: Path
    line_number: int
    """line number (first line is 1)"""
    error_description: str


def run_type_checker(type_check_command: list[str]) -> list[TypeCheckingError]:
    errors = []

    completed_process = subprocess.run(type_check_command, capture_output=True, encoding="utf-8")

    if completed_process.returncode not in (0, 1) or (
        completed_process.returncode == 1 and not completed_process.stdout.strip()
    ):
        raise Exception(
            f"type check command failed with exit status {completed_process.returncode}. "
            f"Got: {completed_process.stdout} (stderr: {completed_process.stderr})"
        )

    try:
        if "mypy" in type_check_command:
            # mypy prints a lone newline (not an empty string) when it found no errors
            report = [json.loads(line) for line in completed_process.stdout.splitlines() if line.strip()]
        else:
            report = json.loads(completed_process.stdout)
    except json.JSONDecodeError:
        raise Exception(
            f"type check command did not return JSON. Got: {completed_process.stdout} (stderr: {completed_process.stderr})"
        )

    if "pyrefly" in type_check_command:
        errors = parse_pyrefly_report(cast(dict[str, Any], report))
    elif "mypy" in type_check_command:
        errors = parse_mypy_report(report)
    elif "ty" in type_check_command:
        errors = parse_ty_report(report)
    else:
        errors = parse_pyright_report(cast(dict[str, Any], report))

    return errors


def parse_pyright_report(result: dict[str, Any]) -> list[TypeCheckingError]:
    if "generalDiagnostics" not in result:
        raise Exception(f'Invalid pyright report. Could not find key "generalDiagnostics". Found: {set(result.keys())}')

    errors = []
    for diagnostic in result["generalDiagnostics"]:
        errors.append(
            TypeCheckingError(
                file_path=Path(diagnostic["file"]),
                line_number=diagnostic["range"]["start"]["line"] + 1,
                error_description=diagnostic["message"],
            )
        )

    return errors


def parse_pyrefly_report(result: dict[str, Any]) -> list[TypeCheckingError]:
    if "errors" not in result:
        raise Exception(f'Invalid pyrefly report. Could not find key "errors". Found: {set(result.keys())}')

    errors = []

    for error in result["errors"]:
        errors.append(
            TypeCheckingError(
                file_path=Path(error["path"]).absolute(),
                line_number=error["line"],
                error_description=error["concise_description"],
            )
        )

    return errors


def parse_mypy_report(result: list[dict[str, Any]]) -> list[TypeCheckingError]:
    errors = []

    for diagnostic in result:
        if diagnostic["severity"] != "error":
            continue
        errors.append(
            TypeCheckingError(
                file_path=Path(diagnostic["file"]).absolute(),
                line_number=diagnostic["line"],
                error_description=diagnostic["message"],
            )
        )

    return errors


def parse_ty_report(result: list[dict[str, Any]]) -> list[TypeCheckingError]:
    errors = []

    for diagnostic in result:
        # assuming the gitlab code quality report format, these severities seem okay
        # https://docs.gitlab.com/ci/testing/code_quality/#code-quality-report-format
        if diagnostic["severity"] not in ("major", "critical", "blocker"):
            continue
        errors.append(
            TypeCheckingError(
                file_path=Path(diagnostic["location"]["path"]).absolute(),
                line_number=diagnostic["location"]["positions"]["begin"]["line"],
                error_description=diagnostic["description"],
            )
        )

    return errors
