"""Secret masking in model context, results, session logs and exports (S08)."""

from __future__ import annotations

import json
import sys

from local_coding_agent.controller import Controller
from local_coding_agent.redaction import redact_data, redact_json_text, redact_text
from local_coding_agent.session_events import SessionLog, derive_messages
from local_coding_agent.session_query import SessionQueryEngine
from local_coding_agent.task import TaskEnvelope

PASS_CHECK = f'"{sys.executable}" -c "pass"'


class RecordingModel:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def chat(self, messages, *, tools=None, **kwargs):
        self.requests.append({"messages": json.loads(json.dumps(messages))})
        return self.responses.pop(0)


def test_redact_text_masks_private_keys_assignments_and_tokens():
    text = (
        "PASSWORD=hunter2\n"
        'API_KEY = "sk-abcdefghijklmnop1234"\n'
        "MY_SECRET_TOKEN='abc123'\n"
        "Authorization: Bearer private-token\n"
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEowIBAAKCAQEAsecretkeymaterial\n"
        "-----END RSA PRIVATE KEY-----\n"
    )
    masked, count = redact_text(text)

    assert count >= 5
    for leaked in ("hunter2", "sk-abcdefghijklmnop1234", "abc123", "private-token", "secretkeymaterial"):
        assert leaked not in masked
    assert "PASSWORD=[REDACTED]" in masked
    assert "MY_SECRET_TOKEN='[REDACTED]'" in masked
    assert "-----BEGIN" not in masked
    assert "MIIEowIBAAKCAQEAsecretkeymaterial" not in masked
    assert redact_text(masked)[1] == 0


def test_redact_text_leaves_legitimate_code_and_pii_alone():
    text = (
        "def calculate(value):\n"
        "    return value + 1\n"
        "CONTACT = 'user@example.com'\n"
    )
    masked, count = redact_text(text)

    assert count == 0
    assert masked == text


def test_redact_text_masks_env_secret_value_from_environment(monkeypatch):
    monkeypatch.setenv("MY_SECRET_TOKEN", "secret-sentinel-123")
    masked, count = redact_text("token is secret-sentinel-123")
    assert count == 1
    assert "secret-sentinel-123" not in masked
    assert "[REDACTED]" in masked


def test_controller_masks_secrets_in_model_context_and_result(tmp_path):
    (tmp_path / "allowed.py").write_text(
        "PASSWORD=hunter2\nAPI_KEY=\"sk-abcdefghijklmnop1234\"\nVALUE = 1\n",
        encoding="utf-8",
    )
    task = TaskEnvelope(
        id="secrets",
        goal="fix value",
        files=("allowed.py",),
        context="DB_PASSWORD=context-secret-999",
    )
    model = RecordingModel(
        [
            {
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {"function": {"name": "read_file", "arguments": {"path": "allowed.py"}}}
                    ],
                }
            },
            {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "status": "candidate",
                            "summary": "used PASSWORD=hunter2 and DB_PASSWORD=context-secret-999",
                            "patch": "",
                            "checks": [],
                            "risks": [],
                        }
                    ),
                }
            },
        ]
    )

    result = Controller(model, tmp_path).run(task)
    all_requests = json.dumps(model.requests, ensure_ascii=False)

    assert result["status"] == "accepted"
    for leaked in ("hunter2", "sk-abcdefghijklmnop1234", "context-secret-999"):
        assert leaked not in all_requests
    assert "DB_PASSWORD=[REDACTED]" in all_requests
    assert "context-secret-999" not in json.dumps(result, ensure_ascii=False)
    assert "hunter2" not in json.dumps(result, ensure_ascii=False)
    assert result["redacted_secrets"] >= 2


def test_controller_keeps_applied_patch_and_disk_bytes_unmasked(tmp_path):
    target = tmp_path / "config.py"
    target.write_text("PASSWORD=hunter2\nVALUE = 1\n", encoding="utf-8")
    task = TaskEnvelope(id="apply", goal="change value", files=("config.py",), checks=(PASS_CHECK,))
    model = RecordingModel(
        [
            {
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {"function": {"name": "read_file", "arguments": {"path": "config.py"}}}
                    ],
                }
            },
            {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "status": "candidate",
                            "summary": "change value",
                            "edits": [
                                {"file": "config.py", "search": "VALUE = 1", "replace": "VALUE = 2"}
                            ],
                            "checks": [],
                            "risks": [],
                        }
                    ),
                }
            },
        ]
    )

    result = Controller(model, tmp_path, max_repair_rounds=0).run(task, apply=True)

    assert result["status"] == "accepted", result
    assert result["applied"] is True
    assert target.read_text(encoding="utf-8") == "PASSWORD=hunter2\nVALUE = 2\n"
    context = json.dumps(model.requests, ensure_ascii=False)
    assert "hunter2" not in context
    assert "PASSWORD=[REDACTED]" in context


def test_session_log_and_query_redact_secrets_on_save_preview_and_trace(tmp_path):
    log_path = tmp_path / "session.jsonl"
    log = SessionLog("s_secret", log_path=log_path)
    log.record_created()
    log.record_user_prompt("Use API_KEY=sk-abcdefghijklmnop1234")
    log.record_model_turn("Authorization: Bearer private-token")
    log.record_tool_result("c1", "run_tests", result={"stdout": "PASSWORD=hunter2"})
    log.record_completed("success", summary="-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----")

    saved = log_path.read_text(encoding="utf-8")
    messages = json.dumps(derive_messages(log.events), ensure_ascii=False)
    for leaked in ("sk-abcdefghijklmnop1234", "private-token", "hunter2", "BEGIN RSA"):
        assert leaked not in saved
        assert leaked not in messages
    assert any(
        int(getattr(event, "metadata", {}).get("redacted_secrets", 0)) > 0
        for event in log.events
    )

    engine = SessionQueryEngine(":memory:")
    engine.index_session_log(log)
    trace = json.dumps(engine.get_session_trace("s_secret"), ensure_ascii=False)
    events = json.dumps(engine.search_events("API_KEY"), ensure_ascii=False)
    sessions = json.dumps(engine.search_sessions("redacted"), ensure_ascii=False)
    for leaked in ("sk-abcdefghijklmnop1234", "private-token", "hunter2"):
        assert leaked not in trace
        assert leaked not in events
        assert leaked not in sessions
    engine.close()


def test_session_query_redacts_manually_indexed_event():
    from local_coding_agent.session_events import UserPromptEvent

    engine = SessionQueryEngine(":memory:")
    engine.index_event(
        UserPromptEvent(
            session_id="s",
            seq=0,
            timestamp="2026-08-21T00:00:00Z",
            content="PASSWORD=hunter2",
        )
    )
    trace = json.dumps(engine.get_session_trace("s"), ensure_ascii=False)
    assert "hunter2" not in trace
    assert "PASSWORD=[REDACTED]" in trace
    engine.close()


def test_service_redacts_result_preview_and_mirror(tmp_path):
    from local_coding_agent.service import DelegationRequest, DelegationService
    from local_coding_agent.task import TaskEnvelope

    (tmp_path / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
    model = RecordingModel(
        [
            {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "status": "candidate",
                            "summary": "PASSWORD=hunter2",
                            "patch": "",
                            "checks": [],
                            "risks": [],
                        }
                    ),
                }
            }
        ]
    )
    service = DelegationService({"fixture": tmp_path}, model_factory=lambda profile: model)
    request = DelegationRequest(
        request_id="r1",
        workspace_ref="fixture",
        model_profile="qwen2.5-1.5b",
        task=TaskEnvelope(id="t", goal="g", files=("allowed.py",)),
    )

    result = service.delegate("caller", request)
    preview = service.proposal_preview("caller", "fixture", "r1")
    journal = (tmp_path / ".local_agent_tasks.json").read_text(encoding="utf-8")

    assert result["status"] == "accepted"
    assert result["redacted_secrets"] >= 1
    assert "hunter2" not in json.dumps(result, ensure_ascii=False)
    assert "hunter2" not in json.dumps(preview, ensure_ascii=False)
    assert "hunter2" not in journal
    assert "PASSWORD=[REDACTED]" in result["summary"]


def test_redact_text_ignores_python_annotations_metadata_and_comparisons():
    code = (
        "def f(token: str) -> str:\n"
        "    max_tokens = 1024\n"
        "    token_count = 3\n"
        "    password_hash: str = \"\"\n"
        "    password: str = \"\"\n"
        "    self.token = value\n"
        "    password = get_password()\n"
        "    token = os.environ[\"X\"]\n"
        "    if password == expected:\n"
        "        return token\n"
    )
    masked, count = redact_text(code)
    assert count == 0
    assert masked == code


def test_redact_text_edge_false_positives_and_config_space():
    code = (
        "password = get_password ()\n"
        "token = os.environ [\"X\"]\n"
        "password = {\"a\": \"b\"}\n"
    )
    masked, count = redact_text(code)
    assert count == 0
    assert masked == code

    masked_config, count_config = redact_text("config. PASSWORD=hunter2\n")
    assert count_config == 1
    assert masked_config == "config. PASSWORD=[REDACTED]\n"


def test_redact_text_masks_real_secret_forms_and_keys_with_digits():
    text = (
        "DB_PASSWORD=hunter2\n"
        'password = "quoted-secret"\n'
        '{"password": "json-secret"}\n'
        "PASSWORD1=digit-password\n"
        'TOKEN99="digit-token"\n'
        "API_KEY2=digit-api-key\n"
    )
    masked, count = redact_text(text)
    for leaked in (
        "hunter2", "quoted-secret", "json-secret",
        "digit-password", "digit-token", "digit-api-key",
    ):
        assert leaked not in masked
    assert "DB_PASSWORD=[REDACTED]" in masked
    assert 'password = "[REDACTED]"' in masked
    assert '{"password": "[REDACTED]"}' in masked
    assert "PASSWORD1=[REDACTED]" in masked
    assert "TOKEN99=\"[REDACTED]\"" in masked
    assert "API_KEY2=[REDACTED]" in masked
    assert count >= 6


def test_redact_text_masks_url_credentials_pgp_and_skips_empty_values():
    text = (
        "https://user:s3cretpass@example.com/path\n"
        "-----BEGIN PGP PRIVATE KEY BLOCK-----\n"
        "PGPSECRETMATERIAL\n"
        "-----END PGP PRIVATE KEY BLOCK-----\n"
        "PASSWORD=\n"
        "PASSWORD=None\n"
        "TOKEN=''\n"
    )
    masked, count = redact_text(text)

    assert "s3cretpass" not in masked
    assert "PGPSECRETMATERIAL" not in masked
    assert "BEGIN PGP" not in masked
    assert "PASSWORD=\n" in masked
    assert "PASSWORD=None\n" in masked
    assert "TOKEN=''\n" in masked
    assert count == 2


def test_env_secret_in_bearer_header_is_counted_once(monkeypatch):
    monkeypatch.setenv("MY_SECRET_TOKEN", "secret-sentinel-123")
    masked, count = redact_text("Authorization: Bearer secret-sentinel-123")
    assert count == 1
    assert "secret-sentinel-123" not in masked


def test_redact_data_depth_limit_prevents_recursion_error():
    nested: dict = {}
    current = nested
    for _ in range(200):
        current["child"] = {}
        current = current["child"]
    current["password"] = "hunter2"
    redacted, count = redact_data(nested)
    assert count >= 1
    assert "hunter2" not in json.dumps(redacted, ensure_ascii=False)


def test_redact_json_text_handles_extreme_nesting_without_crashing():
    secret = "deep-secret-value-123"
    depth = 200
    deep = "[" * depth + json.dumps(f"API_KEY={secret}") + "]" * depth
    masked, count = redact_json_text(deep)
    assert isinstance(masked, str)
    assert count >= 1
    assert masked != deep
    assert secret not in masked
    assert "API_KEY=deep-secret-value-123" not in masked
    assert "[REDACTED]" in masked
    # A non-zero count must never be allowed to mean "return the original string unchanged".
    assert masked.count("[REDACTED]") == 1
    # Also cover the RecursionError fallback path on much deeper JSON.
    deeper = "[" * 10000 + json.dumps(f"API_KEY={secret}") + "]" * 10000
    fallback, fallback_count = redact_json_text(deeper)
    assert fallback == "[REDACTED]" and fallback_count == 1
    assert secret not in fallback


def test_outbound_redaction_cache_survives_compaction(tmp_path):
    from local_coding_agent.controller import Controller

    class DummyModel:
        pass

    controller = Controller(DummyModel(), tmp_path)
    old = {"role": "user", "content": "old"}
    controller._redacted_message_ids = {id(old): old}
    controller._redact_outbound_messages([old], [], 1)
    new = {"role": "tool", "content": json.dumps({"error": "PASSWORD=hunter2"})}
    controller._redact_outbound_messages([new], [], 2)
    assert "hunter2" not in new["content"]
    assert id(old) not in controller._redacted_message_ids


def test_controller_preserves_host_goal_and_propose_patch_result(tmp_path):
    target = tmp_path / "allowed.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")
    task = TaskEnvelope(
        id="host-fields",
        goal="Set PASSWORD=goal-secret-value in the code",
        files=("allowed.py",),
        context="API_KEY=context-secret-value",
    )
    model = RecordingModel(
        [
            {
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "function": {
                                "name": "propose_patch",
                                "arguments": {
                                    "edits": [
                                        {
                                            "file": "allowed.py",
                                            "search": "VALUE = 1",
                                            "replace": "PASSWORD=hunter2",
                                        }
                                    ]
                                },
                            }
                        }
                    ],
                }
            },
            {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "status": "candidate",
                            "summary": "done",
                            "patch": "",
                            "checks": [],
                            "risks": [],
                        }
                    ),
                }
            },
        ]
    )

    result = Controller(model, tmp_path, max_retries=0).run(task)
    requests_text = json.dumps(model.requests, ensure_ascii=False)

    initial_payload = json.loads(model.requests[0]["messages"][1]["content"])
    assert initial_payload["goal"] == "Set PASSWORD=[REDACTED] in the code"
    assert "goal-secret-value" not in requests_text
    assert "API_KEY=[REDACTED]" in initial_payload["context"]
    assert "context-secret-value" not in requests_text
    tool_message = next(
        message
        for message in model.requests[-1]["messages"]
        if message.get("role") == "tool" and message.get("tool_name") == "propose_patch"
    )
    payload = json.loads(tool_message["content"])
    # Data shown back to the model keeps the raw proposed patch/edits for handoff.
    assert "PASSWORD=hunter2" in payload["patch"]
    assert payload["edits"][0]["replace"] == "PASSWORD=hunter2"
    # The valid proposal's concrete outcome is deterministic: accepted, proposal-only.
    assert result["status"] == "accepted", result.get("validation")
    assert "PASSWORD=hunter2" in result["patch"]
    assert target.read_text(encoding="utf-8") == "VALUE = 1\n"
    assert "goal-secret-value" not in json.dumps(result, ensure_ascii=False)
    assert "context-secret-value" not in json.dumps(result, ensure_ascii=False)


def test_escalation_keeps_last_patch_raw_for_handoff(tmp_path):
    (tmp_path / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
    task = TaskEnvelope(
        id="escalate",
        goal="change",
        files=("allowed.py",),
        context="DB_PASSWORD=context-secret-999",
    )
    model = RecordingModel(
        [
            {
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "function": {
                                "name": "propose_patch",
                                "arguments": {
                                    "edits": [
                                        {
                                            "file": "allowed.py",
                                            "search": "VALUE = 1",
                                            "replace": "PASSWORD=hunter2",
                                        }
                                    ]
                                },
                            }
                        }
                    ],
                }
            },
            {"message": {"role": "assistant", "content": "not json"}},
        ]
    )

    result = Controller(model, tmp_path, max_retries=0).run(task)

    assert result["status"] == "failed"
    assert "PASSWORD=hunter2" in result["escalation"]["last_patch"]
    assert "context-secret-999" not in json.dumps(result, ensure_ascii=False)
    assert "context-secret-999" not in result["escalation"]["task"]["context"]
    assert "DB_PASSWORD=[REDACTED]" in result["escalation"]["task"]["context"]


def test_idempotency_hashes_context_and_normalizes_old_results(tmp_path):
    from local_coding_agent.service import DelegationRequest, DelegationService
    from local_coding_agent.task import TaskEnvelope

    store = tmp_path / "store"
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
    model = RecordingModel(
        [
            {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "status": "candidate",
                            "summary": "PASSWORD=summary-secret-888",
                            "patch": "",
                            "checks": [],
                            "risks": [],
                        }
                    ),
                }
            }
        ]
    )
    service = DelegationService(
        {"fixture": workspace},
        model_factory=lambda profile: model,
        idempotency_dir=store,
    )
    request = DelegationRequest(
        request_id="r1",
        workspace_ref="fixture",
        model_profile="qwen2.5-1.5b",
        task=TaskEnvelope(
            id="t",
            goal="Fix PASSWORD=goal-secret-111",
            files=("allowed.py",),
            context="DB_PASSWORD=context-secret-999",
            checks=("echo API_KEY=check-secret-333",),
        ),
    )
    service.delegate("caller", request)
    stored_files = list(store.glob("*.json"))
    assert len(stored_files) == 1
    raw = stored_files[0].read_text(encoding="utf-8")
    for leaked in (
        "goal-secret-111",
        "context-secret-999",
        "check-secret-333",
        "summary-secret-888",
    ):
        assert leaked not in raw
    assert "sha256:" in raw
    assert "PASSWORD=[REDACTED]" in raw
    assert "API_KEY=[REDACTED]" in raw

    # Simulate an old persisted entry with an unmasked summary.
    payload = json.loads(raw)
    payload["entries"][0]["result"]["summary"] = "PASSWORD=legacy-secret-777"
    stored_files[0].write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    second_model = RecordingModel(
        [
            {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "status": "candidate",
                            "summary": "fresh",
                            "patch": "",
                            "checks": [],
                            "risks": [],
                        }
                    ),
                }
            }
        ]
    )
    second = DelegationService(
        {"fixture": workspace},
        model_factory=lambda profile: second_model,
        idempotency_dir=store,
    )
    replayed = second.delegate("caller", request)
    assert "legacy-secret-777" not in json.dumps(replayed, ensure_ascii=False)
    assert replayed["summary"] == "PASSWORD=[REDACTED]"
    assert len(second_model.requests) == 0


def test_old_idempotency_entry_without_hash_is_a_cache_miss(tmp_path):
    from local_coding_agent.service import DelegationRequest, DelegationService
    from local_coding_agent.task import TaskEnvelope

    store = tmp_path / "store"
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
    first = DelegationService(
        {"fixture": workspace},
        model_factory=lambda profile: RecordingModel(
            [
                {
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(
                            {
                                "status": "candidate",
                                "summary": "ok",
                                "patch": "",
                                "checks": [],
                                "risks": [],
                            }
                        ),
                    }
                }
            ]
        ),
        idempotency_dir=store,
    )
    request = DelegationRequest(
        request_id="r1",
        workspace_ref="fixture",
        model_profile="qwen2.5-1.5b",
        task=TaskEnvelope(id="t", goal="g", files=("allowed.py",)),
    )
    first.delegate("caller", request)
    stored = list(store.glob("*.json"))[0]
    payload = json.loads(stored.read_text(encoding="utf-8"))
    # Old layout: raw request dict without new TaskEnvelope fields.
    entry = payload["entries"][0]
    entry["request"] = {
        "request_id": "r1",
        "workspace_ref": "fixture",
        "model_profile": "qwen2.5-1.5b",
        "repair_rounds": 2,
        "samples": 1,
        "strategy": "single",
        "max_model_calls": 30,
        "think": None,
        "task": {"id": "t", "goal": "g", "files": ["allowed.py"], "context": ""},
    }
    stored.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    fresh_model = RecordingModel(
        [
            {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "status": "candidate",
                            "summary": "fresh",
                            "patch": "",
                            "checks": [],
                            "risks": [],
                        }
                    ),
                }
            }
        ]
    )
    second = DelegationService(
        {"fixture": workspace},
        model_factory=lambda profile: fresh_model,
        idempotency_dir=store,
    )
    result = second.delegate("caller", request)
    assert result["status"] == "accepted"
    assert result["summary"] == "fresh"
    assert len(fresh_model.requests) == 1


def test_session_record_returns_redacted_and_old_jsonl_round_trip(tmp_path):
    from local_coding_agent.session_events import UserPromptEvent, event_to_dict

    log = SessionLog("s_return")
    prompt = log.record_user_prompt("PASSWORD=hunter2")
    assert "hunter2" not in prompt.content
    assert "hunter2" not in log[0].content
    assert prompt.metadata.get("redacted_secrets", 0) >= 1
    tool_result = log.record_tool_result("c1", "run_tests", result={"stdout": "API_KEY=sk-abcdefghijklmnop1234"})
    assert "sk-abcdefghijklmnop1234" not in json.dumps(tool_result.result)
    completed = log.record_completed("success", summary="Bearer private-token")
    assert "private-token" not in completed.summary

    old_path = tmp_path / "old.jsonl"
    old_event = UserPromptEvent(
        session_id="old",
        seq=0,
        timestamp="2026-08-21T00:00:00Z",
        content="PASSWORD=legacy-secret-777",
    )
    old_path.write_text(
        json.dumps(old_event.as_dict(), ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    loaded = SessionLog.load_from_jsonl(old_path)
    assert "legacy-secret-777" not in loaded[0].content
    assert "legacy-secret-777" not in loaded.to_jsonl()
    assert "legacy-secret-777" not in json.dumps(event_to_dict(old_event))
    saved = tmp_path / "saved.jsonl"
    loaded.save(saved)
    assert "legacy-secret-777" not in saved.read_text(encoding="utf-8")


def test_preview_masks_patch_and_declares_that_raw_patch_is_applied(tmp_path):
    from local_coding_agent.service import DelegationRequest, DelegationService

    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "value.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")
    patch = (
        "diff --git a/value.py b/value.py\n"
        "--- a/value.py\n"
        "+++ b/value.py\n"
        "@@ -1 +1,2 @@\n"
        "-VALUE = 1\n"
        "+VALUE = 2\n"
        "+PASSWORD=hunter2\n"
    )
    model = RecordingModel(
        [
            {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "status": "candidate",
                            "summary": "add config",
                            "patch": patch,
                            "checks": [],
                            "risks": [],
                        }
                    ),
                }
            }
        ]
    )
    service = DelegationService({"fixture": workspace}, model_factory=lambda profile: model)
    request = DelegationRequest(
        request_id="r1",
        workspace_ref="fixture",
        model_profile="qwen2.5-1.5b",
        task=TaskEnvelope(id="t", goal="g", files=("value.py",), checks=(PASS_CHECK,)),
    )
    service.delegate("caller", request)
    preview = service.proposal_preview("caller", "fixture", "r1")
    assert preview["patch_masked"] is True
    assert "hunter2" not in preview["patch"]
    assert "raw patch" in preview["patch_note"]
    applied = service.apply("caller", "fixture", "r1")
    assert applied["applied"] is True
    assert target.read_text(encoding="utf-8") == "VALUE = 2\nPASSWORD=hunter2\n"


def _candidate_patch_reply(patch: str, summary: str = "update value") -> dict:
    return {
        "message": {
            "role": "assistant",
            "content": json.dumps(
                {
                    "status": "candidate",
                    "summary": summary,
                    "patch": patch,
                    "checks": [],
                    "risks": [],
                }
            ),
        }
    }


VALUE_PATCH = (
    "diff --git a/value.py b/value.py\n"
    "--- a/value.py\n"
    "+++ b/value.py\n"
    "@@ -1 +1 @@\n"
    "-VALUE = 1\n"
    "+VALUE = 2\n"
)


def _write_check_command(argument: str) -> str:
    return (
        f'"{sys.executable}" -c "import sys, pathlib; '
        "pathlib.Path('ran.txt').write_text(sys.argv[1])\" " + argument
    )


def test_persisted_cache_apply_after_restart_fails_closed_for_redacted_checks(tmp_path):
    from local_coding_agent.service import DelegationRequest, DelegationService

    store = tmp_path / "store"
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "value.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")
    check = _write_check_command("API_KEY=check-secret-333")
    model = RecordingModel([_candidate_patch_reply(VALUE_PATCH)])
    first = DelegationService(
        {"fixture": workspace},
        model_factory=lambda profile: model,
        idempotency_dir=store,
    )
    request = DelegationRequest(
        request_id="restart-apply",
        workspace_ref="fixture",
        model_profile="qwen2.5-1.5b",
        task=TaskEnvelope(
            id="t", goal="update value", files=("value.py",), checks=(check,)
        ),
    )
    first.delegate("caller", request)
    raw = next(store.glob("*.json")).read_text(encoding="utf-8")
    assert "check-secret-333" not in raw
    assert '"request_redacted": true' in raw

    second_model = RecordingModel([])
    second = DelegationService(
        {"fixture": workspace},
        model_factory=lambda profile: second_model,
        idempotency_dir=store,
    )
    preview = second.proposal_preview("caller", "fixture", "restart-apply")
    assert preview["checks_redacted"] is True
    assert any("[REDACTED]" in check for check in preview["checks"])
    applied = second.apply("caller", "fixture", "restart-apply")
    assert applied["status"] == "failed"
    assert applied["error"]["kind"] == "checks_unavailable"
    assert target.read_text(encoding="utf-8") == "VALUE = 1\n"
    assert not (workspace / "ran.txt").exists()
    assert len(second_model.requests) == 0


def test_plain_check_with_redacted_literal_applies_after_restart(tmp_path):
    from local_coding_agent.service import DelegationRequest, DelegationService

    store = tmp_path / "store"
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "value.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")
    check = _write_check_command("[REDACTED]")
    first = DelegationService(
        {"fixture": workspace},
        model_factory=lambda profile: RecordingModel([_candidate_patch_reply(VALUE_PATCH)]),
        idempotency_dir=store,
    )
    request = DelegationRequest(
        request_id="literal-redacted",
        workspace_ref="fixture",
        model_profile="qwen2.5-1.5b",
        task=TaskEnvelope(
            id="t", goal="update value", files=("value.py",), checks=(check,)
        ),
    )
    first.delegate("caller", request)
    raw = next(store.glob("*.json")).read_text(encoding="utf-8")
    assert '"request_redacted": false' in raw

    second = DelegationService(
        {"fixture": workspace},
        model_factory=lambda profile: RecordingModel([]),
        idempotency_dir=store,
    )
    preview = second.proposal_preview("caller", "fixture", "literal-redacted")
    assert preview["checks_redacted"] is False
    applied = second.apply("caller", "fixture", "literal-redacted")
    assert applied["applied"] is True
    assert target.read_text(encoding="utf-8") == "VALUE = 2\n"
    assert (workspace / "ran.txt").read_text(encoding="utf-8") == "[REDACTED]"


def test_persisted_non_hex_fingerprint_is_cache_miss(tmp_path):
    from local_coding_agent.service import DelegationRequest, DelegationService

    store = tmp_path / "store"
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
    first = DelegationService(
        {"fixture": workspace},
        model_factory=lambda profile: RecordingModel(
            [_candidate_patch_reply("", summary="first")]
        ),
        idempotency_dir=store,
    )
    request = DelegationRequest(
        request_id="non-hex",
        workspace_ref="fixture",
        model_profile="qwen2.5-1.5b",
        task=TaskEnvelope(id="t", goal="g", files=("allowed.py",)),
    )
    first.delegate("caller", request)
    stored = next(store.glob("*.json"))
    payload = json.loads(stored.read_text(encoding="utf-8"))
    payload["entries"][0]["fingerprint"] = "g" * 64
    stored.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    fresh_model = RecordingModel([_candidate_patch_reply("", summary="fresh")])
    second = DelegationService(
        {"fixture": workspace},
        model_factory=lambda profile: fresh_model,
        idempotency_dir=store,
    )
    result = second.delegate("caller", request)
    assert result["status"] == "accepted"
    assert result["summary"] == "fresh"
    assert len(fresh_model.requests) == 1


def test_persisted_cache_apply_after_restart_runs_plain_check_and_raw_cache_hit(tmp_path):
    from local_coding_agent.service import DelegationRequest, DelegationService

    # Plain check: no secrets, so Apply after restart really executes it.
    store = tmp_path / "store_plain"
    workspace = tmp_path / "ws_plain"
    workspace.mkdir()
    target = workspace / "value.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")
    plain_check = _write_check_command("plain-ok")
    first = DelegationService(
        {"fixture": workspace},
        model_factory=lambda profile: RecordingModel([_candidate_patch_reply(VALUE_PATCH)]),
        idempotency_dir=store,
    )
    plain_request = DelegationRequest(
        request_id="plain",
        workspace_ref="fixture",
        model_profile="qwen2.5-1.5b",
        task=TaskEnvelope(
            id="t", goal="update value", files=("value.py",), checks=(plain_check,)
        ),
    )
    first.delegate("caller", plain_request)
    second = DelegationService(
        {"fixture": workspace},
        model_factory=lambda profile: RecordingModel([]),
        idempotency_dir=store,
    )
    applied = second.apply("caller", "fixture", "plain")
    assert applied["applied"] is True
    assert target.read_text(encoding="utf-8") == "VALUE = 2\n"
    assert (workspace / "ran.txt").read_text(encoding="utf-8") == "plain-ok"

    # Cache hit with raw incoming request restores raw checks for Apply.
    secret_store = tmp_path / "store_secret"
    secret_workspace = tmp_path / "ws_secret"
    secret_workspace.mkdir()
    secret_target = secret_workspace / "value.py"
    secret_target.write_text("VALUE = 1\n", encoding="utf-8")
    secret_check = _write_check_command("API_KEY=check-secret-333")
    secret_request = DelegationRequest(
        request_id="secret-hit",
        workspace_ref="fixture",
        model_profile="qwen2.5-1.5b",
        task=TaskEnvelope(
            id="t", goal="update value", files=("value.py",), checks=(secret_check,)
        ),
    )
    secret_first = DelegationService(
        {"fixture": secret_workspace},
        model_factory=lambda profile: RecordingModel([_candidate_patch_reply(VALUE_PATCH)]),
        idempotency_dir=secret_store,
    )
    secret_first.delegate("caller", secret_request)
    second_model = RecordingModel([])
    secret_second = DelegationService(
        {"fixture": secret_workspace},
        model_factory=lambda profile: second_model,
        idempotency_dir=secret_store,
    )
    replayed = secret_second.delegate("caller", secret_request)
    assert replayed["status"] == "accepted"
    assert len(second_model.requests) == 0
    raw_preview = secret_second.proposal_preview("caller", "fixture", "secret-hit")
    assert raw_preview["checks_redacted"] is False
    applied_secret = secret_second.apply("caller", "fixture", "secret-hit")
    assert applied_secret["applied"] is True
    assert secret_target.read_text(encoding="utf-8") == "VALUE = 2\n"
    assert (
        secret_workspace / "ran.txt"
    ).read_text(encoding="utf-8") == "API_KEY=check-secret-333"


def test_idempotency_fingerprint_uses_raw_secrets_for_conflict(tmp_path):
    from local_coding_agent.service import DelegationRequest, DelegationService

    store = tmp_path / "store"
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
    model = RecordingModel(
        [
            {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "status": "candidate",
                            "summary": "ok",
                            "patch": "",
                            "checks": [],
                            "risks": [],
                        }
                    ),
                }
            }
        ]
    )
    service = DelegationService(
        {"fixture": workspace},
        model_factory=lambda profile: model,
        idempotency_dir=store,
    )
    base = DelegationRequest(
        request_id="conflict-goal",
        workspace_ref="fixture",
        model_profile="qwen2.5-1.5b",
        task=TaskEnvelope(
            id="t",
            goal="Do PASSWORD=alpha-secret",
            files=("allowed.py",),
        ),
    )
    service.delegate("caller", base)

    second_model = RecordingModel([])
    restarted = DelegationService(
        {"fixture": workspace},
        model_factory=lambda profile: second_model,
        idempotency_dir=store,
    )
    changed_goal = DelegationRequest(
        request_id="conflict-goal",
        workspace_ref="fixture",
        model_profile="qwen2.5-1.5b",
        task=TaskEnvelope(
            id="t",
            goal="Do PASSWORD=beta-secret",
            files=("allowed.py",),
        ),
    )
    conflict = restarted.delegate("caller", changed_goal)
    assert conflict["status"] == "failed"
    assert conflict["error"]["kind"] == "idempotency_conflict"
    assert len(second_model.requests) == 0

    checks_model = RecordingModel(
        [
            {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "status": "candidate",
                            "summary": "ok",
                            "patch": "",
                            "checks": [],
                            "risks": [],
                        }
                    ),
                }
            }
        ]
    )
    check_service = DelegationService(
        {"fixture": workspace},
        model_factory=lambda profile: checks_model,
    )
    first_checks = DelegationRequest(
        request_id="conflict-check",
        workspace_ref="fixture",
        model_profile="qwen2.5-1.5b",
        task=TaskEnvelope(
            id="t",
            goal="check",
            files=("allowed.py",),
            checks=("echo API_KEY=one-secret",),
        ),
    )
    check_service.delegate("caller", first_checks)
    calls_after_first = len(checks_model.requests)
    other_checks = DelegationRequest(
        request_id="conflict-check",
        workspace_ref="fixture",
        model_profile="qwen2.5-1.5b",
        task=TaskEnvelope(
            id="t",
            goal="check",
            files=("allowed.py",),
            checks=("echo API_KEY=two-secret",),
        ),
    )
    checks_conflict = check_service.delegate("caller", other_checks)
    assert checks_conflict["error"]["kind"] == "idempotency_conflict"
    assert len(checks_model.requests) == calls_after_first


def test_persisted_rejected_result_masks_patch_secret(tmp_path):
    from local_coding_agent.service import DelegationRequest, DelegationService

    store = tmp_path / "store"
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
    bad_patch = (
        "diff --git a/value.py b/value.py\n"
        "--- a/value.py\n"
        "+++ b/value.py\n"
        "@@ -1 +1 @@\n"
        "-MISSING = 1\n"
        "+PASSWORD=hunter2\n"
    )
    service = DelegationService(
        {"fixture": workspace},
        model_factory=lambda profile: RecordingModel([_candidate_patch_reply(bad_patch)]),
        idempotency_dir=store,
    )
    request = DelegationRequest(
        request_id="rejected-secret",
        workspace_ref="fixture",
        model_profile="qwen2.5-1.5b",
        task=TaskEnvelope(
            id="t", goal="update value", files=("value.py",), checks=(PASS_CHECK,)
        ),
    )
    result = service.delegate("caller", request)
    raw = next(store.glob("*.json")).read_text(encoding="utf-8")
    assert result["status"] == "rejected"
    assert "hunter2" not in raw
    assert "PASSWORD=[REDACTED]" in raw
