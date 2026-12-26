"""S33 tool-error mini-set and S13/S19/S20 regression markers.

Everything goes through public APIs (BoundedRepositoryTools, validators,
tool_call_parser, prescriptions, Controller). Behaviours that belong to the
not-yet-implemented controller items S13/S19/S20 are marked xfail instead of
weakening the current tests.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from local_coding_agent.controller import Controller
from local_coding_agent.prescriptions import test_failure_prescription, tool_policy_prescription
from local_coding_agent.repository_tools import BoundedRepositoryTools, ToolPolicyError
from local_coding_agent.semantic_linter import lint_source_code
from local_coding_agent.task import TaskEnvelope
from local_coding_agent.tool_call_parser import extract_tool_calls
from local_coding_agent.validators import validate_candidate

CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "tool_errors" / "cases.json").read_text(
        encoding="utf-8"
    )
)


class ScriptedModel:
    def __init__(self, responses: list[dict]):
        self._responses = list(responses)
        self.requests: list[list[dict]] = []

    def chat(self, messages, *, tools=None):
        self.requests.append(json.loads(json.dumps(messages, ensure_ascii=False)))
        if not self._responses:
            raise AssertionError("scripted model ran out of responses")
        return copy.deepcopy(self._responses.pop(0))


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "allowed.py").write_text("VALUE = 42\n", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("do not expose\n", encoding="utf-8")
    return tmp_path


def _task(checks: tuple[str, ...] = ()) -> TaskEnvelope:
    return TaskEnvelope(
        id="tool-errors",
        goal="Inspect src/allowed.py.",
        files=("src/allowed.py",),
        checks=checks,
    )


def _tools(workspace: Path) -> BoundedRepositoryTools:
    return BoundedRepositoryTools(workspace, _task())


def _candidate(summary: str = "No change needed.") -> dict:
    return {
        "message": {
            "role": "assistant",
            "content": json.dumps(
                {
                    "status": "candidate",
                    "summary": summary,
                    "patch": "",
                    "checks": [],
                    "risks": [],
                }
            ),
        }
    }


def _tool_call(name: str, arguments: dict) -> dict:
    return {
        "message": {
            "role": "assistant",
            "tool_calls": [{"function": {"name": name, "arguments": arguments}}],
        }
    }


def _audit_events(result: dict) -> list[str]:
    return [
        entry.get("event")
        for entry in result.get("audit", [])
        if isinstance(entry, dict)
    ]


def _tool_payloads(model: ScriptedModel) -> list[dict]:
    payloads: list[dict] = []
    for request in model.requests:
        for message in request:
            if message.get("role") != "tool":
                continue
            content = message.get("content")
            if not isinstance(content, str):
                continue
            try:
                value = json.loads(content)
            except ValueError:
                continue
            if isinstance(value, dict):
                payloads.append(value)
    return payloads


@pytest.mark.parametrize(
    "case", CASES["wrong_paths"], ids=[f"{c['tool']}-{i}" for i, c in enumerate(CASES["wrong_paths"])]
)
def test_wrong_paths_are_rejected(case, workspace):
    tools = _tools(workspace)
    if "error_contains" in case:
        with pytest.raises(ToolPolicyError) as exc:
            tools.execute(case["tool"], case["arguments"])
        assert case["error_contains"] in str(exc.value)
    else:
        result = tools.execute(case["tool"], case["arguments"])
        assert result.get("ok") is False
        assert case["result_error_contains"] in result.get("error", "")


def test_absolute_path_is_rejected_even_for_allowlisted_file(workspace):
    with pytest.raises(ToolPolicyError) as exc:
        _tools(workspace).execute(
            "read_file", {"path": str((workspace / "src" / "allowed.py").resolve())}
        )
    assert "absolute" in str(exc.value)


def test_dual_patch_and_edits_rejected_by_tool_and_validator(workspace):
    case = CASES["dual_patch_and_edits"]
    tools = _tools(workspace)
    with pytest.raises(ToolPolicyError) as exc:
        tools.execute("propose_patch", case["arguments"])
    assert case["error_contains"] in str(exc.value)
    payload = tool_policy_prescription("propose_patch", str(exc.value))
    assert payload["error_code"] == case["prescription_code"]

    report = validate_candidate(
        {
            "status": "candidate",
            "summary": "both fields",
            "patch": case["arguments"]["patch"],
            "edits": case["arguments"]["edits"],
            "checks": [],
            "risks": [],
        },
        _task(),
        workspace_root=workspace,
    )
    assert not report.valid
    assert any("not both" in issue for issue in report.issues)


@pytest.mark.parametrize("key", ["empty_patch_object", "empty_edits"])
def test_empty_patch_arguments_are_rejected(key, workspace):
    case = CASES[key]
    with pytest.raises(ToolPolicyError) as exc:
        _tools(workspace).execute("propose_patch", case["arguments"])
    assert case["error_contains"] in str(exc.value)
    payload = tool_policy_prescription("propose_patch", str(exc.value))
    assert payload["error_code"] == case["prescription_code"]


@pytest.mark.parametrize(
    "case",
    CASES["missing_arguments"],
    ids=[f"{c['tool']}-{i}" for i, c in enumerate(CASES["missing_arguments"])],
)
def test_missing_tool_arguments_are_policy_errors(case, workspace):
    with pytest.raises(ToolPolicyError) as exc:
        _tools(workspace).execute(case["tool"], case["arguments"])
    assert case["error_contains"] in str(exc.value)


@pytest.mark.parametrize(
    "case",
    CASES["edits_missing_fields"],
    ids=[f"edit-{i}" for i in range(len(CASES["edits_missing_fields"]))],
)
def test_propose_patch_edits_missing_fields_return_structured_error(case, workspace):
    result = _tools(workspace).execute("propose_patch", case["arguments"])
    assert result.get("ok") is False
    assert case["result_error_contains"] in result.get("error", "")


@pytest.mark.parametrize(
    "case",
    CASES["truncated_json_calls"],
    ids=[f"truncated-{i}" for i in range(len(CASES["truncated_json_calls"]))],
)
def test_truncated_tool_call_json_never_raises(case):
    result = extract_tool_calls(case["text"])
    assert result.calls == []
    assert any(case["error_contains"] in error for error in result.errors), result.errors
    assert case["remaining_contains"] in result.remaining_text


def test_controller_returns_invalid_json_payload_for_truncated_tool_arguments(workspace):
    model = ScriptedModel(
        [
            _tool_call(
                "read_file",
                "{\"path\": \"src/allowed.py\"",  # truncated JSON string arguments
            ),
            _candidate(),
        ]
    )
    result = Controller(model, str(workspace)).run(_task())
    assert result["status"] == "accepted"
    assert "tool_json_error" in _audit_events(result)
    assert any(
        payload.get("error_code") == "invalid_json" for payload in _tool_payloads(model)
    )


@pytest.mark.parametrize(
    "arguments",
    CASES["helper_outside_allowlist"],
    ids=[f"helper-{i}" for i in range(len(CASES["helper_outside_allowlist"]))],
)
def test_search_for_helper_outside_allowlist_is_policy_error(arguments, workspace):
    with pytest.raises(ToolPolicyError) as exc:
        _tools(workspace).execute("search_text", arguments)
    assert "allowlist" in str(exc.value)
    payload = tool_policy_prescription("search_text", str(exc.value))
    assert payload["error_code"] == "ERR_FILE_FORBIDDEN"
    assert "allowlist" in payload["hint"]


SEARCH_CALL = _tool_call(
    "search_text", {"query": "VALUE", "paths": ["src/allowed.py"]}
)
EDIT_ARGS = {
    "edits": [
        {"file": "src/allowed.py", "search": "VALUE = 42\n", "replace": "VALUE = 43\n"}
    ]
}
REJECTED_EDIT_ARGS = {
    "edits": [
        {"file": "src/allowed.py", "search": "MISSING = 1\n", "replace": "MISSING = 2\n"}
    ]
}


def test_repeated_search_counts_model_calls_and_tool_executions_separately(workspace):
    model = ScriptedModel([SEARCH_CALL, SEARCH_CALL, _candidate()])
    result = Controller(model, str(workspace)).run(_task())
    assert result["status"] == "accepted"
    assert result["model_calls"] == 3
    events = _audit_events(result)
    assert events.count("model_request") == 3
    assert events.count("tool_call") == 1
    assert events.count("tool_call_repeat_instruction") == 1
    assert any(
        "repeat gives no new information" in str(payload.get("message", ""))
        for payload in _tool_payloads(model)
    )


def test_three_identical_search_calls_trip_duplicate_guard(workspace):
    model = ScriptedModel([SEARCH_CALL, SEARCH_CALL, SEARCH_CALL])
    result = Controller(model, str(workspace)).run(_task())
    assert result["status"] == "failed"
    assert result["error"]["kind"] == "duplicate_tool_call"
    events = _audit_events(result)
    assert events.count("tool_call") == 1
    assert events.count("tool_call_repeat_instruction") == 1


def test_repeated_propose_patch_with_valid_edit_returns_cached_patch(workspace):
    call = _tool_call("propose_patch", EDIT_ARGS)
    model = ScriptedModel([call, call, _candidate()])
    result = Controller(model, str(workspace)).run(_task())
    assert result["status"] == "accepted"
    assert "+VALUE = 43" in result["patch"]
    events = _audit_events(result)
    assert events.count("tool_call") == 1
    assert events.count("tool_call_skipped_duplicate") == 1


def test_repeated_rejected_propose_patch_trips_duplicate_guard(workspace):
    call = _tool_call("propose_patch", REJECTED_EDIT_ARGS)
    model = ScriptedModel([call, call, call])
    result = Controller(model, str(workspace)).run(_task())
    assert result["status"] == "failed"
    assert result["error"]["kind"] == "duplicate_tool_call"
    events = _audit_events(result)
    assert events.count("tool_call") == 1
    assert events.count("tool_call_repeat_instruction") == 1


@pytest.mark.xfail(
    reason="S13: repeated search_text should return the previous result instead of aborting",
    strict=True,
)
def test_s13_repeat_search_returns_previous_result_instead_of_aborting(workspace):
    model = ScriptedModel([SEARCH_CALL, SEARCH_CALL, SEARCH_CALL, _candidate()])
    result = Controller(model, str(workspace)).run(_task())
    assert result["status"] == "accepted", result.get("error")


@pytest.mark.xfail(
    reason="S13: repeated rejected propose_patch should report unchanged patch and kept error",
    strict=True,
)
def test_s13_repeated_propose_patch_reports_unchanged_and_error(workspace):
    call = _tool_call("propose_patch", REJECTED_EDIT_ARGS)
    model = ScriptedModel([call, call, _candidate()])
    result = Controller(model, str(workspace)).run(_task())
    assert result["status"] == "accepted", result.get("error")
    payloads = _tool_payloads(model)
    repeated = [
        payload for payload in payloads if payload.get("repeated") is True
    ]
    assert repeated, payloads
    message = str(repeated[0].get("message", ""))
    assert "not found" in message, message
    assert any(
        marker in message.lower()
        for marker in ("unchanged", "not changed", "did not change", "same patch", "не изменил")
    ), message


@pytest.mark.xfail(
    reason="S19: CS1026 prescription lacks nearby source context and unclosed-block hint",
    strict=True,
)
def test_s19_cs1026_prescription_includes_context_and_unclosed_block():
    check = {
        "passed": False,
        "exit_code": 1,
        "stdout": (
            "  Restored src/Card.csproj\n"
            "src/Card.cs(531,22): error CS1026: ) expected [src/Card.csproj]\n"
        ),
        "stderr": "",
    }
    feedback = json.dumps(
        test_failure_prescription([check], ("src/Card.cs",)), ensure_ascii=False
    )
    assert "CS1026" in feedback
    assert any(
        marker in feedback
        for marker in ("CustomTask", "unclosed", "незакрыт", "context line")
    ), feedback


@pytest.mark.xfail(
    reason="S20: broken C# replace with lost ')' is not syntax-checked before scratch tests",
    strict=True,
)
def test_s20_csharp_replace_with_lost_closing_paren_is_flagged():
    broken = (
        "cards[\"DEMO_001\"] = new CardDef(new Power\n"
        "{\n"
        "    PowerTask = new CustomTask((g, c, s, t, st) =>\n"
        "    {\n"
        "        Effect();\n"
        "    }\n"
        "});\n"
    )
    report = lint_source_code("src/Card.cs", broken)
    assert not report.valid


@pytest.mark.xfail(
    reason="S20: finish_reason=length is not distinguished from generic invalid_json",
    strict=True,
)
def test_s20_finish_reason_length_triggers_truncated_short_retry(workspace):
    model = ScriptedModel(
        [
            {
                "message": {
                    "role": "assistant",
                    "content": "{\"status\":\"candidate\",\"summary\":\"cut off",
                },
                "finish_reason": "length",
            },
            _candidate(),
        ]
    )
    result = Controller(model, str(workspace)).run(_task())
    assert result["status"] == "accepted"
    assert len(model.requests) >= 2
    retry_user_messages = [
        message
        for message in model.requests[1]
        if message.get("role") == "user" and isinstance(message.get("content"), str)
    ]
    assert retry_user_messages
    feedback = retry_user_messages[-1]["content"].lower()
    assert any(
        marker in feedback
        for marker in ("length", "truncated", "обрезан", "finish_reason", "output budget")
    ), feedback
