"""Explicit test-edit policy shared by tools, controller and apply gates.

Opt-in ``allow_test_edits`` requires at least one independent check. Independence
here is syntactic: the check command must not name any changed test file through
the existing check-target matcher. A generic runner such as ``pytest`` or
``python -c "pass"`` therefore counts as independent; the host remains
responsible for making the check meaningful for the test change.
"""

from __future__ import annotations

from fnmatch import fnmatchcase
import os
from pathlib import Path
import re
import shlex
from typing import Any, Iterable

from .task import TaskEnvelope

_TEST_DIRS = {"test", "tests", "__tests__"}
_TEST_NAME_PATTERNS = (
    "test_*.py",
    "*_test.py",
    "*_spec.py",
    "*.test.*",
    "*.spec.*",
)
_CS_TEST_RE = re.compile(r"Tests?\.cs$")


def normalize_path(path: str) -> str:
    """Collapse duplicate slashes, ``./`` segments and backslashes to posix."""
    slash = path.replace("\\", "/")
    return "/".join(part for part in slash.split("/") if part not in {"", "."})


def _norm(path: str) -> str:
    return normalize_path(path).casefold()


def _is_glob(pattern: str) -> bool:
    return any(char in pattern for char in "*?[")


def _matches_explicit(normalized: str, explicit: Iterable[str]) -> bool:
    for raw in explicit:
        raw_slash = raw.replace("\\", "/")
        is_directory = raw_slash.endswith("/") or raw.endswith("\\")
        pattern = _norm(raw)
        if not pattern:
            continue
        if _is_glob(pattern):
            if fnmatchcase(normalized, pattern):
                return True
        elif is_directory and normalized.startswith(pattern + "/"):
            return True
        elif normalized == pattern:
            return True
    return False


def is_test_file(path: str, explicit: Iterable[str] = ()) -> bool:
    normalized_raw = normalize_path(path)
    normalized = normalized_raw.casefold()
    if _matches_explicit(normalized, explicit):
        return True
    *directories, name = normalized.split("/")
    if any(part in _TEST_DIRS for part in directories):
        return True
    if any(fnmatchcase(name, pattern) for pattern in _TEST_NAME_PATTERNS):
        return True
    original_name = normalized_raw.rsplit("/", 1)[-1]
    return bool(_CS_TEST_RE.search(original_name))


def changed_test_files(task: TaskEnvelope, changed: Iterable[str]) -> list[str]:
    return sorted(name for name in changed if is_test_file(name, task.test_files))


def check_target_matches(checks: Iterable[str], changed: Iterable[str]) -> list[str]:
    targets = set()
    for command in checks:
        try:
            for token in shlex.split(command, posix=False):
                path = token.strip('"\'').split("::", 1)[0].replace("\\", "/").removeprefix("./")
                targets.add(os.path.normcase(path).replace("\\", "/"))
        except ValueError:
            continue
    protected = []
    for name in changed:
        normalized = os.path.normcase(name.replace("\\", "/")).replace("\\", "/")
        for target in targets:
            if target == ".":
                match = Path(name).name.startswith("test_") or Path(name).name.endswith("_test.py")
            else:
                match = (
                    normalized == target
                    or normalized.startswith(target.rstrip("/") + "/")
                    or fnmatchcase(normalized, target)
                )
            if match:
                protected.append(name)
                break
    return protected


def check_target_issues(task: TaskEnvelope, changed: Iterable[str]) -> list[str]:
    changed = list(changed)
    if task.allow_test_edits:
        test_files = set(changed_test_files(task, changed))
        changed = [name for name in changed if name not in test_files]
    protected = check_target_matches(task.checks, changed)
    return ["do not change an explicit check target: " + ", ".join(protected)] if protected else []


def test_edit_issues(task: TaskEnvelope, changed: Iterable[str]) -> list[str]:
    test_files = changed_test_files(task, changed)
    if not test_files:
        return []
    if not task.allow_test_edits:
        return [
            "test file edits are forbidden unless allow_test_edits=true: " + ", ".join(test_files)
        ]
    # Independence is syntactic: any command that does not explicitly target
    # the changed test files satisfies the opt-in gate.
    independent = [
        command for command in task.checks if not check_target_matches((command,), test_files)
    ]
    if not independent:
        return [
            "test file edits require an independent check that does not target changed tests: "
            + ", ".join(test_files)
        ]
    return []


def annotate_test_edits(result: dict[str, Any], task: TaskEnvelope, changed: Iterable[str]) -> list[str]:
    test_files = changed_test_files(task, changed)
    result["test_edits"] = bool(test_files)
    result["test_files"] = test_files
    return test_files
