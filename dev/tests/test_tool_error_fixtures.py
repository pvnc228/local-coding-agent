"""S33 tool-error mini-set and S13/S19/S20 regression markers.

Everything goes through public APIs (BoundedRepositoryTools, validators,
tool_call_parser, prescriptions, Controller). Behaviours that belong to the
not-yet-implemented controller items S13/S19/S20 are marked xfail instead of
weakening the current tests. Executor call counts come from a wrapper on the
real BoundedRepositoryTools, independently from the controller audit.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

from local_coding_agent.controller import Controller
from local_coding_agent.prescriptions import tool_policy_prescription
from local_coding_agent.repository_tools import BoundedRepositoryTools, ToolPolicyError
from local_coding_agent.semantic_linter import lint_source_code
from local_coding_agent.task import TaskEnvelope
from local_coding_agent.tool_call_parser import extract_tool_calls
from local_coding_agent.validators import validate_candidate

CASES = {'wrong_paths': [{'tool': 'read_file', 'arguments': {'path': 'secret.txt'}, 'error_contains': 'allowlist'},
                 {'tool': 'read_file',
                  'arguments': {'path': '../secret.txt'},
                  'error_contains': 'escapes workspace'},
                 {'tool': 'read_file',
                  'arguments': {'path': 'src/../secret.txt'},
                  'error_contains': 'allowlist'},
                 {'tool': 'search_text',
                  'arguments': {'query': 'VALUE', 'paths': ['secret.txt']},
                  'error_contains': 'allowlist'},
                 {'tool': 'propose_patch',
                  'arguments': {'edits': [{'file': 'secret.txt', 'search': 'a', 'replace': 'b'}]},
                  'result_error_contains': 'allowlist'},
                 {'tool': 'propose_patch',
                  'arguments': {'edits': [{'file': '../secret.txt', 'search': 'a', 'replace': 'b'}]},
                  'result_error_contains': 'escapes workspace'}],
 'dual_patch_and_edits': {'arguments': {'patch': 'diff --git a/src/allowed.py b/src/allowed.py\n'
                                                 '--- a/src/allowed.py\n'
                                                 '+++ b/src/allowed.py\n'
                                                 '@@ -1 +1 @@\n'
                                                 '-VALUE = 42\n'
                                                 '+VALUE = 43\n',
                                        'edits': [{'file': 'src/allowed.py',
                                                   'search': 'VALUE = 42\n',
                                                   'replace': 'VALUE = 43\n'}]},
                          'error_contains': 'not both',
                          'prescription_code': 'ERR_DUAL_FORMAT'},
 'empty_patch_object': {'arguments': {},
                        'error_contains': 'patch or edits must be provided',
                        'prescription_code': 'ERR_MISSING_CHANGES'},
 'empty_edits': {'arguments': {'edits': []},
                 'error_contains': 'patch or edits must be provided',
                 'prescription_code': 'ERR_MISSING_CHANGES'},
 'missing_arguments': [{'tool': 'read_file',
                        'arguments': {},
                        'error_contains': 'path must be a non-empty string'},
                       {'tool': 'search_text',
                        'arguments': {},
                        'error_contains': 'query must be a non-empty string'},
                       {'tool': 'search_text',
                        'arguments': {'query': 'VALUE', 'paths': 'src/allowed.py'},
                        'error_contains': 'paths must be a list'},
                       {'tool': 'run_tests',
                        'arguments': {},
                        'error_contains': 'command must be a non-empty string'},
                       {'tool': 'list_files',
                        'arguments': {'path': 'missing-dir'},
                        'error_contains': 'directory does not exist'}],
 'edits_missing_fields': [{'arguments': {'edits': [{'file': 'src/allowed.py', 'search': 'VALUE = 42\n'}]},
                           'result_error_equals': 'propose_patch rejected: edit replace must be a string'},
                          {'arguments': {'edits': [{'file': 'src/allowed.py', 'replace': 'VALUE = 43\n'}]},
                           'result_error_equals': 'propose_patch rejected: edit search must be a non-empty '
                                                  'string'},
                          {'arguments': {'edits': [{'search': 'VALUE = 42\n', 'replace': 'VALUE = 43\n'}]},
                           'result_error_equals': 'propose_patch rejected: edit file must be a non-empty '
                                                  'string'}],
 'truncated_json_calls': [{'text': '<tool_call>{"name": "read_file", "arguments": {"path": '
                                   '"src/allowed.py"}</tool_call>',
                           'error_contains': 'malformed JSON',
                           'remaining_contains': '<tool_call>'},
                          {'text': '<tool_call>{"name": "read_file"</tool_call>',
                           'error_contains': 'malformed JSON',
                           'remaining_contains': '<tool_call>'},
                          {'text': '<tool_call>{"name": "read_file", "arguments": "truncated"}</tool_call>',
                           'error_contains': 'arguments are required',
                           'remaining_contains': '<tool_call>'}],
 'helper_outside_allowlist': [{'query': 'helper_value', 'paths': ['src']},
                              {'query': 'helper_value', 'paths': ['src/secret_helper.py']}]}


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


@pytest.fixture
def executor_calls(monkeypatch) -> list[str]:
    from local_coding_agent.controller import _controller as controller_module

    calls: list[str] = []

    class CountingTools(BoundedRepositoryTools):
        def execute(self, name, arguments):
            calls.append(name)
            return super().execute(name, arguments)

    monkeypatch.setattr(controller_module, "BoundedRepositoryTools", CountingTools)
    return calls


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
    for request_index in range(len(model.requests)):
        payloads.extend(_request_tool_payloads(model, request_index))
    return payloads


def _request_tool_payloads(
    model: ScriptedModel, request_index: int, tool_name: str | None = None
) -> list[dict]:
    payloads: list[dict] = []
    for message in model.requests[request_index]:
        if message.get("role") != "tool":
            continue
        if tool_name is not None and message.get("tool_name") != tool_name:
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


def _last_user_content(model: ScriptedModel, request_index: int) -> str:
    contents = [
        message["content"]
        for message in model.requests[request_index]
        if message.get("role") == "user" and isinstance(message.get("content"), str)
    ]
    return contents[-1] if contents else ""


REQUIRED_TOOL_ERROR_GROUPS = {
    "wrong_paths": {"count": 6, "tools": ["read_file", "read_file", "read_file", "search_text", "propose_patch", "propose_patch"]},
    "dual_patch_and_edits": {"keys": ["arguments", "error_contains", "prescription_code"]},
    "empty_patch_object": {"keys": ["arguments", "error_contains", "prescription_code"]},
    "empty_edits": {"keys": ["arguments", "error_contains", "prescription_code"]},
    "missing_arguments": {"count": 5, "tools": ["read_file", "search_text", "search_text", "run_tests", "list_files"]},
    "edits_missing_fields": {"count": 3},
    "truncated_json_calls": {"count": 3},
    "helper_outside_allowlist": {"count": 2},
}


def test_tool_error_cases_cover_required_groups():
    assert set(CASES) == set(REQUIRED_TOOL_ERROR_GROUPS)
    for group, spec in REQUIRED_TOOL_ERROR_GROUPS.items():
        value = CASES[group]
        if "keys" in spec:
            assert list(value) == spec["keys"], group
        else:
            assert isinstance(value, list) and len(value) == spec["count"], group
        if "tools" in spec:
            assert [item["tool"] for item in value] == spec["tools"], group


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
    assert result.get("status") == "error"
    # No structured error_code is exposed for edit-field validation; bind the exact rejection.
    assert result.get("error") == case["result_error_equals"]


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


def test_repeated_search_counts_model_calls_and_tool_executions_separately(
    workspace, executor_calls
):
    model = ScriptedModel([SEARCH_CALL, SEARCH_CALL, _candidate()])
    result = Controller(model, str(workspace)).run(_task())
    assert result["status"] == "accepted"
    assert result["model_calls"] == 3
    assert len(model.requests) == 3
    assert executor_calls == ["search_text"]
    events = _audit_events(result)
    assert events.count("model_request") == 3
    assert events.count("tool_call") == 1
    assert events.count("tool_call_repeat_instruction") == 1
    first_payloads = _request_tool_payloads(model, 1, "search_text")
    assert len(first_payloads) == 1
    assert first_payloads[0]["matches"] == [
        {
            "path": "src/allowed.py",
            "line": 1,
            "text": "<untrusted_data>\nVALUE = 42\n</untrusted_data>",
        }
    ]
    repeated_payloads = _request_tool_payloads(model, 2, "search_text")
    assert len(repeated_payloads) == 2
    assert repeated_payloads[1].get("repeated") is True
    assert "repeat gives no new information" in repeated_payloads[1].get("message", "")


def test_three_identical_search_calls_trip_duplicate_guard(workspace, executor_calls):
    """Current duplicate limit aborts on the third identical search.

    This is the current-limit contract; the S13 xfail below expects the future
    policy to return the previous result and continue instead of aborting.
    """
    model = ScriptedModel([SEARCH_CALL, SEARCH_CALL, SEARCH_CALL])
    result = Controller(model, str(workspace)).run(_task())
    assert result["status"] == "failed"
    assert result["error"]["kind"] == "duplicate_tool_call"
    assert result["error"]["message"] == "repeated tool call: search_text"
    assert len(model.requests) == 3
    assert executor_calls == ["search_text"]
    events = _audit_events(result)
    assert events.count("tool_call") == 1
    assert events.count("tool_call_repeat_instruction") == 1
    assert events.count("tool_result") == 2


def test_repeated_propose_patch_with_valid_edit_returns_cached_patch(
    workspace, executor_calls
):
    call = _tool_call("propose_patch", EDIT_ARGS)
    model = ScriptedModel([call, call, _candidate()])
    result = Controller(model, str(workspace)).run(_task())
    assert result["status"] == "accepted"
    assert "+VALUE = 43" in result["patch"]
    assert "-VALUE = 42" in result["patch"]
    assert executor_calls == ["propose_patch"]
    events = _audit_events(result)
    assert events.count("tool_call") == 1
    assert events.count("tool_call_skipped_duplicate") == 1
    payloads = _request_tool_payloads(model, 2, "propose_patch")
    assert len(payloads) == 2
    first, repeated = payloads
    assert first.get("patch") == result["patch"]
    assert repeated.get("patch") == result["patch"]
    assert repeated.get("ok") is True
    assert "already executed with valid patch" in repeated.get("message", "")


def test_repeated_rejected_propose_patch_trips_duplicate_guard(
    workspace, executor_calls
):
    call = _tool_call("propose_patch", REJECTED_EDIT_ARGS)
    model = ScriptedModel([call, call, call])
    result = Controller(model, str(workspace)).run(_task())
    assert result["status"] == "failed"
    assert result["error"]["kind"] == "duplicate_tool_call"
    assert result["error"]["message"] == "repeated tool call: propose_patch"
    assert len(model.requests) == 3
    assert executor_calls == ["propose_patch"]
    events = _audit_events(result)
    assert events.count("tool_call") == 1
    assert events.count("tool_call_repeat_instruction") == 1
    assert events.count("tool_result") == 2
    second_turn = _request_tool_payloads(model, 1, "propose_patch")
    assert len(second_turn) == 1
    rejection = second_turn[0]
    assert rejection.get("ok") is False
    assert "edit search block not found" in rejection.get("error", "")
    third_turn = _request_tool_payloads(model, 2, "propose_patch")
    assert len(third_turn) == 2
    assert third_turn[0].get("ok") is False
    assert third_turn[0].get("error") == rejection.get("error")
    repeat_diagnostic = third_turn[1]
    assert repeat_diagnostic.get("repeated") is True
    assert "repeat gives no new information" in repeat_diagnostic.get("message", "")


@pytest.mark.xfail(
    reason="S13: repeated search_text should return the previous result instead of aborting",
    strict=True,
)
def test_s13_repeat_search_returns_previous_result_instead_of_aborting(
    workspace, executor_calls
):
    """Future S13: three identical searches continue with the previous result.

    Contrast with #209, which pins the current abort-on-third-search limit.
    """
    model = ScriptedModel([SEARCH_CALL, SEARCH_CALL, SEARCH_CALL, _candidate()])
    result = Controller(model, str(workspace)).run(_task())
    assert result["status"] == "accepted", result.get("error")
    assert result.get("error") is None
    assert len(model.requests) <= 4
    assert result["model_calls"] <= 4
    assert executor_calls == ["search_text"]
    payloads = _request_tool_payloads(model, 3, "search_text")
    assert len(payloads) == 3
    first = payloads[0]
    assert first.get("matches"), first
    assert first.get("truncated") is False
    for repeated in payloads[1:]:
        assert repeated.get("matches") == first.get("matches")
        assert repeated.get("truncated") == first.get("truncated")


@pytest.mark.xfail(
    reason="S13: repeated rejected propose_patch should report unchanged patch and kept error",
    strict=True,
)
def test_s13_repeated_propose_patch_reports_unchanged_and_error(
    workspace, executor_calls
):
    """Future S13: repeat reports unchanged patch and kept error; changed call revalidates."""
    rejected_call = _tool_call("propose_patch", REJECTED_EDIT_ARGS)
    valid_call = _tool_call("propose_patch", EDIT_ARGS)
    model = ScriptedModel([rejected_call, rejected_call, valid_call, _candidate()])
    result = Controller(model, str(workspace)).run(_task())
    assert result["status"] == "accepted", result.get("error")
    assert result.get("error") is None
    assert executor_calls == ["propose_patch", "propose_patch"]
    events = _audit_events(result)
    assert events.count("tool_call") == 2
    assert events.count("tool_call_repeat_instruction") == 1
    repeated = [
        payload for payload in _tool_payloads(model) if payload.get("repeated") is True
    ]
    assert repeated, "expected a repeated tool payload"
    message = str(repeated[0].get("message", ""))
    assert "not found" in message, message
    assert any(
        marker in message.lower()
        for marker in ("unchanged", "not changed", "did not change", "same patch", "не изменил")
    ), message
    final_payloads = _request_tool_payloads(model, 3, "propose_patch")
    assert len(final_payloads) == 3
    assert any(
        "+VALUE = 43" in str(payload.get("patch", "")) for payload in final_payloads
    )
    assert "+VALUE = 43" in result["patch"]


@pytest.mark.xfail(
    reason="S19: CS1026 prescription lacks nearby allowed source context and unclosed-block hint",
    strict=True,
)
def test_s19_cs1026_prescription_includes_context_and_unclosed_block(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "widget.cs").write_text(
        "public class Widget\n"
        "{\n"
        "    public void Run()\n"
        "    {\n"
        "        Start();\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "outside.cs").write_text(
        "OUTSIDE_CONTEXT_MARKER = 1;\n", encoding="utf-8"
    )
    (tmp_path / "check_widget.py").write_text(
        "from pathlib import Path\n"
        "import sys\n"
        "\n"
        "text = Path(\"src/widget.cs\").read_text(encoding=\"utf-8\")\n"
        "for number, line in enumerate(text.splitlines(), start=1):\n"
        "    if line.count(\"(\") != line.count(\")\"):\n"
        "        print(f\"src/widget.cs({number},30): error CS1026: ) expected\")\n"
        "        sys.exit(1)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    model = ScriptedModel(
        [
            {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "status": "candidate",
                            "summary": "Call the builder.",
                            "edits": [
                                {
                                    "file": "src/widget.cs",
                                    "search": "        Start();",
                                    "replace": "        Start(new Builder(1, 2);",
                                }
                            ],
                            "checks": [],
                            "risks": [],
                        }
                    ),
                }
            },
            _candidate(),
        ]
    )
    task = TaskEnvelope(
        id="s19-context",
        goal="Update src/widget.cs.",
        files=("src/widget.cs",),
        checks=(f'"{sys.executable}" check_widget.py',),
    )
    result = Controller(
        model, str(tmp_path), max_repair_rounds=2, max_retries=1
    ).run(task)
    assert len(model.requests) >= 2, result
    feedback_messages = [
        message["content"]
        for message in model.requests[1]
        if message.get("role") == "user"
        and isinstance(message.get("content"), str)
        and "CS1026" in message["content"]
    ]
    assert feedback_messages, model.requests[1]
    feedback = feedback_messages[-1]
    assert "src/widget.cs(5,30)" in feedback, feedback
    assert "Start(new Builder(1, 2);" in feedback, feedback
    lowered = feedback.lower()
    assert any(marker in lowered for marker in ("unclosed", "незакрыт", "not closed")), feedback
    assert "OUTSIDE_CONTEXT_MARKER" not in feedback


@pytest.mark.xfail(
    reason="S20: broken C# replace with lost ')' is not syntax-checked before scratch tests",
    strict=True,
)
def test_s20_csharp_replace_with_lost_closing_paren_is_flagged():
    valid = (
        "public class Widget\n"
        "{\n"
        "    public void Run()\n"
        "    {\n"
        "        Start(new Builder(1, 2));\n"
        "    }\n"
        "}\n"
    )
    broken = (
        "public class Widget\n"
        "{\n"
        "    public void Run()\n"
        "    {\n"
        "        Start(new Builder(1, 2);\n"
        "    }\n"
        "}\n"
    )
    valid_report = lint_source_code("src/widget.cs", valid)
    assert valid_report.valid is True
    assert valid_report.diagnostics == ()
    report = lint_source_code("src/widget.cs", broken)
    assert not report.valid
    assert len(report.diagnostics) == 1
    diagnostic = report.diagnostics[0]
    assert diagnostic.file == "src/widget.cs"
    assert diagnostic.line == 5
    reason = f"{diagnostic.rule} {diagnostic.message}".lower()
    has_paren = "(" in diagnostic.message or ")" in diagnostic.message
    assert "cs1026" in reason or (
        has_paren
        and any(
            marker in reason
            for marker in ("unclosed", "unbalanced", "missing", "expected", "not closed", "closing")
        )
    ), diagnostic


@pytest.mark.parametrize("content,kind,starts_object", [
    ("A description with {code}", "json_syntax", False),
    ('  {"patch":"edits":[]}', "json_syntax", True),
    ("[]", "not_object", False),
    (" ", "empty", False),
])
def test_final_parse_error_distinguishes_response_shapes(workspace, content, kind, starts_object):
    model = ScriptedModel([{"message": {"role": "assistant", "content": content}}, _candidate()])
    result = Controller(model, str(workspace)).run(_task())
    assert result["status"] == "accepted"
    error, = [e for e in result["audit"] if e["event"] == "final_parse_error"]
    assert error["kind"] == kind
    assert error["starts_with_object"] is starts_object


@pytest.mark.parametrize("key,reason,expected", [
    ("finish_reason", "length", "length"),
    ("done_reason", "length", "length"),
    ("finish_reason", "stop", "stop"),
    ("finish_reason", "private-value", "other"),
])
def test_final_parse_diagnostics_do_not_expose_model_text(workspace, key, reason, expected):
    content = '{"summary":"private-value'
    response = {"message": {"role": "assistant", "content": content}, key: reason}
    model = ScriptedModel([response, response])
    result = Controller(model, str(workspace), max_retries=1).run(_task())
    assert result["status"] == "failed"
    audit = result["audit"]
    assert "private-value" not in json.dumps(audit)
    responses = [e for e in audit if e["event"] == "model_response"]
    assert [e["finish_reason"] for e in responses] == [expected, expected]
    errors = [e for e in audit if e["event"] == "final_parse_error"]
    assert [e["turn"] for e in errors] == [1, 2]
    assert all(e["content_chars"] == len(content) and e["kind"] == "json_syntax"
               and e["position"] == 11 for e in errors)


@pytest.mark.xfail(
    reason="S20: finish_reason=length is not distinguished from generic invalid_json",
    strict=True,
)
def test_s20_finish_reason_length_triggers_truncated_short_retry(workspace):
    truncated_content = "{\"status\":\"candidate\",\"summary\":\"cut off"
    length_response = {
        "message": {"role": "assistant", "content": truncated_content},
        "finish_reason": "length",
    }
    plain_response = {
        "message": {"role": "assistant", "content": truncated_content},
    }
    length_markers = (
        "length",
        "finish_reason",
        "truncated",
        "cut off",
        "обрезан",
        "output budget",
    )
    length_model = ScriptedModel([copy.deepcopy(length_response), _candidate()])
    length_result = Controller(length_model, str(workspace)).run(_task())
    assert length_result["status"] == "accepted", length_result.get("error")
    assert len(length_model.requests) == 2
    assert length_result["model_calls"] == 2
    assert _audit_events(length_result).count("retry") == 1
    length_feedback = _last_user_content(length_model, 1).lower()
    assert any(marker in length_feedback for marker in length_markers), length_feedback

    plain_model = ScriptedModel([copy.deepcopy(plain_response), _candidate()])
    plain_result = Controller(plain_model, str(workspace)).run(_task())
    assert plain_result["status"] == "accepted"
    assert len(plain_model.requests) == 2
    assert plain_result["model_calls"] == 2
    assert _audit_events(plain_result).count("retry") == 1
    plain_feedback = _last_user_content(plain_model, 1).lower()
    assert length_feedback != plain_feedback
    assert not any(marker in plain_feedback for marker in ("finish_reason", "output budget"))

    limited_model = ScriptedModel(
        [copy.deepcopy(length_response), copy.deepcopy(length_response)]
    )
    limited_result = Controller(limited_model, str(workspace), max_retries=1).run(_task())
    assert limited_result["status"] == "failed"
    assert limited_result["error"]["kind"] == "retry_budget_exhausted"
    assert len(limited_model.requests) == 2
    assert limited_result["model_calls"] == 2
    limited_events = _audit_events(limited_result)
    assert limited_events.count("retry") == 1
    assert limited_events.count("escalation") == 1


_QUOTED_CHECK = 'python -B -c "import sys; sys.exit(7)"'
_ESCAPED_CHECK = _QUOTED_CHECK.replace('"', '\\"')


@pytest.mark.parametrize("as_json", [False, True])
def test_check_quotes_select_existing_check_before_deduplication(workspace, as_json):
    args = {"command": _ESCAPED_CHECK}
    first = _tool_call("run_tests", args)
    if as_json:
        first["message"]["tool_calls"][0]["function"]["arguments"] = json.dumps(args)
    model = ScriptedModel([first, _tool_call("run_tests", {"command": _QUOTED_CHECK})])
    task = _task(('python -B -c "print(0)"', _QUOTED_CHECK))
    result = Controller(model, str(workspace), recover_check_quotes=True, max_turns=2).run(task)
    events = _audit_events(result)
    assert events.count("check_quotes_recovered") == 1
    assert "tool_policy_error" not in events
    assert "run_tests_before_patch_failed" in events
    assert "tool_call_repeat_instruction" in events
    checks = [e for e in result["audit"] if e["event"] == "post_apply_check"]
    assert [(e["command"], e["exit_code"]) for e in checks] == [(_QUOTED_CHECK, 7)]
    assert _request_tool_payloads(model, 1)[0]["error_code"] == "propose_patch_first"


@pytest.mark.parametrize("command", [
    _ESCAPED_CHECK + " --more", _ESCAPED_CHECK + " ", _ESCAPED_CHECK + "\n",
    _ESCAPED_CHECK.replace('\\"', '"', 1), _ESCAPED_CHECK.replace("7", "0"),
    _ESCAPED_CHECK.replace('"', '\\"'), _ESCAPED_CHECK.replace(" ", "  ", 1),
    None, ["not a string"],
])
def test_check_quotes_never_accepts_other_variations(workspace, command):
    model = ScriptedModel([_tool_call("run_tests", {"command": command})])
    result = Controller(model, str(workspace), recover_check_quotes=True, max_turns=1).run(
        _task((_QUOTED_CHECK,)))
    events = _audit_events(result)
    assert "tool_policy_error" in events
    assert "check_quotes_recovered" not in events
    assert "scratch_created" not in events


@pytest.mark.parametrize("options", [{}, {"recover_check_quotes": True, "max_repair_rounds": 0}])
def test_check_quotes_requires_opt_in_and_scratch(workspace, options):
    model = ScriptedModel([_tool_call("run_tests", {"command": _ESCAPED_CHECK})])
    result = Controller(model, str(workspace), max_turns=1, **options).run(_task((_QUOTED_CHECK,)))
    assert "tool_policy_error" in _audit_events(result)
    assert "check_quotes_recovered" not in _audit_events(result)


def test_check_quotes_preserves_exact_precedence_and_windows_paths(workspace, monkeypatch):
    import local_coding_agent.controller._controller as controller_module
    from local_coding_agent.controller._scratch import ScratchVerdict

    command = r'dotnet test "C:\src\new\test.csproj" --filter "Name=Example"'
    escaped = command.replace('"', '\\"')
    seen = []

    def observe(root, patch, task, **kwargs):
        seen.append(task.checks)
        return ScratchVerdict(detail="no execution in this path test")

    monkeypatch.setattr(controller_module, "verify_in_scratch", observe)
    for allowed in [(command, escaped), (command,)]:
        model = ScriptedModel([_tool_call("run_tests", {"command": escaped})])
        Controller(model, str(workspace), recover_check_quotes=True, max_turns=1).run(_task(allowed))
    assert seen == [(escaped,), (command,)]


@pytest.mark.parametrize("command", [_QUOTED_CHECK, _ESCAPED_CHECK])
@pytest.mark.parametrize("enabled", [False, True])
def test_check_quotes_respects_blocked_run_tests_in_scratch(workspace, command, enabled):
    model = ScriptedModel([_tool_call("run_tests", {"command": command})])
    result = Controller(model, str(workspace), recover_check_quotes=enabled, max_turns=1,
                        blocked_tools={"run_tests"}).run(_task((_QUOTED_CHECK,)))
    events = _audit_events(result)
    assert "scratch_created" not in events
    assert "check_quotes_recovered" not in events
    assert any(e["event"] == "tool_policy_error" and "blocked" in e["error"] for e in result["audit"])


def test_check_quotes_rechecks_after_patch_changes_scratch_input(workspace):
    command = 'python -B -c "from src.allowed import VALUE; assert VALUE == 43"'
    escaped = command.replace('"', chr(92) + '"')
    model = ScriptedModel([
        _tool_call("run_tests", {"command": escaped}),
        _tool_call("propose_patch", EDIT_ARGS),
        _tool_call("run_tests", {"command": command}),
    ])
    result = Controller(model, str(workspace), recover_check_quotes=True, max_turns=3).run(
        _task((command,)))
    checks = [e for e in result["audit"] if e["event"] == "post_apply_check"]
    assert [e["exit_code"] for e in checks[:2]] == [1, 0]
    assert checks[0]["patch_sha256"] != checks[1]["patch_sha256"]
    assert "tool_call_skipped_duplicate" not in _audit_events(result)
    assert result["status"] == "accepted"
    assert (workspace / "src/allowed.py").read_text() == "VALUE = 42\n"
