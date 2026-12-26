"""Transport-neutral, proposal-only entry point for bounded delegations."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import sys
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from threading import Event, RLock
from typing import Any, Callable, Mapping

from .atomizer import TaskBudget, preflight
from .controller import Controller, ModelClient, mediated_apply
from .controller._post_apply import apply_failure, files_snapshot
from .ollama_adapter import ModelProfile, build_client
from .profiles import get_profile
from .redaction import redact_data, redact_persisted_result, redact_result, redact_text
from .stats import append_stats, default_stats_path
from .task import TaskEnvelope
from .task_queue_store import (
    read_task_records_unlocked,
    task_queue_lock,
    write_task_records_unlocked,
)
from .quality import run_quality




def default_idempotency_dir() -> Path:
    return Path.home() / ".local_coding_agent" / "idempotency"


@dataclass(frozen=True)
class DelegationRequest:
    """A host-approved request that is independent of any transport schema."""

    request_id: str
    workspace_ref: str
    model_profile: str
    task: TaskEnvelope
    repair_rounds: int = 2
    samples: int = 1
    strategy: str = 'single'
    max_model_calls: int = 30
    think: bool | None = None

    def __post_init__(self) -> None:
        for name, value in (
            ("request_id", self.request_id),
            ("workspace_ref", self.workspace_ref),
            ("model_profile", self.model_profile),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"delegation field '{name}' must be a non-empty string")
        if not isinstance(self.task, TaskEnvelope):
            raise ValueError("delegation field 'task' must be a TaskEnvelope")
        for name, lower, upper in (('repair_rounds', 0, 5), ('samples', 1, 5), ('max_model_calls', 1, 100)):
            value = getattr(self, name)
            if type(value) is not int or not lower <= value <= upper:
                raise ValueError(f'{name} must be an integer between {lower} and {upper}')
        if self.strategy not in ('single', 'tests', 'plan', 'per_file', 'by_files'):
            raise ValueError('unknown delegation strategy')
        if self.think is not None and type(self.think) is not bool:
            raise ValueError('think must be a boolean or null (inherit profile)')

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "DelegationRequest":
        if not isinstance(value, Mapping):
            raise ValueError("delegation request must be an object")
        task = value.get("task")
        if not isinstance(task, Mapping):
            raise ValueError("delegation field 'task' must be an object")
        return cls(
            request_id=value.get("request_id"),
            workspace_ref=value.get("workspace_ref"),
            model_profile=value.get("model_profile"),
            task=TaskEnvelope.from_mapping(task),
            repair_rounds=value.get('repair_rounds', 2),
            samples=value.get('samples', 1),
            strategy=value.get('strategy', 'single'),
            max_model_calls=value.get('max_model_calls', 30),
            think=value.get('think'),
        )


@dataclass
class _CachedResult:
    fingerprint: str
    completed: Event
    result: dict[str, Any] | None = None
    request: DelegationRequest | None = None
    snapshot: dict[str, str | None] | None = None
    request_redacted: bool = False
    version: str = field(default_factory=lambda: os.urandom(16).hex())


class DelegationService:
    """Direct adapter that resolves only host-registered workspaces and profiles.

    Direct ``delegate`` remains proposal-only and does not accept an apply flag
    or arbitrary paths. The separate mediated ``apply`` method is host-facing,
    confirmation-bound and still keeps policy/result ownership in the controller
    and service boundary.
    """

    def __init__(
        self,
        workspaces: Mapping[str, str | Path],
        *,
        model_factory: Callable[[ModelProfile], ModelClient] = build_client,
        max_turns: int | None = None,
        max_cached_results: int = 256,
        preflight_budget: TaskBudget = TaskBudget(),
        default_profile: str | None = None,
        endpoint: str | None = None,
        idempotency_dir: str | Path | None = None,
    ) -> None:
        if max_turns is not None and (type(max_turns) is not int or max_turns <= 0):
            raise ValueError("max_turns must be positive")
        if max_cached_results <= 0:
            raise ValueError("max_cached_results must be positive")
        if not isinstance(preflight_budget, TaskBudget):
            raise ValueError("preflight_budget must be a TaskBudget")
        registered: dict[str, Path] = {}
        for reference, raw_path in workspaces.items():
            if not isinstance(reference, str) or not reference.strip():
                raise ValueError("workspace references must be non-empty strings")
            path = Path(raw_path).resolve()
            if not path.is_dir():
                raise ValueError(f"registered workspace {reference!r} is not a directory: {path}")
            registered[reference] = path
        self._workspaces = registered
        self._apply_locks = {reference: RLock() for reference in registered}
        self._model_factory = model_factory
        self._max_turns = max_turns
        self._max_cached_results = max_cached_results
        self._preflight_budget = preflight_budget
        self.default_profile = default_profile
        self.endpoint = endpoint
        self._cache: OrderedDict[tuple[str, str, str], _CachedResult] = OrderedDict()
        self._cache_lock = RLock()
        self._idempotency_dir = Path(idempotency_dir) if idempotency_dir is not None else None
        if self._idempotency_dir is not None:
            with self._cache_lock:
                for reference in registered:
                    self._load_persisted_locked(reference)

    def delegate(
        self,
        caller_id: str,
        request: DelegationRequest,
        *,
        cancel_event: Event | None = None,
        completion_event: Event | None = None,
    ) -> dict[str, Any]:
        """Run one proposal-only delegation with caller-scoped idempotency."""

        controller_started = Event()
        try:
            if not isinstance(caller_id, str) or not caller_id.strip():
                return self._policy_failure("invalid_caller", "caller_id must be a non-empty string")
            if not isinstance(request, DelegationRequest):
                return self._policy_failure("invalid_request", "request must be a DelegationRequest")

            cache_key = (caller_id, request.workspace_ref, request.request_id)
            fingerprint = self._fingerprint(request)
            with self._cache_lock:
                cached = self._cache.get(cache_key)
                if cached is None:
                    self._load_persisted_locked(request.workspace_ref)
                    cached = self._cache.get(cache_key)
                if cached is None:
                    if len(self._cache) >= self._max_cached_results:
                        for stale_key, stale_record in self._cache.items():
                            if stale_record.completed.is_set():
                                self._cache.pop(stale_key)
                                # Eviction must also leave persisted storage, otherwise
                                # a later cache miss in this process reloads the evicted
                                # result (and its old proposal version).
                                self._save_persisted_locked(stale_key[1])
                                break
                        else:
                            return self._policy_failure(
                                "idempotency_capacity",
                                "in-memory idempotency capacity is exhausted by active requests",
                            )
                    cached = _CachedResult(fingerprint=fingerprint, completed=Event(), request=request)
                    self._cache[cache_key] = cached
                    owner = True
                elif cached.fingerprint != fingerprint:
                    return self._policy_failure(
                        "idempotency_conflict",
                        "request_id was already used with a different request payload",
                    )
                else:
                    # Cache hit: the incoming request carries the raw task
                    # (including executable checks), so Apply in this process
                    # can use it instead of the masked persisted snapshot.
                    cached.request = request
                    cached.request_redacted = False
                    self._cache.move_to_end(cache_key)
                    owner = False

            if not owner:
                cached.completed.wait()
                assert cached.result is not None
                return copy.deepcopy(self._normalize_result(cached.result))

            result: dict[str, Any] | None = None
            snapshot: dict[str, str | None] | None = None
            snapshot_holder: dict[str, Any] = {}
            started_ns = time.monotonic_ns()
            try:
                try:
                    result = self._execute(
                        request,
                        cancel_event=cancel_event,
                        completion_event=completion_event,
                        controller_started=controller_started,
                        snapshot_holder=snapshot_holder,
                    )
                except Exception as error:
                    safe_error, _ = redact_text(str(error))
                    print(
                        f"controller execution failed: {type(error).__name__}: {safe_error}"[:1000],
                        file=sys.stderr,
                    )
                    result = self._policy_failure("controller_error", f"controller execution failed: {error}")
            finally:
                snapshot = snapshot_holder.get("snapshot")
                if result is None:
                    result = self._policy_failure("interrupted", "controller execution interrupted")
                normalized = self._normalize_result(result)
                append_stats(
                    default_stats_path(),
                    normalized,
                    model=request.model_profile,
                    latency_ns=time.monotonic_ns() - started_ns,
                )
                with self._cache_lock:
                    cached.result = copy.deepcopy(normalized)
                    cached.snapshot = snapshot
                    cached.completed.set()
                    evicted = self._evict_completed_results()
                    self._save_persisted_locked(request.workspace_ref)
                    for reference in evicted:
                        if reference != request.workspace_ref:
                            self._save_persisted_locked(reference)
                self._mirror_desktop_task(request, normalized, snapshot, version=cached.version)
            return copy.deepcopy(normalized)
        finally:
            if completion_event is not None and not controller_started.is_set():
                completion_event.set()

    def _mirror_desktop_task(
        self,
        request: DelegationRequest,
        result: Mapping[str, Any],
        snapshot: Mapping[str, str | None] | None = None,
        *,
        version: str,
    ) -> None:
        """Surface a completed delegation in the desktop task panel.

        The desktop harness polls ``<workspace>/.local_agent_tasks.json``; MCP /
        stdio / CLI delegations run in a separate process and would otherwise be
        invisible there. This upstreams the same shared-file journal pattern as
        :func:`append_stats` so every delegation shows up in one place.

        # ponytail: best-effort; never raises. The whole read-modify-write runs
        # under the shared inter-process queue lock; an unreadable queue is left
        # untouched instead of being replaced with an empty list.
        A repeated request id replaces the existing card as a new version;
        version-bound Desktop workers/apply/rollback from the old card then
        refuse to mutate it.
        """
        workspace = self._workspaces.get(request.workspace_ref)
        if workspace is None:
            return
        path = Path(workspace) / ".local_agent_tasks.json"
        try:
            status = "accepted" if result.get("status") in ("accepted", "candidate") else "failed"
            error = result.get("error") or ""
            if isinstance(error, dict):
                error = error.get("message", "")
            raw_patch = str(result.get("patch") or "")
            raw_checks = list(request.task.checks)
            raw_goal = request.task.goal
            record = {
                "id": request.request_id,
                "goal": request.task.goal,
                "files": list(request.task.files),
                "checks": raw_checks,
                "profile": request.model_profile,
                "status": status,
                "created_at": time.time(),
                "started_at": time.time(),
                "finished_at": time.time(),
                "summary": str(result.get("summary") or ""),
                "patch": raw_patch,
                "checks_results": result.get("checks") if isinstance(result.get("checks"), list) else [],
                "error": str(error),
                "test_edits": result.get("test_edits") is True,
                "test_files": [
                    str(name) for name in (result.get("test_files") or []) if isinstance(name, str) and name
                ],
                "allow_test_edits": bool(request.task.allow_test_edits),
                "test_files_policy": list(request.task.test_files),
                "version": version,
            }
            record, redacted = redact_data(record)
            # The journal keeps only the masked display copy; Apply/retry refuse
            # records whose patch or commands were masked instead of replaying them.
            record["patch_masked"] = record.get("patch") != raw_patch
            record["checks_redacted"] = record.get("checks") != raw_checks
            record["goal_redacted"] = record.get("goal") != raw_goal
            record["snapshot"] = dict(snapshot) if snapshot is not None else None
            if redacted:
                record["redacted_secrets"] = redacted
            with task_queue_lock(path):
                # Re-read under the lock so a concurrent Desktop writer's record
                # (or status update) is merged instead of overwritten by a stale read.
                tasks = read_task_records_unlocked(path)
                tasks = [t for t in tasks if t.get("id") != record["id"]]
                tasks.insert(0, record)
                write_task_records_unlocked(path, tasks)
        except Exception:
            pass

    def _execute(
        self,
        request: DelegationRequest,
        *,
        cancel_event: Event | None = None,
        completion_event: Event | None = None,
        controller_started: Event | None = None,
        snapshot_holder: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        workspace = self._workspaces.get(request.workspace_ref)
        if workspace is None:
            return self._policy_failure(
                "unknown_workspace",
                f"workspace_ref is not registered: {request.workspace_ref!r}",
            )
        report = preflight(request.task, self._preflight_budget)
        if not report.accepted:
            return self._policy_failure("preflight_rejected", report.reason or "preflight_rejected")
        try:
            overrides = {'endpoint': self.endpoint} if self.endpoint else {}
            if request.think is not None:
                overrides['think'] = request.think
            profile = get_profile(request.model_profile, **overrides)
        except ValueError:
            return self._policy_failure(
                "unknown_model_profile",
                f"model_profile is not allowlisted: {request.model_profile!r}",
            )
        if snapshot_holder is not None:
            snapshot_holder["snapshot"] = files_snapshot(workspace, request.task.files)
        # apply is intentionally absent: direct delegation always remains a proposal.
        if controller_started is not None:
            controller_started.set()
        def controller_factory(index):
            sample_profile = profile if index == 0 else replace(
                profile, temperature=(0.2, 0.5, 0.8)[(index - 1) % 3], seed=(profile.seed or 0) + index)
            return Controller(self._model_factory(sample_profile), workspace, max_turns=self._max_turns,
                              max_files=self._preflight_budget.max_files, preflight_budget=self._preflight_budget,
                              max_repair_rounds=request.repair_rounds, system_contract=profile.system_contract)
        return run_quality(request.task, controller_factory, samples=request.samples, strategy=request.strategy,
                           max_model_calls=request.max_model_calls, cancel_event=cancel_event, completion_event=completion_event)

    def apply(
        self,
        caller_id: str,
        workspace_ref: str,
        request_id: str,
        *,
        cancel_event: Event | None = None,
        expected_version: str | None = None,
    ) -> dict[str, Any]:
        """Apply a previously stored terminal proposal to its workspace.

        Mediated-apply: revalidates the stored patch against the current
        workspace, applies it, runs the task's allowlisted checks, and rolls
        back on any failure. Only a stored terminal proposal whose status is
        ``accepted`` and that carries a resolved ``patch`` is applied; the local
        model is never invoked again.
        """

        audit: list[dict[str, Any]] = [{"event": "apply_requested", "request_id": request_id}]
        if not isinstance(caller_id, str) or not caller_id.strip():
            return self._policy_failure("invalid_caller", "caller_id must be a non-empty string")
        cache_key = (caller_id, workspace_ref, request_id)
        with self._cache_lock:
            record = self._cache.get(cache_key)
            if record is None:
                return apply_failure("unknown_proposal", "proposal is unknown for this caller/workspace", audit)
            if expected_version is not None and record.version != expected_version:
                return apply_failure(
                    "apply_confirmation_mismatch",
                    "proposal version changed after confirmation; request a new confirmation",
                    audit,
                )
        assert record.request is not None
        request = record.request
        record.completed.wait()
        proposal = record.result
        if proposal is None:
            return apply_failure("unknown_proposal", "proposal has no stored result", audit)
        if proposal.get("status") != "accepted":
            return apply_failure("proposal_not_accepted", "only an accepted proposal may be applied", audit)
        patch = proposal.get("patch")
        if not isinstance(patch, str) or not patch.strip():
            return apply_failure("no_patch", "proposal carries no resolved patch", audit)
        if not request.task.checks:
            return apply_failure(
                "apply_requires_checks",
                "applying a non-empty patch requires at least one targeted check",
                audit,
            )
        if record.request_redacted:
            return apply_failure(
                "checks_unavailable",
                "persisted request was redacted; re-submit the request to apply",
                audit,
            )

        workspace = self._workspaces.get(request.workspace_ref)
        if workspace is None:
            return apply_failure("unknown_workspace", "workspace_ref is not registered", audit)

        workspace_lock = self._apply_locks.get(request.workspace_ref)
        if workspace_lock is None:
            return apply_failure("unknown_workspace", "workspace_ref is not registered", audit)
        with workspace_lock:
            return self._apply_to_workspace(
                request, proposal, workspace, patch, cancel_event, audit, snapshot=record.snapshot
            )

    def _apply_to_workspace(
        self,
        request: DelegationRequest,
        proposal: Mapping[str, Any],
        workspace: Path,
        patch: str,
        cancel_event: Event | None,
        audit: list[dict[str, Any]],
        *,
        snapshot: Mapping[str, str | None] | None = None,
    ) -> dict[str, Any]:
        """Delegate the mutation pipeline to the shared mediated-apply seam."""

        result = mediated_apply(
            workspace, patch, request.task, cancel_event=cancel_event, audit=audit,
            expected_snapshot=snapshot,
        )
        if result.get("applied") is True:
            result["summary"] = proposal.get("summary", "")
            result["patch"] = patch
        result, redacted = redact_result(result)
        if redacted:
            result["redacted_secrets"] = int(result.get("redacted_secrets", 0)) + redacted
        return result


    def proposal_preview(
        self,
        caller_id: str,
        workspace_ref: str,
        request_id: str,
    ) -> dict[str, Any]:
        """Return bounded, read-only details for an informed apply confirmation."""

        cache_key = (caller_id, workspace_ref, request_id)
        with self._cache_lock:
            record = self._cache.get(cache_key)
        if record is None or record.request is None:
            return {"status": "unknown_proposal", "request_id": request_id}
        if not record.completed.is_set() or record.result is None:
            return {"status": "working", "request_id": request_id}
        proposal = record.result
        request = record.request
        workspace = self._workspaces.get(request.workspace_ref)
        current = files_snapshot(workspace, request.task.files) if workspace is not None else None
        if record.snapshot is None or current is None:
            freshness = "unknown"
        else:
            freshness = "current" if current == record.snapshot else "stale"
        raw_patch = proposal.get("patch", "")
        preview = {
            "status": proposal.get("status"),
            "request_id": request_id,
            "workspace_ref": workspace_ref,
            "version": record.version,
            "summary": proposal.get("summary", ""),
            "files": list(request.task.files),
            "checks": list(request.task.checks),
            "checks_redacted": bool(record.request_redacted),
            "patch": raw_patch,
            "test_edits": bool(proposal.get("test_edits", False)),
            "test_files": list(proposal.get("test_files", [])),
            "snapshot": dict(record.snapshot) if record.snapshot is not None else current,
            "freshness": freshness,
        }
        preview, redacted = redact_data(preview)
        patch_masked = preview["patch"] != raw_patch
        preview["patch_masked"] = patch_masked
        if patch_masked:
            preview["patch_note"] = (
                "display is masked; the original raw patch including masked values will be applied"
            )
        preview["redacted_secrets"] = int(proposal.get("redacted_secrets", 0)) + redacted
        return preview

    def _idempotency_path(self, workspace_ref: str) -> Path | None:
        if self._idempotency_dir is None:
            return None
        workspace = self._workspaces.get(workspace_ref)
        if workspace is None:
            return None
        digest = hashlib.sha256(os.path.normcase(str(workspace)).encode("utf-8")).hexdigest()[:32]
        return self._idempotency_dir / f"{digest}.json"

    def _load_persisted_locked(self, workspace_ref: str) -> None:
        path = self._idempotency_path(workspace_ref)
        if path is None:
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        entries = payload.get("entries") if isinstance(payload, Mapping) else None
        if not isinstance(entries, list):
            return
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            caller_id = entry.get("caller_id")
            request_id = entry.get("request_id")
            result = entry.get("result")
            request_mapping = entry.get("request")
            snapshot = entry.get("snapshot")
            if not isinstance(snapshot, Mapping) or not all(
                isinstance(key, str) and (value is None or isinstance(value, str))
                for key, value in snapshot.items()
            ):
                snapshot = None
            if (
                not isinstance(caller_id, str)
                or not caller_id.strip()
                or not isinstance(request_id, str)
                or not isinstance(result, Mapping)
                or not isinstance(request_mapping, Mapping)
            ):
                continue
            task_mapping = request_mapping.get("task")
            if not isinstance(task_mapping, Mapping):
                continue
            if "allow_test_edits" not in task_mapping or "test_files" not in task_mapping:
                continue
            stored_context = task_mapping.get("context", "")
            if stored_context and not (
                isinstance(stored_context, str) and stored_context.startswith("sha256:")
            ):
                continue
            request_redacted = entry.get("request_redacted")
            fingerprint = entry.get("fingerprint")
            if (
                not isinstance(request_redacted, bool)
                or not isinstance(fingerprint, str)
                or not re.fullmatch(r"[0-9a-f]{64}", fingerprint)
            ):
                continue
            try:
                request = DelegationRequest.from_mapping(request_mapping)
            except (TypeError, ValueError):
                continue
            if (
                request.request_id != request_id
                or request.workspace_ref != workspace_ref
            ):
                continue
            stored_version = entry.get("version")
            version = (
                stored_version
                if isinstance(stored_version, str) and stored_version.strip()
                else os.urandom(16).hex()
            )
            key = (caller_id, workspace_ref, request_id)
            if key not in self._cache:
                sanitized, sanitized_count = redact_persisted_result(result)
                normalized_result = self._normalize_result(sanitized)
                if sanitized_count:
                    normalized_result["redacted_secrets"] += sanitized_count
                record = _CachedResult(
                    fingerprint=fingerprint,
                    completed=Event(),
                    result=normalized_result,
                    request=request,
                    snapshot=dict(snapshot) if snapshot is not None else None,
                    request_redacted=request_redacted,
                    version=version,
                )
                record.completed.set()
                self._cache[key] = record
            else:
                self._cache.move_to_end(key)
        evicted_refs: set[str] = set()
        while len(self._cache) > self._max_cached_results:
            for key, record in self._cache.items():
                if record.completed.is_set():
                    self._cache.pop(key)
                    evicted_refs.add(key[1])
                    break
            else:
                break
        for reference in evicted_refs:
            self._save_persisted_locked(reference)

    def _save_persisted_locked(self, workspace_ref: str) -> None:
        path = self._idempotency_path(workspace_ref)
        if path is None:
            return
        entries = []
        for (caller_id, ref, request_id), record in self._cache.items():
            if (
                ref != workspace_ref
                or not record.completed.is_set()
                or record.result is None
                or record.request is None
            ):
                continue
            # shortcut: for accepted proposals top-level patch/edits stay raw
            # so a restarted service can still apply them; context is hashed,
            # host text/checks are masked (checks that changed set
            # request_redacted so Apply fails closed), nested patch-like fields
            # are masked for every status, and file mode is 0600 best-effort.
            snapshot, checks_redacted = self._request_snapshot(record.request)
            persisted_result, _ = redact_persisted_result(record.result)
            entries.append(
                {
                    "caller_id": caller_id,
                    "request_id": request_id,
                    "fingerprint": record.fingerprint,
                    "request_redacted": bool(checks_redacted or record.request_redacted),
                    "request": snapshot,
                    "result": persisted_result,
                    "snapshot": record.snapshot,
                    "version": record.version,
                }
            )
        temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        try:
            # ponytail: no cross-process lock, last writer wins; add one if two servers share a workspace.
            path.parent.mkdir(parents=True, exist_ok=True)
            temp.write_text(
                json.dumps({"version": 1, "entries": entries}, ensure_ascii=False),
                encoding="utf-8",
            )
            temp.replace(path)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        except (OSError, TypeError, ValueError):
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass

    def _evict_completed_results(self) -> set[str]:
        evicted: set[str] = set()
        while len(self._cache) > self._max_cached_results:
            for key, record in self._cache.items():
                if record.completed.is_set():
                    self._cache.pop(key)
                    evicted.add(key[1])
                    break
            else:
                # Active reservations must keep their idempotency boundary.
                break
        return evicted

    @staticmethod
    def _normalize_result(result: Mapping[str, Any]) -> dict[str, Any]:
        normalized, redacted = redact_result(dict(result))
        if redacted:
            normalized["redacted_secrets"] = int(normalized.get("redacted_secrets", 0)) + redacted
        normalized.setdefault("test_edits", False)
        normalized.setdefault("test_files", [])
        normalized.setdefault("redacted_secrets", 0)
        normalized["applied"] = False
        return normalized

    @staticmethod
    def _request_snapshot(request: DelegationRequest) -> tuple[dict[str, Any], bool]:
        mapping = asdict(request)
        task = dict(mapping["task"])
        context = task.get("context", "")
        task["context"] = (
            "sha256:" + hashlib.sha256(context.encode("utf-8")).hexdigest() if context else ""
        )
        if isinstance(task.get("goal"), str):
            task["goal"] = redact_text(task["goal"])[0]
        checks_redacted = False
        for field in ("constraints", "acceptance", "checks"):
            values = task.get(field) or []
            redacted_values = []
            for item in values:
                if isinstance(item, str):
                    redacted, count = redact_text(item)
                    if field == "checks" and redacted != item:
                        checks_redacted = True
                    redacted_values.append(redacted)
                else:
                    redacted_values.append(item)
            task[field] = redacted_values
        mapping["task"] = task
        return mapping, checks_redacted

    @staticmethod
    def _fingerprint(request: DelegationRequest) -> str:
        # Fingerprint hashes the RAW request so different secrets in the same
        # request_id still produce idempotency_conflict. Older persisted
        # entries without request_redacted/64-hex fingerprint are cache misses.
        raw = json.dumps(
            asdict(request),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _policy_failure(kind: str, message: str) -> dict[str, Any]:
        return {
            "status": "failed",
            "error": {"kind": kind, "message": message},
            "audit": [{"event": "policy_rejected", "kind": kind}],
        }
