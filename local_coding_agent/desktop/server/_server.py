"""Desktop Harness embedded HTTP server with persistent storage and process orchestration."""

from __future__ import annotations

import ipaddress
import json
import os
import secrets
import subprocess
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping

from ...controller._post_apply import files_snapshot
from ...profiles import get_profile
from ...redaction import redact_data
from ...stats import DelegationStats
from ...task import TaskEnvelope
from ...task_queue_store import (
    PersistenceError,
    TaskQueueReadError,
    read_task_records_unlocked,
    task_queue_lock,
    write_json_atomic,
)
from ._handlers import (
    DesktopRequestHandler,
    build_queue_controller,
    detect_relevant_files,
    detect_test_checks,
)
from ._models import (
    DEFAULT_LLAMA_SERVER_ENDPOINT,
    DEFAULT_OLLAMA_ENDPOINT,
    configured_llama_server_endpoint,
    configured_ollama_endpoint,
    llama_server_env_override,
    normalize_endpoint,
    ollama_env_override,
)

# How often the background task worker polls the store for queued records.
_TASK_POLL_INTERVAL = 0.3
# Poll interval while waiting for an abandoned model call to report real completion.
# Expiry is never treated as proof that the call finished or that its slot is free.
_TASK_COMPLETION_WAIT_SECONDS = 120.0
# shortcut: raw patch/checks and file paths stay verbatim in workspace JSON so
# Apply/retry work; transcripts, goals, summaries, errors and check output are masked before save.
_TASK_STORAGE_PRESERVE_KEYS = frozenset(
    {"patch", "checks", "files", "test_files_policy", "snapshot"}
)
_SESSION_STORAGE_PRESERVE_KEYS = frozenset(
    {"patch", "checks", "files", "test_files", "test_files_policy"}
)
_UNSET = object()


def _make_cancel_event() -> threading.Event:
    return threading.Event()


def _redact_storage_record(
    record: Mapping[str, Any], preserve_keys: frozenset[str]
) -> dict[str, Any]:
    cleaned, redacted = redact_data(dict(record), preserve_keys=preserve_keys)
    if not isinstance(cleaned, dict):
        return dict(record)
    if redacted:
        prior = record.get("redacted_secrets", 0)
        base = int(prior) if isinstance(prior, int) and prior > 0 else 0
        cleaned["redacted_secrets"] = base + redacted
    return cleaned


def _sanitize_task_record(record: Mapping[str, Any]) -> dict[str, Any]:
    cleaned = _redact_storage_record(record, _TASK_STORAGE_PRESERVE_KEYS)
    if record.get("goal_redacted") is True or cleaned.get("goal") != record.get("goal"):
        cleaned["goal_redacted"] = True
    if record.get("checks_redacted") is True or cleaned.get("checks") != record.get("checks"):
        cleaned["checks_redacted"] = True
    return cleaned


class DesktopServer:
    """Desktop Harness embedded HTTP server with persistent storage and process orchestration."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        workspace: str | Path = ".",
        default_profile: str = "qwen2.5-coder",
        stats: DelegationStats | None = None,
    ) -> None:
        self.host = host
        self.port = port
        # Hard security boundary: the mutation token is injected into the served
        # HTML, so a non-loopback bind would hand it to every LAN peer.
        self._require_loopback(host)
        self.workspace = str(Path(workspace).resolve())
        self.default_profile = default_profile
        profile_ollama_endpoint = None
        profile_llama_endpoint = None
        try:
            default_profile_obj = get_profile(default_profile)
        except ValueError:
            default_profile_obj = None
        if default_profile_obj is not None:
            if default_profile_obj.provider == "openai":
                profile_llama_endpoint = default_profile_obj.endpoint
            else:
                profile_ollama_endpoint = default_profile_obj.endpoint
        self._ollama_env_override = ollama_env_override() is not None
        self._llama_env_override = llama_server_env_override() is not None
        self._profile_ollama_endpoint = normalize_endpoint(profile_ollama_endpoint, DEFAULT_OLLAMA_ENDPOINT)
        self._profile_llama_endpoint = normalize_endpoint(
            profile_llama_endpoint, DEFAULT_LLAMA_SERVER_ENDPOINT
        )
        self.ollama_endpoint = configured_ollama_endpoint(profile_ollama_endpoint)
        self.llama_server_endpoint = configured_llama_server_endpoint(profile_llama_endpoint)
        self.mutation_token = secrets.token_urlsafe(32)
        self.stats = stats or DelegationStats()
        self.started_at = time.monotonic()
        self.spawned_processes: dict[str, subprocess.Popen[Any]] = {}
        # ponytail: single-slot "last apply" tracking — a second apply overwrites
        # the first, so rollback undoes only the most recent apply, not a full
        # undo stack.
        self.last_applied_files: list[str] = []
        self.last_applied_patch: str = ""
        self.last_applied_session_id: str | None = None
        self.last_applied_baseline: dict[str, tuple[str | None, bytes | None]] | None = None
        self.last_applied_task_id: str | None = None
        self.last_applied_task_version: str | None = None
        self.apply_lock = threading.Lock()
        # ponytail: monotonically-increasing counter drives the hybrid classifier's
        # periodic re-evaluation cadence (classify_mode counter % n_every == 0).
        self.hybrid_counter = 0
        # Context window used when spawning llama-server (-c). Overridable per
        # chat/model-load request; the running server must be relaunched to
        # apply a change, so remember what is currently loaded.
        self.llama_num_ctx = 8192
        self.llama_gguf_path: str | None = None
        self.llama_gguf_label: str | None = None
        # Read back from llama-server /props after launch: what the server
        # actually serves may be clamped to the model's native context length.
        self.llama_effective_ctx: int | None = None
        self.sessions_file = Path(self.workspace) / ".local_agent_sessions.json"
        self.sessions_lock = threading.Lock()
        # Background task queue (R23): persisted proposal-only delegation jobs.
        self.tasks_file = Path(self.workspace) / ".local_agent_tasks.json"
        self._legacy_tasks_checked = False
        self.task_queue_lock = threading.Lock()
        self._task_events: dict[str, threading.Event] = {}
        self._task_stop = threading.Event()
        self._task_thread: threading.Thread | None = None
        # Test seam: when set, the worker builds its controller through
        # controller_factory(profile, workspace, cancel_event=...) -> object
        # with .run(task). When None it mirrors /api/delegate's construction.
        self.controller_factory: Any = None
        self._recover_interrupted_tasks()
        self._httpd = ThreadingHTTPServer((host, port), DesktopRequestHandler)
        self._httpd.desktop_server = self  # type: ignore[attr-defined]
        self._thread: threading.Thread | None = None

    @staticmethod
    def _require_loopback(host: str) -> None:
        candidate = "127.0.0.1" if host == "localhost" else host
        try:
            addr = ipaddress.ip_address(candidate)
        except ValueError as error:
            raise ValueError(f"Desktop server host must be a loopback address, got {host!r}") from error
        if not addr.is_loopback:
            raise ValueError(
                f"Desktop server refuses non-loopback bind ({host}); the UI page embeds "
                "the mutation token and must stay local-only"
            )

    @property
    def actual_port(self) -> int:
        return self._httpd.server_address[1]

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.actual_port}"

    def load_sessions(self) -> list[dict[str, Any]]:
        with self.sessions_lock:
            return self._load_sessions_unlocked()

    def _load_sessions_unlocked(self) -> list[dict[str, Any]]:
        if not self.sessions_file.exists():
            return []
        try:
            data = json.loads(self.sessions_file.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise PersistenceError(f"Cannot read session history without data loss: {error}") from error
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            raise PersistenceError("Session history must be a JSON array of objects")
        return [_redact_storage_record(item, _SESSION_STORAGE_PRESERVE_KEYS) for item in data]

    def sanitize_sessions(self, sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [_redact_storage_record(s, _SESSION_STORAGE_PRESERVE_KEYS) for s in sessions if isinstance(s, dict)]

    def write_sessions(self, sessions: list[dict[str, Any]]) -> None:
        """Atomic session write with storage redaction; callers hold sessions_lock."""
        self._atomic_write_json(self.sessions_file, self.sanitize_sessions(sessions)[:50])

    def save_session(self, session: dict[str, Any]) -> dict[str, Any]:
        stored = _redact_storage_record(session, _SESSION_STORAGE_PRESERVE_KEYS)
        with self.sessions_lock:
            sessions = self._load_sessions_unlocked()
            sessions = [s for s in sessions if s.get("id") != stored.get("id")]
            sessions.insert(0, stored)
            self.write_sessions(sessions)
        return stored

    @staticmethod
    def _atomic_write_json(path: Path, value: Any) -> None:
        write_json_atomic(path, value)

    # ---- Background task queue store (newest first, capped at 100) ----

    def load_tasks(self) -> list[dict[str, Any]]:
        with task_queue_lock(self.tasks_file):
            data = read_task_records_unlocked(self.tasks_file)
            if self._legacy_tasks_checked:
                return data
            sanitized = [_sanitize_task_record(t) for t in data]
            if sanitized != data:
                # Raises PersistenceError on failure; the checked flag stays False so a
                # later read retries the migration instead of returning raw on-disk data.
                self._write_tasks(sanitized)
            else:
                self._legacy_tasks_checked = True
            return sanitized

    def _write_tasks(self, tasks: list[dict[str, Any]]) -> None:
        sanitized = [
            _sanitize_task_record(t) if isinstance(t, Mapping) else t
            for t in tasks[:100]
        ]
        self._atomic_write_json(self.tasks_file, sanitized)
        self._legacy_tasks_checked = True

    def save_task(self, task: dict[str, Any]) -> dict[str, Any]:
        with task_queue_lock(self.tasks_file):
            tasks = [t for t in self.load_tasks() if t.get("id") != task.get("id")]
            tasks.insert(0, task)
            self._write_tasks(tasks)
        return _sanitize_task_record(task)

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        return next((t for t in self.load_tasks() if t.get("id") == task_id), None)

    def update_task(
        self,
        task_id: str,
        *,
        expected_version: Any = _UNSET,
        allowed_statuses: frozenset[str] | None = None,
        add_redacted_secrets: int = 0,
        _detailed: bool = False,
        **fields: Any,
    ) -> Any:
        """Patch a stored record; optional id/version/status guards are atomic.

        With guards the id, version and allowed status are checked and the
        record replaced under one inter-process lock. ``update_task_if`` returns
        the guard outcome; plain callers keep the record-or-None shape.
        """
        with task_queue_lock(self.tasks_file):
            tasks = self.load_tasks()
            for index, record in enumerate(tasks):
                if record.get("id") != task_id:
                    continue
                if expected_version is not _UNSET and record.get("version") != expected_version:
                    return ("version_mismatch", record) if _detailed else None
                if allowed_statuses is not None and record.get("status") not in allowed_statuses:
                    return ("state_mismatch", record) if _detailed else None
                if add_redacted_secrets > 0:
                    prior = record.get("redacted_secrets", 0)
                    base = int(prior) if isinstance(prior, int) and prior > 0 else 0
                    fields["redacted_secrets"] = base + add_redacted_secrets
                record.update(fields)
                tasks[index] = record
                self._write_tasks(tasks)
                updated = _redact_storage_record(record, _TASK_STORAGE_PRESERVE_KEYS)
                return ("updated", updated) if _detailed else updated
            return ("missing", None) if _detailed else None

    def update_task_if(
        self,
        task_id: str,
        *,
        expected_version: Any,
        allowed_statuses: frozenset[str],
        add_redacted_secrets: int = 0,
        **fields: Any,
    ) -> tuple[str, dict[str, Any] | None]:
        """Patch a record only if its id, version and status still match.

        The check and atomic write share one inter-process lock so a concurrent
        replacement card cannot slip in between them. Returns
        ``("updated"|"missing"|"version_mismatch"|"state_mismatch", record)``.
        """
        return self.update_task(
            task_id,
            expected_version=expected_version,
            allowed_statuses=allowed_statuses,
            add_redacted_secrets=add_redacted_secrets,
            _detailed=True,
            **fields,
        )

    def claim_queued_task(self, task_id: str, expected_version: Any) -> str | None:
        """Move a still-matching queued record to running under one lock.

        Returns the version binding this run, or None when the record was
        cancelled or replaced before the worker entered the controller.
        """
        with task_queue_lock(self.tasks_file):
            tasks = self.load_tasks()
            for index, record in enumerate(tasks):
                if record.get("id") != task_id:
                    continue
                if record.get("status") != "queued" or record.get("version") != expected_version:
                    return None
                version = record.get("version")
                if not isinstance(version, str) or not version.strip():
                    version = secrets.token_hex(16)
                record.update(status="running", started_at=time.time(), version=version)
                tasks[index] = record
                self._write_tasks(tasks)
                return version
            return None

    def _recover_interrupted_tasks(self) -> None:
        """Fail records left 'running' by a previous process.

        Queued tasks stay queued and are picked up on start() (persistence
        gives this for free); a running Controller cannot survive its process,
        so its record fails honestly instead of hanging forever.
        """
        with task_queue_lock(self.tasks_file):
            try:
                tasks = self.load_tasks()
            except TaskQueueReadError:
                return  # keep the unreadable file intact; the API reports it explicitly
            stuck = [t for t in tasks if t.get("status") == "running"]
            if not stuck:
                return
            for record in stuck:
                now = time.time()
                record["status"] = "failed"
                record["finished_at"] = now
                record["slot_released_at"] = now
                record["error"] = "server restarted while the task was running"
            self._write_tasks(tasks)

    # ---- Background task worker ----

    def _task_worker_loop(self) -> None:
        """Sequential background executor: one queued task at a time.

        # ponytail: sequential queue — concurrent pool only when batch
        throughput measurably matters. Survives any exception by failing the
        record and continuing. Polls every 0.3s; queued tasks persist across
        restarts, so anything left queued is simply picked up next start().
        """
        while not self._task_stop.wait(_TASK_POLL_INTERVAL):
            try:
                with self.task_queue_lock:
                    queued = [t for t in self.load_tasks() if t.get("status") == "queued"]
                    record = dict(queued[-1]) if queued else None  # newest-first -> last is oldest
            except Exception:
                continue  # storage error: keep polling until the store recovers
            if record is None:
                continue
            try:
                self._execute_task(record)
            except Exception as error:  # never let the worker thread die
                try:
                    with self.task_queue_lock:
                        now = time.time()
                        self.update_task_if(
                            record["id"],
                            expected_version=record.get("version"),
                            allowed_statuses=frozenset({"queued", "running"}),
                            status="failed",
                            finished_at=now,
                            slot_released_at=now,
                            error=str(error),
                        )
                except Exception:
                    pass

    def _execute_task(self, record: dict[str, Any]) -> None:
        """Run one delegated task proposal-only and store the outcome."""
        task_id = record["id"]
        cancel_event = _make_cancel_event()
        completion_event = threading.Event()
        snapshot: dict[str, str | None] | None = None
        proposal_version: str | None = None
        try:
            with self.task_queue_lock:
                proposal_version = self.claim_queued_task(task_id, record.get("version"))
                if proposal_version is None:
                    return  # cancelled or replaced between pick-up and execution
                self._task_events[task_id] = cancel_event
            files = [str(f) for f in (record.get("files") or [])]
            if not files:
                files = detect_relevant_files(self.workspace, record["goal"])
            checks = [str(c) for c in (record.get("checks") or [])]
            if not checks:
                checks = detect_test_checks(self.workspace)
            if not files:
                with self.task_queue_lock:
                    now = time.time()
                    self.update_task_if(
                        task_id,
                        expected_version=proposal_version,
                        allowed_statuses=frozenset({"running"}),
                        status="failed",
                        finished_at=now,
                        slot_released_at=now,
                        error={
                            "kind": "needs_context",
                            "message": "No unambiguous existing file scope was provided for this build task.",
                        },
                    )
                return
            snapshot = files_snapshot(self.workspace, files)
            envelope = TaskEnvelope(
                id=task_id,
                goal=record["goal"],
                files=tuple(files),
                checks=tuple(checks),
                allow_test_edits=record.get("allow_test_edits") is True,
                test_files=tuple(
                    name for name in (record.get("test_files_policy") or []) if isinstance(name, str) and name
                ),
            )
            factory = self.controller_factory or build_queue_controller
            controller = factory(
                record.get("profile") or self.default_profile,
                self.workspace,
                cancel_event=cancel_event,
            )
            try:
                controller.completion_event = completion_event
            except Exception:
                pass
            result = controller.run(envelope) or {}
            if not getattr(controller, "_tracks_completion", False):
                completion_event.set()
            else:
                # A wait timeout is only a poll boundary, not proof the model call ended.
                # Keep the slot until the real completion event fires.
                while not completion_event.wait(timeout=_TASK_COMPLETION_WAIT_SECONDS):
                    continue
            with self.task_queue_lock:
                if cancel_event.is_set():
                    final_status = "cancelled"
                elif result.get("status") == "accepted":
                    final_status = "accepted"
                elif result.get("status") == "rejected":
                    final_status = "rejected"
                else:
                    final_status = "failed"
                error = result.get("error") or None
                # Only failed and rejected tasks get a derived reason; a risk or summary on an accepted task is not an error.
                if not error and final_status in ("failed", "rejected"):
                    risks = result.get("risks")
                    if isinstance(risks, list) and risks:
                        first_risk = risks[0]
                        if isinstance(first_risk, dict) and first_risk.get("message"):
                            error = first_risk.get("message")
                if not error and final_status in ("failed", "rejected"):
                    val_issues = result.get("validation_issues")
                    if isinstance(val_issues, list) and val_issues:
                        error = "; ".join(val_issues)
                if not error and final_status in ("failed", "rejected"):
                    summary = result.get("summary") or ""
                    if summary and summary.strip().lower() != envelope.goal.strip().lower():
                        error = str(summary)
                    else:
                        error = f"Task ended with status {result.get('status', final_status)}"
                now = time.time()
                result_checks = result.get("checks") if isinstance(result.get("checks"), list) else []
                result_test_files = result.get("test_files")
                result_redacted = result.get("redacted_secrets")
                task_fields: dict[str, Any] = {
                    "status": final_status,
                    "finished_at": now,
                    "slot_released_at": now,
                    "files": files,
                    "summary": str(result.get("summary") or ""),
                    "patch": str(result.get("patch") or ""),
                    "checks_results": result_checks,
                    "error": error,
                    "version": proposal_version,
                    "test_edits": result.get("test_edits") is True,
                    "test_files": [
                        str(name) for name in result_test_files if isinstance(name, str) and name
                    ] if isinstance(result_test_files, list) else [],
                    "snapshot": snapshot,
                }
                redacted_increment = (
                    int(result_redacted)
                    if isinstance(result_redacted, int) and result_redacted > 0
                    else 0
                )
                self.update_task_if(
                    task_id,
                    expected_version=proposal_version,
                    allowed_statuses=frozenset({"running"}),
                    add_redacted_secrets=redacted_increment,
                    **task_fields,
                )
        except Exception as error:
            try:
                with self.task_queue_lock:
                    if proposal_version is not None:
                        status = "cancelled" if cancel_event.is_set() else "failed"
                        now = time.time()
                        self.update_task_if(
                            task_id,
                            expected_version=proposal_version,
                            allowed_statuses=frozenset({"running"}),
                            status=status,
                            finished_at=now,
                            slot_released_at=now,
                            error=str(error),
                        )
            except Exception:
                pass
        finally:
            completion_event.set()
            with self.task_queue_lock:
                if self._task_events.get(task_id) is cancel_event:
                    self._task_events.pop(task_id, None)

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="local-agent-desktop-http",
            daemon=True,
        )
        self._thread.start()
        self._task_stop.clear()
        self._task_thread = threading.Thread(
            target=self._task_worker_loop,
            name="local-agent-desktop-tasks",
            daemon=True,
        )
        self._task_thread.start()

    def stop(self) -> None:
        # Wake/join the task worker briefly: a running Controller finishes in
        # its daemon thread (never killed mid-write); queued tasks remain
        # queued on restart via the persisted store.
        self._task_stop.set()
        if self._task_thread is not None:
            self._task_thread.join(timeout=2.0)
            self._task_thread = None

        for name, proc in list(self.spawned_processes.items()):
            try:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, check=False)
                else:
                    proc.terminate()
                    proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self.spawned_processes.clear()

        if self._thread is None:
            return
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=3.0)
        self._thread = None

    def __enter__(self) -> DesktopServer:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.stop()
