"""Offline metrics for C106 pilot / holdout run artifacts (S31, S32).

Standard library only; never starts a model server.

Supported inputs (a file or directory, repeated):
  * c106-five layout: ``results/<task>.try<N>.json`` plus optional
    ``<task>.try<N>.time`` and ``hints/<task>.try<N>.txt``;
  * holdout layout: ``runs-clean/<task>-a<N>.json`` (or any directory of
    JSON records wrapping a controller ``result``);
  * normalized JSON records: ``{"task", "attempt", "result", ...}`` or a
    list of such records. Optional fields: ``elapsed_seconds``/``seconds``,
    ``hint``/``hint_kind``, ``independent_verified``, ``false_acceptance``.

The controller result audit is the source of truth for model calls, actual
tool executions, duplicate skips and real scratch test runs. An accepted
patch is only counted as a false acceptance when an artifact explicitly marks
``false_acceptance`` or ``independent_verified`` is false; otherwise it is
reported as unverified, not silently counted as verified.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

HINT_KINDS = ("none", "direction", "api_example", "helper_snippet", "oracle")
_HINT_ALIASES = {
    "": "none",
    "none": "none",
    "no_hint": "none",
    "direction": "direction",
    "hint": "direction",
    "api": "api_example",
    "api_example": "api_example",
    "example": "api_example",
    "helper": "helper_snippet",
    "helper_snippet": "helper_snippet",
    "oracle": "oracle",
    "ready_code": "oracle",
    "code": "oracle",
}
_TRY_RE = re.compile(r"^(?P<task>.+?)\.try(?P<attempt>\d+)$")
_ATTEMPT_RE = re.compile(r"^(?P<task>.+?)[-_]a(?P<attempt>\d+)$")


@dataclass
class Run:
    task: str
    attempt: int
    status: str
    error_kind: str | None
    hint_kind: str
    independent_verified: bool | None
    false_acceptance: bool
    model_calls: int
    tool_executions: int
    tool_call_skips: int
    scratch_duplicate_skips: int
    tokens: int
    seconds: float | None
    real_test_runs: int
    source: str = ""
    audit_counts: dict[str, int] = field(default_factory=dict)


def normalize_hint_kind(value: Any) -> str:
    """Normalize an explicit hint kind; unknown non-empty kinds are preserved.

    Keeping unknown explicit values (e.g. ``manual_note``) visible in the
    S32 breakdown is preferable to silently folding them into ``none``.
    """
    if value is None:
        return "none"
    text = str(value).strip().lower().replace("-", "_").replace(" ", "_")
    if not text:
        return "none"
    return _HINT_ALIASES.get(text, text)


def classify_hint_kind(text: Any) -> str:
    """Classify host hint text as direction / api_example / helper_snippet / oracle."""
    if not isinstance(text, str) or not text.strip():
        return "none"
    raw = text.strip()
    lower = raw.lower()
    # Exact ready registration or explicit oracle wording.
    if (
        re.search(r"\breplace\b.*\bwith\b.*\bexact(?:ly)?\b", lower)
        or "use exactly this registration" in lower
        or "this exact registration" in lower
        or (
            re.search(r"(?<!не\s)готов(?:ый|ая|ое|ую|ого)\s+(?:код|регистрац)", lower)
            and not re.search(r"(?:не|not)\s+(?:это\s+)?готов", lower)
        )
    ):
        return "oracle"
    # Helper lookup must win over generic code examples, but a hint that merely
    # mentions an existing helper call (e.g. Generic.AddEnchantmentBlock) is an
    # API example, not a helper snippet.
    if "helper call" not in lower and (
        "helper in the same core" in lower
        or "use the helper" in lower
        or "helper snippet" in lower
        or "хелпер" in lower
        or re.search(r"\bhelper\b[^\n]{0,40}\b[A-Z]\w*\.[A-Z]\w*", raw)
    ):
        return "helper_snippet"
    # API example: require code-like tokens, not ordinary prose punctuation or
    # the word "example" in a direction sentence.
    if (
        "=>" in raw
        or re.search(r"\bnew\s+[A-Z]\w*(?:\.\w+)*\s*\(", raw)
        or re.search(r"\b[A-Z]\w*(?:\.\w+)*\.[A-Z]\w*\s*\(", raw)
        or re.search(
            r"\b(?:PowerTask|DeathrattleTask|Battlecry|Trigger|SingleTask)\s*=",
            raw,
        )
    ):
        return "api_example"
    return "direction"


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _parse_stem(stem: str) -> tuple[str | None, int | None]:
    for pattern in (_TRY_RE, _ATTEMPT_RE):
        match = pattern.match(stem)
        if match:
            return match.group("task"), int(match.group("attempt"))
    return None, None


def _summary_rows(root: Path) -> dict[tuple[str, int], dict[str, Any]]:
    rows: dict[tuple[str, int], dict[str, Any]] = {}
    candidates = [
        root / "results" / "summary.json",
        root / "summary.json",
        root / "runs-clean" / "summary.json",
        root / "runs" / "summary.json",
    ]
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            data = _read_json(candidate)
        except (OSError, ValueError):
            continue
        cards = data.get("cards") if isinstance(data, dict) else None
        if isinstance(cards, dict):
            for task, attempts in cards.items():
                if not isinstance(attempts, list):
                    continue
                for row in attempts:
                    if isinstance(row, dict) and isinstance(row.get("attempt"), int):
                        rows[(str(task), row["attempt"])] = row
        tasks = data.get("tasks") if isinstance(data, dict) else None
        if isinstance(tasks, list):
            for row in tasks:
                if isinstance(row, dict) and row.get("task"):
                    attempt = row.get("attempt", 1)
                    if isinstance(attempt, int):
                        rows[(str(row["task"]), attempt)] = row
        if rows:
            break
    return rows


def _artifact_files(root: Path) -> list[Path]:
    for name in ("results", "runs-clean", "runs"):
        candidate = root / name
        if candidate.is_dir():
            return [
                path
                for path in sorted(candidate.glob("*.json"))
                if path.name.lower() != "summary.json"
            ]
    return _json_files(root)


def _json_files(directory: Path) -> list[Path]:
    files = [
        path
        for path in sorted(directory.rglob("*.json"))
        if path.name.lower() != "summary.json"
    ]
    return files


def _hints_dir(root: Path) -> Path | None:
    candidate = root / "hints"
    return candidate if candidate.is_dir() else None


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _bool_or_none(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _seconds_for(path: Path, meta: dict[str, Any], result: dict[str, Any],
                 summary_row: dict[str, Any] | None) -> float | None:
    for container in (meta, result, summary_row or {}):
        for key in ("elapsed_seconds", "elapsed_s", "seconds"):
            value = _number(container.get(key))
            if value is not None:
                return value
    time_file = path.with_suffix(".time")
    if time_file.is_file():
        value = _number(time_file.read_text(encoding="utf-8-sig", errors="replace"))
        if value is not None:
            return value
    return None


def _hint_kind_for(path: Path, root: Path, meta: dict[str, Any],
                   summary_row: dict[str, Any] | None) -> str:
    explicit = meta.get("hint_kind")
    if explicit is None and summary_row:
        explicit = summary_row.get("hint_kind")
    if explicit is not None:
        return normalize_hint_kind(explicit)
    hint_text = meta.get("hint")
    if not isinstance(hint_text, str) or not hint_text.strip():
        hints = _hints_dir(root)
        if hints is None:
            hints = path.parent.parent / "hints" if path.parent.name == "results" else None
        if hints is not None and hints.is_dir():
            hint_file = hints / f"{path.stem}.txt"
            if hint_file.is_file():
                hint_text = hint_file.read_text(encoding="utf-8-sig", errors="replace")
    return classify_hint_kind(hint_text)


def _build_run(path: Path, root: Path, result: dict[str, Any], meta: dict[str, Any],
               summary_row: dict[str, Any] | None) -> Run:
    task = meta.get("task") or meta.get("card")
    attempt = meta.get("attempt")
    if not isinstance(task, str) or not task:
        task = None
    if not isinstance(attempt, int) or isinstance(attempt, bool):
        attempt = None
    stem_task, stem_attempt = _parse_stem(path.stem)
    task = task or stem_task or path.stem
    attempt = attempt or stem_attempt or 1

    audit = result.get("audit")
    if not isinstance(audit, list):
        audit = meta.get("audit") if isinstance(meta.get("audit"), list) else []
    events = [
        entry.get("event")
        for entry in audit
        if isinstance(entry, dict) and isinstance(entry.get("event"), str)
    ]
    audit_counts: dict[str, int] = {}
    for event in events:
        audit_counts[event] = audit_counts.get(event, 0) + 1

    def count(*names: str) -> int:
        return sum(audit_counts.get(name, 0) for name in names)

    model_calls = result.get("model_calls")
    if not isinstance(model_calls, int) or isinstance(model_calls, bool):
        model_calls = meta.get("model_calls")
    if not isinstance(model_calls, int) or isinstance(model_calls, bool):
        model_calls = count("model_request")

    tokens = result.get("eval_count")
    if not isinstance(tokens, int) or isinstance(tokens, bool):
        tokens = meta.get("eval_count")
    if not isinstance(tokens, int) or isinstance(tokens, bool):
        tokens = sum(
            entry.get("eval_tokens", 0)
            for entry in audit
            if isinstance(entry, dict)
            and entry.get("event") == "model_response"
            and isinstance(entry.get("eval_tokens"), int)
            and not isinstance(entry.get("eval_tokens"), bool)
        )

    # "tool_call" is audited right before execution after argument decoding and
    # signature checks. Policy errors happen after "tool_call"; decode/JSON
    # errors happen before it and therefore have no matching "tool_call".
    tool_executions = count("tool_call") - count("tool_policy_error")
    tool_call_skips = count("tool_call_repeat_instruction", "tool_call_skipped_duplicate")
    scratch_duplicate_skips = count("scratch_duplicate_skipped")
    real_test_runs = count("post_apply_check", "run_tests_before_patch_failed")
    if real_test_runs == 0:
        real_test_runs = count("scratch_verified")

    status = result.get("status") or meta.get("status") or "unknown"
    error = result.get("error") if isinstance(result.get("error"), dict) else meta.get("error")
    error_kind = error.get("kind") if isinstance(error, dict) else None

    hint_kind = _hint_kind_for(path, root, meta, summary_row)
    if hint_kind == "none" and summary_row:
        hint_kind = normalize_hint_kind(summary_row.get("hint_kind"))

    explicit_false = _bool_or_none(meta.get("false_acceptance"))
    if explicit_false is None:
        explicit_false = _bool_or_none(result.get("false_acceptance"))
    independent = meta.get("independent_verified")
    if independent is None:
        independent = result.get("independent_verified")
    if independent is None and summary_row:
        independent = summary_row.get("independent_verified")
    independent = _bool_or_none(independent)
    # A false acceptance is a wrong accepted patch; explicit flags on rejected
    # or failed runs do not count, and non-boolean strings are ignored.
    false_acceptance = status == "accepted" and (
        explicit_false is True or independent is False
    )

    return Run(
        task=str(task),
        attempt=int(attempt),
        status=str(status),
        error_kind=str(error_kind) if error_kind else None,
        hint_kind=hint_kind,
        independent_verified=independent,
        false_acceptance=false_acceptance,
        model_calls=int(model_calls),
        tool_executions=tool_executions,
        tool_call_skips=tool_call_skips,
        scratch_duplicate_skips=scratch_duplicate_skips,
        tokens=int(tokens),
        seconds=_seconds_for(path, meta, result, summary_row),
        real_test_runs=real_test_runs,
        source=str(path),
        audit_counts=audit_counts,
    )


def _runs_from_file(path: Path, root: Path,
                    summary: dict[tuple[str, int], dict[str, Any]]) -> list[Run]:
    data = _read_json(path)
    runs: list[Run] = []
    items: list[Any]
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict) and isinstance(data.get("records"), list):
        items = data["records"]
    else:
        items = [data]
    for item in items:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("result"), dict):
            result = item["result"]
            meta = {key: value for key, value in item.items() if key != "result"}
        elif "status" in item or "audit" in item or "model_calls" in item:
            result = item
            meta = {}
        else:
            continue
        task = meta.get("task")
        attempt = meta.get("attempt")
        summary_row = None
        if isinstance(task, str) and isinstance(attempt, int):
            summary_row = summary.get((task, attempt))
        elif not task or not isinstance(attempt, int):
            stem_task, stem_attempt = _parse_stem(path.stem)
            if stem_task and stem_attempt:
                summary_row = summary.get((stem_task, stem_attempt))
        runs.append(_build_run(path, root, result, meta, summary_row))
    return runs


def collect_runs(paths: Iterable[str | Path]) -> list[Run]:
    runs: list[Run] = []
    for raw in paths:
        path = Path(raw)
        if not path.exists():
            raise FileNotFoundError(str(path))
        if path.is_dir():
            summary = _summary_rows(path)
            for json_file in _artifact_files(path):
                runs.extend(_runs_from_file(json_file, path, summary))
        else:
            summary = _summary_rows(path.parent.parent)
            runs.extend(_runs_from_file(path, path.parent, summary))
    # Stable order and deduplicate identical task/attempt/source triples.
    seen: set[tuple[str, int, str]] = set()
    unique: list[Run] = []
    for run in runs:
        key = (run.task, run.attempt, run.source)
        if key in seen:
            continue
        seen.add(key)
        unique.append(run)
    unique.sort(key=lambda run: (run.task, run.attempt, run.source))
    return unique


def compute_metrics(runs: list[Run]) -> dict[str, Any]:
    by_task: dict[str, list[Run]] = {}
    for run in runs:
        by_task.setdefault(run.task, []).append(run)

    attempts_by_kind = {kind: 0 for kind in HINT_KINDS}
    accepted_by_kind = {kind: 0 for kind in HINT_KINDS}
    statuses: dict[str, int] = {}
    accepted_verified = 0
    accepted_unverified = 0
    per_task: dict[str, Any] = {}

    for task in sorted(by_task):
        attempts = sorted(by_task[task], key=lambda run: run.attempt)
        for run in attempts:
            attempts_by_kind[run.hint_kind] = attempts_by_kind.get(run.hint_kind, 0) + 1
            statuses[run.status] = statuses.get(run.status, 0) + 1
            if run.status == "accepted":
                accepted_by_kind[run.hint_kind] = accepted_by_kind.get(run.hint_kind, 0) + 1
                if not run.false_acceptance:
                    if run.independent_verified is True:
                        accepted_verified += 1
                    else:
                        accepted_unverified += 1
        first = next((run for run in attempts if run.attempt == 1), None)
        accepted_attempts = [run for run in attempts if run.status == "accepted"]
        per_task[task] = {
            "attempts": len(attempts),
            "first_attempt_accepted": bool(first and first.status == "accepted"),
            "within_3_accepted": any(
                run.status == "accepted" and run.attempt <= 3 for run in attempts
            ),
            "any_accepted": bool(accepted_attempts),
            "accepted_attempts": [run.attempt for run in accepted_attempts],
            "accepted_hint_kinds": [run.hint_kind for run in accepted_attempts],
            "false_acceptances": sum(
                run.false_acceptance for run in attempts if run.status == "accepted"
            ),
            "model_calls": sum(run.model_calls for run in attempts),
            "tool_executions": sum(run.tool_executions for run in attempts),
            "tokens": sum(run.tokens for run in attempts),
            "seconds": round(sum(run.seconds or 0.0 for run in attempts), 2),
            "real_test_runs": sum(run.real_test_runs for run in attempts),
            "runs": [
                {
                    "attempt": run.attempt,
                    "status": run.status,
                    "error_kind": run.error_kind,
                    "hint_kind": run.hint_kind,
                    "model_calls": run.model_calls,
                    "tool_executions": run.tool_executions,
                    "tool_call_skips": run.tool_call_skips,
                    "scratch_duplicate_skips": run.scratch_duplicate_skips,
                    "tokens": run.tokens,
                    "seconds": round(run.seconds, 2) if run.seconds is not None else None,
                    "real_test_runs": run.real_test_runs,
                    "false_acceptance": run.false_acceptance,
                }
                for run in attempts
            ],
        }

    total_tasks = len(by_task)
    first_count = sum(1 for info in per_task.values() if info["first_attempt_accepted"])
    within3_count = sum(1 for info in per_task.values() if info["within_3_accepted"])
    seconds_total = sum(run.seconds or 0.0 for run in runs)
    false_total = sum(
        run.false_acceptance for run in runs if run.status == "accepted"
    )
    return {
        "runs": len(runs),
        "tasks": total_tasks,
        "first_attempt_accepted": {
            "count": first_count,
            "total": total_tasks,
            "rate": round(first_count / total_tasks, 4) if total_tasks else 0.0,
        },
        "within_3_accepted": {
            "count": within3_count,
            "total": total_tasks,
            "rate": round(within3_count / total_tasks, 4) if total_tasks else 0.0,
        },
        "accepted_total": statuses.get("accepted", 0),
        "rejected_total": statuses.get("rejected", 0),
        "failed_total": statuses.get("failed", 0),
        "statuses": dict(sorted(statuses.items())),
        "false_acceptances": false_total,
        "accepted_verified": accepted_verified,
        "accepted_unverified": accepted_unverified,
        "model_calls": sum(run.model_calls for run in runs),
        "tool_executions": sum(run.tool_executions for run in runs),
        "tool_call_skips": sum(run.tool_call_skips for run in runs),
        "scratch_duplicate_skips": sum(run.scratch_duplicate_skips for run in runs),
        "tokens": sum(run.tokens for run in runs),
        "seconds": round(seconds_total, 2),
        "real_test_runs": sum(run.real_test_runs for run in runs),
        "host_hints": {
            "attempts_by_kind": {k: v for k, v in attempts_by_kind.items() if v},
            "accepted_by_kind": {k: v for k, v in accepted_by_kind.items() if v},
            "oracle_assisted_successes": accepted_by_kind.get("oracle", 0),
        },
        "per_task": per_task,
    }


def format_summary(metrics: dict[str, Any]) -> str:
    lines: list[str] = []
    first = metrics["first_attempt_accepted"]
    within = metrics["within_3_accepted"]
    lines.append(f"Tasks: {metrics['tasks']}  Runs: {metrics['runs']}")
    lines.append(
        f"First-attempt accepted: {first['count']}/{first['total']} ({first['rate']:.0%})"
    )
    lines.append(
        f"Accepted within 3 attempts: {within['count']}/{within['total']} "
        f"({within['rate']:.0%})"
    )
    lines.append(
        f"Accepted total: {metrics['accepted_total']}  "
        f"Rejected: {metrics['rejected_total']}  Failed: {metrics['failed_total']}"
    )
    lines.append(
        f"False acceptances: {metrics['false_acceptances']}  "
        f"(verified accepted: {metrics['accepted_verified']}, "
        f"unverified accepted: {metrics['accepted_unverified']})"
    )
    lines.append(
        f"Model calls: {metrics['model_calls']}  "
        f"Tool executions: {metrics['tool_executions']}  "
        f"Tool call skips: {metrics['tool_call_skips']}  "
        f"Scratch duplicate skips: {metrics['scratch_duplicate_skips']}"
    )
    lines.append(
        f"Tokens (eval): {metrics['tokens']}  Time: {metrics['seconds']}s  "
        f"Real test runs: {metrics['real_test_runs']}"
    )
    hints = metrics["host_hints"]
    lines.append("Host hints (attempts / accepted):")
    extra_kinds = sorted(
        (set(hints["attempts_by_kind"]) | set(hints["accepted_by_kind"]))
        - set(HINT_KINDS)
    )
    for kind in (*HINT_KINDS, *extra_kinds):
        attempts_count = hints["attempts_by_kind"].get(kind, 0)
        accepted_count = hints["accepted_by_kind"].get(kind, 0)
        lines.append(f"  {kind}: {attempts_count} / {accepted_count}")
    lines.append(f"  oracle-assisted successes: {hints['oracle_assisted_successes']}")
    lines.append("Per task:")
    for task, info in metrics["per_task"].items():
        parts = [
            f"try{row['attempt']} {row['status']}"
            + (f"[{row['error_kind']}]" if row["error_kind"] else "")
            + f" hint={row['hint_kind']}"
            + (f" false_acceptance" if row["false_acceptance"] else "")
            for row in info["runs"]
        ]
        lines.append(f"  {task} ({info['attempts']}): " + " | ".join(parts))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Summarize C106 pilot/holdout run artifacts without live models."
    )
    parser.add_argument("paths", nargs="+", help="Run directories or JSON record files")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    args = parser.parse_args(argv)
    try:
        runs = collect_runs(args.paths)
    except (OSError, ValueError) as error:
        print(f"c106_metrics: error reading artifacts: {error}", file=sys.stderr)
        return 2
    if not runs:
        print("c106_metrics: no run records found", file=sys.stderr)
        return 1
    metrics = compute_metrics(runs)
    if args.json:
        print(json.dumps(metrics, ensure_ascii=False, indent=2))
    else:
        print(format_summary(metrics))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
