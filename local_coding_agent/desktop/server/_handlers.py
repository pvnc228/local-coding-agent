"""HTTP request handler serving the Desktop UI and REST endpoints."""

from __future__ import annotations

import http.client
import hmac
import json
import os
import re
import shutil
import subprocess
import time
import urllib.request
import uuid
from dataclasses import replace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import unquote, urlparse

from ... import help_docs
from ...controller import mediated_apply
from ...controller._post_apply import baseline_restored, files_snapshot, record_baseline, restore_baseline
from ...doctor import remediate_environment
from ...memory import ModelMemoryManager
from ...model_scanner import discover_llama_server_binary, get_live_system_path
from ...ollama_adapter import OllamaError, build_client
from ...profiles import ModelProfile, get_profile, list_profiles
from ...redaction import redact_result
from ...task import TaskEnvelope
from ...task_queue_store import PersistenceError
from ...validators import apply_patch, parse_unified_diff
from ...vram_fit import ContextFit, fit_context, kv_bytes_per_token, read_gguf_ctx_params
from ..ui import render_desktop_html
from ._models import (
    DEFAULT_LLAMA_SERVER_ENDPOINT,
    DEFAULT_OLLAMA_ENDPOINT,
    _classify_backend_error,
    discover_local_ollama_models,
    endpoint_host_port,
    endpoint_with_port,
    find_discovered_gguf,
    normalize_endpoint,
    resolve_model_profile,
    select_available_profile,
)
from ._telemetry import get_nvidia_gpu_telemetry

# Bounded recent-prompt history feeding the hybrid mode router's isolated
# context. Kept module-level (not on server state) so DesktopServer.__init__
# needs no change. Mutations are guarded by server_inst.apply_lock; a deque
# could replace the list if it ever needs to grow past a small bound.
_MAX_RECENT_PROMPTS = 6
_recent_prompts: list[str] = []
_ASSET_DIR = Path(__file__).resolve().parent.parent / "assets"

# Hard resource ceiling for a client-supplied context override. The per-model
# VRAM preflight in _launch_llama_model clamps below this, but the cap keeps a
# hostile/mistyped request from ever reaching llama-server.
_MAX_CTX_OVERRIDE = 262144
_DEFAULT_LLAMA_CTX = 8192
_MAX_REQUEST_BODY_BYTES = 8 * 1024 * 1024
_MAX_BODY_READ_CHUNK = 64 * 1024
_MAX_REJECTED_BODY_DRAIN = 64 * 1024
_REQUEST_BODY_IDLE_TIMEOUT = 2.0
# Default ports come from the backend endpoint constants (single source of truth).
def _default_port_from_endpoint(endpoint: str) -> int:
    port = urlparse(endpoint).port
    if port is None:
        raise ValueError(f"default endpoint must include an explicit port: {endpoint}")
    return port


_DEFAULT_OLLAMA_PORT = _default_port_from_endpoint(DEFAULT_OLLAMA_ENDPOINT)
_DEFAULT_LLAMA_SERVER_PORT = _default_port_from_endpoint(DEFAULT_LLAMA_SERVER_ENDPOINT)


class _RequestBodyError(ValueError):
    """A request body cannot be safely framed or read."""

    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def build_queue_controller(profile_name: str, workspace_str: str, cancel_event: Any = None) -> Any:
    """Build the real Controller for a queued desktop task.

    Mirrors _handle_delegate's construction exactly (resolve_model_profile ->
    build_client -> Controller) and resolves symbols through this module's
    namespace, so tests can monkeypatch ``build_client`` / the Controller
    class with the existing idioms. The background worker passes a
    cooperative cancel Event through to the controller.
    """
    profile = resolve_model_profile(profile_name)
    client = build_client(profile)
    from ...controller import Controller

    return Controller(client, workspace_str, cancel_event=cancel_event)


def _task_backend(profile_name: str) -> str | None:
    """Map a configured profile name to its backend; unknown names stay unknown."""
    try:
        profile = get_profile(profile_name)
    except ValueError:
        return None
    provider = getattr(profile, "provider", None)
    if provider == "openai":
        return "llama_server"
    return str(provider) if provider else None


def _parse_test_edit_policy(
    data: Mapping[str, Any],
) -> tuple[bool, tuple[str, ...], str | None]:
    allow_test_edits = data.get("allow_test_edits", False)
    if type(allow_test_edits) is not bool:
        return False, (), "allow_test_edits must be a boolean"
    test_files = data.get("test_files", [])
    if (
        isinstance(test_files, str)
        or not isinstance(test_files, list)
        or not all(isinstance(name, str) and name.strip() for name in test_files)
    ):
        return False, (), "test_files must be a list of non-empty strings"
    return allow_test_edits, tuple(test_files), None


def _validate_test_files(test_files: tuple[str, ...]) -> str | None:
    if not test_files:
        return None
    try:
        TaskEnvelope._validate_paths(test_files, "task test_file")
    except ValueError as error:
        return str(error)
    return None


def _new_task_record(
    *,
    goal: str,
    files: list[Any],
    checks: list[Any],
    profile_name: str,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "id": f"task-{uuid.uuid4().hex[:12]}",
        "goal": goal.strip(),
        "files": [str(f) for f in files],
        "checks": [str(c) for c in checks],
        "profile": profile_name,
        "backend": _task_backend(profile_name),
        "version": uuid.uuid4().hex,
        "status": "queued",
        "created_at": time.time(),
        "started_at": None,
        "finished_at": None,
        "summary": "",
        "patch": "",
        "checks_results": [],
        "error": "",
        "cancel_requested_at": None,
        "slot_released_at": None,
    }
    if extra:
        record.update(extra)
    return record


def _present_task(
    record: Mapping[str, Any],
    queue_position: int | None = None,
    workspace: str | Path | None = None,
) -> dict[str, Any]:
    """Add observed stage/slot fields without inventing outcomes."""
    presented = dict(record)
    status = str(record.get("status") or "")
    if status == "accepted":
        snapshot = record.get("snapshot")
        if isinstance(snapshot, Mapping) and workspace is not None:
            current = files_snapshot(workspace, snapshot.keys())
            presented["freshness"] = "current" if current == dict(snapshot) else "stale"
        else:
            presented["freshness"] = "unknown"
    started = record.get("started_at") is not None
    cancel_mode = record.get("cancel_mode")
    cancelling = status == "running" and record.get("cancel_requested_at") is not None
    if status == "queued":
        stage, slot = "queued", "waiting"
    elif status == "running":
        stage, slot = ("cancelling" if cancelling else "running"), "held"
    elif status == "accepted":
        has_patch = bool(str(record.get("patch") or "").strip())
        outcome = record.get("outcome")
        if has_patch and outcome == "applied":
            stage = "applied"
        elif has_patch and outcome == "rolled_back":
            stage = "rolled_back"
        elif has_patch and outcome == "unknown":
            stage = "apply_unknown"
        elif has_patch:
            stage = "awaiting_verification"
        else:
            stage = "completed"
        slot = "released" if started else "unknown"
    elif status in ("failed", "rejected"):
        stage, slot = status, ("released" if started else "unknown")
    elif status == "cancelled":
        if cancel_mode == "queued" or not started:
            stage, slot = "cancelled_queued", "not_acquired"
        else:
            stage, slot = "cancelled_running", "released"
    else:
        stage, slot = (status or "unknown"), "unknown"
    presented["stage"] = stage
    presented["slot"] = slot
    presented["cancelling"] = cancelling
    if queue_position is not None:
        presented["queue_position"] = queue_position
    return presented


def _present_task_list(
    tasks: list[Any], workspace: str | Path | None = None
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    records = [t for t in tasks if isinstance(t, Mapping)]
    # Worker takes the oldest queued record first (newest-first store -> reversed).
    queued_ids = [str(t.get("id")) for t in reversed(records) if t.get("status") == "queued" and t.get("id")]
    positions = {task_id: index + 1 for index, task_id in enumerate(queued_ids)}
    running = next((t for t in records if t.get("status") == "running"), None)
    presented = [_present_task(t, positions.get(str(t.get("id"))), workspace) for t in records]
    queue = {
        "running": running.get("id") if running else None,
        "queued": queued_ids,
        "slot": "held" if running else "free",
    }
    return presented, queue


class DesktopRequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler serving the Desktop UI and REST endpoints."""

    @property
    def server_inst(self) -> Any:
        return getattr(self.server, "desktop_server", self.server)

    def _ollama_endpoint(self) -> str:
        return normalize_endpoint(
            getattr(self.server_inst, "ollama_endpoint", None), DEFAULT_OLLAMA_ENDPOINT
        )

    def _llama_server_endpoint(self) -> str:
        return normalize_endpoint(
            getattr(self.server_inst, "llama_server_endpoint", None), DEFAULT_LLAMA_SERVER_ENDPOINT
        )

    def _backend_url(self, backend: str, path: str) -> str:
        base = self._ollama_endpoint() if backend == "ollama" else self._llama_server_endpoint()
        return f"{base}{path}"

    def _effective_profile_endpoint(self, profile: ModelProfile | None) -> str | None:
        if profile is None:
            return None
        provider = getattr(profile, "provider", None)
        if provider == "openai":
            configured = self._llama_server_endpoint()
            profile_endpoint = normalize_endpoint(
                getattr(profile, "endpoint", None), DEFAULT_LLAMA_SERVER_ENDPOINT
            )
            base = normalize_endpoint(
                getattr(self.server_inst, "_profile_llama_endpoint", None),
                DEFAULT_LLAMA_SERVER_ENDPOINT,
            )
            override_active = bool(
                getattr(self.server_inst, "_llama_env_override", False)
                or configured != base
            )
        elif provider == "ollama":
            configured = self._ollama_endpoint()
            profile_endpoint = normalize_endpoint(
                getattr(profile, "endpoint", None), DEFAULT_OLLAMA_ENDPOINT
            )
            base = normalize_endpoint(
                getattr(self.server_inst, "_profile_ollama_endpoint", None),
                DEFAULT_OLLAMA_ENDPOINT,
            )
            override_active = bool(
                getattr(self.server_inst, "_ollama_env_override", False)
                or configured != base
            )
        else:
            return getattr(profile, "endpoint", None)
        return configured if override_active else profile_endpoint

    def _apply_server_endpoint(self, profile: ModelProfile | None) -> ModelProfile | None:
        if profile is None:
            return None
        endpoint = self._effective_profile_endpoint(profile)
        if endpoint and getattr(profile, "endpoint", None) != endpoint:
            return replace(profile, endpoint=endpoint)
        return profile

    def _resolve_profile(self, profile_name: Any) -> ModelProfile | None:
        return self._apply_server_endpoint(resolve_model_profile(profile_name))

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")

        # DNS rebinding: a hostile page can resolve its own name to 127.0.0.1 and read GETs (the /app token too).
        rejection = self._host_rejection_reason()
        if rejection:
            self._send_json({"status": "rejected", "error": rejection}, HTTPStatus.FORBIDDEN)
            return

        if path in {"", "/app", "/index.html"}:
            self._send_response(
                HTTPStatus.OK,
                "text/html; charset=utf-8",
                render_desktop_html(self.server_inst.mutation_token).encode("utf-8"),
            )
        elif path == "/assets/tailwind.css":
            self._send_asset("tailwind.css", "text/css; charset=utf-8")
        elif path == "/assets/lucide.min.js":
            self._send_asset("lucide.min.js", "text/javascript; charset=utf-8")
        elif path in {"/api/status", "/status"}:
            self._handle_status()
        elif path in {"/api/gpu", "/gpu", "/api/gpu/telemetry"}:
            self._handle_gpu_telemetry()
        elif path in {"/api/models", "/models", "/api/profiles"}:
            self._handle_models()
        elif path in {"/api/sessions", "/sessions"}:
            self._handle_sessions()
        elif path in {"/api/tasks", "/tasks"}:
            self._handle_tasks_list()
        elif path in {"/api/workspace/files", "/workspace/files"}:
            self._handle_workspace_files()
        elif path in {"/api/health", "/health"}:
            self._send_json({"status": "ok", "uptime": round(time.monotonic() - self.server_inst.started_at, 2)})
        elif path in {"/api/ui-settings", "/ui-settings"}:
            self._handle_ui_settings_get()
        elif path == "/v1/models":
            self._handle_v1_models()
        elif path == "/api/help":
            self._send_json(help_docs.help_index())
        elif path.startswith("/api/help/"):
            self._handle_help_doc(unquote(path[len("/api/help/"):]))
        else:
            self._send_response(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"404 Not Found\n")

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")

        self._request_body = None
        try:
            content_length = self._parse_content_length()
        except _RequestBodyError as error:
            self._send_request_body_error(error)
            return

        rejection = self._unsafe_mutation_reason(content_length)
        if rejection:
            # Windows may reset a connection when the handler closes it while
            # the client request body is still buffered.  Drain the declared
            # body before returning the intentional 403 so callers receive
            # the rejection instead of a transport-level connection abort.
            # The drain is capped; a connection with unread bytes is closed
            # rather than being reused with an unknown request boundary.
            try:
                self._discard_request_body(content_length)
            except _RequestBodyError as error:
                self._send_request_body_error(error)
                return
            self._send_json(
                {"status": "rejected", "error": rejection},
                HTTPStatus.FORBIDDEN,
            )
            return

        try:
            self._request_body = self._read_request_body(content_length)
        except _RequestBodyError as error:
            self._send_request_body_error(error)
            return

        if path in {"/api/chat", "/chat"}:
            self._handle_chat()
        elif path in {"/api/delegate", "/delegate"}:
            self._handle_delegate()
        elif path in {"/api/tasks", "/tasks", "/api/tasks/submit", "/tasks/submit"}:
            self._handle_tasks_submit()
        elif path in {"/api/tasks/retry", "/tasks/retry"}:
            self._handle_tasks_retry()
        elif path in {"/api/tasks/cancel", "/tasks/cancel"}:
            self._handle_tasks_cancel()
        elif path in {"/api/apply", "/apply"}:
            self._handle_apply()
        elif path in {"/api/rollback", "/rollback"}:
            self._handle_rollback()
        elif path in {"/api/server/start", "/server/start"}:
            self._handle_server_start()
        elif path in {"/api/server/stop", "/server/stop"}:
            self._handle_server_stop()
        elif path in {"/api/model/load", "/model/load"}:
            self._handle_model_load()
        elif path in {"/api/model/unload", "/model/unload"}:
            self._handle_model_unload()
        elif path in {"/api/model/unload_all", "/model/unload_all"}:
            self._handle_model_unload_all()
        elif path in {"/api/doctor/fix", "/doctor/fix"}:
            self._handle_doctor_fix()
        elif path in {"/api/sessions", "/sessions"}:
            self._handle_create_session()
        elif path in {"/api/models/scan", "/models/scan"}:
            self._handle_model_scan()
        elif path == "/v1/chat/completions":
            self._handle_v1_chat_completions()
        elif path in {"/api/models/add_dir", "/models/add_dir"}:
            self._handle_model_add_dir()
        elif path in {"/api/models/remove_dir", "/models/remove_dir"}:
            self._handle_model_remove_dir()
        elif path in {"/api/ui-settings", "/ui-settings"}:
            self._handle_ui_settings_post()
        elif path == "/api/ui-settings/contrast-fix":
            self._handle_ui_settings_contrast_fix()
        else:
            self._send_response(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"404 Not Found\n")

    def _allowed_hosts(self) -> set[str]:
        expected_port = self.server_inst.actual_port
        return {
            f"127.0.0.1:{expected_port}",
            f"localhost:{expected_port}",
            f"[::1]:{expected_port}",
        }

    def _host_rejection_reason(self) -> str:
        if self.headers.get("Host", "").lower() not in self._allowed_hosts():
            return "Host must target this loopback desktop server"
        return ""

    def _unsafe_mutation_reason(self, content_length: int | None = None) -> str:
        """Reject browser-driven loopback CSRF while preserving local CLI use."""
        allowed_hosts = self._allowed_hosts()
        host_rejection = self._host_rejection_reason()
        if host_rejection:
            return host_rejection

        supplied_token = self.headers.get("X-Desktop-Token", "")
        if not hmac.compare_digest(supplied_token, self.server_inst.mutation_token):
            return "Missing or invalid desktop mutation token"

        origin = self.headers.get("Origin")
        if origin:
            parsed = urlparse(origin)
            origin_host = (parsed.netloc or "").lower()
            if parsed.scheme not in {"http", "https"} or origin_host not in allowed_hosts:
                return "Cross-origin desktop API mutations are not allowed"

        if content_length is None:
            content_length = self._parse_content_length()
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_length > 0 and content_type != "application/json":
            return "State-changing request bodies must use application/json"
        return ""

    def _parse_content_length(self) -> int:
        """Parse one bounded Content-Length or reject ambiguous framing."""
        values = None
        get_all = getattr(self.headers, "get_all", None)
        if get_all is not None:
            values = get_all("Content-Length")
        if values is None:
            raw = self.headers.get("Content-Length")
            values = [] if raw is None else [raw]
        if len(values) > 1:
            raise _RequestBodyError(HTTPStatus.BAD_REQUEST, "Exactly one Content-Length header is required")

        transfer_encoding = self.headers.get("Transfer-Encoding", "")
        if transfer_encoding.strip():
            raise _RequestBodyError(
                HTTPStatus.BAD_REQUEST,
                "Transfer-Encoding is unsupported; use a single Content-Length header",
            )
        if not values:
            return 0

        raw = str(values[0]).strip()
        if not raw or not re.fullmatch(r"[0-9]+", raw):
            raise _RequestBodyError(
                HTTPStatus.BAD_REQUEST,
                "Content-Length must be a non-negative decimal integer",
            )
        digits = raw.lstrip("0") or "0"
        maximum = str(_MAX_REQUEST_BODY_BYTES)
        if len(digits) > len(maximum) or (len(digits) == len(maximum) and digits > maximum):
            raise _RequestBodyError(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                f"Request body exceeds the {_MAX_REQUEST_BODY_BYTES}-byte limit",
            )
        return int(digits)

    def _read_request_body(self, length: int, *, retain: bool = True) -> bytes:
        """Read exactly ``length`` bytes with a bounded per-read idle timeout."""
        if length <= 0:
            return b""

        connection = getattr(self, "connection", None)
        original_timeout = None
        if connection is not None:
            original_timeout = connection.gettimeout()
            connection.settimeout(_REQUEST_BODY_IDLE_TIMEOUT)
        chunks: list[bytes] = []
        remaining = length
        try:
            while remaining:
                try:
                    chunk = self.rfile.read(min(remaining, _MAX_BODY_READ_CHUNK))
                except (TimeoutError, OSError) as error:
                    raise _RequestBodyError(
                        HTTPStatus.BAD_REQUEST,
                        "Request body was incomplete or idle before its Content-Length was satisfied",
                    ) from error
                if not chunk:
                    raise _RequestBodyError(
                        HTTPStatus.BAD_REQUEST,
                        "Request body was shorter than its Content-Length",
                    )
                remaining -= len(chunk)
                if retain:
                    chunks.append(chunk)
        finally:
            if connection is not None:
                connection.settimeout(original_timeout)
        return b"".join(chunks) if retain else b""

    def _discard_request_body(self, length: int | None = None) -> None:
        """Drain a bounded rejected body and close if bytes remain unsynchronized."""
        if length is None:
            try:
                length = self._parse_content_length()
            except _RequestBodyError:
                return
        if length <= 0:
            return
        drain_length = min(length, _MAX_REJECTED_BODY_DRAIN)
        if drain_length < length:
            self.close_connection = True
        self._read_request_body(drain_length, retain=False)

    def _read_json_body(self) -> dict[str, Any]:
        body = getattr(self, "_request_body", None)
        if body is None:
            body = self._read_request_body(self._parse_content_length())
        if not body:
            return {}
        try:
            val = json.loads(body.decode("utf-8"))
            return val if isinstance(val, dict) else {}
        except Exception:
            return {}

    def _send_asset(self, filename: str, content_type: str) -> None:
        try:
            body = (_ASSET_DIR / filename).read_bytes()
        except OSError:
            self._send_response(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Asset not found\n")
            return
        self._send_response(HTTPStatus.OK, content_type, body)

    def _handle_help_doc(self, slug: str) -> None:
        # The slug is only a key into the current listing of the packaged docs folder; it never becomes a path.
        doc = help_docs.read_help_doc(slug)
        if doc is None:
            self._send_json({"status": "not_found", "error": "Unknown help document"}, HTTPStatus.NOT_FOUND)
            return
        self._send_json(doc)

    def _handle_status(self) -> None:
        workspace = self.server_inst.workspace
        branch = "main"
        try:
            res = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=workspace,
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                branch = res.stdout.strip()
        except Exception:
            pass

        # Check configured server endpoints with loading / ready distinction
        ollama_endpoint = self._ollama_endpoint()
        llama_endpoint = self._llama_server_endpoint()
        ollama_online, ollama_status = self._probe_server_status(f"{ollama_endpoint}/api/tags")
        llama_online, llama_status = self._probe_server_status(f"{llama_endpoint}/v1/models")

        # 1. First priority: real hardware readings from nvidia-smi.  Missing
        # telemetry is an unknown, never a synthetic 16 GiB "System GPU".
        gpu_telemetry = get_nvidia_gpu_telemetry()
        vram_info = gpu_telemetry or {
            "status": "unavailable",
            "source": "nvidia-smi",
            "error": "GPU telemetry is unavailable on this host",
            "gpu_name": None,
            "used_mb": None,
            "total_mb": None,
            "used_gb": None,
            "total_gb": None,
            "percent": None,
            "utilization_pct": None,
            "temp_c": None,
        }

        # Ollama can confirm loaded-model bytes, but /api/ps is not a GPU
        # capacity source. Keep this partial observation separate from VRAM
        # capacity and percentage fields.
        if not gpu_telemetry and ollama_online:
            try:
                client = build_client(
                    self._apply_server_endpoint(get_profile(self.server_inst.default_profile))
                )
                snap = ModelMemoryManager(client).snapshot()
                if snap.is_supported:
                    vram_info["loaded_models"] = [
                        {
                            "name": model.name,
                            "size_vram": model.size_vram,
                            "size": model.size,
                            "expires_at": model.expires_at,
                        }
                        for model in snap.models
                    ]
                    vram_info["loaded_vram_bytes"] = snap.total_vram_bytes
                    vram_info["loaded_vram_source"] = "ollama:/api/ps"
            except Exception:
                pass

        task_counts = {"queued": 0, "running": 0}
        tasks_error: str | None = None
        try:
            for record in self.server_inst.load_tasks():
                status = record.get("status")
                if status in task_counts:
                    task_counts[status] += 1
        except Exception as error:
            tasks_error = str(error)

        payload = {
            "status": "healthy",
            "uptime_seconds": round(time.monotonic() - self.server_inst.started_at, 2),
            "workspace": str(Path(workspace).resolve()),
            "workspace_name": Path(workspace).resolve().name,
            "git_branch": branch,
            "profile": self.server_inst.default_profile,
            "servers": {
                "ollama": {"online": ollama_online, "status": ollama_status, "endpoint": ollama_endpoint},
                "llama_server": {
                    "online": llama_online,
                    "status": llama_status,
                    "endpoint": llama_endpoint,
                    "requested_ctx": self.server_inst.llama_num_ctx,
                    "effective_ctx": self.server_inst.llama_effective_ctx,
                },
            },
            "vram": vram_info,
            "stats": self.server_inst.stats.snapshot() if self.server_inst.stats else {},
            "tasks": task_counts,
        }
        if tasks_error is not None:
            payload["tasks_error"] = tasks_error
        self._send_json(payload)

    def _handle_gpu_telemetry(self) -> None:
        gpu = get_nvidia_gpu_telemetry()
        if gpu and gpu.get("status") == "ok":
            self._send_json({"status": "ok", "gpu": gpu})
        else:
            self._send_json({
                "status": gpu.get("status", "unavailable") if gpu else "unavailable",
                "message": gpu.get("error", "nvidia-smi telemetry not available on this host") if gpu else "nvidia-smi telemetry not available on this host",
            })

    def _handle_models(self) -> None:
        profiles_data = []
        for name in list_profiles():
            prof = get_profile(name)
            profiles_data.append({
                "name": name,
                "model": prof.model,
                "provider": prof.provider,
                "endpoint": self._effective_profile_endpoint(prof),
                "num_ctx": prof.num_ctx,
                "policy_context_cap": prof.max_context_length,
                "model_context_limit": prof.model_context_limit,
            })

        ollama_endpoint = self._ollama_endpoint()
        llama_endpoint = self._llama_server_endpoint()
        ollama_online, _ = self._probe_server_status(f"{ollama_endpoint}/api/tags")
        ollama_models = discover_local_ollama_models(ollama_endpoint)

        llama_online, _ = self._probe_server_status(f"{llama_endpoint}/v1/models")
        llama_models = self._list_llama_model_ids() if llama_online else []

        from ...model_scanner import get_model_registry
        discovered_ggufs = [m.to_dict() for m in get_model_registry().get_models(auto_scan=True)]

        self._send_json({
            "profiles": profiles_data,
            "active_profile": self.server_inst.default_profile,
            "backends": {
                "ollama": {"online": ollama_online, "endpoint": ollama_endpoint, "models": ollama_models},
                "llama_server": {"online": llama_online, "endpoint": llama_endpoint, "models": llama_models},
                "local_gguf": {"models": discovered_ggufs},
            },
        })

    def _handle_model_scan(self) -> None:
        from ...model_scanner import get_model_registry
        data = self._read_json_body()
        deep = bool(data.get("deep", False))
        registry = get_model_registry()
        models = registry.scan(deep=deep)
        self._send_json({"status": "ok", "total_models": len(models), "models": [m.to_dict() for m in models]})

    def _handle_model_add_dir(self) -> None:
        from ...model_scanner import get_model_registry
        data = self._read_json_body()
        path_val = data.get("path", "").strip()
        if not path_val or not Path(path_val).is_dir():
            self._send_json({"status": "failed", "error": f"Directory does not exist: {path_val}"})
            return
        added = get_model_registry().add_custom_directory(path_val)
        self._send_json({"status": "added" if added else "already_present", "path": path_val})

    def _handle_model_remove_dir(self) -> None:
        from ...model_scanner import get_model_registry
        data = self._read_json_body()
        path_val = data.get("path", "").strip()
        removed = get_model_registry().remove_custom_directory(path_val)
        self._send_json({"status": "removed" if removed else "not_found", "path": path_val})

    def _handle_ui_settings_get(self) -> None:
        from ..settings import load_ui_settings
        settings = load_ui_settings()
        self._send_json(settings)

    def _handle_ui_settings_post(self) -> None:
        from ..settings import update_ui_settings
        try:
            data = self._read_json_body()
        except Exception as error:
            self._send_json({"status": "failed", "error": f"Invalid JSON body: {error}"}, HTTPStatus.BAD_REQUEST)
            return

        settings, err = update_ui_settings(data)
        if err:
            self._send_json({"status": "failed", "error": err}, HTTPStatus.BAD_REQUEST)
            return
        self._send_json({"status": "ok", "settings": settings})

    def _handle_ui_settings_contrast_fix(self) -> None:
        from ..settings import DEFAULT_SETTINGS, suggest_contrast_fix, validate_ui_settings
        try:
            data = self._read_json_body()
        except Exception as error:
            self._send_json({"status": "failed", "error": f"Invalid JSON body: {error}"}, HTTPStatus.BAD_REQUEST)
            return

        variant = data.get("variant") if isinstance(data, dict) else None
        if variant not in ("dark", "light"):
            self._send_json({"status": "failed", "error": "variant must be 'dark' or 'light'"}, HTTPStatus.BAD_REQUEST)
            return
        clean, err = validate_ui_settings({"custom": {variant: data.get("custom", {})}})
        if err:
            self._send_json({"status": "failed", "error": err}, HTTPStatus.BAD_REQUEST)
            return

        colors = {**DEFAULT_SETTINGS["custom"][variant], **clean.get("custom", {}).get(variant, {})}
        fixed = suggest_contrast_fix(variant, colors)
        if fixed is None:
            self._send_json({"status": "failed", "error": "No colour in this palette can meet the contrast thresholds"}, HTTPStatus.BAD_REQUEST)
            return
        self._send_json({"status": "ok", "custom": fixed})

    def _handle_workspace_files(self) -> None:
        workspace = Path(self.server_inst.workspace)
        files = []
        for p in workspace.rglob("*"):
            if p.is_file() and not any(part.startswith(".") or part in ("__pycache__", "venv", ".git", "build", "dist", "node_modules") for part in p.parts):
                rel = str(p.relative_to(workspace).as_posix())
                files.append({
                    "path": rel,
                    "name": p.name,
                    "size_bytes": p.stat().st_size,
                    "is_code": p.suffix in (".py", ".ts", ".js", ".go", ".rs", ".json", ".md"),
                })
        files.sort(key=lambda x: (not x["is_code"], x["path"]))
        self._send_json({"workspace": str(workspace), "files": files[:80]})

    def _handle_sessions(self) -> None:
        try:
            self._send_json({"sessions": self.server_inst.load_sessions()})
        except Exception as error:
            self._send_json({"status": "failed", "sessions": [], "error": str(error)})

    def _handle_create_session(self) -> None:
        data = self._read_json_body()
        session_id = data.get("id") or f"sess-{uuid.uuid4().hex[:12]}"
        session_type = data.get("type", "user")
        title = data.get("title", "New Task Session")
        file_path = data.get("file", "src/main.py")
        patch = data.get("patch", "")
        checks = data.get("checks", [])

        session = {
            "id": session_id,
            "type": session_type,
            "title": title,
            "file": file_path,
            "patch": patch,
            "checks": checks,
            "status": data.get("status", "Active"),
            "evidence_verified": False,
            "time": "Just now",
        }
        for key in (
            "prompt",
            "profile",
            "message",
            "thinking",
            "testResult",
            "plan",
            "test_evidence",
            "files",
            "test_edits",
            "test_files",
            "redacted_secrets",
            "allow_test_edits",
            "test_files_policy",
        ):
            if key in data:
                session[key] = data[key]
        try:
            stored = self.server_inst.save_session(session)
        except Exception as error:
            self._send_json({"status": "failed", "persisted": False, "error": str(error)})
            return
        self._send_json({"status": "created", "persisted": True, "session": stored})

    def _save_chat_session(
        self,
        response: dict[str, Any],
        task_checks: list[str],
        *,
        status: str,
        evidence_verified: bool = False,
    ) -> None:
        prompt = str(response.get("prompt") or "")
        session = {
            "id": response.get("task_id") or f"sess-{uuid.uuid4().hex[:12]}",
            "type": "user",
            "mode": response.get("mode", "chat"),
            "title": prompt[:50] + ("..." if len(prompt) > 50 else ""),
            "prompt": prompt,
            "profile": response.get("profile", self.server_inst.default_profile),
            "file": response.get("file", "workspace"),
            "files": response.get("files") or [],
            "patch": response.get("patch", ""),
            "checks": task_checks,
            "test_evidence": response.get("checks") or [],
            "status": status,
            "evidence_verified": evidence_verified,
            "time": "Just now",
            "message": response.get("message", ""),
            "thinking": response.get("thinking", ""),
            "testResult": response.get("testResult", "NOT RUN"),
        }
        if response.get("plan") is not None:
            session["plan"] = response["plan"]
        if response.get("rejection"):
            session["rejection"] = response["rejection"]
        if response.get("error"):
            session["error"] = response["error"]
        for key in ("test_edits", "test_files", "redacted_secrets", "allow_test_edits", "test_files_policy"):
            if key in response:
                session[key] = response[key]
        if "workspace_state" in response:
            session["workspace_state"] = response["workspace_state"]
        if "rolled_back" in response:
            session["rolled_back"] = response["rolled_back"]
        if "outcome" in response:
            session["outcome"] = response["outcome"]
        try:
            stored = self.server_inst.save_session(session)
            response["persisted"] = True
            if stored.get("redacted_secrets"):
                response["redacted_secrets"] = max(
                    int(response.get("redacted_secrets", 0) or 0),
                    int(stored["redacted_secrets"]),
                )
        except Exception as error:
            response["persisted"] = False
            response["persistence_error"] = str(error)

    def _server_log_file(self, backend: str) -> Path:
        log_dir = Path(self.server_inst.workspace) / ".local_agent" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        return log_dir / f"{backend}.log"

    def _read_log_tail(self, backend: str, n: int = 40) -> str:
        log_file = self._server_log_file(backend)
        if not log_file.exists():
            return ""
        try:
            with open(log_file, "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()
            return "".join(lines[-n:])
        except Exception:
            return ""

    def _wait_for_ready(self, url: str, proc: subprocess.Popen, backend: str, timeout: float = 30.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            online, status = self._probe_server_status(url)
            if online and status == "ready":
                return {"ok": True, "status": "started"}
            if proc.poll() is not None:
                return {
                    "ok": False,
                    "status": "failed",
                    "error": f"Server exited during startup (code {proc.returncode}). Log tail:\n{self._read_log_tail(backend)}",
                }
            time.sleep(0.5)

        if proc.poll() is not None:
            return {
                "ok": False,
                "status": "failed",
                "error": f"Server exited during startup (code {proc.returncode}). Log tail:\n{self._read_log_tail(backend)}",
            }
        return {
            "ok": False,
            "status": "loading",
            "message": "server started but not ready yet",
        }

    def _ollama_env(self, endpoint: str | None = None) -> dict[str, str]:
        env = os.environ.copy()
        host, port = endpoint_host_port(endpoint or self._ollama_endpoint(), _DEFAULT_OLLAMA_PORT)
        host_part = f"[{host}]" if ":" in host else host
        env["OLLAMA_HOST"] = f"{host_part}:{port}"
        return env

    def _handle_server_start(self) -> None:
        data = self._read_json_body()
        backend = data.get("backend", "ollama")
        custom_path = data.get("custom_path")
        model_path = data.get("model_path")

        if backend == "ollama":
            ollama_bin = self._find_ollama_bin()
            if not ollama_bin:
                self._send_json({"status": "failed", "error": "Ollama executable not found. Please install Ollama from ollama.com"})
                return
            try:
                log_handle = open(self._server_log_file("ollama"), "ab")
                proc = subprocess.Popen(
                    [ollama_bin, "serve"],
                    stdout=log_handle,
                    stderr=log_handle,
                    env=self._ollama_env(),
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                log_handle.close()
                self.server_inst.spawned_processes["ollama"] = proc
                result = self._wait_for_ready(self._backend_url("ollama", "/api/tags"), proc, "ollama")
                if result.get("status") == "started":
                    self._send_json({
                        "status": "started",
                        "backend": "ollama",
                        "pid": proc.pid,
                        "endpoint": self._ollama_endpoint(),
                    })
                else:
                    self._send_json(result)
            except Exception as error:
                self._send_json({"status": "failed", "error": f"{error}\nLog tail:\n{self._read_log_tail('ollama')}"})

        elif backend in ("llama_server", "llama.cpp"):
            llama_url = self._backend_url("llama_server", "/v1/models")
            llama_endpoint = self._llama_server_endpoint()
            if self._probe_models_loaded(llama_url):
                self._send_json({
                    "status": "already_running",
                    "backend": "llama_server",
                    "endpoint": llama_endpoint,
                })
                return

            llama_bin = self._find_llama_server_bin(custom_path)
            if not llama_bin:
                self._send_json({
                    "status": "failed",
                    "error": (
                        "llama-server executable not found in system PATH. "
                        "Add your llama-server directory to PATH or set LLAMA_SERVER_PATH."
                    ),
                })
                return

            host, port = endpoint_host_port(llama_endpoint, _DEFAULT_LLAMA_SERVER_PORT)
            self._kill_llama_on_port(port)
            gguf_path = self._find_gguf_model(model_path)
            cmd = [llama_bin, "--host", host, "--port", str(port)]
            if gguf_path:
                alias = Path(gguf_path).stem
                cmd.extend(["-m", gguf_path, "-c", str(self.server_inst.llama_num_ctx), "--alias", alias])
                self.server_inst.llama_gguf_path = gguf_path
                self.server_inst.llama_gguf_label = alias

            try:
                log_handle = open(self._server_log_file("llama_server"), "ab")
                proc = subprocess.Popen(
                    cmd,
                    stdout=log_handle,
                    stderr=log_handle,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                log_handle.close()
                self.server_inst.spawned_processes["llama_server"] = proc
                if gguf_path:
                    result = self._wait_for_model_loaded(proc, "llama_server")
                else:
                    result = self._wait_for_ready(llama_url, proc, "llama_server")
                if result.get("status") == "started":
                    self._send_json({
                        "status": "started",
                        "backend": "llama_server",
                        "pid": proc.pid,
                        "bin": llama_bin,
                        "model": gguf_path or "unspecified",
                        "endpoint": llama_endpoint,
                    })
                else:
                    self._send_json(result)
            except Exception as error:
                self._send_json({"status": "failed", "error": f"{error}\nLog tail:\n{self._read_log_tail('llama_server')}"})
        else:
            self._send_json({"status": "failed", "error": f"Unknown backend: {backend}"})

    def _find_llama_server_bin(self, custom: str | None = None) -> str | None:
        return discover_llama_server_binary(custom)

    def _find_ollama_bin(self) -> str | None:
        live_path = get_live_system_path()
        ollama_bin = shutil.which("ollama", path=live_path) or shutil.which("ollama.exe", path=live_path)
        if not ollama_bin:
            appdata_ollama = Path(os.path.expandvars(r"%LOCALAPPDATA%\Programs\Ollama\ollama.exe"))
            if appdata_ollama.exists():
                ollama_bin = str(appdata_ollama)
        return ollama_bin

    def _ensure_ollama_running(self, endpoint: str | None = None) -> bool:
        """Start ollama serve if offline; return True when the API is reachable."""
        target = normalize_endpoint(endpoint or self._ollama_endpoint(), DEFAULT_OLLAMA_ENDPOINT)
        online, _ = self._probe_server_status(f"{target}/api/tags")
        if online:
            return True
        ollama_bin = self._find_ollama_bin()
        if not ollama_bin:
            return False
        try:
            log_handle = open(self._server_log_file("ollama"), "ab")
            proc = subprocess.Popen(
                [ollama_bin, "serve"],
                stdout=log_handle,
                stderr=log_handle,
                env=self._ollama_env(target),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            log_handle.close()
            self.server_inst.spawned_processes["ollama"] = proc
        except Exception:
            return False
        result = self._wait_for_ready(f"{target}/api/tags", proc, "ollama")
        return result.get("status") == "started"

    def _find_gguf_model(self, custom: str | None = None) -> str | None:
        if custom and custom.strip() and Path(custom.strip()).is_file():
            return str(Path(custom.strip()).resolve())

        env_model = os.environ.get("LLAMA_MODEL_PATH") or os.environ.get("GGUF_MODEL_PATH")
        if env_model and Path(env_model.strip()).is_file():
            return str(Path(env_model.strip()).resolve())

        return None

    def _handle_server_stop(self) -> None:
        data = self._read_json_body()
        backend = data.get("backend", "all")
        stopped = []

        for name in list(self.server_inst.spawned_processes):
            if backend in (name, "all"):
                self._stop_backend(name)
                stopped.append(name)

        self._send_json({"status": "stopped", "backends": stopped})

    def _auto_fit_llama_ctx(self, gguf: dict) -> int | None:
        """Fit llama-server ctx from GGUF metadata + free VRAM for num_ctx=auto.

        Best-effort: never raises; leaves ``llama_num_ctx`` untouched when the
        metadata, exact model size, or VRAM telemetry is unavailable.  A
        numeric context is applied only for an explicit ``fits`` result.
        """
        params = read_gguf_ctx_params(gguf["path"])
        gpu = get_nvidia_gpu_telemetry()
        if not gpu or not isinstance(gpu.get("total_mb"), (int, float)) or not isinstance(gpu.get("used_mb"), (int, float)):
            return None
        total_mb = float(gpu["total_mb"])
        used_mb = float(gpu["used_mb"])
        if total_mb <= 0 or used_mb < 0 or used_mb > total_mb:
            return None
        try:
            weights_bytes = Path(gguf["path"]).stat().st_size
        except (KeyError, OSError, TypeError):
            return None
        kv = (
            kv_bytes_per_token(
                params["n_layers"], params["n_head_kv"], params["head_dim"]
            )
            if params.get("n_layers") and params.get("n_head_kv") and params.get("head_dim")
            else 0
        )
        native = params.get("native_context_length")
        if not native:
            return None
        result = fit_context(
            int((total_mb - used_mb) * 1024 * 1024),
            weights_bytes,
            kv,
            max_ctx=native,
        )
        if result.status == "fits" and result.context is not None:
            return result.context
        return None

    def _handle_model_load(self) -> None:
        data = self._read_json_body()
        model_name = data.get("model") or self.server_inst.default_profile
        requested_ctx = data.get("num_ctx")
        requested_llama_ctx = None
        if requested_ctx is not None and requested_ctx != "auto":
            ctx, ctx_error = self._parse_ctx_override(requested_ctx)
            if ctx_error:
                self._send_json({"status": "failed", "error": ctx_error}, HTTPStatus.BAD_REQUEST)
                return
            requested_llama_ctx = ctx
        try:
            gguf = find_discovered_gguf(model_name)
            if gguf and gguf.get("path"):
                launch_ctx = requested_llama_ctx
                if requested_ctx == "auto":
                    auto_ctx = self._auto_fit_llama_ctx(gguf)
                    # Evaluate auto for the new model.  If fit evidence is
                    # unavailable, use the documented launch default rather
                    # than inheriting a previous model's context.
                    launch_ctx = auto_ctx or _DEFAULT_LLAMA_CTX
                result = self._launch_llama_model(
                    gguf["path"],
                    gguf.get("display_name") or gguf.get("name") or model_name,
                    num_ctx=launch_ctx,
                )
                if result.get("status") == "started":
                    try:
                        warmup = ModelProfile(
                            name=gguf.get("display_name") or model_name,
                            model=gguf.get("display_name") or model_name,
                            provider="openai",
                            endpoint=self._llama_server_endpoint(),
                            num_ctx=self.server_inst.llama_num_ctx,
                        )
                        build_client(warmup).complete("warmup", system="warmup", max_tokens=1)
                    except Exception:
                        pass
                    self._send_json({
                        "status": "loaded",
                        "model": model_name,
                        "backend": "llama_server",
                        "path": gguf["path"],
                        "effective_ctx": self.server_inst.llama_effective_ctx,
                        **({"ctx_warning": result["ctx_warning"]} if result.get("ctx_warning") else {}),
                    })
                else:
                    self._send_json(result)
                return

            prof = self._resolve_profile(model_name)
            client = build_client(prof)
            if prof.provider == "ollama":
                if not self._ensure_ollama_running(prof.endpoint):
                    self._send_json({
                        "status": "failed",
                        "error": f"Ollama ({prof.endpoint}) could not be started. Start it manually or check PATH.",
                    })
                    return
                if hasattr(client, "_request_json"):
                    try:
                        client._request_json("POST", "/api/generate", {"model": prof.model, "prompt": "", "keep_alive": "10m"})
                    except OllamaError as oe:
                        if "not found" in str(oe).lower():
                            base = prof.model.split(":", 1)[0]
                            candidates = [prof.model, f"{base}:latest", base]
                            avail = set()
                            try:
                                for m in client.available_models().get("models", []):
                                    if isinstance(m, dict) and "name" in m:
                                        avail.add(m["name"])
                            except Exception:
                                avail = set(discover_local_ollama_models(prof.endpoint))
                            alt = next((c for c in candidates if c in avail), None)
                            if alt is None:
                                raise
                            client._request_json("POST", "/api/generate", {"model": alt, "prompt": "", "keep_alive": "10m"})
                        else:
                            raise
                else:
                    client.complete("warmup", system="warmup", max_tokens=1)
            elif prof.provider == "openai":
                if hasattr(client, "complete"):
                    client.complete("warmup", system="warmup", max_tokens=1)
                elif hasattr(client, "chat"):
                    client.chat([{"role": "user", "content": "warmup"}])
            else:
                if hasattr(client, "complete"):
                    client.complete("warmup", system="warmup", max_tokens=1)
            self._send_json({"status": "loaded", "model": model_name, "backend": prof.provider})
        except Exception as error:
            kind = _classify_backend_error(error)
            if kind == "offline":
                is_llama = prof.provider == "openai"
                backend_name = (
                    f"llama-server ({prof.endpoint})" if is_llama else f"Ollama ({prof.endpoint})"
                )
                self._send_json({"status": "failed", "error": f"{backend_name} is OFFLINE. Start it in Local Inference Servers."})
            else:
                self._send_json({"status": "failed", "error": str(error)})

    def _launch_llama_model(self, gguf_path: str, model_label: str, num_ctx: int | None = None) -> dict:
        """Launch llama-server with a specific GGUF file (single-model server).

        Uses ``--alias`` so the model id exposed by ``/v1/models`` is the clean
        stem (e.g. ``Ling-3.0-tiny-Q6_K``) rather than the on-disk filename.
        ``-ngl`` is intentionally omitted: forcing ``-ngl 99`` aborts the load
        when free VRAM cannot fit every layer, whereas the default auto-fit
        spills only the overflow to CPU.

        Resource preflight (P1): before stopping the running server, the
        requested context is clamped to what the GGUF geometry + free VRAM
        actually fit, so a typo'd 200k window cannot wedge the machine.
        On a failed relaunch the previous configuration is relaunched once so
        the user keeps a working server.
        """
        previous_ctx = self.server_inst.llama_num_ctx
        previous_path = self.server_inst.llama_gguf_path
        previous_label = self.server_inst.llama_gguf_label
        effective_ctx = num_ctx
        ctx_warning = ""
        if num_ctx is not None:
            requested = max(512, int(num_ctx))
            fit = self._preflight_context_fit(gguf_path)
            if fit.status == "does_not_fit":
                return {
                    "status": "failed",
                    "error": fit.reason or "Requested context cannot fit the verified model and VRAM resources.",
                }
            if fit.status == "fits" and fit.context is not None and fit.context != requested:
                ctx_warning = (
                    f"Requested context {requested} exceeds what free VRAM fits next to "
                    f"the model weights; clamped to {fit.context} tokens."
                )
                effective_ctx = fit.context
        llama_bin = self._find_llama_server_bin(None)
        if not llama_bin:
            return {
                "status": "failed",
                "error": (
                    "llama-server executable not found in PATH. "
                    "Add your llama-server directory to PATH or set LLAMA_SERVER_PATH."
                ),
            }
        llama_host, llama_port = endpoint_host_port(self._llama_server_endpoint(), _DEFAULT_LLAMA_SERVER_PORT)
        if effective_ctx is not None:
            self.server_inst.llama_num_ctx = max(512, int(effective_ctx))
        self._stop_backend("llama_server")
        self._kill_llama_on_port(llama_port)
        cmd = [
            llama_bin, "--host", llama_host, "--port", str(llama_port),
            "-m", gguf_path,
            "-c", str(self.server_inst.llama_num_ctx), "--alias", model_label,
        ]
        try:
            log_handle = open(self._server_log_file("llama_server"), "ab")
            proc = subprocess.Popen(
                cmd,
                stdout=log_handle,
                stderr=log_handle,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            log_handle.close()
            self.server_inst.spawned_processes["llama_server"] = proc
            self.server_inst.llama_gguf_path = gguf_path
            self.server_inst.llama_gguf_label = model_label
            result = self._wait_for_model_loaded(proc, "llama_server")
            if result.get("status") == "started":
                effective = self._read_effective_ctx(port=llama_port)
                self.server_inst.llama_effective_ctx = effective
                if effective is not None and effective != self.server_inst.llama_num_ctx:
                    readback = (
                        f"Requested context {self.server_inst.llama_num_ctx} via -c "
                        f"but llama-server reports n_ctx={effective}; the window was "
                        "likely clamped to the model's native context length."
                    )
                    ctx_warning = f"{ctx_warning} {readback}".strip() if ctx_warning else readback
                result.update({"backend": "llama_server", "pid": proc.pid, "model": model_label})
                if ctx_warning:
                    result["ctx_warning"] = ctx_warning
                return result
            failure = result
        except Exception as error:
            failure = {"status": "failed", "error": f"{error}\nLog tail:\n{self._read_log_tail('llama_server')}"}

        # Relaunch failed: restore the previous working configuration once so
        # the risky reload never leaves the machine without a server.
        self.server_inst.llama_num_ctx = previous_ctx
        self.server_inst.llama_gguf_path = previous_path
        self.server_inst.llama_gguf_label = previous_label
        if previous_path:
            restore = self._launch_llama_model(previous_path, previous_label or Path(previous_path).stem, num_ctx=previous_ctx)
            if restore.get("status") == "started":
                failure["restored"] = f"Previous configuration restored ({Path(previous_path).name}, -c {previous_ctx})."
            else:
                failure["restore_error"] = restore.get("error", "unknown error")
        return failure

    def _preflight_context_fit(self, gguf_path: str) -> ContextFit:
        """Return an explicit fit state before stopping a running backend."""
        try:
            params = read_gguf_ctx_params(gguf_path)
            n_layers = params.get("n_layers")
            n_head_kv = params.get("n_head_kv")
            head_dim = params.get("head_dim")
            if not (n_layers and n_head_kv and head_dim):
                return ContextFit("unknown", reason="GGUF KV-cache geometry is unavailable")
            native = params.get("native_context_length")
            if not native:
                return ContextFit("unknown", reason="GGUF native context length is unavailable")
            gpu = get_nvidia_gpu_telemetry()
            if not gpu or not isinstance(gpu.get("total_mb"), (int, float)) or not isinstance(gpu.get("used_mb"), (int, float)):
                return ContextFit("unknown", reason="GPU VRAM telemetry is unavailable")
            total_mb = float(gpu["total_mb"])
            used_mb = float(gpu["used_mb"])
            if total_mb <= 0 or used_mb < 0 or used_mb > total_mb:
                return ContextFit("unknown", reason="GPU VRAM telemetry is invalid")
            try:
                weights_bytes = Path(gguf_path).stat().st_size
            except OSError:
                return ContextFit("unknown", reason="GGUF weight size is unavailable")
            kv = kv_bytes_per_token(n_layers, n_head_kv, head_dim)
            return fit_context(
                int((total_mb - used_mb) * 1024 * 1024),
                weights_bytes,
                kv,
                max_ctx=native,
            )
        except Exception:
            return ContextFit("unknown", reason="Context fit could not be verified")

    def _preflight_ctx_fit(self, gguf_path: str, requested: int) -> int | None:
        """Backward-compatible numeric view of the explicit fit result."""
        result = self._preflight_context_fit(gguf_path)
        if result.status == "fits" and result.context is not None and requested > result.context:
            return result.context
        return None

    def _wait_for_model_loaded(self, proc: subprocess.Popen, backend: str, timeout: float = 90.0) -> dict:
        """Wait until llama-server actually exposes a loaded model in /v1/models."""
        deadline = time.monotonic() + timeout
        models_url = self._backend_url("llama_server", "/v1/models")
        while time.monotonic() < deadline:
            if self._probe_models_loaded(models_url):
                return {"ok": True, "status": "started"}
            if proc.poll() is not None:
                return {
                    "ok": False,
                    "status": "failed",
                    "error": f"Server exited during startup (code {proc.returncode}). Log tail:\n{self._read_log_tail(backend)}",
                }
            time.sleep(1.0)
        if proc.poll() is not None:
            return {
                "ok": False,
                "status": "failed",
                "error": f"Server exited during startup (code {proc.returncode}). Log tail:\n{self._read_log_tail(backend)}",
            }
        return {"ok": False, "status": "loading", "message": "server started but model not loaded yet"}

    def _probe_models_loaded(self, url: str) -> bool:
        """Return True only when the backend lists at least one loaded model."""
        try:
            req = urllib.request.Request(url)
            with urllib.request.urlopen(req, timeout=0.5) as resp:
                if resp.status != 200:
                    return False
                data = json.loads(resp.read().decode("utf-8"))
        except Exception:
            return False
        models = data.get("data") or data.get("models") or []
        return isinstance(models, list) and len(models) > 0

    def _read_effective_ctx(self, port: int | None = None) -> int | None:
        """Read back the context window llama-server actually serves (/props).

        llama-server may silently clamp ``-c`` to the model's native context
        length, so verify reality instead of trusting the launch flag. Returns
        None when /props is unavailable (older builds, external servers).
        """
        try:
            configured = (
                self._llama_server_endpoint()
                if self is not None
                else DEFAULT_LLAMA_SERVER_ENDPOINT
            )
            base = (
                endpoint_with_port(configured, port)
                if port is not None
                else configured
            )
            req = urllib.request.Request(f"{base}/props")
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                if resp.status != 200:
                    return None
                props = json.loads(resp.read().decode("utf-8"))
            n_ctx = (props.get("default_generation_settings") or {}).get("n_ctx")
            return int(n_ctx) if n_ctx else None
        except Exception:
            return None

    def _list_llama_model_ids(self) -> list[str]:
        """Model ids currently served by llama-server /v1/models ([] if offline)."""
        try:
            req = urllib.request.Request(self._backend_url("llama_server", "/v1/models"))
            with urllib.request.urlopen(req, timeout=0.5) as resp:
                if resp.status != 200:
                    return []
                data = json.loads(resp.read().decode("utf-8"))
            raw_list = data.get("data") or data.get("models") or []
            ids = []
            for m in raw_list:
                if isinstance(m, dict) and "id" in m:
                    ids.append(m["id"])
                elif isinstance(m, dict) and "name" in m:
                    ids.append(m["name"])
            return ids
        except Exception:
            return []

    def _list_ollama_model_tags(self) -> list[str]:
        return discover_local_ollama_models(self._ollama_endpoint())

    def _resolve_v1_target(self, model_id: str) -> tuple[str, int] | None:
        """Map a requested model id to the local backend that serves it.

        Resident llama-server wins when the id matches (or is unspecified);
        exact Ollama tag match otherwise; None means no local backend serves it.
        """
        llama_endpoint = self._llama_server_endpoint()
        if self._probe_server_status(f"{llama_endpoint}/v1/models")[0]:
            llama_ids = self._list_llama_model_ids()
            if not model_id or model_id in llama_ids:
                return endpoint_host_port(llama_endpoint, _DEFAULT_LLAMA_SERVER_PORT)
        if model_id and model_id in self._list_ollama_model_tags():
            return endpoint_host_port(self._ollama_endpoint(), _DEFAULT_OLLAMA_PORT)
        return None

    def _handle_v1_models(self) -> None:
        """OpenAI-compatible catalog: union of both local backends."""
        data = [{"id": mid, "object": "model", "owned_by": "llama-server"} for mid in self._list_llama_model_ids()]
        data.extend({"id": tag, "object": "model", "owned_by": "ollama"} for tag in self._list_ollama_model_tags())
        self._send_json({"object": "list", "data": data})

    def _handle_v1_chat_completions(self) -> None:
        """OpenAI-compatible chat proxy to the active local backend.

        Both Ollama and llama-server already speak OpenAI wire format natively,
        so this is a byte-level router: resolve the model id to a backend and
        stream the upstream response straight back without translation.
        """
        body = getattr(self, "_request_body", None)
        if body is None:
            body = self._read_request_body(self._parse_content_length()) or b"{}"
        try:
            payload = json.loads(body.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            payload = {}
        model_id = str(payload.get("model") or "")
        target = self._resolve_v1_target(model_id)
        if target is None:
            available = sorted(set(self._list_llama_model_ids()) | set(self._list_ollama_model_tags()))
            self._send_json({
                "error": {
                    "message": (
                        f"Model '{model_id or '(unspecified)'}' is not served by any local backend. "
                        f"Available models: {available}. Load one via the Desktop Harness "
                        "(Local Inference Servers panel) and retry."
                    ),
                    "type": "model_not_found",
                    "code": 404,
                }
            }, status=HTTPStatus.NOT_FOUND)
            return
        host, port = target
        try:
            conn = http.client.HTTPConnection(host, port, timeout=600)
            conn.request(
                "POST",
                "/v1/chat/completions",
                body=body,
                headers={"Content-Type": "application/json", "Accept": self.headers.get("Accept", "*/*")},
            )
            upstream = conn.getresponse()
            self.send_response(upstream.status)
            self.send_header("Content-Type", upstream.getheader("Content-Type", "application/json"))
            self.end_headers()
            while True:
                chunk = upstream.read(4096)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
            conn.close()
        except Exception as error:
            # Headers may already be on the wire mid-stream; then the client
            # just sees a truncated body — nothing sane left to send.
            try:
                self._send_json({
                    "error": {
                        "message": f"Upstream {host}:{port} failed: {error}",
                        "type": "upstream_error",
                        "code": 502,
                    }
                }, status=HTTPStatus.BAD_GATEWAY)
            except Exception:
                pass

    def _find_pid_on_port(self, port: int) -> int | None:
        if os.name == "nt":
            try:
                out = subprocess.run(
                    ["netstat", "-ano", "-p", "tcp"],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=5,
                ).stdout
                for line in out.splitlines():
                    parts = line.split()
                    if len(parts) >= 5 and f":{port}" in parts[1] and parts[3].upper() == "LISTENING":
                        try:
                            return int(parts[4])
                        except ValueError:
                            continue
            except Exception:
                pass
        else:
            try:
                out = subprocess.run(
                    ["lsof", "-ti", f":{port}"],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=5,
                ).stdout
                pid = out.strip().splitlines()[0] if out.strip() else ""
                if pid.isdigit():
                    return int(pid)
            except Exception:
                pass
        return None

    def _looks_like_llama(self, pid: int) -> bool:
        if os.name == "nt":
            try:
                out = subprocess.run(
                    ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=5,
                ).stdout
                return "llama" in out.lower()
            except Exception:
                return False
        return True

    def _kill_llama_on_port(self, port: int) -> None:
        """Stop only a backend owned by this server instance.

        A port lookup cannot prove process ownership: another listener may
        share a name, expose a similar port (for example ``:80801``), or be a
        user's independently managed llama-server.  The registered Popen
        handle is the only trustworthy ownership evidence, and normal launch
        cleanup already removes that handle before this compatibility hook is
        reached.  External listeners are therefore left untouched; the next
        bind reports the real conflict to the caller.
        """
        del port  # retained for callers of the old compatibility seam
        for name, proc in list(self.server_inst.spawned_processes.items()):
            if name == "llama_server" and proc is not None:
                self._stop_backend(name)

    def _stop_backend(self, name: str) -> None:
        proc = self.server_inst.spawned_processes.pop(name, None)
        if proc is None:
            return
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                    check=False,
                )
            else:
                proc.terminate()
                proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _handle_model_unload(self) -> None:
        data = self._read_json_body()
        model_name = data.get("model")
        if not model_name:
            self._send_json({"status": "failed", "error": "model name required"})
            return
        try:
            client = build_client(self._resolve_profile(self.server_inst.default_profile))
            manager = ModelMemoryManager(client)
            snap = manager.unload_model(model_name)
            self._send_json({"status": "unloaded", "model": model_name, "remaining": [m.name for m in snap.models]})
        except Exception as error:
            self._send_json({"status": "failed", "error": str(error)})

    def _handle_model_unload_all(self) -> None:
        try:
            client = build_client(self._resolve_profile(self.server_inst.default_profile))
            manager = ModelMemoryManager(client)
            snap = manager.unload_all()
            stopped = []
            for name in list(self.server_inst.spawned_processes):
                if name == "llama_server":
                    self._stop_backend(name)
                    stopped.append(name)
            self.server_inst.llama_effective_ctx = None
            self.server_inst.llama_gguf_path = None
            self.server_inst.llama_gguf_label = None
            self._send_json({
                "status": "unloaded_all",
                "remaining_bytes": snap.total_vram_bytes,
                "stopped": stopped,
            })
        except Exception as error:
            self._send_json({"status": "failed", "error": str(error)})

    @staticmethod
    def _parse_ctx_override(requested_ctx: Any) -> tuple[int | None, str | None]:
        if requested_ctx is None:
            return None, None
        if isinstance(requested_ctx, bool):
            return None, "Context override must be an integer of at least 512 tokens"
        try:
            ctx = int(requested_ctx)
        except (TypeError, ValueError):
            return None, "Context override must be an integer of at least 512 tokens"
        if isinstance(requested_ctx, float) and not requested_ctx.is_integer():
            return None, "Context override must be an integer of at least 512 tokens"
        if ctx < 512:
            return None, "Context override must be at least 512 tokens"
        if ctx > _MAX_CTX_OVERRIDE:
            return None, (
                f"Context override {ctx} is too large; the hard resource cap is "
                f"{_MAX_CTX_OVERRIDE} tokens"
            )
        return ctx, None

    def _apply_ctx_override(self, profile: ModelProfile, requested_ctx: Any) -> tuple[ModelProfile, str | None]:
        """Clamp and apply a per-request context-window override.

        Returns (profile, relaunch_error). For openai-provider (llama-server)
        profiles the context window is fixed at server launch (``-c``), so a
        changed value triggers a relaunch of the remembered GGUF; when the
        server was started externally the caller gets a prescriptive error.
        """
        ctx, error = self._parse_ctx_override(requested_ctx)
        if error:
            return profile, error
        if ctx is None:
            return profile, None
        # Static profile values are policy recommendations, not proof of the
        # installed model's runtime limit.  Clamp only to a verified limit.
        max_len = getattr(profile, "model_context_limit", None)
        if max_len and ctx > max_len:
            ctx = int(max_len)
        profile = replace(profile, num_ctx=ctx)
        if profile.provider != "openai":
            return profile, None  # Ollama receives options.num_ctx per request
        if self.server_inst.llama_num_ctx == ctx:
            return profile, None
        gguf_path = self.server_inst.llama_gguf_path
        if not gguf_path:
            return profile, (
                f"llama-server is running with -c {self.server_inst.llama_num_ctx}. "
                f"To use a {ctx}-token context window, reload the model from the "
                "model panel (Load into VRAM) with the Context Override set."
            )
        label = self.server_inst.llama_gguf_label or Path(gguf_path).stem
        result = self._launch_llama_model(gguf_path, label, num_ctx=ctx)
        if result.get("status") != "started":
            error = (
                f"llama-server relaunch with -c {ctx} failed: {result.get('error', 'unknown error')}"
            )
            if result.get("restored"):
                error += f" {result['restored']}"
            elif result.get("restore_error"):
                error += f" Automatic restore of the previous configuration also failed: {result['restore_error']}"
            return profile, error
        return profile, None

    def _handle_chat(self) -> None:
        data = self._read_json_body()
        prompt = str(data.get("prompt", "")).strip()
        raw_profile = data.get("profile")
        if raw_profile is not None and not isinstance(raw_profile, str):
            self._send_json({"status": "failed", "error": "profile must be a string"})
            return
        if raw_profile is None or not raw_profile.strip():
            # Only an omitted profile falls back to an available local model;
            # an explicit profile name must stay exact and deterministic.
            profile_name = select_available_profile(self.server_inst.default_profile)
        else:
            profile_name = raw_profile.strip()
        allow_test_edits, task_test_files, policy_error = _parse_test_edit_policy(data)
        if policy_error:
            self._send_json({"status": "failed", "error": policy_error})
            return
        path_error = _validate_test_files(task_test_files)
        if path_error:
            self._send_json({"status": "failed", "error": path_error})
            return
        files = data.get("files") or []
        checks = data.get("checks") or []
        requested_ctx = data.get("num_ctx")

        if not prompt:
            self._send_json({"status": "failed", "error": "Prompt cannot be empty"})
            return
        _, ctx_error = self._parse_ctx_override(requested_ctx)
        if ctx_error:
            self._send_json({"status": "failed", "error": ctx_error}, HTTPStatus.BAD_REQUEST)
            return

        from ...mode_router import MODES, classify_fast, classify_mode

        # Resolve the user-selected interaction mode. Invalid / missing falls
        # back to "hybrid" (auto-classify to chat/build/plan).
        raw_mode = data.get("mode")
        mode = raw_mode if raw_mode in MODES else "hybrid"
        # `mode` is reclassified for Auto below; the info branch keys off what the user picked.
        selected_mode = mode
        if mode == "hybrid":
            # Keep a bounded recent-prompt history for the router's isolated context.
            with self.server_inst.apply_lock:
                _recent_prompts.append(prompt)
                del _recent_prompts[:-_MAX_RECENT_PROMPTS]
                recent_snapshot = list(_recent_prompts)
            router = None
            try:
                from ...mode_router import build_mode_router

                # Small default profile in the isolated context, never the main profile.
                router = build_mode_router()
            except Exception:
                router = None  # ponytail: deterministic fallback, never break chat
            mode = classify_mode(
                prompt,
                current_mode=None,
                router=router,
                n_every=3,
                counter=self.server_inst.hybrid_counter,
                recent_prompts=recent_snapshot,
            )
            with self.server_inst.apply_lock:
                self.server_inst.hybrid_counter += 1

        workspace = self.server_inst.workspace
        # Scope discovery is for mutation/build work.  Chat and small-talk do
        # not need a repository scan, and an informational request without an
        # explicit file must ask for context rather than guess one.
        if not files and mode == "plan":
            files = detect_plan_candidates(workspace)
        elif not files and (mode != "chat" or re.search(r"[\w./\\-]+\.\w{1,5}", prompt)):
            files = detect_relevant_files(workspace, prompt)
        if not checks and mode == "build":
            checks = detect_test_checks(workspace)
        if mode == "build" and not files:
            self._send_json({
                "status": "needs_context",
                "mode": "build",
                "message": "Name an existing file or provide an explicit scope before requesting a build change.",
                "files": [],
            })
            return

        # ponytail: uuid suffix — int(time.time()) collided when two chats
        # landed in the same second and silently overwrote History.
        task_id = f"task-{uuid.uuid4().hex[:12]}"

        # Read-only planning for plan mode — never produces a patch, always
        # returns a PlanArtifact. Failures degrade to an empty plan, never raise.
        if mode == "plan":
            try:
                from ...plan_mode import PlanArtifact
                from ...controller import Controller
                profile = self._resolve_profile(profile_name)
                profile, ctx_error = self._apply_ctx_override(profile, requested_ctx)
                if ctx_error:
                    self._send_json({"status": "failed", "error": ctx_error})
                    return
                client = build_client(profile)
                task = TaskEnvelope(
                    id=task_id,
                    goal=prompt,
                    files=tuple(files),
                    checks=tuple(checks),
                    allow_test_edits=allow_test_edits,
                    test_files=task_test_files,
                )
                # Read-only enforcement at the tool-policy layer: block the two
                # tools that mutate the workspace so plan mode cannot patch.
                controller = Controller(
                    client, workspace,
                    blocked_tools={"propose_patch", "run_tests"},
                )
                result = controller.run(task, apply=False)

                if result.get("status") in ("failed", "rejected") or result.get("error"):
                    err = result.get("error")
                    err_msg = (err.get("message") if isinstance(err, dict) else str(err)) if err else (result.get("summary") or "Model could not produce a plan")
                    response = {
                        "status": "failed",
                        "mode": "plan",
                        "task_id": task_id,
                        "prompt": prompt,
                        "profile": profile_name,
                        "plan": None,
                        "file": "workspace",
                        "files": list(files),
                        "patch": "",
                        "thinking": f"Plan mode failed: {err_msg}",
                        "testResult": "FAILED",
                        "checks": [],
                        "message": f"Plan generation failed: {err_msg}",
                        "error": err_msg,
                    }
                    self._save_chat_session(response, [], status="Plan failed", evidence_verified=False)
                    self._send_json(response)
                    return

                summary = result.get("summary") or ""
                steps = [summary] if summary else []
                risks = result.get("risks") or []
                files_to_modify = list(files)
                plan = PlanArtifact(
                    goal=prompt,
                    steps=[str(s) for s in steps],
                    risks=[str(r) if isinstance(r, str) else str(r.get("message", "")) for r in risks],
                    files_to_modify=[str(f) for f in files_to_modify],
                )
                plan_dict = plan.to_dict()
                message = summary or f"Plan generated for '{prompt}'."
                response = {
                    "status": "completed",
                    "mode": "plan",
                    "task_id": task_id,
                    "prompt": prompt,
                    "profile": profile_name,
                    "plan": plan_dict,
                    "file": "workspace",
                    "files": list(files),
                    "patch": "",
                    "thinking": "Plan mode: read-only exploration produced a plan.",
                    "testResult": "READY",
                    "checks": [],
                    "message": message,
                }
                self._save_chat_session(response, [], status="Planned")
                self._send_json(response)
                return
            except Exception as error:
                response = {
                    "status": "failed",
                    "mode": "plan",
                    "task_id": task_id,
                    "prompt": prompt,
                    "profile": profile_name,
                    "plan": None,
                    "file": "workspace",
                    "files": list(files),
                    "patch": "",
                    "thinking": f"Plan mode failed: {error}",
                    "testResult": "FAILED",
                    "checks": [],
                    "message": f"Could not generate a detailed plan: {error}",
                    "error": str(error),
                }
                self._save_chat_session(response, [], status="Plan failed", evidence_verified=False)
                self._send_json(response)
                return

        # Friendly conversational / small-talk handling. The Controller tool-loop
        # demands structured JSON that small models can't reliably emit for
        # non-coding prompts, so route small talk to a plain completion.
        greetings = {"hi", "hello", "hey", "привет", "здравствуйте", "yo", "sup", "help", "test", "ok", "thanks", "спасибо"}
        greeting_phrases = ("how are you", "what's up", "whats up", "wassup", "how are u")
        lowered = prompt.lower().strip("!.,? ")
        tokens = lowered.split()
        is_small_talk = (
            lowered in greetings
            or any(phrase in lowered for phrase in greeting_phrases)
            or (len(tokens) <= 4 and any(tok.strip("!.,?") in greetings for tok in tokens))
        )
        if is_small_talk:
            try:
                profile = self._resolve_profile(profile_name)
                profile, ctx_error = self._apply_ctx_override(profile, requested_ctx)
                if ctx_error:
                    self._send_json({"status": "failed", "error": ctx_error})
                    return
                client = build_client(profile)
                resp = client.chat([
                    {"role": "system", "content": "You are a concise local coding assistant."},
                    {"role": "user", "content": prompt},
                ])
                reply = (resp.get("message") or {}).get("content")
            except Exception as error:
                self._send_offline_or_error(error, profile_name)
                return
            response = {
                "status": "completed",
                "mode": mode,
                "task_id": task_id,
                "prompt": prompt,
                "profile": profile_name,
                "file": "workspace",
                "patch": "",
                "thinking": "Conversational intent detected.",
                "testResult": "READY",
                "checks": [],
                "message": reply or (
                    f"Hello! Connected to `{profile_name}`. "
                    "Please give me a specific coding task, bug fix, or refactoring goal "
                    "(e.g. 'Fix off-by-one in sliding window' or 'Write unit tests for tax logic')."
                ),
            }
            self._save_chat_session(response, [], status="Answered")
            self._send_json(response)
            return

        # Informational / Code Inquiry Handling (e.g. "read main.py and tell me what it does",
        # "explain foo", "can u tell me what main.py does?"). Runs in Chat and Hybrid modes;
        # in explicit Build mode, the user requested patch generation so it always goes to
        # the controller.
        if selected_mode in ("chat", "hybrid") and classify_fast(prompt) == "chat" and files:
            try:
                profile = self._resolve_profile(profile_name)
                profile, ctx_error = self._apply_ctx_override(profile, requested_ctx)
                if ctx_error:
                    self._send_json({"status": "failed", "error": ctx_error})
                    return
                if profile.num_predict < 2048:
                    profile = replace(profile, num_predict=2048)
                client = build_client(profile)
                if not files:
                    self._send_json({
                        "status": "needs_context",
                        "mode": "chat",
                        "message": "Please name the file or provide its path so I can answer from repository evidence.",
                        "file": None,
                    })
                    return
                target_file = files[0]
                # Strict Scope Boundary (server-enforced, mirrors apply): normalize
                # and verify the resolved path stays inside the workspace before
                # reading. An absolute path or `../` escapes the workspace -> skip.
                # Up to 3 allowlisted files are injected: "what component does X"
                # usually spans more than one file and a single-file context makes
                # the model answer "I don't have access".
                workspace_root = Path(workspace).resolve()
                snippets: list[str] = []
                for candidate_file in (files[:3] or ["src/main.py"]):
                    try:
                        resolved = (workspace_root / candidate_file).resolve()
                        if resolved.is_relative_to(workspace_root) and resolved.is_file():
                            body = resolved.read_text(encoding="utf-8", errors="replace")[:6000]
                            snippets.append(f"--- {candidate_file} ---\n{body}")
                    except Exception:
                        continue
                content_snippet = "\n\n".join(snippets)

                messages = [
                    {"role": "system", "content": f"You are a helpful coding assistant answering a question about this workspace. Relevant files: {', '.join(files[:3]) or target_file}\n\n{content_snippet}"},
                    {"role": "user", "content": prompt},
                ]
                resp = client.chat(messages)
                msg_content = (resp.get("message") or {}).get("content") or "No response received."

                response = {
                    "status": "completed",
                    "mode": mode,
                    "task_id": task_id,
                    "prompt": prompt,
                    "profile": profile_name,
                    "file": target_file,
                    "patch": "",
                    "thinking": f"Read context from {target_file} and formulated code explanation.",
                    "testResult": "READY",
                    "checks": [],
                    "message": msg_content,
                }
                self._save_chat_session(response, checks, status="Answered")
                self._send_json(response)
                return
            except Exception as error:
                self._send_offline_or_error(error, profile_name)
                return

        # Plain conversational completion for chat mode — never runs the
        # Controller. Reached only for chat-mode prompts that are neither
        # small talk nor questions (opinions, jokes, ...); questions above
        # already got the file-aware answer.
        if mode == "chat":
            try:
                profile = self._resolve_profile(profile_name)
                profile, ctx_error = self._apply_ctx_override(profile, requested_ctx)
                if ctx_error:
                    self._send_json({"status": "failed", "error": ctx_error}, HTTPStatus.BAD_REQUEST)
                    return
                client = build_client(profile)
                resp = client.chat([
                    {"role": "system", "content": "You are a concise local coding assistant."},
                    {"role": "user", "content": prompt},
                ])
                reply = (resp.get("message") or {}).get("content")
            except Exception as error:
                self._send_offline_or_error(error, profile_name)
                return
            response = {
                "status": "completed",
                "mode": "chat",
                "task_id": task_id,
                "prompt": prompt,
                "profile": profile_name,
                "file": "workspace",
                "patch": "",
                "thinking": "Conversational intent detected.",
                "testResult": "READY",
                "checks": [],
                "message": reply or (
                    f"Hello! Connected to `{profile_name}`. "
                    "Please give me a specific coding task, bug fix, or refactoring goal "
                    "(e.g. 'Fix off-by-one in sliding window' or 'Write unit tests for tax logic')."
                ),
            }
            self._save_chat_session(response, [], status="Answered")
            self._send_json(response)
            return

        try:
            task = TaskEnvelope(
                id=task_id,
                goal=prompt,
                files=tuple(files),
                checks=tuple(checks),
                allow_test_edits=allow_test_edits,
                test_files=task_test_files,
            )
        except ValueError as task_error:
            self._send_json({"status": "failed", "error": f"Invalid task: {task_error}"})
            return

        try:
            from ...controller import Controller
            profile = self._resolve_profile(profile_name)
            profile, ctx_error = self._apply_ctx_override(profile, requested_ctx)
            if ctx_error:
                self._send_json({"status": "failed", "error": ctx_error})
                return
            client = build_client(profile)
            controller = Controller(client, workspace)
            result = controller.run(task, apply=False)

            patch_content = result.get("patch", "")
            target_file = files[0] if files else "src/main.py"
            check_evidence = result.get("checks") if isinstance(result.get("checks"), list) else []
            evidence_verified = bool(check_evidence) and all(
                isinstance(item, dict) and item.get("passed") is True
                for item in check_evidence
            )

            summary = result.get("summary") or ""
            # The controller's default summary is the goal itself, which is not a reason.
            summary_reason = "" if summary.strip().lower() == prompt.strip().lower() else summary
            error = result.get("error")
            err_kind = error.get("kind") if isinstance(error, dict) else None
            err_message = (error.get("message") or err_kind or "") if isinstance(error, dict) else str(error or "")
            if err_kind == "duplicate_tool_call":
                friendly = "The model got stuck repeating the same step. Try a simpler single-step task, or a larger model."
            elif err_kind == "context_overflow":
                friendly = err_message or summary_reason or "The request does not fit the model context. Try a shorter request or a larger context."
            elif err_kind == "retry_budget_exhausted":
                friendly = "The model couldn't produce a valid result after several attempts. Simplify the request or switch to a larger model."
            elif not patch_content and mode == "build":
                friendly = err_message or "The model returned no patch. Try a larger model or a narrower instruction."
            elif result.get("status") == "failed":
                friendly = f"The task could not be completed: {summary_reason}" if summary_reason else "The task could not be completed."
            else:
                friendly = summary

            rejection_reason = None
            if not patch_content and mode == "build":
                test_res = "REJECTED"
                rejection_reason = err_message or friendly
            elif evidence_verified:
                test_res = "PASSED"
            elif result.get("status") == "accepted":
                test_res = "NOT RUN"
            elif result.get("status") == "rejected":
                test_res = "REJECTED"
            else:
                test_res = "FAILED"

            if not rejection_reason:
                err_obj = result.get("error")
                if isinstance(err_obj, dict):
                    rejection_reason = err_obj.get("message") or err_obj.get("kind")
                elif isinstance(err_obj, str):
                    rejection_reason = err_obj

            result_test_files = result.get("test_files")
            response = {
                "status": result.get("status", "completed"),
                "mode": mode,
                "task_id": task_id,
                "prompt": prompt,
                "profile": profile_name,
                "file": target_file,
                "files": list(files),
                "patch": patch_content,
                "thinking": friendly or "AST context compacted, generated candidate patch, ran external tests.",
                "testResult": test_res,
                "checks": check_evidence,
                "message": friendly or f"Task processed for '{prompt}'.",
                "test_edits": result.get("test_edits") is True,
                "test_files": (
                    [str(name) for name in result_test_files if isinstance(name, str) and name]
                    if isinstance(result_test_files, list)
                    else []
                ),
                "redacted_secrets": (
                    int(result.get("redacted_secrets") or 0)
                    if isinstance(result.get("redacted_secrets"), int)
                    else 0
                ),
                "allow_test_edits": allow_test_edits,
                "test_files_policy": list(task_test_files),
            }
            if rejection_reason:
                response["rejection"] = rejection_reason

            self._save_chat_session(
                response,
                checks,
                status="Verified" if evidence_verified else ("Rejected" if test_res == "REJECTED" else "Needs Review"),
                evidence_verified=evidence_verified,
            )
            self._send_json(response)
        except Exception as error:
            kind = _classify_backend_error(error)
            if kind == "offline":
                is_llama = profile.provider == "openai"
                endpoint = profile.endpoint
                server_name = f"llama-server ({endpoint})" if is_llama else f"Ollama ({endpoint})"
                prescript = f"Local backend server ({server_name}) is currently OFFLINE. Click 'Load model and start' or launch your local engine."
                self._send_json({"status": "failed", "error": prescript, "offline_server": "llama_server" if is_llama else "ollama"})
            else:
                self._send_json({"status": "failed", "error": str(error)})

    def _handle_delegate(self) -> None:
        data = self._read_json_body()
        raw_task = data.get("task", {})
        profile_name = data.get("profile", self.server_inst.default_profile)
        apply_flag = bool(data.get("apply", False))

        try:
            from ...controller import Controller
            task = TaskEnvelope.from_mapping(raw_task)
            profile = self._resolve_profile(profile_name)
            client = build_client(profile)
            controller = Controller(client, self.server_inst.workspace)
            result = controller.run(task, apply=apply_flag)
            self._send_json(result)
        except Exception as error:
            self._send_json({"status": "failed", "error": str(error)})

    def _handle_tasks_submit(self) -> None:
        data = self._read_json_body()
        server = self.server_inst
        goal = data.get("goal")
        if not isinstance(goal, str) or not goal.strip():
            self._send_json({"status": "failed", "error": "goal is required"})
            return
        files = data.get("files") or []
        checks = data.get("checks") or []
        if not isinstance(files, list) or not all(isinstance(f, str) and f for f in files):
            self._send_json({"status": "failed", "error": "files must be a list of non-empty strings"})
            return
        if not isinstance(checks, list) or not all(isinstance(c, str) and c for c in checks):
            self._send_json({"status": "failed", "error": "checks must be a list of non-empty strings"})
            return
        profile_name = str(data.get("profile") or server.default_profile)
        allow_test_edits, task_test_files, policy_error = _parse_test_edit_policy(data)
        if policy_error:
            self._send_json({"status": "failed", "error": policy_error})
            return
        path_error = _validate_test_files(task_test_files)
        if path_error:
            self._send_json({"status": "failed", "error": path_error})
            return
        record = _new_task_record(
            goal=goal,
            files=files,
            checks=checks,
            profile_name=profile_name,
            extra={
                "allow_test_edits": allow_test_edits,
                "test_files_policy": list(task_test_files),
            },
        )
        try:
            with server.task_queue_lock:
                stored = server.save_task(record)
        except Exception as error:
            self._send_json({"status": "failed", "error": f"Cannot persist task: {error}"})
            return
        self._send_json({"status": "queued", "task": _present_task(stored)})

    def _handle_tasks_list(self) -> None:
        try:
            with self.server_inst.task_queue_lock:
                tasks = self.server_inst.load_tasks()
        except Exception as error:
            self._send_json({"status": "failed", "error": str(error)})
            return
        presented, queue = _present_task_list(tasks, self.server_inst.workspace)
        self._send_json({"tasks": presented, "queue": queue})

    def _handle_tasks_cancel(self) -> None:
        data = self._read_json_body()
        task_id = str(data.get("id") or "")
        server = self.server_inst
        response: dict[str, Any]
        try:
            with server.task_queue_lock:
                record = server.get_task(task_id)
                if record is None:
                    response = {"status": "failed", "error": f"Unknown task id: {task_id}"}
                else:
                    status = record.get("status")
                    now = time.time()
                    if status == "queued":
                        try:
                            updated = server.update_task(
                                task_id, status="cancelled", finished_at=now, cancel_mode="queued"
                            )
                        except Exception as error:
                            response = {"status": "failed", "error": f"Cannot persist task state: {error}"}
                        else:
                            response = {
                                "status": "cancelled",
                                "cancel_mode": "queued",
                                "slot_held": False,
                                "slot_released": False,
                                "task": _present_task(updated or record),
                            }
                    elif status == "running":
                        event = server._task_events.get(task_id)
                        if event is None:
                            response = {
                                "status": "failed",
                                "error": f"Task {task_id} has no active worker to cancel",
                            }
                        else:
                            fields: dict[str, Any] = {"cancel_mode": "running"}
                            if record.get("cancel_requested_at") is None:
                                fields["cancel_requested_at"] = now
                            try:
                                updated = server.update_task(task_id, **fields)
                            except Exception as error:
                                response = {"status": "failed", "error": f"Cannot persist cancellation: {error}"}
                            else:
                                event.set()
                                response = {
                                    "status": "cancelling",
                                    "cancel_mode": "running",
                                    "slot_held": True,
                                    "slot_released": False,
                                    "task": _present_task(updated or record),
                                }
                    else:
                        response = {"status": "failed", "error": f"Task {task_id} is already {status}"}
        except Exception as error:
            response = {"status": "failed", "error": f"Cannot read task queue: {error}"}
        self._send_json(response)

    def _handle_tasks_retry(self) -> None:
        data = self._read_json_body()
        server = self.server_inst
        source_id = data.get("id")
        if not isinstance(source_id, str) or not source_id.strip():
            self._send_json({"status": "failed", "error": "id is required"})
            return
        source_id = source_id.strip()
        response: dict[str, Any] | None = None
        record: dict[str, Any] | None = None
        try:
            with server.task_queue_lock:
                previous = server.get_task(source_id)
                if previous is None:
                    response = {"status": "failed", "error": f"Unknown task id: {source_id}"}
                else:
                    status = previous.get("status")
                    if status in ("queued", "running"):
                        response = {
                            "status": "failed",
                            "error": f"Task {source_id} is still {status}; retry after it finishes",
                        }
                    elif previous.get("checks_redacted") is True or previous.get("goal_redacted") is True:
                        response = {
                            "status": "failed",
                            "error": (
                                f"Task {source_id} has redacted goal or checks; masked input cannot be re-run — "
                                "re-submit the raw task"
                            ),
                        }
                    else:
                        goal = previous.get("goal")
                        if not isinstance(goal, str) or not goal.strip():
                            response = {"status": "failed", "error": "Previous task has no goal to retry"}
                        else:
                            raw_files = data.get("files") if data.get("files") is not None else data.get("scope")
                            files = (previous.get("files") or []) if raw_files is None else raw_files
                            checks = previous.get("checks") or []
                            raw_profile = data.get("profile")
                            previous_policy = previous.get("test_files_policy")
                            default_policy = (
                                list(previous_policy) if isinstance(previous_policy, list) else []
                            )
                            effective_policy = {
                                "allow_test_edits": data.get(
                                    "allow_test_edits", previous.get("allow_test_edits", False)
                                ),
                                "test_files": data.get("test_files", default_policy),
                            }
                            allow_test_edits, task_test_files, policy_err = _parse_test_edit_policy(
                                effective_policy
                            )
                            if not policy_err:
                                policy_err = _validate_test_files(task_test_files)
                            if not isinstance(files, list) or not all(isinstance(f, str) and f for f in files):
                                response = {
                                    "status": "failed",
                                    "error": "files must be a list of non-empty strings",
                                }
                            elif not isinstance(checks, list) or not all(isinstance(c, str) and c for c in checks):
                                response = {
                                    "status": "failed",
                                    "error": "Previous task checks are invalid; cannot reuse saved checks",
                                }
                            elif raw_profile is not None and not isinstance(raw_profile, str):
                                response = {"status": "failed", "error": "profile must be a string"}
                            elif policy_err:
                                response = {"status": "failed", "error": policy_err}
                            else:
                                profile_name = (raw_profile or "").strip() if isinstance(raw_profile, str) else ""
                                if not profile_name:
                                    profile_name = str(previous.get("profile") or server.default_profile)
                                previous_attempt = {
                                    "id": previous.get("id", source_id),
                                    "status": status,
                                    "error": previous.get("error") or "",
                                    "summary": previous.get("summary") or "",
                                    "checks": list(checks),
                                    "checks_results": (
                                        previous.get("checks_results")
                                        if isinstance(previous.get("checks_results"), list)
                                        else []
                                    ),
                                    "outcome": previous.get("outcome"),
                                    "freshness": previous.get("freshness"),
                                    "profile": previous.get("profile"),
                                    "started_at": previous.get("started_at"),
                                    "finished_at": previous.get("finished_at"),
                                    "test_edits": previous.get("test_edits") is True,
                                    "test_files": (
                                        list(previous.get("test_files"))
                                        if isinstance(previous.get("test_files"), list)
                                        else []
                                    ),
                                }
                                record = _new_task_record(
                                    goal=goal,
                                    files=files,
                                    checks=checks,
                                    profile_name=profile_name,
                                    extra={
                                        "retry_of": source_id,
                                        "previous_attempt": previous_attempt,
                                        "allow_test_edits": allow_test_edits,
                                        "test_files_policy": list(task_test_files),
                                    },
                                )
                                try:
                                    stored = server.save_task(record)
                                except Exception as error:
                                    response = {
                                        "status": "failed",
                                        "error": f"Cannot persist task retry: {error}",
                                    }
                                else:
                                    response = {
                                        "status": "queued",
                                        "task": _present_task(stored),
                                        "retry_of": source_id,
                                    }
        except Exception as error:
            response = {"status": "failed", "error": f"Cannot read task queue: {error}"}
        if response is None:
            response = {"status": "failed", "error": "Retry was not queued"}
        self._send_json(response)

    def _validate_task_apply(
        self,
        task_id: str,
        version: Any,
        patch_str: str,
        files: list[str],
        checks: list[str],
        allow_test_edits: bool,
        apply_test_files: tuple[str, ...],
        workspace: Path,
    ) -> tuple[str | None, str | None]:
        try:
            with self.server_inst.task_queue_lock:
                target = self.server_inst.get_task(task_id)
        except PersistenceError as error:
            return "task_store_unavailable", f"Cannot read task queue: {error}"
        if target is None:
            return "unknown_task", f"Unknown task id: {task_id}"
        status = target.get("status")
        if status in ("queued", "running"):
            return "task_not_ready", f"Task {task_id} is still {status}; proposal is not ready to apply"
        if status != "accepted":
            return "proposal_not_accepted", f"Task {task_id} is {status}; only an accepted proposal may be applied"
        if target.get("patch_masked") is True:
            return (
                "patch_unavailable",
                "Task patch was masked in storage; the exact original is unavailable — re-submit the raw task",
            )
        if target.get("checks_redacted") is True:
            return (
                "checks_unavailable",
                "Task checks were redacted; masked commands cannot be executed — re-submit the raw task",
            )
        stored_version = target.get("version")
        if (
            not isinstance(version, str)
            or not version.strip()
            or not isinstance(stored_version, str)
            or not stored_version.strip()
            or version != stored_version
        ):
            return (
                "task_version_mismatch",
                f"Apply version does not match the stored proposal for task {task_id}; reload and re-confirm the card",
            )
        if patch_str != str(target.get("patch") or ""):
            return "task_version_mismatch", f"Apply patch does not match the stored proposal for task {task_id}"
        if list(files) != list(target.get("files") or []):
            return "task_version_mismatch", f"Apply files do not match the stored proposal for task {task_id}"
        if list(checks) != list(target.get("checks") or []):
            return "task_version_mismatch", f"Apply checks do not match the stored proposal for task {task_id}"
        stored_allow = target.get("allow_test_edits") is True
        stored_policy = [str(x) for x in (target.get("test_files_policy") or []) if isinstance(x, str)]
        if bool(allow_test_edits) != stored_allow or list(apply_test_files) != stored_policy:
            return (
                "task_policy_mismatch",
                f"Apply test-edit policy does not match the stored proposal for task {task_id}",
            )
        snapshot = target.get("snapshot")
        if not isinstance(snapshot, Mapping):
            return (
                "freshness_unknown",
                "Task has no recorded workspace snapshot; exact proposal freshness cannot be verified",
            )
        current = files_snapshot(workspace, snapshot.keys())
        if current != dict(snapshot):
            changed = sorted(name for name in snapshot if current.get(name) != snapshot.get(name))
            return (
                "stale_workspace",
                f"Workspace inputs changed since the proposal was recorded: {', '.join(changed)}",
            )
        return None, None

    def _handle_apply(self) -> None:
        data = self._read_json_body()
        session_id = data.get("session_id")
        task_id = data.get("task_id")
        version = data.get("version")
        patch_str = data.get("patch", "")
        checks = data.get("checks", [])
        files = data.get("files", [])
        workspace = Path(self.server_inst.workspace)

        if session_id is not None and not isinstance(session_id, str):
            self._send_json({"status": "rejected", "error": "session_id must be a string"})
            return
        if task_id is not None and not isinstance(task_id, str):
            self._send_json({"status": "rejected", "error": "task_id must be a string"})
            return
        if not isinstance(patch_str, str) or not patch_str.strip():
            self._send_json({"status": "failed", "error": "No patch content provided to apply"})
            return
        if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
            self._send_json({"status": "rejected", "error": "files must be a list of strings"})
            return
        if not isinstance(checks, list) or not all(isinstance(c, str) for c in checks):
            self._send_json({"status": "rejected", "error": "checks must be a list of strings"})
            return
        allow_test_edits, apply_test_files, policy_error = _parse_test_edit_policy(data)
        if policy_error:
            self._send_json({"status": "rejected", "error": policy_error})
            return

        # Strict Scope Boundary (server-enforced, mirrors validate_candidate):
        # the caller must declare the allowlist. The boundary lives on the
        # server, not the client.
        if not files:
            self._send_json({
                "status": "rejected",
                "error": "No declared file scope; refusing to apply a patch with an empty allowlist",
            })
            return

        try:
            task = TaskEnvelope(
                id="desktop-apply",
                goal="apply reviewed patch",
                files=tuple(files),
                checks=tuple(checks),
                allow_test_edits=allow_test_edits,
                test_files=apply_test_files,
            )
        except ValueError as error:
            self._send_json({"status": "rejected", "error": f"Invalid apply request: {error}"})
            return

        # Mediated apply under the lock: the same verification gate as the CLI
        # and service paths (declared scope, semantic lint, targeted checks,
        # verified rollback). Holding the lock across apply->checks->rollback
        # closes the race on last_applied_files.
        with self.server_inst.apply_lock:
            if task_id:
                kind, message = self._validate_task_apply(
                    task_id, version, patch_str, files, checks,
                    allow_test_edits, apply_test_files, workspace
                )
                if kind is not None:
                    self._send_json({
                        "status": "rejected",
                        "error": message,
                        "rejection": message,
                        "error_kind": kind,
                        "outcome": "unchanged",
                        "workspace_state": "original",
                        "rolled_back": False,
                        "checks": [],
                        "risks": [],
                    })
                    return
            changed_pre, _ = parse_unified_diff(patch_str)
            baseline = record_baseline(workspace, changed_pre)
            result = mediated_apply(workspace, patch_str, task)
            applied = result.get("applied") is True
            checks_res = result.get("checks", [])
            rolled_back = bool(result.get("rolled_back"))
            # mediated_apply always reports the state; a missing value is treated as unknown, never guessed.
            workspace_state = result.get("workspace_state", "unknown")
            outcome = result.get("outcome") or (
                "applied" if applied else "rolled_back" if rolled_back else
                "unknown" if workspace_state == "unknown" else "unchanged"
            )
            risks = result.get("risks") or []

            payload: dict[str, Any] = {
                "status": "applied" if applied else "rejected",
                "checks": checks_res,
                "rolled_back": rolled_back,
                "workspace_state": workspace_state,
                "outcome": outcome,
                "risks": risks,
            }
            if applied:
                changed, _ = parse_unified_diff(patch_str)
                # Record only the files the patch actually changes (not the
                # declared allowlist), so a later rollback never wipes unrelated
                # work.
                self.server_inst.last_applied_files = list(changed)
                self.server_inst.last_applied_patch = patch_str
                self.server_inst.last_applied_session_id = session_id
                self.server_inst.last_applied_baseline = baseline
            else:
                error = result.get("error")
                error_msg = error.get("message", "apply rejected") if isinstance(error, dict) else str(error)
                payload["error"] = error_msg
                if isinstance(error, dict) and "kind" in error:
                    payload["rejection"] = error.get("message") or error.get("kind")

            result_test_files = result.get("test_files")
            payload["test_edits"] = result.get("test_edits") is True
            payload["test_files"] = (
                [str(name) for name in result_test_files if isinstance(name, str) and name]
                if isinstance(result_test_files, list)
                else []
            )
            if isinstance(result.get("redacted_secrets"), int) and result["redacted_secrets"] > 0:
                payload["redacted_secrets"] = int(result["redacted_secrets"])
            redacted_payload, redacted_count = redact_result(payload)
            if isinstance(redacted_payload, dict):
                payload = redacted_payload
            if redacted_count:
                payload["redacted_secrets"] = int(payload.get("redacted_secrets", 0) or 0) + redacted_count
            checks_res = payload.get("checks", [])
            risks = payload.get("risks") or []

            if task_id:
                updated = None
                try:
                    task_fields: dict[str, Any] = {
                        "outcome": outcome,
                        "workspace_state": workspace_state,
                        "last_apply_at": time.time(),
                        "test_edits": payload["test_edits"],
                        "test_files": payload["test_files"],
                    }
                    kind, current = self.server_inst.update_task_if(
                        task_id,
                        expected_version=version,
                        allowed_statuses=frozenset({"accepted"}),
                        add_redacted_secrets=(
                            int(payload["redacted_secrets"])
                            if payload.get("redacted_secrets")
                            else 0
                        ),
                        **task_fields,
                    )
                    if kind == "updated":
                        updated = current
                    elif kind == "missing":
                        payload["task_update_error"] = f"Unknown task id: {task_id}"
                    elif kind == "version_mismatch":
                        # A new card replaced the confirmed version while apply ran.
                        payload["task_update_error"] = (
                            f"Task {task_id} changed while apply was running; outcome not recorded"
                        )
                    else:
                        current_status = (current or {}).get("status")
                        if current_status in ("queued", "running"):
                            payload["task_update_error"] = (
                                f"Task {task_id} is still {current_status}; outcome not recorded"
                            )
                        else:
                            payload["task_update_error"] = (
                                f"Task {task_id} is {current_status}; outcome not recorded"
                            )
                except Exception as error:
                    payload["task_update_error"] = str(error)
                if applied:
                    if updated is not None:
                        self.server_inst.last_applied_task_id = task_id
                        self.server_inst.last_applied_task_version = version
                    else:
                        self.server_inst.last_applied_task_id = None
                        self.server_inst.last_applied_task_version = None
            elif applied:
                self.server_inst.last_applied_task_id = None
                self.server_inst.last_applied_task_version = None

            if session_id:
                try:
                    with self.server_inst.sessions_lock:
                        sessions = self.server_inst._load_sessions_unlocked()
                        for s in sessions:
                            if s.get("id") == session_id:
                                # The session keeps the command strings; check results live in test_evidence.
                                s["checks"] = list(checks)
                                s["test_edits"] = payload["test_edits"]
                                s["test_files"] = list(payload["test_files"])
                                if payload.get("redacted_secrets"):
                                    prior = s.get("redacted_secrets", 0)
                                    base = int(prior) if isinstance(prior, int) and prior > 0 else 0
                                    s["redacted_secrets"] = base + int(payload["redacted_secrets"])
                                if applied:
                                    s["status"] = "Verified"
                                    s["evidence_verified"] = True
                                    s["test_evidence"] = checks_res
                                    s["testResult"] = "PASSED"
                                    s["applied"] = True
                                    s["workspace_state"] = workspace_state
                                    s["outcome"] = outcome
                                    s["risks"] = risks
                                    s["rolled_back"] = False
                                else:
                                    s["evidence_verified"] = False
                                    s["test_evidence"] = checks_res
                                    s["rolled_back"] = rolled_back
                                    s["workspace_state"] = workspace_state
                                    s["outcome"] = outcome
                                    s["risks"] = risks
                                    if checks_res and any(not c.get("passed") for c in checks_res):
                                        s["status"] = "Failed"
                                        s["testResult"] = "FAILED"
                                    else:
                                        s["status"] = "Rejected"
                                        s["testResult"] = "REJECTED"
                                        s["rejection"] = payload.get("rejection") or payload.get("error")
                                self.server_inst.write_sessions(sessions)
                                break
                except Exception as ex:
                    payload["session_update_error"] = str(ex)

            self._send_json(payload)

    def _handle_rollback(self) -> None:
        workspace = Path(self.server_inst.workspace)
        with self.server_inst.apply_lock:
            targets = list(self.server_inst.last_applied_files)
            patch = self.server_inst.last_applied_patch
            session_id = self.server_inst.last_applied_session_id
            baseline = getattr(self.server_inst, "last_applied_baseline", None)
            task_id = getattr(self.server_inst, "last_applied_task_id", None)
            task_version = getattr(self.server_inst, "last_applied_task_version", None)
            if not targets or not patch:
                self._send_json({
                    "status": "rolled_back",
                    "restored": [],
                    "outcome": "unchanged",
                    "workspace_state": "original",
                })
                return

            def mark_task(outcome_value: str, state_value: str) -> str | None:
                if not task_id:
                    return None
                if not isinstance(task_version, str) or not task_version.strip():
                    return (
                        f"Task {task_id} was replaced after apply; rollback outcome not recorded"
                    )
                try:
                    kind, current = self.server_inst.update_task_if(
                        task_id,
                        expected_version=task_version,
                        allowed_statuses=frozenset({"accepted"}),
                        outcome=outcome_value,
                        workspace_state=state_value,
                        last_rollback_at=time.time(),
                    )
                except Exception as error:
                    return str(error)
                if kind == "updated":
                    return None
                if kind in ("missing", "version_mismatch"):
                    return (
                        f"Task {task_id} was replaced after apply; rollback outcome not recorded"
                    )
                current_status = (current or {}).get("status")
                return f"Task {task_id} is {current_status}; rollback outcome not recorded"
            # Scoped rollback via reverse-apply of the stored patch: handles both
            # modified (tracked) and newly-created (untracked) files uniformly,
            # unlike `git restore` which cannot remove untracked files. Restores
            # only the files this apply touched — never unrelated work.
            reverted, detail = apply_patch(workspace, patch, reverse=True)
            if reverted and baseline is not None:
                restore_baseline(workspace, baseline)
                if not baseline_restored(workspace, baseline):
                    reverted, detail = False, "rollback did not restore the recorded baseline"
            if not reverted:
                task_error = mark_task("unknown", "unknown")
                failure_payload: dict[str, Any] = {
                    "status": "failed",
                    "error": f"Rollback failed: {detail}",
                    "restored": [],
                    "outcome": "unknown",
                    "workspace_state": "unknown",
                }
                if task_error:
                    failure_payload["task_update_error"] = task_error
                self._send_json(failure_payload)
                return
            if session_id:
                try:
                    with self.server_inst.sessions_lock:
                        sessions = self.server_inst._load_sessions_unlocked()
                        for s in sessions:
                            if s.get("id") == session_id:
                                s["status"] = "Rolled back"
                                s["evidence_verified"] = False
                                s["applied"] = False
                                s["rolled_back"] = True
                                s["workspace_state"] = "original"
                                s["outcome"] = "rolled_back"
                                s["testResult"] = "NOT RUN"
                                s["test_evidence"] = []
                                self.server_inst.write_sessions(sessions)
                                break
                except Exception:
                    pass
            task_error = mark_task("rolled_back", "original")
            self.server_inst.last_applied_files = []
            self.server_inst.last_applied_patch = ""
            self.server_inst.last_applied_session_id = None
            self.server_inst.last_applied_baseline = None
            self.server_inst.last_applied_task_id = None
            self.server_inst.last_applied_task_version = None
            # The client updates only the session named here, and only when files were restored.
            rollback_payload: dict[str, Any] = {
                "status": "rolled_back",
                "restored": targets,
                "session_id": session_id,
                "outcome": "rolled_back",
                "workspace_state": "original",
            }
            if task_error:
                rollback_payload["task_update_error"] = task_error
            self._send_json(rollback_payload)

    def _handle_doctor_fix(self) -> None:
        try:
            report = remediate_environment(write=True)
            report_data = report.to_dict()
            if report.success:
                self._send_json({"status": "ok", "report": report_data})
                return
            errors = getattr(report, "errors", [])
            actions = getattr(report, "actions", [])
            if actions:
                # Partial success: some targets applied, others were denied
                # (e.g. permission-denied global .gemini/.codex/.claude). A
                # bare 500 would hide the real progress from the user.
                self._send_json({
                    "status": "partial",
                    "error": "; ".join(errors) or "Doctor remediation was incomplete",
                    "report": report_data,
                })
                return
            self._send_json(
                {
                    "status": "failed",
                    "error": "; ".join(errors) or "Doctor remediation was incomplete",
                    "report": report_data,
                },
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )
        except Exception as error:
            self._send_json(
                {"status": "failed", "error": str(error)},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    def _probe_port(self, url: str) -> bool:
        online, _ = self._probe_server_status(url)
        return online

    def _probe_server_status(self, url: str) -> tuple[bool, str]:
        try:
            req = urllib.request.Request(url)
            with urllib.request.urlopen(req, timeout=0.3) as resp:
                if resp.status == 200:
                    return True, "ready"
                return True, "loading"
        except urllib.error.HTTPError as e:
            if e.code == 503:
                return True, "loading"
            return False, "offline"
        except Exception:
            return False, "offline"

    def _send_json(self, data: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send_response(status, "application/json; charset=utf-8", body)

    def _send_request_body_error(self, error: _RequestBodyError) -> None:
        """Return a framing error and prevent reuse of an unsynchronized socket."""
        self.close_connection = True
        self._send_json({"status": "rejected", "error": error.message}, error.status)

    def _send_offline_or_error(self, error: Exception, profile_name: Any) -> None:
        """Prescriptive failure for chat completions - never mask a dead
        backend behind the canned 'Connected' greeting."""
        try:
            profile = self._resolve_profile(profile_name)
        except Exception:
            profile = None
        if profile is not None and _classify_backend_error(error) == "offline":
            is_llama = profile.provider == "openai"
            endpoint = profile.endpoint
            server_name = f"llama-server ({endpoint})" if is_llama else f"Ollama ({endpoint})"
            self._send_json({
                "status": "failed",
                "error": (
                    f"Local backend server ({server_name}) is currently OFFLINE. "
                    f"Click 'Load model and start' or launch your local engine."
                ),
                "offline_server": "llama_server" if is_llama else "ollama",
            })
        else:
            self._send_json({"status": "failed", "error": str(error)})

    def _send_response(self, status: HTTPStatus, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        del format, args


def detect_relevant_files(workspace: str, prompt: str) -> list[str]:
    """Heuristic allowlist for a task with no explicit files.

    Module-level (not a handler method) so the background task worker can
    resolve a file scope without an HTTP request context.
    """
    ws_path = Path(workspace)

    # 1. Files explicitly named in the prompt win over every heuristic:
    # "what does main.py do?" must not answer about an unrelated dirty file.
    lowered = prompt.lower()
    # ponytail: dot-token candidates let "__main__.py" match a "main.py"
    # mention via suffix; drop the stem tier if false positives appear.
    candidates = {
        tok.strip("./\\'\"(),:?!")
        for tok in re.findall(r"[\w./\\-]+\.\w{1,5}", lowered)
    } - {""}
    # A bare basename is an explicit scope only when it identifies one real
    # file.  Duplicate basenames require the caller to provide a path.
    basename_counts: dict[str, int] = {}
    # Keyword scoring turns "desktop ui components" into desktop/ui.py +
    # desktop/components.py when no filename is mentioned outright.
    # ponytail: substring scoring, no stopwords — noise only widens the
    # allowlist; tighten if wrong-file answers ever come back.
    keywords = re.findall(r"[a-z_]{2,}", lowered)
    mentioned: list[str] = []
    scored: list[tuple[int, str]] = []
    file_records: list[tuple[str, str, str]] = []
    try:
        # One os.walk both discovers files and counts basenames, so an
        # explicit ``main.py`` can be rejected when duplicate paths exist
        # without traversing the workspace twice.
        for root, dirs, files_os in os.walk(ws_path):
            dirs[:] = [
                d for d in dirs
                if not d.startswith(".") and d not in ("__pycache__", "venv", ".venv", "build", "dist", "node_modules")
            ]
            for fname in files_os:
                p = Path(root) / fname
                if p.suffix.lower() not in {
                    ".py", ".js", ".ts", ".tsx", ".jsx", ".md", ".json", ".toml",
                    ".yaml", ".yml", ".rs", ".go", ".c", ".h", ".cpp", ".java",
                    ".rb", ".php", ".sh", ".ps1", ".sql", ".css", ".html",
                }:
                    continue
                rel = p.relative_to(ws_path).as_posix()
                name = fname.lower()
                file_records.append((rel, name, root))
                basename_counts[name] = basename_counts.get(name, 0) + 1

        for rel, name, root in file_records:
                if (
                    len(mentioned) < 3
                    and (
                        any(
                            (
                                ("/" in cand or "\\" in cand)
                                and rel.lower() == cand.replace("\\", "/")
                            )
                            or (
                                "/" not in cand
                                and "\\" not in cand
                                and name == cand
                                and basename_counts.get(cand, 0) == 1
                            )
                            for cand in candidates
                        )
                    )
                ):
                    mentioned.append(rel)
                    continue
                if keywords:
                    stem = name.rsplit(".", 1)[0]
                    parent = Path(root).name.lower()
                    score = 0
                    for kw in keywords:
                        if len(kw) >= 4:
                            if kw in stem:
                                score += 2
                            elif kw in rel.lower():
                                score += 1
                        elif kw == stem or kw == parent:
                            score += 2
                    if score:
                        scored.append((score, rel))
    except Exception:
        pass
    if mentioned:
        return mentioned
    if any(
        "/" not in candidate and "\\" not in candidate and basename_counts.get(candidate, 0) > 1
        for candidate in candidates
    ):
        return []
    if scored:
        scored.sort(key=lambda t: (-t[0], t[1]))
        return [rel for _, rel in scored[:3]]

    # No explicit or high-confidence scope: callers must request context
    # instead of turning dirty files or a guessed ``src/main.py`` into a
    # permission to patch an arbitrary file.
    return []


def detect_plan_candidates(workspace: str) -> list[str]:
    """Return existing dirty files as read-only plan suggestions.

    Plan mode may show the user what changed, but this candidate list is not
    reused as a build/apply allowlist.  An unavailable Git view yields no
    fabricated path.
    """
    try:
        result = subprocess.run(
            ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
            cwd=workspace,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            return []
        candidates: list[str] = []
        entries = result.stdout.split("\0")
        index = 0
        while index < len(entries):
            entry = entries[index]
            index += 1
            if len(entry) < 4:
                continue
            status, path = entry[:2], entry[3:].replace("\\", "/")
            if "R" in status or "C" in status:
                index += 1
            parts = Path(path).parts
            if not path or any(part.startswith(".") for part in parts) or any(part in ("__pycache__", "venv", ".venv", "node_modules") for part in parts):
                continue
            if Path(path).suffix.lower() in (".pyc", ".pyo", ".pyd", ".exe", ".dll", ".so", ".dylib", ".bin", ".obj", ".o", ".a", ".lib"):
                continue
            if (Path(workspace) / path).is_file():
                candidates.append(path)
        return candidates[:3]
    except (OSError, subprocess.SubprocessError):
        return []


def detect_test_checks(workspace: str) -> list[str]:
    ws_path = Path(workspace)
    package_path = ws_path / "package.json"
    if package_path.is_file():
        try:
            package = json.loads(package_path.read_text(encoding="utf-8-sig"))
            scripts = package.get("scripts") if isinstance(package, dict) else None
            if isinstance(scripts, dict) and isinstance(scripts.get("test"), str) and scripts["test"].strip():
                return ["npm test"]
        except (OSError, UnicodeError, json.JSONDecodeError):
            return []

    if (ws_path / "Cargo.toml").is_file():
        return ["cargo test"]
    if (ws_path / "go.mod").is_file():
        return ["go test ./..."]

    python_manifest = any(
        (ws_path / name).is_file()
        for name in ("pyproject.toml", "setup.cfg", "setup.py", "pytest.ini", "tox.ini")
    )
    if python_manifest:
        if (ws_path / "tests").is_dir():
            return ["pytest tests/"]
        if (ws_path / "test").is_dir():
            return ["pytest test/"]
        return ["pytest"]
    return []
