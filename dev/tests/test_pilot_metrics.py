"""Tests for dev/tools/pilot_metrics.py on synthetic artifacts."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parents[1] / "tools"
_SPEC = importlib.util.spec_from_file_location(
    "pilot_metrics_under_test", TOOLS_DIR / "pilot_metrics.py"
)
metrics_module = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = metrics_module
assert _SPEC.loader is not None
_SPEC.loader.exec_module(metrics_module)


def _events(*entries: tuple[str, int]) -> list[dict]:
    audit: list[dict] = []
    for name, count in entries:
        for _ in range(count):
            entry = {"event": name}
            if name == "model_response":
                entry["eval_tokens"] = 0
            audit.append(entry)
    return audit


def _record(
    task: str,
    attempt: int,
    status: str,
    *,
    error_kind: str | None = None,
    audit: list[dict] | None = None,
    model_calls: int | None = None,
    tokens: int | None = None,
    seconds: float | None = None,
    hint: str | None = None,
    hint_kind: str | None = None,
    independent_verified: bool | None = None,
    false_acceptance=None,
) -> dict:
    result: dict = {"status": status, "audit": audit or []}
    if error_kind:
        result["error"] = {"kind": error_kind}
    if model_calls is not None:
        result["model_calls"] = model_calls
    if tokens is not None:
        result["eval_count"] = tokens
    record: dict = {"task": task, "attempt": attempt, "result": result}
    if seconds is not None:
        record["elapsed_seconds"] = seconds
    if hint is not None:
        record["hint"] = hint
    if hint_kind is not None:
        record["hint_kind"] = hint_kind
    if independent_verified is not None:
        record["independent_verified"] = independent_verified
    if false_acceptance is not None:
        record["false_acceptance"] = false_acceptance
    return record


def _synthetic_records() -> list[dict]:
    return [
        _record(
            "T1", 1, "rejected", error_kind="repair_budget_exhausted",
            audit=_events(
                ("model_request", 2), ("model_response", 2),
                ("tool_call", 1), ("tool_result", 1),
                ("post_apply_check", 1), ("scratch_verified", 1),
            ),
            model_calls=2, tokens=10, seconds=2.0,
        ),
        _record(
            "T1", 2, "accepted", hint_kind="oracle", independent_verified=True,
            audit=_events(
                ("model_request", 3), ("model_response", 3),
                ("tool_call", 1), ("tool_result", 1),
                ("tool_call_skipped_duplicate", 1),
                ("post_apply_check", 1), ("scratch_verified", 1),
            ),
            model_calls=3, tokens=20, seconds=3.0,
        ),
        _record(
            "T2", 1, "failed", error_kind="duplicate_tool_call",
            audit=_events(
                ("model_request", 3), ("model_response", 3),
                ("tool_call", 1), ("tool_result", 2),
                ("tool_call_repeat_instruction", 1),
            ),
            model_calls=3, tokens=5, seconds=1.0,
        ),
        _record(
            "T2", 2, "rejected", error_kind="repair_budget_exhausted",
            hint_kind="direction",
            audit=_events(
                ("model_request", 2), ("model_response", 2),
                ("tool_call", 2), ("tool_policy_error", 1), ("tool_result", 2),
                ("post_apply_check", 1), ("scratch_duplicate_skipped", 1),
            ),
            model_calls=2, tokens=15, seconds=2.5,
        ),
        _record(
            "T2", 3, "failed", error_kind="retry_budget_exhausted",
            hint_kind="direction",
            audit=_events(("model_request", 2), ("model_response", 2)),
            model_calls=2, tokens=7, seconds=0.5,
        ),
        _record(
            "T3", 1, "accepted", independent_verified=False,
            audit=_events(("model_request", 1), ("model_response", 1)),
            model_calls=1, tokens=4, seconds=1.0,
        ),
        _record(
            "T4", 1, "accepted",
            hint="Existing API example from another module: new Job(\"sample\").Run(1, 2);",
            audit=_events(("model_request", 1), ("model_response", 1)),
            model_calls=1, tokens=8, seconds=1.0,
        ),
    ]


def test_compute_metrics_counts_s32_fields(tmp_path):
    path = tmp_path / "records.json"
    path.write_text(json.dumps(_synthetic_records(), ensure_ascii=False), encoding="utf-8")
    runs = metrics_module.collect_runs([path])
    metrics = metrics_module.compute_metrics(runs)

    assert metrics["runs"] == 7
    assert metrics["tasks"] == 4
    assert metrics["first_attempt_accepted"] == {"count": 2, "total": 4, "rate": 0.5}
    assert metrics["within_3_accepted"] == {"count": 3, "total": 4, "rate": 0.75}
    assert metrics["accepted_total"] == 3
    assert metrics["rejected_total"] == 2
    assert metrics["failed_total"] == 2
    assert metrics["false_acceptances"] == 1
    assert metrics["accepted_verified"] == 1
    assert metrics["accepted_unverified"] == 1
    assert metrics["model_calls"] == 14
    assert metrics["tool_executions"] == 4
    assert metrics["tool_call_skips"] == 2
    assert metrics["scratch_duplicate_skips"] == 1
    assert metrics["tokens"] == 69
    assert metrics["seconds"] == 11.0
    assert metrics["real_test_runs"] == 3
    assert metrics["host_hints"]["attempts_by_kind"] == {
        "none": 3, "direction": 2, "api_example": 1, "oracle": 1,
    }
    assert metrics["host_hints"]["accepted_by_kind"] == {
        "none": 1, "api_example": 1, "oracle": 1,
    }
    assert metrics["host_hints"]["oracle_assisted_successes"] == 1
    assert metrics["per_task"]["T1"]["first_attempt_accepted"] is False
    assert metrics["per_task"]["T1"]["within_3_accepted"] is True
    assert metrics["per_task"]["T1"]["accepted_attempts"] == [2]
    assert metrics["per_task"]["T2"]["within_3_accepted"] is False
    assert metrics["per_task"]["T3"]["false_acceptances"] == 1
    assert metrics["per_task"]["T4"]["runs"][0]["hint_kind"] == "api_example"


def test_summary_and_cli_outputs(tmp_path, capsys):
    path = tmp_path / "records.json"
    path.write_text(json.dumps(_synthetic_records(), ensure_ascii=False), encoding="utf-8")

    assert metrics_module.main([str(path)]) == 0
    summary = capsys.readouterr().out
    assert "First-attempt accepted: 2/4 (50%)" in summary
    assert "Accepted within 3 attempts: 3/4 (75%)" in summary
    assert "False acceptances: 1" in summary
    assert "Model calls: 14" in summary
    assert "oracle: 1 / 1" in summary
    assert "T1" in summary and "T2" in summary

    assert metrics_module.main([str(path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["first_attempt_accepted"]["count"] == 2
    assert payload["host_hints"]["accepted_by_kind"]["oracle"] == 1


def test_cli_errors_for_missing_and_empty_inputs(tmp_path, capsys):
    assert metrics_module.main([str(tmp_path / "missing.json")]) == 2
    assert "error reading artifacts" in capsys.readouterr().err
    empty = tmp_path / "empty"
    empty.mkdir()
    assert metrics_module.main([str(empty)]) == 1
    assert "no run records found" in capsys.readouterr().err


def test_loads_trial_directory_layout(tmp_path):
    root = tmp_path / "trial"
    (root / "results").mkdir(parents=True)
    (root / "hints").mkdir()
    result = {
        "status": "accepted",
        "model_calls": 2,
        "eval_count": 33,
        "audit": _events(("model_request", 2), ("tool_call", 1), ("post_apply_check", 1)),
    }
    (root / "results" / "TASK_A.try1.json").write_text(
        json.dumps(result), encoding="utf-8"
    )
    (root / "results" / "TASK_A.try1.time").write_text("12.5\n", encoding="utf-8")
    (root / "hints" / "TASK_A.try1.txt").write_text(
        "Replace the placeholder line with exactly:\n"
        "result = build(1, 2)\n",
        encoding="utf-8",
    )
    metrics = metrics_module.compute_metrics(metrics_module.collect_runs([root]))
    assert metrics["tasks"] == 1
    assert metrics["first_attempt_accepted"]["count"] == 1
    run = metrics["per_task"]["TASK_A"]["runs"][0]
    assert run["seconds"] == 12.5
    assert run["hint_kind"] == "oracle"
    assert metrics["tool_executions"] == 1
    assert metrics["real_test_runs"] == 1
    assert metrics["tokens"] == 33


def test_loads_holdout_wrapped_record_layout(tmp_path):
    root = tmp_path / "holdout"
    runs = root / "runs-clean"
    runs.mkdir(parents=True)
    record = {
        "task": "TASK_B",
        "attempt": 1,
        "elapsed_seconds": 4.25,
        "hint": "",
        "result": {
            "status": "failed",
            "error": {"kind": "retry_budget_exhausted", "message": "invalid_json"},
            "audit": _events(
                ("model_request", 2), ("model_response", 2), ("retry", 1), ("escalation", 1)
            ),
        },
    }
    (runs / "TASK_B-a1.json").write_text(json.dumps(record), encoding="utf-8")
    (runs / "summary.json").write_text('{"tasks": []}', encoding="utf-8")
    metrics = metrics_module.compute_metrics(metrics_module.collect_runs([root]))
    assert metrics["tasks"] == 1
    row = metrics["per_task"]["TASK_B"]["runs"][0]
    assert row["status"] == "failed"
    assert row["error_kind"] == "retry_budget_exhausted"
    assert row["hint_kind"] == "none"
    assert row["seconds"] == 4.25
    assert metrics["model_calls"] == 2
    assert metrics["real_test_runs"] == 0


def test_holdout_parent_summary_fills_missing_seconds_and_keeps_own_time(tmp_path):
    root = tmp_path / "holdout"
    runs = root / "runs-clean"
    runs.mkdir(parents=True)
    record = {
        "task": "TASK_C",
        "attempt": 1,
        "hint": "",
        "result": {
            "status": "failed",
            "error": {"kind": "duplicate_tool_call", "message": "repeated tool call"},
            "audit": _events(("model_request", 2), ("model_response", 2)),
        },
    }
    own_time = {
        "task": "TASK_D",
        "attempt": 1,
        "elapsed_seconds": 3.5,
        "hint": "",
        "result": {
            "status": "failed",
            "error": {"kind": "duplicate_tool_call", "message": "repeated tool call"},
            "audit": _events(("model_request", 2), ("model_response", 2)),
        },
    }
    (runs / "TASK_C-a1.json").write_text(json.dumps(record), encoding="utf-8")
    (runs / "TASK_D-a1.json").write_text(json.dumps(own_time), encoding="utf-8")
    (runs / "summary.json").write_text(
        json.dumps(
            {
                "tasks": [
                    {"task": "TASK_C", "attempt": 1, "elapsed_s": 9.75},
                    {"task": "TASK_D", "attempt": 1, "elapsed_s": 9.75},
                ]
            }
        ),
        encoding="utf-8",
    )
    metrics = metrics_module.compute_metrics(metrics_module.collect_runs([root]))
    assert metrics["per_task"]["TASK_C"]["runs"][0]["seconds"] == 9.75
    assert metrics["per_task"]["TASK_D"]["runs"][0]["seconds"] == 3.5


def test_tool_executions_keeps_valid_calls_next_to_truncated_json(tmp_path):
    record = _record(
        "MIXED",
        1,
        "accepted",
        audit=[
            {"event": "tool_call", "name": "read_file"},
            {"event": "tool_result", "name": "read_file"},
            {"event": "tool_json_error", "name": "read_file"},
            {"event": "tool_result", "name": "read_file"},
        ],
        model_calls=2,
        tokens=5,
    )
    path = tmp_path / "mixed.json"
    path.write_text(json.dumps([record]), encoding="utf-8")
    metrics = metrics_module.compute_metrics(metrics_module.collect_runs([path]))
    assert metrics["tool_executions"] == 1


def test_false_acceptance_requires_boolean_true_on_accepted_run(tmp_path):
    records = [
        _record(
            "A", 1, "accepted", false_acceptance="false",
            independent_verified=True,
            audit=_events(("model_request", 1), ("model_response", 1)),
        ),
        _record(
            "B", 1, "rejected", false_acceptance=True,
            audit=_events(("model_request", 1), ("model_response", 1)),
        ),
        _record(
            "C", 1, "accepted", false_acceptance=True,
            audit=_events(("model_request", 1), ("model_response", 1)),
        ),
        _record(
            "D", 1, "accepted", false_acceptance="false",
            audit=_events(("model_request", 1), ("model_response", 1)),
        ),
    ]
    path = tmp_path / "false_accept.json"
    path.write_text(json.dumps(records), encoding="utf-8")
    metrics = metrics_module.compute_metrics(metrics_module.collect_runs([path]))
    assert metrics["false_acceptances"] == 1
    assert metrics["accepted_verified"] == 1
    assert metrics["accepted_unverified"] == 1
    assert metrics["per_task"]["B"]["false_acceptances"] == 0
    assert metrics["per_task"]["B"]["runs"][0]["false_acceptance"] is False
    assert metrics["per_task"]["C"]["false_acceptances"] == 1
    assert metrics["per_task"]["D"]["runs"][0]["false_acceptance"] is False


def test_unknown_explicit_hint_kind_is_preserved_in_breakdown(tmp_path):
    record = _record(
        "H", 1, "accepted", hint_kind="manual_note",
        audit=_events(("model_request", 1), ("model_response", 1)),
    )
    path = tmp_path / "hint.json"
    path.write_text(json.dumps([record]), encoding="utf-8")
    metrics = metrics_module.compute_metrics(metrics_module.collect_runs([path]))
    assert metrics["host_hints"]["attempts_by_kind"] == {"manual_note": 1}
    assert metrics["host_hints"]["accepted_by_kind"] == {"manual_note": 1}
    summary = metrics_module.format_summary(metrics)
    assert "manual_note: 1 / 1" in summary


HINT_SAMPLES = [('none-blank', '', 'none'),
 ('none-whitespace', '   \n', 'none'),
 ('direction-change-line', 'Change only the target line and leave everything else untouched.', 'direction'),
 ('direction-ru-not-ready', 'Это не готовый код, а только направление.', 'direction'),
 ('api-example-new', 'Existing API example from another module: new Job("sample").Run(1, 2);', 'api_example'),
 ('api-example-helper-call',
  'Existing helper call from another unit: Registry.Open("sample") returns a handle.',
  'api_example'),
 ('helper-same-core',
  'Existing helper in the same core: Registry.BuildTask() returns a task.',
  'helper_snippet'),
 ('helper-directive', 'Use the helper to create the value.', 'helper_snippet'),
 ('oracle-replace', 'Replace the placeholder line with exactly:\nresult = build(1, 2)', 'oracle'),
 ('oracle-registration',
  'Use exactly this registration (replace only the empty line):\nentry = new Entry()',
  'oracle'),
 ('oracle-ru-ready', 'Здесь готовый код для вставки.', 'oracle')]

REQUIRED_HINT_IDS = {
    "none-blank",
    "none-whitespace",
    "direction-change-line",
    "direction-ru-not-ready",
    "api-example-new",
    "api-example-helper-call",
    "helper-same-core",
    "helper-directive",
    "oracle-replace",
    "oracle-registration",
    "oracle-ru-ready",
}


@pytest.mark.parametrize(
    ("hint_id", "text", "expected"),
    HINT_SAMPLES,
    ids=[item[0] for item in HINT_SAMPLES],
)
def test_hint_samples_classification(hint_id, text, expected):
    assert hint_id
    assert metrics_module.classify_hint_kind(text) == expected, hint_id


def test_hint_samples_cover_required_classes_and_ids():
    ids = [item[0] for item in HINT_SAMPLES]
    assert len(HINT_SAMPLES) == 11
    assert len(set(ids)) == len(ids)
    assert set(ids) == REQUIRED_HINT_IDS
    assert {item[2] for item in HINT_SAMPLES} == {
        "none", "direction", "api_example", "helper_snippet", "oracle"
    }


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", "none"),
        ("Change only the target line.", "direction"),
        (
            "Existing API example from another module: new Job(\"sample\").Run(1, 2);",
            "api_example",
        ),
        (
            "Use Widget = new Builder((a, b) => { ... }) inside new Config(new Options { ... }).",
            "api_example",
        ),
        (
            "Existing helper in the same core: Registry.BuildTask() returns a task. "
            "Shape example from other modules: new Config(new Options { Value = ... });",
            "helper_snippet",
        ),
        (
            "Replace the placeholder line with exactly:\n"
            "result = build(1, 2)",
            "oracle",
        ),
        (
            "Use exactly this registration (replace only the empty line):\n"
            "entry = new Entry()",
            "oracle",
        ),
        ("Did you check the configuration? It is in the file.", "direction"),
        ("For example, change only the target line.", "direction"),
        ("Wrap the body in braces { } if needed.", "direction"),
        ("Это не готовый код, а только направление.", "direction"),
        ("This is not ready code, only a direction.", "direction"),
    ],
)
def test_classify_hint_kind(text, expected):
    assert metrics_module.classify_hint_kind(text) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("ready_code", "oracle"),
        ("oracle", "oracle"),
        ("helper", "helper_snippet"),
        ("api", "api_example"),
        ("direction", "direction"),
        ("manual_note", "manual_note"),
        ("Custom Hint", "custom_hint"),
        ("", "none"),
        (None, "none"),
    ],
)
def test_normalize_hint_kind_aliases(value, expected):
    assert metrics_module.normalize_hint_kind(value) == expected
