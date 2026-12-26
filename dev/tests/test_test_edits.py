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


def test_explicit_test_files_supports_globs_and_directories(monkeypatch):
    from local_coding_agent import test_policy

    assert not is_test_file("qa/custom.py")
    assert is_test_file("qa/custom.py", ["qa/"])
    assert is_test_file("qa/custom.py", ["qa\\"])
    assert is_test_file("qa/custom.py", ["qa/*.py"])
    assert is_test_file("qa/custom.py", ["qa\\*.py"])
    assert is_test_file("qa/nested/custom.py", ["qa/"])
    assert not is_test_file("src/custom.py", ["qa/", "qa/*.py"])
    assert not is_test_file("src/helper.py", ["*_spec.py"])

    # Positive assertions must exercise explicit rules, not merely built-in heuristics.
    monkeypatch.setattr(test_policy, "_matches_explicit", lambda *args, **kwargs: False)
    assert not is_test_file("qa/custom.py", ["qa/"])
    assert not is_test_file("qa/custom.py", ["qa\\"])
    assert not is_test_file("qa/custom.py", ["qa/*.py"])
    assert not is_test_file("qa/custom.py", ["qa\\*.py"])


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
    """Documented syntactic limit: a generic pytest command does not name the changed test file.

    It can still pass when the model pushes a failing assert toward a tautology.
    The host owns check meaningfulness; policy only rejects checks that explicitly
    target a changed test file. Meaningful independent checks are covered below.
    """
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
    assert "assert 1 == 2" in (tmp_path / "tests/test_a.py").read_text(encoding="utf-8")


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


def _multi_edit_candidate(edits: list[dict]) -> dict:
    return {
        "message": {
            "role": "assistant",
            "content": json.dumps(
                {
                    "status": "candidate",
                    "summary": "test edit",
                    "edits": edits,
                    "checks": [],
                    "risks": [],
                }
            ),
        }
    }


@pytest.mark.parametrize("strategy", ["single", "per_file", "by_files", "plan"])
def test_composite_strategies_report_test_edits_after_patch_merge(tmp_path, strategy):
    from local_coding_agent.service import DelegationRequest, DelegationService

    (tmp_path / "test_value.py").write_text("VALUE = 1\n", encoding="utf-8")
    check = f'"{sys.executable}" -c "from test_value import VALUE; assert VALUE == 2"'
    edit = _multi_edit_candidate(
        [{"file": "test_value.py", "search": "VALUE = 1", "replace": "VALUE = 2"}]
    )
    responses = [edit]
    if strategy == "plan":
        responses = [
            {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "steps": [
                                {
                                    "goal": "edit test",
                                    "files": ["test_value.py"],
                                    "check": check,
                                }
                            ]
                        }
                    ),
                }
            },
            edit,
        ]
    model = ScriptedModel(responses)
    service = DelegationService({"fixture": tmp_path}, model_factory=lambda profile: model)
    request = DelegationRequest(
        request_id=f"r-{strategy}",
        workspace_ref="fixture",
        model_profile="qwen2.5-1.5b",
        strategy=strategy,
        task=TaskEnvelope(
            id="t",
            goal="edit test",
            files=("test_value.py",),
            checks=(check,),
            allow_test_edits=True,
        ),
    )
    result = service.delegate("caller", request)
    assert result["status"] == "accepted", result.get("error")
    assert result["test_edits"] is True
    assert result["test_files"] == ["test_value.py"]
    preview = service.proposal_preview("caller", "fixture", f"r-{strategy}")
    assert preview["test_edits"] is True
    assert preview["test_files"] == ["test_value.py"]
    assert "VALUE = 2" in preview["patch"]
    assert (tmp_path / "test_value.py").read_text(encoding="utf-8") == "VALUE = 1\n"


def test_tests_strategy_reports_test_edits_after_combining_children(tmp_path):
    from local_coding_agent.service import DelegationRequest, DelegationService

    (tmp_path / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "check_test.py").write_text(
        "from value import VALUE\n\n"
        "def test_one():\n    assert VALUE == 2\n\n"
        "def test_two():\n    assert VALUE == 2\n",
        encoding="utf-8",
    )
    (tests / "extra_test.py").write_text("VALUE = 1\n", encoding="utf-8")
    check = "python -m pytest -q tests/check_test.py"
    failing_value = _multi_edit_candidate(
        [{"file": "value.py", "search": "VALUE = 1", "replace": "VALUE = 0"}]
    )
    first_child = _multi_edit_candidate(
        [
            {"file": "value.py", "search": "VALUE = 1", "replace": "VALUE = 2"},
            {"file": "tests/extra_test.py", "search": "VALUE = 1", "replace": "VALUE = 2"},
        ]
    )
    second_child = _multi_edit_candidate(
        [{"file": "tests/extra_test.py", "search": "VALUE = 2", "replace": "VALUE = 3"}]
    )
    model = ScriptedModel([failing_value, failing_value, first_child, second_child])
    service = DelegationService({"fixture": tmp_path}, model_factory=lambda profile: model)
    request = DelegationRequest(
        request_id="r-tests",
        workspace_ref="fixture",
        model_profile="qwen2.5-1.5b",
        strategy="tests",
        repair_rounds=1,
        task=TaskEnvelope(
            id="t",
            goal="fix value",
            files=("value.py", "tests/extra_test.py"),
            checks=(check,),
            allow_test_edits=True,
        ),
    )
    result = service.delegate("caller", request)
    assert result["status"] == "accepted", result.get("error")
    assert result["strategy"] == "tests"
    assert len(result.get("children", [])) == 2
    assert result["test_edits"] is True
    assert result["test_files"] == ["tests/extra_test.py"]
    assert "VALUE = 0" not in result["patch"]
    assert "VALUE = 9" not in result["patch"]
    preview = service.proposal_preview("caller", "fixture", "r-tests")
    assert preview["test_edits"] is True
    assert preview["test_files"] == ["tests/extra_test.py"]
    assert (tmp_path / "value.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert (tmp_path / "tests" / "extra_test.py").read_text(encoding="utf-8") == "VALUE = 1\n"


def test_cli_and_mcp_delegate_expose_composite_test_edit_fields(tmp_path, monkeypatch, capsys):
    import asyncio
    import contextlib
    import io
    from unittest import mock

    from local_coding_agent.cli import handle_subcommand
    from local_coding_agent.cli._parser import build_parser
    from local_coding_agent.mcp_server import build_server
    from local_coding_agent.service import DelegationService

    (tmp_path / "test_value.py").write_text("VALUE = 1\n", encoding="utf-8")
    check = f'"{sys.executable}" -c "from test_value import VALUE; assert VALUE == 2"'
    edit = _multi_edit_candidate(
        [{"file": "test_value.py", "search": "VALUE = 1", "replace": "VALUE = 2"}]
    )
    task_payload = {
        "id": "t",
        "goal": "edit test",
        "files": ["test_value.py"],
        "checks": [check],
        "allow_test_edits": True,
    }

    with mock.patch("local_coding_agent.cli._handlers.build_client", return_value=ScriptedModel([edit])), \
         mock.patch("local_coding_agent.cli._handlers.append_stats"), \
         mock.patch("local_coding_agent.cli._handlers._persist_proposal"), \
         contextlib.redirect_stdout(io.StringIO()) as buf:
        code = handle_subcommand(
            build_parser().parse_args(
                [
                    "delegate", "--task", json.dumps(task_payload), "--workspace", str(tmp_path),
                    "--strategy", "per_file", "--json",
                ]
            )
        )
    assert code == 0
    cli_payload = json.loads(buf.getvalue())
    assert cli_payload["status"] == "accepted"
    assert cli_payload["test_edits"] is True
    assert cli_payload["test_files"] == ["test_value.py"]

    service = DelegationService(
        {"fixture": tmp_path}, model_factory=lambda profile: ScriptedModel([edit])
    )
    server = build_server(service, enable_tasks=False)

    async def run_mcp():
        from mcp.client import Client

        async with Client(server) as client:
            return await client.call_tool(
                "delegate_code",
                {
                    "request_id": "mcp-composite",
                    "workspace_ref": "fixture",
                    "model_profile": "qwen2.5-1.5b",
                    "strategy": "per_file",
                    "task": task_payload,
                },
            )

    result = asyncio.run(run_mcp())
    assert not result.is_error, result.structured_content
    assert result.structured_content["test_edits"] is True
    assert result.structured_content["test_files"] == ["test_value.py"]
    preview = service.proposal_preview("mcp-stdio", "fixture", "mcp-composite")
    assert preview["test_edits"] is True and preview["test_files"] == ["test_value.py"]

    # The informed-consent confirmation must carry the merged test-edit fields too.
    from mcp.client import Client
    from mcp.types import ElicitResult

    service2 = DelegationService(
        {"fixture": tmp_path}, model_factory=lambda profile: ScriptedModel([edit])
    )
    server2 = build_server(service2, enable_tasks=True)

    async def run_mcp2():
        from local_coding_agent.service import DelegationRequest

        delegated = service2.delegate(
            "mcp-stdio",
            DelegationRequest(
                request_id="mcp-confirm",
                workspace_ref="fixture",
                model_profile="qwen2.5-1.5b",
                strategy="per_file",
                task=TaskEnvelope(
                    id="t",
                    goal="edit test",
                    files=("test_value.py",),
                    checks=(check,),
                    allow_test_edits=True,
                ),
            ),
        )
        assert delegated["status"] == "accepted"
        messages = []

        async def decline(context, params):
            messages.append(str(getattr(params, "message", "")))
            return ElicitResult(action="decline")

        async with Client(server2, elicitation_callback=decline) as client:
            await client.call_tool(
                "apply_proposal", {"request_id": "mcp-confirm", "workspace_ref": "fixture"}
            )
        return messages

    messages = asyncio.run(run_mcp2())
    assert messages and "test_edits: true" in messages[0]
    assert "test_files: test_value.py" in messages[0]
    assert (tmp_path / "test_value.py").read_text(encoding="utf-8") == "VALUE = 1\n"


@pytest.mark.parametrize("strategy", ["plan", "tests"])
def test_cli_and_mcp_composite_plan_and_tests_expose_merged_test_edits(tmp_path, strategy, capsys):
    import asyncio
    import contextlib
    import io
    from unittest import mock

    from local_coding_agent.cli import handle_subcommand
    from local_coding_agent.cli._parser import build_parser
    from local_coding_agent.mcp_server import build_server
    from local_coding_agent.service import DelegationService

    def setup(workspace: Path):
        workspace.mkdir()
        if strategy == "plan":
            (workspace / "test_value.py").write_text("VALUE = 1\n", encoding="utf-8")
            check = f'"{sys.executable}" -c "from test_value import VALUE; assert VALUE == 2"'
            edit = _multi_edit_candidate(
                [{"file": "test_value.py", "search": "VALUE = 1", "replace": "VALUE = 2"}]
            )
            plan = {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {"steps": [{"goal": "edit test", "files": ["test_value.py"], "check": check}]}
                    ),
                }
            }
            payload = {
                "id": "t",
                "goal": "edit test",
                "files": ["test_value.py"],
                "checks": [check],
                "allow_test_edits": True,
            }
            return payload, [plan, edit], ["test_value.py"]
        (workspace / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
        tests = workspace / "tests"
        tests.mkdir()
        (tests / "check_test.py").write_text(
            "from value import VALUE\n\n"
            "def test_one():\n    assert VALUE == 2\n\n"
            "def test_two():\n    assert VALUE == 2\n",
            encoding="utf-8",
        )
        (tests / "extra_test.py").write_text("VALUE = 1\n", encoding="utf-8")
        check = "python -m pytest -q tests/check_test.py"
        failing = _multi_edit_candidate(
            [{"file": "value.py", "search": "VALUE = 1", "replace": "VALUE = 0"}]
        )
        first_child = _multi_edit_candidate(
            [
                {"file": "value.py", "search": "VALUE = 1", "replace": "VALUE = 2"},
                {"file": "tests/extra_test.py", "search": "VALUE = 1", "replace": "VALUE = 2"},
            ]
        )
        second_child = _multi_edit_candidate(
            [{"file": "tests/extra_test.py", "search": "VALUE = 2", "replace": "VALUE = 3"}]
        )
        payload = {
            "id": "t",
            "goal": "fix value",
            "files": ["value.py", "tests/extra_test.py"],
            "checks": [check],
            "allow_test_edits": True,
        }
        return payload, [failing, failing, first_child, second_child], ["tests/extra_test.py"]

    cli_ws = tmp_path / f"{strategy}-cli"
    payload, responses, expected_files = setup(cli_ws)
    with mock.patch("local_coding_agent.cli._handlers.build_client", return_value=ScriptedModel(responses)), \
         mock.patch("local_coding_agent.cli._handlers.append_stats"), \
         mock.patch("local_coding_agent.cli._handlers._persist_proposal"), \
         contextlib.redirect_stdout(io.StringIO()) as buf:
        code = handle_subcommand(
            build_parser().parse_args(
                [
                    "delegate", "--task", json.dumps(payload), "--workspace", str(cli_ws),
                    "--strategy", strategy, "--repair-rounds", "1", "--json",
                ]
            )
        )
    assert code == 0
    cli_payload = json.loads(buf.getvalue())
    assert cli_payload["status"] == "accepted", cli_payload.get("error")
    assert cli_payload["test_edits"] is True
    assert cli_payload["test_files"] == expected_files
    assert (cli_ws / expected_files[0]).read_text(encoding="utf-8") == "VALUE = 1\n"

    mcp_ws = tmp_path / f"{strategy}-mcp"
    payload, responses, expected_files = setup(mcp_ws)
    service = DelegationService(
        {"fixture": mcp_ws}, model_factory=lambda profile: ScriptedModel(responses)
    )
    server = build_server(service, enable_tasks=False)

    async def run_mcp():
        from mcp.client import Client

        async with Client(server) as client:
            return await client.call_tool(
                "delegate_code",
                {
                    "request_id": f"mcp-{strategy}",
                    "workspace_ref": "fixture",
                    "model_profile": "qwen2.5-1.5b",
                    "strategy": strategy,
                    "repair_rounds": 1,
                    "task": payload,
                },
            )

    result = asyncio.run(run_mcp())
    assert not result.is_error, result.structured_content
    assert result.structured_content["status"] == "accepted"
    assert result.structured_content["test_edits"] is True
    assert result.structured_content["test_files"] == expected_files
    preview = service.proposal_preview("mcp-stdio", "fixture", f"mcp-{strategy}")
    assert preview["test_edits"] is True and preview["test_files"] == expected_files
    assert (mcp_ws / expected_files[0]).read_text(encoding="utf-8") == "VALUE = 1\n"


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


def _meaningful_check_script(tmp_path: Path, expected: str, *, marker: str = "verified.marker") -> str:
    script = tmp_path / "verify_changed_test.py"
    script.write_text(
        "from pathlib import Path\n"
        "import sys\n"
        "text = Path('tests/test_a.py').read_text(encoding='utf-8')\n"
        f"Path({marker!r}).write_text('ran', encoding='utf-8')\n"
        f"sys.exit(0 if {expected!r} in text and 'assert 1 == 2' not in text else 1)\n",
        encoding="utf-8",
    )
    return f'"{sys.executable}" verify_changed_test.py'


def test_controller_allows_opted_in_test_edit_with_independent_check(tmp_path):
    tests = tmp_path / "tests"
    tests.mkdir()
    target = tests / "test_a.py"
    target.write_text("def test_a():\n    assert 1 == 2\n", encoding="utf-8")
    check = _meaningful_check_script(tmp_path, "assert 1 == 1")
    task = TaskEnvelope(
        id="t",
        goal="edit test",
        files=("tests/test_a.py",),
        checks=(check,),
        allow_test_edits=True,
    )
    model = ScriptedModel([_edit_candidate("tests/test_a.py", "assert 1 == 2", "assert 1 == 1")])

    result = Controller(model, tmp_path).run(task)

    assert result["status"] == "accepted", result.get("validation")
    assert result["test_edits"] is True
    assert result["test_files"] == ["tests/test_a.py"]
    assert "assert 1 == 2" in target.read_text(encoding="utf-8")
    assert not (tmp_path / "verified.marker").exists()  # verification ran in scratch only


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
    marker = tmp_path / "check.marker"
    marker_check = (
        f'"{sys.executable}" -c "from pathlib import Path; Path(\'check.marker\').write_text(\'1\')"'
    )
    default_task = TaskEnvelope(
        id="t", goal="edit test", files=("tests/test_a.py",), checks=(marker_check,)
    )
    rejected = mediated_apply(tmp_path, patch, default_task)
    assert rejected["status"] == "failed"
    assert rejected["error"]["kind"] == "test_edits_not_allowed"
    assert rejected["test_edits"] is True
    assert rejected["test_files"] == ["tests/test_a.py"]
    assert "assert 1 == 2" in target.read_text(encoding="utf-8")
    assert not marker.exists()  # rejected before write/checks

    targeted = TaskEnvelope(
        id="t",
        goal="edit test",
        files=("tests/test_a.py",),
        checks=(f'"{sys.executable}" -m pytest -q tests/test_a.py',),
        allow_test_edits=True,
    )
    not_independent = mediated_apply(tmp_path, patch, targeted)
    assert not_independent["status"] == "failed"
    assert not_independent["error"]["kind"] == "test_edits_not_allowed"
    assert "independent check" in not_independent["error"]["message"]
    assert "assert 1 == 2" in target.read_text(encoding="utf-8")

    check = _meaningful_check_script(tmp_path, "assert 1 == 1")
    opted_in = TaskEnvelope(
        id="t",
        goal="edit test",
        files=("tests/test_a.py",),
        checks=(check,),
        allow_test_edits=True,
    )
    applied = mediated_apply(tmp_path, patch, opted_in)
    assert applied["status"] == "accepted"
    assert applied["test_edits"] is True
    assert applied["test_files"] == ["tests/test_a.py"]
    assert "assert 1 == 1" in target.read_text(encoding="utf-8")
    assert (tmp_path / "verified.marker").exists()  # the independent check actually ran

    # A wrong value passes policy but fails the external check and restores the original bytes.
    target.write_text("def test_a():\n    assert 1 == 2\n", encoding="utf-8")
    (tmp_path / "verified.marker").unlink()
    wrong_check = _meaningful_check_script(tmp_path, "assert 9 == 9")
    wrong_task = TaskEnvelope(
        id="t",
        goal="edit test wrong",
        files=("tests/test_a.py",),
        checks=(wrong_check,),
        allow_test_edits=True,
    )
    rolled_back = mediated_apply(tmp_path, patch, wrong_task)
    assert rolled_back["status"] == "rejected"
    assert rolled_back["rolled_back"] is True and rolled_back["outcome"] == "rolled_back"
    assert rolled_back["workspace_state"] == "original"
    assert rolled_back["test_edits"] is True
    assert target.read_text(encoding="utf-8") == "def test_a():\n    assert 1 == 2\n"
    assert (tmp_path / "verified.marker").exists()  # failing check ran, then rollback restored file


def test_scratch_and_direct_apply_share_explicit_check_target_policy(tmp_path):
    from local_coding_agent.controller._scratch import verify_in_scratch

    runner = tmp_path / "value.py"
    runner.write_text(
        "from pathlib import Path\n"
        "Path('run.marker').write_text('ran', encoding='utf-8')\n"
        "VALUE = 1\n",
        encoding="utf-8",
    )
    _git_repo(tmp_path)
    patch = (
        "diff --git a/value.py b/value.py\n--- a/value.py\n+++ b/value.py\n"
        "@@ -1,3 +1,3 @@\n"
        " from pathlib import Path\n"
        " Path('run.marker').write_text('ran', encoding='utf-8')\n"
        "-VALUE = 1\n"
        "+VALUE = 2\n"
    )
    blocked_task = TaskEnvelope(
        id="target",
        goal="edit value",
        files=("value.py",),
        checks=(f'"{sys.executable}" value.py',),
    )
    verdict = verify_in_scratch(tmp_path, patch, blocked_task)
    assert verdict.state == "apply_failed"
    direct = mediated_apply(tmp_path, patch, blocked_task)
    assert direct["status"] == "failed" and direct["error"]["kind"] == "check_target_not_allowed"
    assert "VALUE = 1" in runner.read_text(encoding="utf-8")
    assert not (tmp_path / "run.marker").exists()  # neither path ran the targeted check

    verifier = tmp_path / "verify_value.py"
    verifier.write_text(
        "from pathlib import Path\n"
        "import sys\n"
        "Path('verify.marker').write_text('ran', encoding='utf-8')\n"
        "text = Path('value.py').read_text(encoding='utf-8')\n"
        "sys.exit(0 if 'VALUE = 2' in text else 1)\n",
        encoding="utf-8",
    )
    allowed_task = TaskEnvelope(
        id="allowed",
        goal="edit value",
        files=("value.py",),
        checks=(f'"{sys.executable}" verify_value.py',),
    )
    original_bytes = runner.read_bytes()
    allowed_verdict = verify_in_scratch(tmp_path, patch, allowed_task)
    assert allowed_verdict.state == "passed" and allowed_verdict.passed is True
    assert not (tmp_path / "verify.marker").exists()  # scratch run stays isolated
    applied = mediated_apply(tmp_path, patch, allowed_task)
    assert applied["status"] == "accepted" and applied["applied"] is True
    assert "VALUE = 2" in runner.read_text(encoding="utf-8")
    assert (tmp_path / "verify.marker").exists()

    runner.write_bytes(original_bytes)
    (tmp_path / "verify.marker").unlink()
    wrong_patch = patch.replace("+VALUE = 2", "+VALUE = 9")
    rolled_back = mediated_apply(tmp_path, wrong_patch, allowed_task)
    assert rolled_back["status"] == "rejected" and rolled_back["rolled_back"] is True
    assert rolled_back["workspace_state"] == "original" and rolled_back["outcome"] == "rolled_back"
    assert runner.read_bytes() == original_bytes
    assert (tmp_path / "verify.marker").exists()
