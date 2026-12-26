from __future__ import annotations

import hashlib
from pathlib import Path
from threading import Event

from typing import Any, Iterable, Mapping

from ..repository_tools import BoundedRepositoryTools, ToolCancelled, ToolPolicyError
from ..semantic_linter import lint_patch_in_memory
from ..task import TaskEnvelope
from ..test_policy import annotate_test_edits, check_target_issues, test_edit_issues
from ..validators import (
    _normalize_task_path,
    _unsafe_link_component,
    apply_patch,
    check_patch_applies,
    parse_unified_diff,
)


def run_post_apply_checks(
    task: TaskEnvelope,
    tools: BoundedRepositoryTools,
    *,
    active_cancel: Event | None,
    audit: list[dict[str, Any]],
    patch: str | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Run each allowlisted check against the already-applied workspace.

    Module-level so the mediated apply path in ``DelegationService`` reuses the
    exact same evidence contract without re-entering the model loop. Raises
    ``ToolCancelled`` when cancellation is requested between checks.
    """
    checks: list[dict[str, Any]] = []
    if not task.checks:
        raise ToolPolicyError("at least one targeted check is required before apply")
    patch_hash = hashlib.sha256(patch.encode("utf-8")).hexdigest() if patch is not None else None
    for command in task.checks:
        if active_cancel is not None and active_cancel.is_set():
            raise ToolCancelled("task was cancelled")
        check = tools.execute("run_tests", {"command": command})
        observed = {
            "command": command,
            "passed": check["passed"],
            "evidence": check["evidence"],
            "stdout": check.get("stdout", ""),
            "stderr": check.get("stderr", ""),
            "exit_code": check.get("exit_code"),
        }
        checks.append(observed)
        audit.append(
            {
                "event": "post_apply_check",
                "patch_sha256": patch_hash,
                "command": command,
                "passed": check["passed"],
                "exit_code": check.get("exit_code"),
                "stdout": check.get("stdout", ""),
                "stderr": check.get("stderr", ""),
            }
        )
    return checks, all(check["passed"] for check in checks)


def add_risk(result: dict[str, Any], kind: str, message: str) -> None:
    risks = result.get("risks")
    if not isinstance(risks, list):
        risks = []
        result["risks"] = risks
    risks.append({"kind": kind, "message": message})


def apply_failure(
    kind: str,
    message: str,
    audit: list[dict[str, Any]],
    *,
    workspace_state: str = "original",
) -> dict[str, Any]:
    # Refusals before the first write leave the workspace as it was, so "original" is the default.
    return {
        "status": "failed",
        "error": {"kind": kind, "message": message},
        "workspace_state": workspace_state,
        "outcome": "unknown" if workspace_state == "unknown" else "unchanged",
        "audit": [*audit, {"event": "apply_rejected", "kind": kind}],
    }


def _file_digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return None
    except OSError:
        return "unreadable"


def files_snapshot(workspace: str | Path, names: Iterable[str]) -> dict[str, str | None]:
    """Content digests of the declared inputs; missing/unreadable stay explicit."""
    root = Path(workspace)
    resolved = root.resolve()
    return {
        name: "unsafe_link" if _unsafe_link_component(resolved, name) else _file_digest(root / name)
        for name in sorted(set(names))
    }


def record_baseline(workspace: Path, names: Iterable[str]) -> dict[str, tuple[str | None, bytes | None]]:
    return _baseline(workspace, tuple(names))


def restore_baseline(workspace: Path, baseline: Mapping[str, tuple[str | None, bytes | None]]) -> None:
    _restore_line_endings(workspace, dict(baseline))


def baseline_restored(workspace: Path, baseline: Mapping[str, tuple[str | None, bytes | None]]) -> bool:
    return _restored(workspace, dict(baseline))


def _baseline(workspace: Path, changed: tuple[str, ...]) -> dict[str, tuple[str | None, bytes | None]]:
    records: dict[str, tuple[str | None, bytes | None]] = {}
    resolved = workspace.resolve()
    for name in changed:
        if _unsafe_link_component(resolved, name):
            records[name] = ("unsafe_link", None)
            continue
        p = workspace / name
        try:
            content = p.read_bytes()
            records[name] = (hashlib.sha256(content).hexdigest(), content)
        except FileNotFoundError:
            records[name] = (None, None)
        except OSError:
            records[name] = ("unreadable", None)
    return records


def _restore_line_endings(workspace: Path, baseline: dict[str, tuple[str | None, bytes | None]]) -> None:
    # Git on Windows can alter line endings during a reverse apply. A file whose
    # normalized lines match its baseline gets the exact original bytes back.
    resolved = workspace.resolve()
    for name, (digest, original_bytes) in baseline.items():
        if _unsafe_link_component(resolved, name):
            continue
        p = workspace / name
        if _file_digest(p) == digest or digest is None or original_bytes is None:
            continue
        try:
            if p.read_bytes().splitlines() == original_bytes.splitlines():
                p.write_bytes(original_bytes)
        except OSError:
            continue


def _restored(workspace: Path, baseline: dict[str, tuple[str | None, bytes | None]]) -> bool:
    resolved = workspace.resolve()
    if any(_unsafe_link_component(resolved, name) for name in baseline):
        return False
    return all(_file_digest(workspace / name) == digest for name, (digest, _) in baseline.items())


def mediated_apply(
    workspace: Path,
    patch: str,
    task: TaskEnvelope,
    *,
    cancel_event: Event | None = None,
    audit: list[dict[str, Any]] | None = None,
    expected_snapshot: Mapping[str, str | None] | None = None,
) -> dict[str, Any]:
    """Apply a reviewed patch under the full verification gate.

    Single controller-owned implementation shared by the service, CLI and
    desktop apply paths: refuse a patch with no targeted check, enforce the
    declared file scope, pre-check and lint the patch, apply it, run the
    allowlisted checks, and roll back to the recorded baseline on any failure.
    A rollback is only reported as successful when the baseline digests are
    actually restored; otherwise the workspace is reported as modified/unknown.
    """

    audit = list(audit) if audit is not None else []
    changed: tuple[str, ...] = ()

    def _fail(
        kind: str, message: str, *, workspace_state: str = "original"
    ) -> dict[str, Any]:
        result = apply_failure(kind, message, audit, workspace_state=workspace_state)
        annotate_test_edits(result, task, changed)
        return result

    if not isinstance(patch, str) or not patch.strip():
        return _fail("no_patch", "proposal carries no resolved patch")
    if not task.checks:
        return _fail(
            "apply_requires_checks",
            "applying a non-empty patch requires at least one targeted check",
        )

    changed, issues = parse_unified_diff(patch)
    if issues:
        return _fail("patch_parse_failed", "; ".join(issues))
    allowed = {_normalize_task_path(name) for name in task.files}
    outside = [name for name in changed if _normalize_task_path(name) not in allowed]
    if outside:
        return _fail(
            "patch_outside_scope",
            f"patch touches files outside the declared scope: {', '.join(outside)}",
        )
    test_issues = test_edit_issues(task, changed)
    if test_issues:
        return _fail("test_edits_not_allowed", "; ".join(test_issues))
    target_issues = check_target_issues(task, changed)
    if target_issues:
        return _fail("check_target_not_allowed", "; ".join(target_issues))

    if expected_snapshot is not None:
        current = files_snapshot(workspace, expected_snapshot)
        if current != dict(expected_snapshot):
            changed_inputs = sorted(
                name for name in expected_snapshot if current.get(name) != expected_snapshot[name]
            )
            return _fail(
                "stale_workspace",
                f"workspace inputs changed since the proposal was verified: {', '.join(changed_inputs)}",
            )

    try:
        applies, detail = check_patch_applies(workspace, patch)
    except ValueError as error:
        return _fail("apply_policy", str(error))
    if not applies:
        return _fail(
            "stale_workspace",
            f"proposal no longer applies cleanly to the workspace: {detail}",
        )

    # Semantic linter pre-gate (R18): never mutate the workspace with a
    # patch that introduces syntax errors.
    lint_report = lint_patch_in_memory(str(workspace), patch)
    if not lint_report.valid:
        return _fail(
            "semantic_lint_failed",
            "; ".join(lint_report.prescriptions) or "patch failed static analysis",
        )

    baseline = _baseline(workspace, changed)
    try:
        tools = BoundedRepositoryTools(workspace, task, cancel_event=cancel_event)
    except (ToolPolicyError, ValueError) as error:
        return _fail("apply_policy", str(error))

    applied, apply_detail = apply_patch(workspace, patch)
    if not applied:
        # A failed git apply may still have written part of the patch; compare with the baseline.
        _restore_line_endings(workspace, baseline)
        state = "original" if _restored(workspace, baseline) else "unknown"
        return _fail(
            "apply_failed",
            f"patch could not be applied: {apply_detail}",
            workspace_state=state,
        )
    audit.append({"event": "patch_applied"})

    result: dict[str, Any] = {"status": "accepted", "checks": [], "risks": [], "audit": audit}
    annotate_test_edits(result, task, changed)
    try:
        post_checks, post_checks_passed = run_post_apply_checks(
            task, tools, active_cancel=cancel_event, audit=audit, patch=patch
        )
    except ToolCancelled:
        result["status"] = "failed"
        result["error"] = {"kind": "cancelled", "message": "post-apply checks were cancelled"}
        audit.append({"event": "post_apply_cancelled"})
    except ToolPolicyError as error:
        result["status"] = "rejected"
        result["error"] = {"kind": "post_apply_check_failed", "message": f"post-apply check could not complete: {error}"}
        audit.append({"event": "post_apply_check_error", "detail": str(error)})
    except Exception:  # noqa: BLE001 - apply boundary must roll back, never leave a half-applied patch.
        result["status"] = "failed"
        result["error"] = {"kind": "apply_error", "message": "post-apply checks raised an unexpected error"}
        audit.append({"event": "post_apply_check_error", "detail": "unexpected_error"})
    else:
        result["checks"] = post_checks
        if post_checks_passed:
            result["applied"] = True
            result["workspace_state"] = "original"
            result["outcome"] = "applied"
            audit.append({"event": "post_apply_checks_passed"})
            return result
        result["status"] = "rejected"
        result["error"] = {"kind": "post_apply_check_failed", "message": "a targeted check failed after applying the patch"}
        audit.append({"event": "post_apply_check_failed"})

    # Reached only on a cancelled / policy-error / unexpected-error / failed
    # check: roll the patch back. A failed rollback is surfaced explicitly so
    # a consumer never mistakes a still-modified workspace for a clean one.
    try:
        rollback_ok, rollback_detail = apply_patch(workspace, patch, reverse=True)
    except Exception as error:  # noqa: BLE001 - expose uncertain workspace state
        rollback_ok = False
        rollback_detail = str(error)
    if rollback_ok:
        _restore_line_endings(workspace, baseline)
        # ponytail: git apply --reverse can exit 0 without reverting every file
        # (e.g. a partially applied hunk). Compare baseline digests instead of
        # trusting the exit code; verify by content if this ever false-positives.
        if not _restored(workspace, baseline):
            rollback_ok = False
            rollback_detail = "rollback did not restore the recorded baseline"

    if rollback_ok:
        result["rolled_back"] = True
        result["workspace_state"] = "original"
        result["outcome"] = "rolled_back"
        audit.append({"event": "patch_rolled_back"})
        return result

    result["rolled_back"] = False
    result["workspace_modified"] = True
    result["workspace_state"] = "unknown"
    result["outcome"] = "unknown"
    add_risk(result, "rollback_failed", f"patch rollback failed: {rollback_detail}")
    audit.append({"event": "rollback_failed", "detail": rollback_detail})
    return result
