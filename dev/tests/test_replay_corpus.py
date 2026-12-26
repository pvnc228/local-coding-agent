"""Offline replay corpus (S38, S39).

Canonical synthetic model responses are replayed through the public
Controller/run_quality path with a scripted in-process model. No network,
Ollama or llama-server is involved. Real check commands are only tiny local
Python check scripts declared by the fixture itself; the C#-shaped fixtures
simulate compiler-style diagnostics with a Python script and do not compile C#.
"""

from __future__ import annotations

import copy
import json
import re
import socket
import sys
from collections import Counter
from pathlib import Path

import pytest

from local_coding_agent.controller import Controller
from local_coding_agent.quality import run_quality
from local_coding_agent.task import TaskEnvelope

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "replay"
FIXTURE_PATHS = sorted(FIXTURES_DIR.glob("*.json"))


@pytest.fixture(autouse=True)
def _block_network_socket(monkeypatch):
    def forbidden_socket(*args, **kwargs):
        raise AssertionError("offline replay must not open a network socket")

    monkeypatch.setattr(socket, "socket", forbidden_socket)


class ReplayModel:
    def __init__(self, responses: list[dict]):
        self._responses = list(responses)
        self.requests: list[list[dict]] = []

    @property
    def remaining(self) -> int:
        return len(self._responses)

    def chat(self, messages, *, tools=None):
        # Record a snapshot; Controller mutates its own message list afterwards.
        self.requests.append(json.loads(json.dumps(messages, ensure_ascii=False)))
        if not self._responses:
            raise AssertionError("replay ran out of recorded model responses")
        response = copy.deepcopy(self._responses.pop(0))
        message = response.get("message")
        if isinstance(message, dict) and "content_json" in message:
            message["content"] = json.dumps(
                message.pop("content_json"), ensure_ascii=False, separators=(",", ":")
            )
        return response


class MutatingReplayModel(ReplayModel):
    """Replay model that mutates the workspace before returning a chosen call."""

    def __init__(self, responses: list[dict], on_call):
        super().__init__(responses)
        self._on_call = on_call

    def chat(self, messages, *, tools=None):
        self._on_call(len(self.requests))
        return super().chat(messages, tools=tools)


def _instrument_replay(monkeypatch) -> dict:
    from local_coding_agent.controller import _controller as controller_module
    from local_coding_agent.controller import _scratch as scratch_module
    from local_coding_agent.repository_tools import BoundedRepositoryTools

    counts = {"executor": Counter(), "scratch_runs": 0}

    class CountingTools(BoundedRepositoryTools):
        def execute(self, name, arguments):
            counts["executor"][name] += 1
            return super().execute(name, arguments)

    real_verify = scratch_module.verify_in_scratch

    def counting_verify(*args, **kwargs):
        counts["scratch_runs"] += 1
        return real_verify(*args, **kwargs)

    monkeypatch.setattr(controller_module, "BoundedRepositoryTools", CountingTools)
    monkeypatch.setattr(controller_module, "verify_in_scratch", counting_verify)
    return counts


def _write_workspace(root: Path, workspace: dict) -> None:
    for relative, content in workspace.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, list):
            text = "\n".join(content) + "\n"
        else:
            text = content
        target.write_text(text, encoding="utf-8")


def _workspace_bytes(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _task_for(spec: dict) -> TaskEnvelope:
    mapping = dict(spec)
    checks = []
    for command in mapping.get("checks", []):
        checks.append(command.replace("{python}", f'"{sys.executable}"'))
    mapping["checks"] = checks
    return TaskEnvelope.from_mapping(mapping)


def load_fixture(path: Path) -> dict:
    with path.open(encoding="utf-8") as handle:
        fixture = json.load(handle)
    fixture["_path"] = path
    return fixture


def _run_fixture(fixture: dict, workspace_dir: Path, model: ReplayModel,
                 *, expect_workspace_change: bool = False) -> tuple[dict, ReplayModel]:
    _write_workspace(workspace_dir, fixture["workspace"])
    before = _workspace_bytes(workspace_dir)
    task = _task_for(fixture["task"])
    options = dict(fixture.get("controller", {}))
    result = run_quality(
        task,
        lambda _index: Controller(model, str(workspace_dir), **options),
        max_model_calls=fixture.get("max_model_calls", 30),
    )
    if not expect_workspace_change:
        assert _workspace_bytes(workspace_dir) == before, fixture["name"]
    return result, model


def replay_fixture(fixture: dict, tmp_path: Path) -> tuple[dict, ReplayModel]:
    return _run_fixture(fixture, tmp_path, ReplayModel(fixture["responses"]))


def _recorded_message_text(model: ReplayModel) -> str:
    parts: list[str] = []
    for request in model.requests:
        for message in request:
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if isinstance(content, str):
                parts.append(content)
    return "\n".join(parts)


def _request_message_contents(model: ReplayModel, turn: int, role: str,
                              tool_name: str | None = None) -> list[str]:
    if not 1 <= turn <= len(model.requests):
        return []
    contents: list[str] = []
    for message in model.requests[turn - 1]:
        if not isinstance(message, dict) or message.get("role") != role:
            continue
        if tool_name is not None and message.get("tool_name") != tool_name:
            continue
        content = message.get("content")
        if isinstance(content, str):
            contents.append(content)
    return contents


def _tool_payloads(model: ReplayModel, tool_name: str | None = None) -> list[dict]:
    payloads: list[dict] = []
    for request in model.requests:
        for message in request:
            if not isinstance(message, dict) or message.get("role") != "tool":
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


def _assert_expected(fixture: dict, result: dict, model: ReplayModel, counts: dict) -> None:
    expected = fixture.get("expected", {})
    assert result.get("status") == expected.get("status"), (
        fixture["name"], result.get("status"), result.get("error")
    )
    if "error_kind" in expected:
        actual_kind = (result.get("error") or {}).get("kind")
        assert actual_kind == expected["error_kind"], (fixture["name"], actual_kind)
    if "error_message_contains" in expected:
        message = str((result.get("error") or {}).get("message", ""))
        assert expected["error_message_contains"] in message, (fixture["name"], message)
    if "model_calls" in expected:
        assert result.get("model_calls") == expected["model_calls"], (
            fixture["name"], result.get("model_calls"), expected["model_calls"]
        )
        assert len(model.requests) == expected["model_calls"], (
            fixture["name"], len(model.requests), expected["model_calls"]
        )
    audit = result.get("audit") or []
    events = [entry.get("event") for entry in audit if isinstance(entry, dict)]
    counters = Counter(events)
    for event in expected.get("audit_events_include", []):
        assert event in counters, (fixture["name"], event, counters)
    for event in expected.get("audit_events_absent", []):
        assert event not in counters, (fixture["name"], event)
    for event, count in expected.get("audit_counts", {}).items():
        assert counters[event] == count, (fixture["name"], event, counters[event], count)
    if "validation_valid" in expected:
        validation = result.get("validation") or {}
        assert validation.get("valid") is expected["validation_valid"], (
            fixture["name"], validation
        )
    if "changed_files" in expected:
        validation = result.get("validation") or {}
        assert validation.get("changed_files") == expected["changed_files"], (
            fixture["name"], validation.get("changed_files"), expected["changed_files"]
        )
    if "patch_equals" in expected:
        assert (result.get("patch") or "") == expected["patch_equals"], (
            fixture["name"], result.get("patch"), expected["patch_equals"]
        )
    if "patch_contains" in expected:
        assert expected["patch_contains"] in (result.get("patch") or ""), fixture["name"]
    if "patch_absent" in expected:
        assert expected["patch_absent"] not in (result.get("patch") or ""), fixture["name"]
    if "checks_passed" in expected:
        checks = result.get("checks") or []
        assert checks and all(
            check.get("passed") is expected["checks_passed"] for check in checks
        ), (fixture["name"], checks)
    if "propose_patch_payloads_match_patch" in expected:
        payloads = _tool_payloads(model, "propose_patch")
        assert len(payloads) >= 2, (fixture["name"], payloads)
        for payload in payloads:
            if payload.get("ok", True) is False:
                continue
            assert payload.get("patch") == expected["patch_equals"], (
                fixture["name"], payload.get("patch"), expected["patch_equals"]
            )
    if "scratch_runs" in expected:
        assert counts["scratch_runs"] == expected["scratch_runs"], (
            fixture["name"], counts["scratch_runs"], expected["scratch_runs"]
        )
    if "executor_calls" in expected:
        actual_calls = dict(counts["executor"])
        assert actual_calls == expected["executor_calls"], (
            fixture["name"], actual_calls, expected["executor_calls"]
        )
    if "escalation_reason" in expected:
        escalation = result.get("escalation") or {}
        assert escalation.get("reason") == expected["escalation_reason"], (
            fixture["name"], escalation
        )
    if "escalation_attempts" in expected:
        escalation = result.get("escalation") or {}
        assert isinstance(escalation.get("attempts"), list) and len(
            escalation["attempts"]
        ) == expected["escalation_attempts"], (fixture["name"], escalation)
    for check in expected.get("turn_messages", []):
        turn = check["turn"]
        role = check["role"]
        tool_name = check.get("tool_name")
        assert 1 <= turn <= len(model.requests), (fixture["name"], check, len(model.requests))
        candidates = _request_message_contents(model, turn, role, tool_name)
        needles = check.get("contains", [])
        if isinstance(needles, str):
            needles = [needles]
        assert any(
            all(needle in candidate for needle in needles) for candidate in candidates
        ), (fixture["name"], check, candidates)
    recorded = _recorded_message_text(model)
    for needle in expected.get("forbidden_in_history", []):
        assert needle not in recorded, (fixture["name"], needle)
    assert model.remaining == 0, (fixture["name"], "unused recorded responses")


@pytest.mark.parametrize(
    "fixture_path", FIXTURE_PATHS, ids=[path.stem for path in FIXTURE_PATHS]
)
def test_offline_replay_fixture(fixture_path, tmp_path, monkeypatch):
    fixture = load_fixture(fixture_path)
    counts = _instrument_replay(monkeypatch)
    result, model = replay_fixture(fixture, tmp_path)
    _assert_expected(fixture, result, model, counts)


def test_lost_closing_paren_cache_reuses_failed_verdict_only_for_unchanged_inputs(
    tmp_path, monkeypatch
):
    fixture = load_fixture(FIXTURES_DIR / "lost_closing_paren_csharp.json")
    broken = copy.deepcopy(fixture["responses"][0])
    repeated_responses = [copy.deepcopy(broken), copy.deepcopy(broken)]
    expected_patch = fixture["expected"]["patch_equals"]

    same_counts = _instrument_replay(monkeypatch)
    same_result, same_model = _run_fixture(
        fixture, tmp_path / "same", ReplayModel(repeated_responses)
    )
    assert same_result["status"] == "rejected"
    assert same_result["error"]["kind"] == "repair_budget_exhausted"
    assert same_result["patch"] == expected_patch
    assert same_counts["scratch_runs"] == 1
    assert same_counts["executor"] == Counter()
    same_events = [entry.get("event") for entry in same_result.get("audit", [])]
    assert same_events.count("post_apply_check") == 1
    assert same_events.count("repair_feedback") == 1
    assert same_events.count("scratch_duplicate_skipped") == 1
    assert len(same_model.requests) == 2
    assert any(
        "CS1026" in content for content in _request_message_contents(same_model, 2, "user")
    )

    changed_root = tmp_path / "changed"

    def mutate_before_second_call(index: int) -> None:
        if index == 1:
            (changed_root / "changed.txt").write_text("fresh input\n", encoding="utf-8")

    changed_counts = _instrument_replay(monkeypatch)
    changed_model = MutatingReplayModel(repeated_responses, mutate_before_second_call)
    changed_result, changed_model = _run_fixture(
        fixture, changed_root, changed_model, expect_workspace_change=True
    )
    assert changed_result["status"] == "rejected"
    assert changed_result["error"]["kind"] == "repair_budget_exhausted"
    assert changed_result["patch"] == expected_patch
    assert changed_counts["scratch_runs"] == 2
    changed_events = [entry.get("event") for entry in changed_result.get("audit", [])]
    assert changed_events.count("post_apply_check") == 2
    assert changed_events.count("repair_feedback") == 1
    assert "scratch_duplicate_skipped" not in changed_events
    assert len(changed_model.requests) == 2
    assert any(
        "CS1026" in content
        for content in _request_message_contents(changed_model, 2, "user")
    )
    assert (changed_root / "changed.txt").read_text(encoding="utf-8") == "fresh input\n"


def test_replay_socket_is_blocked_by_autouse_fixture():
    with pytest.raises(AssertionError, match="offline replay"):
        socket.socket()


def test_fixture_corpus_covers_s38_regression_scenarios():
    tags = set()
    names = set()
    for path in FIXTURE_PATHS:
        fixture = load_fixture(path)
        names.add(fixture["name"])
        tags.update(fixture.get("tags", []))
        assert fixture.get("source"), path.name
    assert len(names) == len(FIXTURE_PATHS)
    assert names == {path.stem for path in FIXTURE_PATHS}
    assert names == {
        "invented_api_repair",
        "lost_closing_paren_csharp",
        "malformed_tool_json_recovery",
        "missing_arguments_tool_error",
        "patch_and_edits_tool_error",
        "repeated_propose_patch_rejected",
        "repeated_propose_patch_valid_cached",
        "repeated_search_text",
        "retry_budget_exhausted_invalid_json",
        "search_helper_outside_allowlist",
        "truncated_final_json_retry",
    }
    required = {
        "lost_closing_paren",
        "repeated_propose_patch",
        "repeated_search_text",
        "helper_outside_allowlist",
        "invented_api",
        "malformed_json",
    }
    assert required <= tags, sorted(required - tags)


def test_fixtures_are_anonymized_and_path_free():
    fixtures_root = Path(__file__).parent / "fixtures"
    private_patterns = [
        re.compile(r"(?<![A-Za-z])[A-Za-z]:[\\/]"),
        re.compile(r"/Users/"),
        re.compile(r"/home/"),
        re.compile(r"(?m)^\s*/"),
        re.compile(r"\\\\"),
        re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
        re.compile(r"AppData", re.I),
        re.compile(r"llama-server\.exe", re.I),
        re.compile(r"Bearer\s+\S+", re.I),
        re.compile(r"(?:api[_-]?key|secret|password)\s*[:=]", re.I),
    ]
    files = sorted(fixtures_root.rglob("*.json"))
    assert files
    for path in files:
        text = path.read_text(encoding="utf-8")
        for pattern in private_patterns:
            assert not pattern.search(text), (path.name, pattern.pattern)
