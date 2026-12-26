"""Offline replay corpus (S38, S39).

Canonical anonymized model responses are replayed through the public
Controller/run_quality path with a scripted in-process model. No network,
Ollama or llama-server is involved. Real check commands are only tiny local
Python check scripts declared by the fixture itself.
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


def _write_workspace(root: Path, workspace: dict) -> None:
    for relative, content in workspace.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, list):
            text = "\n".join(content) + "\n"
        else:
            text = content
        target.write_text(text, encoding="utf-8")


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


def replay_fixture(fixture: dict, tmp_path: Path) -> tuple[dict, ReplayModel]:
    _write_workspace(tmp_path, fixture["workspace"])
    model = ReplayModel(fixture["responses"])
    task = _task_for(fixture["task"])
    options = dict(fixture.get("controller", {}))
    result = run_quality(
        task,
        lambda _index: Controller(model, str(tmp_path), **options),
        max_model_calls=fixture.get("max_model_calls", 30),
    )
    return result, model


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


def _assert_expected(fixture: dict, result: dict, model: ReplayModel) -> None:
    expected = fixture.get("expected", {})
    assert result.get("status") == expected.get("status"), (
        fixture["name"], result.get("status"), result.get("error")
    )
    if "error_kind" in expected:
        actual_kind = (result.get("error") or {}).get("kind")
        assert actual_kind == expected["error_kind"], (fixture["name"], actual_kind)
    if "model_calls" in expected:
        assert result.get("model_calls") == expected["model_calls"], (
            fixture["name"], result.get("model_calls"), expected["model_calls"]
        )
    audit = result.get("audit") or []
    events = [entry.get("event") for entry in audit if isinstance(entry, dict)]
    counts = Counter(events)
    for event in expected.get("audit_events_include", []):
        assert event in counts, (fixture["name"], event, counts)
    for event in expected.get("audit_events_absent", []):
        assert event not in counts, (fixture["name"], event)
    for event, count in expected.get("audit_counts", {}).items():
        assert counts[event] == count, (fixture["name"], event, counts[event], count)
    if "validation_valid" in expected:
        validation = result.get("validation") or {}
        assert validation.get("valid") is expected["validation_valid"], (
            fixture["name"], validation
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
    recorded = _recorded_message_text(model)
    for needle in expected.get("messages_include", []):
        assert needle in recorded, (fixture["name"], needle)
    assert model.remaining == 0, (fixture["name"], "unused recorded responses")


@pytest.mark.parametrize(
    "fixture_path", FIXTURE_PATHS, ids=[path.stem for path in FIXTURE_PATHS]
)
def test_offline_replay_fixture(fixture_path, tmp_path):
    fixture = load_fixture(fixture_path)
    result, model = replay_fixture(fixture, tmp_path)
    _assert_expected(fixture, result, model)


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
        re.compile(r"mist8", re.I),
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
