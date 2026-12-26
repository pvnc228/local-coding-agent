"""Explicit test-edit opt-in (S07) across task, tools, controller and apply."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from local_coding_agent.controller import mediated_apply
from local_coding_agent.controller import Controller
from local_coding_agent.repository_tools import BoundedRepositoryTools
from local_coding_agent.task import TaskEnvelope
from local_coding_agent.test_policy import is_test_file

PASS_CHECK = f'"{sys.executable}" -c "pass"'
INDEPENDENT_CHECK = f'"{sys.executable}" -c "print(\'independent\')"'


class ScriptedModel:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def chat(self, messages, *, tools=None, **kwargs):
        self.requests.append({"messages": list(messages), "tools": tools})
        return self.responses.pop(0)


def _git_repo(path: Path) -> None:
    git = shutil.which("git")
    if git is None:
        pytest.skip("git unavailable")
    for args in (
        ["init", "-q"],
        ["add", "."],
        ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base", "--allow-empty"],
    ):
        completed = subprocess.run([git, *args], cwd=path, capture_output=True)
        assert completed.returncode == 0, completed.stderr.decode("utf-8", errors="replace")


def _edit_candidate(file_name: str, old: str, new: str) -> dict:
    return {
        "message": {
            "role": "assistant",
            "content": json.dumps(
                {
                    "status": "candidate",
                    "summary": "test edit",
                    "edits": [{"file": file_name, "search": old, "replace": new}],
                    "checks": [],
                    "risks": [],
                }
            ),
        }
    }


def test_task_envelope_parses_and_serializes_test_edit_fields():
    task = TaskEnvelope.from_mapping(
        {
            "id": "tests",
            "goal": "update tests",
            "files": ["tests/test_a.py"],
            "checks": ["pytest tests/test_a.py"],
            "allow_test_edits": True,
            "test_files": ["src/helper.py"],
        }
    )
    assert task.allow_test_edits is True
    assert task.test_files == ("src/helper.py",)
    data = task.as_dict()
    assert data["allow_test_edits"] is True
    assert data["test_files"] == ["src/helper.py"]
    restored = TaskEnvelope.from_mapping(data)
    assert restored == task

    default = TaskEnvelope.from_mapping({"id": "x", "goal": "g", "files": ["a.py"]})
    assert default.allow_test_edits is False
    assert default.test_files == ()
    with pytest.raises(ValueError):
        TaskEnvelope.from_mapping(
            {"id": "x", "goal": "g", "files": ["a.py"], "allow_test_edits": "yes"}
        )
    with pytest.raises(ValueError):
        TaskEnvelope.from_mapping(
            {"id": "x", "goal": "g", "files": ["a.py"], "test_files": ["../test.py"]}
        )


@pytest.mark.parametrize(
    "path",
    [
        "tests/test_a.py",
        "src/__tests__/a.js",
        "test/a.py",
        "Tests/Foo.cs",
        "pkg/test_foo.py",
        "pkg/foo_test.py",
        "src/foo.test.ts",
        "src/foo.spec.ts",
        "src/FooTests.cs",
        "src/FooTest.cs",
        "TESTS/Test_Foo.PY",
    ],
)
def test_test_file_heuristic_matches(path):
    assert is_test_file(path)


@pytest.mark.parametrize(
    "path",
    ["src/value.py", "src/tests.py", "contest.py", "latest.cs", "src/TestHelper.cs"],
)
def test_test_file_heuristic_leaves_normal_files(path):
    assert not is_test_file(path)


@pytest.mark.parametrize("path", ["src/FooTest.cs", "src/FooTests.cs", "src/foo_spec.py"])
def test_test_file_heuristic_handles_csharp_and_spec_names(path):
    assert is_test_file(path)


def test_test_file_heuristic_honors_explicit_test_files_list():
    assert is_test_file("src/helper.py", ["src/helper.py"])
    assert not is_test_file("src/helper.py", ["src/other.py"])


@pytest.mark.parametrize(
    "explicit",
    ["./src/helper.py", "src\\helper.py", "src/./helper.py", "src//helper.py"],
)
def test_explicit_test_files_paths_are_normalized(explicit):
    assert is_test_file("src/helper.py", [explicit])


def test_explicit_test_files_supports_globs_and_directories():
    assert is_test_file("pkg/foo_spec.py", ["*_spec.py"])
    assert is_test_file("tests/nested/a.py", ["tests/"])
    assert is_test_file("tests/nested/a.py", ["tests\\"])
    assert not is_test_file("src/helper.py", ["*_spec.py"])


def test_task_envelope_rejects_unsafe_test_files_like_backslash_parent():
    with pytest.raises(ValueError):
        TaskEnvelope.from_mapping(
            {"id": "x", "goal": "g", "files": ["a.py"], "test_files": ["src\\..\\secret.py"]}
        )
    with pytest.raises(ValueError):
        TaskEnvelope.from_mapping(
            {"id": "x", "goal": "g", "files": ["a.py"], "test_files": ["/abs.py"]}
        )


def test_decompose_preserves_test_edit_fields():
    from local_coding_agent.atomizer import TaskBudget, decompose

    opted_in = TaskEnvelope(
        id="split",
        goal="split",
        files=("a.py", "b.py"),
        checks=(INDEPENDENT_CHECK,),
        allow_test_edits=True,
        test_files=("src/helper.py",),
    )
    children = decompose(opted_in, TaskBudget(max_files=1)).children
    assert len(children) == 2
    assert all(child.allow_test_edits is True for child in children)
    assert all(child.test_files == ("src/helper.py",) for child in children)

    deny = TaskEnvelope(
        id="deny",
        goal="split",
        files=("src/helper.py",),
        checks=(INDEPENDENT_CHECK,),
        test_files=("src/helper.py",),
    )
    deny_children = decompose(deny, TaskBudget(max_files=1)).children
    assert deny_children[0].allow_test_edits is False
    assert deny_children[0].test_files == ("src/helper.py",)


def test_delegator_splits_and_plan_steps_preserve_test_edit_fields():
    from local_coding_agent.delegator import (
        PER_FILE,
        _failed_test_tasks,
        _task_step,
    )
    from local_coding_agent.atomizer import TaskBudget
    from local_coding_agent.test_policy import test_edit_issues

    task = TaskEnvelope(
        id="parent",
        goal="edit helper",
        files=("src/helper.py", "src/other.py"),
        checks=("python -m pytest -q test_a.py",),
        test_files=("src/helper.py",),
    )
    per_file = PER_FILE.split(task, TaskBudget())
    assert all(child.allow_test_edits is False for child in per_file)
    assert all(child.test_files == ("src/helper.py",) for child in per_file)
    helper_child = next(child for child in per_file if child.files == ("src/helper.py",))
    assert test_edit_issues(helper_child, helper_child.files)

    opted = TaskEnvelope(
        id="parent",
        goal="edit tests",
        files=("tests/test_value.py",),
        checks=("python -m pytest -q test_value.py",),
        allow_test_edits=True,
        test_files=("src/helper.py",),
    )
    failed_checks = [{
        "command": "python -m pytest -q test_value.py",
        "passed": False,
        "stdout": "FAILED test_value.py::test_one\nFAILED test_value.py::test_two\n",
    }]
    children, error = _failed_test_tasks(opted, failed_checks)
    assert error is None and len(children) == 2
    assert all(child.allow_test_edits is True for child in children)
    assert all(child.test_files == ("src/helper.py",) for child in children)

    step_child = _task_step(
        opted,
        0,
        {"goal": "step", "files": ["tests/test_value.py"], "check": "python -m pytest -q test_value.py"},
    )
    assert step_child.allow_test_edits is True
    assert step_child.test_files == ("src/helper.py",)


def test_generic_pytest_command_counts_as_syntactically_independent(tmp_path):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_a.py").write_text("def test_a():\n    assert 1 == 2\n", encoding="utf-8")
    task = TaskEnvelope(
        id="generic",
        goal="edit test",
        files=("tests/test_a.py",),
        checks=(f'"{sys.executable}" -m pytest -q',),
        allow_test_edits=True,
    )
    model = ScriptedModel([_edit_candidate("tests/test_a.py", "assert 1 == 2", "assert 1 == 1")])

    result = Controller(model, tmp_path).run(task)

    assert result["status"] == "accepted", result.get("validation")
    assert result["test_edits"] is True


def test_delegation_service_preview_reports_test_edits(tmp_path):
    from local_coding_agent.service import DelegationRequest, DelegationService

    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_a.py").write_text("def test_a():\n    assert 1 == 2\n", encoding="utf-8")
    model = ScriptedModel([_edit_candidate("tests/test_a.py", "assert 1 == 2", "assert 1 == 1")])
    service = DelegationService({"fixture": tmp_path}, model_factory=lambda profile: model)
    request = DelegationRequest(
        request_id="r-test",
        workspace_ref="fixture",
        model_profile="qwen2.5-1.5b",
        task=TaskEnvelope(
            id="t",
            goal="edit test",
            files=("tests/test_a.py",),
            checks=(INDEPENDENT_CHECK,),
            allow_test_edits=True,
        ),
    )
    service.delegate("caller", request)
    preview = service.proposal_preview("caller", "fixture", "r-test")
    assert preview["test_edits"] is True
    assert preview["test_files"] == ["tests/test_a.py"]


def test_early_controller_failures_are_finalized_with_test_edit_fields(tmp_path):
    class NoCallModel:
        def chat(self, messages, *, tools=None, **kwargs):
            raise AssertionError("model must not be called")

    (tmp_path / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
    wide = TaskEnvelope(
        id="wide",
        goal="g",
        files=tuple(f"f{index}.py" for index in range(6)),
    )
    rejected = Controller(NoCallModel(), tmp_path).run(wide)
    assert rejected["error"]["kind"] == "preflight_rejected"
    assert rejected["test_edits"] is False
    assert rejected["test_files"] == []
    assert "redacted_secrets" in rejected

    small = TaskEnvelope(id="small", goal="g", files=("a.py",))
    limited = Controller(NoCallModel(), tmp_path, max_context_bytes=1).run(small)
    assert limited["error"]["kind"] == "context_limit"
    assert limited["test_edits"] is False
    assert limited["test_files"] == []
    assert "redacted_secrets" in limited


def test_mediated_apply_early_failure_annotates_test_edits(tmp_path):
    (tmp_path / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git_repo(tmp_path)
    patch = (
        "diff --git a/tests/test_a.py b/tests/test_a.py\n"
        "--- a/tests/test_a.py\n"
        "+++ b/tests/test_a.py\n"
        "@@ -1 +1 @@\n"
        "-VALUE = 1\n"
        "+VALUE = 2\n"
    )
    task = TaskEnvelope(
        id="t", goal="edit test", files=("value.py",), checks=(PASS_CHECK,)
    )
    result = mediated_apply(tmp_path, patch, task)
    assert result["status"] == "failed"
    assert result["error"]["kind"] == "patch_outside_scope"
    assert result["test_edits"] is True
    assert result["test_files"] == ["tests/test_a.py"]


def test_propose_patch_rejects_test_edit_by_default_and_when_not_independent(tmp_path):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_a.py").write_text("def test_a():\n    assert 1 == 2\n", encoding="utf-8")

    default_task = TaskEnvelope(
        id="t", goal="edit test", files=("tests/test_a.py",), checks=(INDEPENDENT_CHECK,)
    )
    result = BoundedRepositoryTools(tmp_path, default_task).execute(
        "propose_patch",
        {
            "edits": [
                {
                    "file": "tests/test_a.py",
                    "search": "assert 1 == 2",
                    "replace": "assert 1 == 1",
                }
            ]
        },
    )
    assert result.get("ok") is False
    assert "allow_test_edits" in result["error"]

    opted_in = TaskEnvelope(
        id="t",
        goal="edit test",
        files=("tests/test_a.py",),
        checks=("python -m pytest -q tests/test_a.py",),
        allow_test_edits=True,
    )
    result = BoundedRepositoryTools(tmp_path, opted_in).execute(
        "propose_patch",
        {
            "edits": [
                {
                    "file": "tests/test_a.py",
                    "search": "assert 1 == 2",
                    "replace": "assert 1 == 1",
                }
            ]
        },
    )
    assert result.get("ok") is False
    assert "independent check" in result["error"]


def test_controller_rejects_test_edit_without_opt_in(tmp_path):
    tests = tmp_path / "tests"
    tests.mkdir()
    target = tests / "test_a.py"
    target.write_text("def test_a():\n    assert 1 == 2\n", encoding="utf-8")
    task = TaskEnvelope(
        id="t", goal="edit test", files=("tests/test_a.py",), checks=(INDEPENDENT_CHECK,)
    )
    model = ScriptedModel([_edit_candidate("tests/test_a.py", "assert 1 == 2", "assert 1 == 1")])

    result = Controller(model, tmp_path, max_retries=0).run(task)

    assert result["status"] == "rejected"
    assert result["test_edits"] is True
    assert result["test_files"] == ["tests/test_a.py"]
    assert any("allow_test_edits" in issue for issue in result["validation"]["issues"])
    assert "assert 1 == 2" in target.read_text(encoding="utf-8")


def test_controller_rejects_opted_in_test_edit_without_independent_check(tmp_path):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_a.py").write_text("def test_a():\n    assert 1 == 2\n", encoding="utf-8")
    task = TaskEnvelope(
        id="t",
        goal="edit test",
        files=("tests/test_a.py",),
        checks=("python -m pytest -q tests/test_a.py",),
        allow_test_edits=True,
    )
    model = ScriptedModel([_edit_candidate("tests/test_a.py", "assert 1 == 2", "assert 1 == 1")])

    result = Controller(model, tmp_path, max_retries=0).run(task)

    assert result["status"] == "rejected"
    assert result["test_edits"] is True
    assert any("independent check" in issue for issue in result["validation"]["issues"])


def test_controller_allows_opted_in_test_edit_with_independent_check(tmp_path):
    tests = tmp_path / "tests"
    tests.mkdir()
    target = tests / "test_a.py"
    target.write_text("def test_a():\n    assert 1 == 2\n", encoding="utf-8")
    task = TaskEnvelope(
        id="t",
        goal="edit test",
        files=("tests/test_a.py",),
        checks=(INDEPENDENT_CHECK,),
        allow_test_edits=True,
    )
    model = ScriptedModel([_edit_candidate("tests/test_a.py", "assert 1 == 2", "assert 1 == 1")])

    result = Controller(model, tmp_path).run(task)

    assert result["status"] == "accepted", result.get("validation")
    assert result["test_edits"] is True
    assert result["test_files"] == ["tests/test_a.py"]
    assert "assert 1 == 2" in target.read_text(encoding="utf-8")


def test_mediated_apply_enforces_test_edit_policy(tmp_path):
    tests = tmp_path / "tests"
    tests.mkdir()
    target = tests / "test_a.py"
    target.write_text("def test_a():\n    assert 1 == 2\n", encoding="utf-8")
    _git_repo(tmp_path)
    patch = (
        "diff --git a/tests/test_a.py b/tests/test_a.py\n"
        "--- a/tests/test_a.py\n"
        "+++ b/tests/test_a.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def test_a():\n"
        "-    assert 1 == 2\n"
        "+    assert 1 == 1\n"
    )
    default_task = TaskEnvelope(
        id="t", goal="edit test", files=("tests/test_a.py",), checks=(PASS_CHECK,)
    )
    rejected = mediated_apply(tmp_path, patch, default_task)
    assert rejected["status"] == "failed"
    assert rejected["error"]["kind"] == "test_edits_not_allowed"
    assert rejected["test_edits"] is True
    assert rejected["test_files"] == ["tests/test_a.py"]
    assert "assert 1 == 2" in target.read_text(encoding="utf-8")

    opted_in = TaskEnvelope(
        id="t",
        goal="edit test",
        files=("tests/test_a.py",),
        checks=(PASS_CHECK,),
        allow_test_edits=True,
    )
    applied = mediated_apply(tmp_path, patch, opted_in)
    assert applied["status"] == "accepted"
    assert applied["test_edits"] is True
    assert applied["test_files"] == ["tests/test_a.py"]
    assert "assert 1 == 1" in target.read_text(encoding="utf-8")
