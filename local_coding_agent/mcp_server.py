"""MCP server exposing proposal-only ``delegate_code`` via the official SDK.

Built on ``mcp==2.0.0``, which speaks the 2026-07-28 stateless protocol
(per-request ``_meta``, ``server/discover``, ``resultType``) and auto-falls
back to the legacy ``initialize`` handshake for older clients through
``serve_dual_era_loop``. Policy, validation, idempotency and result ownership
stay in :class:`DelegationService`; this server is only a wire adapter.

With ``enable_tasks``, the server also mounts the ``io.modelcontextprotocol/tasks``
extension over a bounded worker pool (async lifecycle) and an ``apply_proposal``
tool whose confirmation is a Multi Round-Trip Request elicitation.

Single-tenant: the stdio server serves one direct client process, so every
request shares the fixed caller id ``"mcp-stdio"`` (idempotency + task pool
namespace). Multi-tenant caller scoping belongs to a remote HTTP gate.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from collections.abc import Mapping
from typing import Annotated, Any

from .service import DelegationService
from .worker_pool import ExecutionOverload, SharedExecutionGate

try:
    from pydantic import BaseModel, Field, StrictBool
except ImportError:  # pragma: no cover - pydantic comes with mcp
    BaseModel = None  # type: ignore[assignment]
    Field = None  # type: ignore[assignment]
    StrictBool = bool  # type: ignore[assignment]

_CALLER_ID = "mcp-stdio"
_SERVER_NAME = "local-coding-agent"
_SERVER_VERSION = "1.2.0"




class _AsyncExecutionGate:
    """Async adapter over the shared thread-safe runtime gate."""

    def __init__(self, runtime_gate: SharedExecutionGate) -> None:
        self._runtime_gate = runtime_gate

    async def run(self, function, *args, **kwargs):
        return await asyncio.to_thread(self._runtime_gate.run, function, *args, **kwargs)

try:
    from mcp.server.mcpserver import MCPServer
    from mcp.types import CallToolResult, TextContent

    _MCP_AVAILABLE = True
except ImportError:  # pragma: no cover - dependency is optional
    MCPServer = None  # type: ignore[assignment]
    CallToolResult = None  # type: ignore[assignment]
    TextContent = None  # type: ignore[assignment]
    _MCP_AVAILABLE = False

try:
    from mcp.server.elicitation import (
        AcceptedElicitation,
        CancelledElicitation,
        DeclinedElicitation,
        ElicitationResult,
    )
    from mcp.server.mcpserver import Context, Elicit, Resolve
except ImportError:  # pragma: no cover - mcp is an optional dependency
    AcceptedElicitation = None  # type: ignore[assignment]
    CancelledElicitation = None  # type: ignore[assignment]
    DeclinedElicitation = None  # type: ignore[assignment]
    ElicitationResult = None  # type: ignore[assignment]
    Context = None  # type: ignore[assignment]
    Elicit = None  # type: ignore[assignment]
    Resolve = None  # type: ignore[assignment]


def _require_mcp() -> None:
    if not _MCP_AVAILABLE:
        raise ImportError(
            "the MCP server requires the 'mcp' package; install it with `pip install mcp==2.0.0`"
        )


def build_delegate_request(arguments: Mapping[str, Any], default_profile: str | None = None):
    """Build a DelegationRequest from raw delegate_code arguments.

    Shared by the synchronous handler and the Tasks extension interceptor so
    top-level overrides (and all execution options) have one precedence rule:
    explicit top-level fields override the matching task fields.
    """
    from .service import DelegationRequest
    from .task import TaskEnvelope

    if not isinstance(arguments, Mapping):
        raise ValueError("delegate_code arguments must be an object")
    task = arguments.get("task")
    if not isinstance(task, Mapping):
        raise ValueError("delegation field 'task' must be an object")
    task_payload = dict(task)
    if "allow_test_edits" in arguments and arguments["allow_test_edits"] is not None:
        allow_test_edits = arguments["allow_test_edits"]
        if type(allow_test_edits) is not bool:
            raise ValueError("delegation field 'allow_test_edits' must be a boolean or null")
        task_payload["allow_test_edits"] = allow_test_edits
    if "test_files" in arguments and arguments["test_files"] is not None:
        test_files = arguments["test_files"]
        if (
            isinstance(test_files, str)
            or not isinstance(test_files, (list, tuple))
            or not all(isinstance(item, str) for item in test_files)
        ):
            raise ValueError("delegation field 'test_files' must be a list of strings or null")
        task_payload["test_files"] = list(test_files)
    return DelegationRequest(
        request_id=arguments.get("request_id"),
        workspace_ref=arguments.get("workspace_ref"),
        model_profile=arguments.get("model_profile") or default_profile,
        task=TaskEnvelope.from_mapping(task_payload),
        repair_rounds=arguments.get("repair_rounds", 2),
        samples=arguments.get("samples", 1),
        strategy=arguments.get("strategy", "single"),
        max_model_calls=arguments.get("max_model_calls", 30),
        think=arguments.get("think"),
    )


def _delegate_request(request_id: Any, workspace_ref: Any, model_profile: Any, task: Any, **options):
    arguments = {
        "request_id": request_id,
        "workspace_ref": workspace_ref,
        "model_profile": model_profile,
        "task": task,
        **options,
    }
    return build_delegate_request(arguments, model_profile)


def _result_defaults(result: dict[str, Any]) -> dict[str, Any]:
    result.setdefault("test_edits", False)
    result.setdefault("test_files", [])
    result.setdefault("redacted_secrets", 0)
    return result


# Module-level apply confirmation model and resolver so the official SDK can
# evaluate the ``apply_proposal`` tool's annotations via ``inspect.signature``.
# Defined only when pydantic/mcp are present; they are referenced solely at
# tool-registration time, after ``_require_mcp`` has already succeeded.
if BaseModel is not None:
    class ApplyConfirmation(BaseModel):
        confirm: bool
        proposal_id: str
        workspace_ref: str
        proposal_digest: str


    def _proposal_digest(preview: dict[str, Any]) -> str:
        canonical = {
            "request_id": preview.get("request_id"),
            "workspace_ref": preview.get("workspace_ref"),
            "version": preview.get("version", ""),
            "status": preview.get("status"),
            "summary": preview.get("summary", ""),
            "files": preview.get("files", []),
            "checks": preview.get("checks", []),
            "checks_redacted": bool(preview.get("checks_redacted", False)),
            "patch": preview.get("patch", ""),
            "patch_masked": bool(preview.get("patch_masked", False)),
            "patch_note": preview.get("patch_note", ""),
            "test_edits": bool(preview.get("test_edits", False)),
            "test_files": preview.get("test_files", []),
            "freshness": preview.get("freshness", "unknown"),
            "snapshot": preview.get("snapshot"),
        }
        encoded = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


    def _require_apply_preview(preview: Any, request_id: str, workspace_ref: str) -> dict[str, Any]:
        if not isinstance(preview, dict):
            raise ValueError("proposal preview is unavailable")
        if preview.get("status") != "accepted":
            raise ValueError("proposal preview is not an accepted proposal")
        if preview.get("request_id") != request_id or preview.get("workspace_ref") != workspace_ref:
            raise ValueError("proposal preview identity does not match the apply request")
        raw_version = preview.get("version")
        if not isinstance(raw_version, str) or not raw_version.strip():
            raise ValueError("proposal preview version is unavailable")
        if not isinstance(preview.get("files"), list):
            raise ValueError("proposal preview files are unavailable")
        if not isinstance(preview.get("checks"), list):
            raise ValueError("proposal preview checks are unavailable")
        if not isinstance(preview.get("patch"), str) or not preview["patch"].strip():
            raise ValueError("proposal preview does not contain a patch")
        if not isinstance(preview.get("test_edits", False), bool):
            raise ValueError("proposal preview test_edits flag is unavailable")
        if not isinstance(preview.get("test_files", []), list):
            raise ValueError("proposal preview test_files are unavailable")
        if not isinstance(preview.get("patch_masked", False), bool):
            raise ValueError("proposal preview patch_masked flag is unavailable")
        if not isinstance(preview.get("patch_note", ""), str):
            raise ValueError("proposal preview patch_note is unavailable")
        if not isinstance(preview.get("checks_redacted", False), bool):
            raise ValueError("proposal preview checks_redacted flag is unavailable")
        return preview

    def _resolve_apply(ctx: Context) -> Elicit[ApplyConfirmation]:
        arguments: dict[str, Any] = {}
        input_params = getattr(ctx, "_input_params", None)
        raw_arguments = getattr(input_params, "arguments", None)
        if isinstance(raw_arguments, dict):
            arguments = raw_arguments
        if not arguments:
            request_context = getattr(ctx, "request_context", None)
            request = getattr(request_context, "request", None)
            raw_arguments = getattr(request, "arguments", None)
            if isinstance(raw_arguments, dict):
                arguments = raw_arguments

        request_id = arguments.get("request_id", "unknown")
        workspace_ref = arguments.get("workspace_ref", "unknown")
        service = getattr(ctx.mcp_server, "_delegation_service", None)
        if service is None:
            service = getattr(ctx.mcp_server, "_codex_service", None)
        preview = _require_apply_preview(
            service.proposal_preview(_CALLER_ID, workspace_ref, request_id), request_id, workspace_ref
        )
        files = ", ".join(str(path) for path in preview.get("files", [])) or "(не указаны)"
        test_files = ", ".join(str(path) for path in preview.get("test_files", [])) or "(нет)"
        patch = preview["patch"]
        test_edits = bool(preview.get("test_edits", False))
        patch_masked = bool(preview.get("patch_masked", False))
        checks_redacted = bool(preview.get("checks_redacted", False))
        message = (
            "Подтвердите применение именно этого предложения к рабочей области.\n"
            f"proposal_id: {preview['request_id']}\n"
            f"workspace: {preview['workspace_ref']}\n"
            f"proposal_digest: {_proposal_digest(preview)}\n"
            f"status: {preview['status']}\n"
            f"freshness: {preview.get('freshness', 'unknown')}\n"
            f"summary: {preview.get('summary', '')}\n"
            f"files: {files}\n"
            f"test_edits: {'true' if test_edits else 'false'}\n"
            f"test_files: {test_files}\n"
            f"patch_masked: {'true' if patch_masked else 'false'}\n"
            f"checks_redacted: {'true' if checks_redacted else 'false'}\n"
        )
        if test_edits:
            message += "test_edit_note: opt-in allow_test_edits разрешает изменить тестовые файлы (test_files).\n"
        if preview.get("patch_note"):
            message += f"patch_note: {preview['patch_note']}\n"
        if checks_redacted:
            message += (
                "checks_note: checks были замаскированы ([REDACTED]) и недоступны; "
                "apply завершится ошибкой checks_unavailable, отправьте исходный запрос заново.\n"
            )
        message += f"diff:\n{patch}"
        return Elicit(message, ApplyConfirmation)


def build_server(
    service: DelegationService,
    *,
    enable_tasks: bool = False,
    max_workers: int = 1,
    max_queue: int = 16,
    task_store: Any | None = None,
):
    """Build an official-SDK MCP server exposing proposal-only ``delegate_code``.

    Args:
        service: The transport-neutral delegation service.
        enable_tasks: When True, mount the Tasks extension (async lifecycle) and
            ``apply_proposal``. When False (default), keep the pure synchronous
            proposal-only path.
        max_workers: Active sync/task worker slots.
        max_queue: Admission queue bound for sync/task work.
        task_store: Optional durable TaskStore for task state persistence across restarts.
    """

    _require_mcp()
    runtime_gate = SharedExecutionGate(max_workers, max_queue)
    execution_gate = _AsyncExecutionGate(runtime_gate)

    extensions: list[Any] = []
    if enable_tasks:
        from .tasks import TasksExtension
        from .worker_pool import BoundedWorkerPool

        pool = BoundedWorkerPool(
            service,
            max_workers=max_workers,
            max_queue=max_queue,
            execution_gate=runtime_gate,
            task_store=task_store,
        )
        extensions.append(TasksExtension(pool, caller_id=_CALLER_ID, default_profile=service.default_profile))


    server = MCPServer(
        name=_SERVER_NAME,
        version=_SERVER_VERSION,
        instructions=(
            "Delegates one atomic, proposal-only coding task to a local model "
            "through the configured backend (Ollama, llama.cpp/llama-server or another "
            "OpenAI-compatible server). Returns a controller-owned result (status, patch, "
            "checks, test_edits, test_files, redacted_secrets, risks, validation, audit); "
            "never modifies repository files or applies changes to the workspace."
        ),
        extensions=extensions or None,
    )
    setattr(server, "_delegation_service", service)
    setattr(server, "_codex_service", service)

    @server.resource(
        "model://profile",
        name="Model Profiles & Capabilities",
        description="Catalog of model profiles, context limits, and verified intelligence ladder tiers",
        mime_type="application/json",
    )
    async def get_model_profiles() -> str:
        from pathlib import Path
        from .profiles import list_profiles, get_profile
        items = []
        for name in list_profiles():
            p = get_profile(name)
            items.append({
                "name": p.name,
                "model": p.model,
                "provider": getattr(p, "provider", "ollama"),
                "num_ctx": p.num_ctx,
                "num_predict": p.num_predict,
                "max_context_length": p.max_context_length,
                "policy_context_cap": p.max_context_length,
                "model_context_limit": p.model_context_limit,
                "think": p.think,
            })
        latest_bench: dict[str, Any] | None = None
        bench_path = Path(".local-run/benchmarks/latest.json")
        if bench_path.is_file():
            try:
                latest_bench = json.loads(bench_path.read_text(encoding="utf-8"))
            except Exception:
                pass
        return _json({
            "profiles": items,
            "default_profile": "qwen3-8b-q6k",
            "latest_benchmark": latest_bench,
        })


    @server.tool(
        name="delegate_code",
        description=(
            "Delegate one atomic, proposal-only coding task to a local model. "
            "task is a JSON object with id, goal, files, optional context, constraints, checks, acceptance, "
            "allow_test_edits (bool, default false: test file edits are rejected unless opted in) and "
            "test_files (relative test paths/directories/globs classified as tests). Optional top-level "
            "allow_test_edits/test_files override the task fields. Returns a controller-owned JSON result "
            "(status, patch/edits, checks, test_edits, test_files, redacted_secrets, risks, validation, audit); "
            "it never modifies repository files or applies the patch."
        ),
    )
    async def delegate_code(
        request_id: str,
        workspace_ref: str,
        task: Annotated[
            dict[str, Any],
            Field(
                description=(
                    "Task envelope JSON object with id, goal, files, optional context, constraints, checks, "
                    "acceptance, allow_test_edits (bool, default false) and test_files (relative test paths/globs; "
                    "directories must end with '/')."
                )
            ),
        ],
        model_profile: str | None = None,
        repair_rounds: int = 2,
        samples: int = 1,
        strategy: str = 'single',
        max_model_calls: int = 30,
        think: bool | None = None,
        allow_test_edits: Annotated[
            StrictBool | None,
            Field(
                description=(
                    "Optional override for task.allow_test_edits. Default false: test file edits are rejected "
                    "unless opted in, and opt-in requires an independent check."
                )
            ),
        ] = None,
        test_files: Annotated[
            list[str] | None,
            Field(
                description=(
                    "Optional override for task.test_files: extra workspace-relative test paths, "
                    "directories (must end with '/', e.g. tests/) or globs classified as tests for allow_test_edits."
                )
            ),
        ] = None,
    ) -> CallToolResult:
        """Run one proposal-only delegation; task JSON accepts allow_test_edits/test_files."""
        # An omitted profile falls back to the one the host started the server with (--profile).
        try:
            arguments = {
                "request_id": request_id,
                "workspace_ref": workspace_ref,
                "model_profile": model_profile,
                "task": task,
                "repair_rounds": repair_rounds,
                "samples": samples,
                "strategy": strategy,
                "max_model_calls": max_model_calls,
                "think": think,
            }
            if allow_test_edits is not None:
                arguments["allow_test_edits"] = allow_test_edits
            if test_files is not None:
                arguments["test_files"] = test_files
            request = build_delegate_request(arguments, getattr(service, "default_profile", None))
        except (ValueError, TypeError) as error:
            result = _result_defaults({'status': 'failed', 'error': {'kind': 'input', 'message': str(error)}, 'applied': False})
            return CallToolResult(content=[TextContent(type='text', text=_json(result))], structured_content=result, is_error=True)
        try:
            result = await execution_gate.run(service.delegate, _CALLER_ID, request)
        except ExecutionOverload:
            result = {
                "status": "failed",
                "error": {"kind": "queue_overload", "message": "bounded execution queue is full"},
                "applied": False,
            }
        result = _result_defaults(result)
        text = _json(result)
        return CallToolResult(
            content=[TextContent(type="text", text=text)],
            structured_content=result,
            is_error=result.get("status") == "failed",
        )

    if enable_tasks:
        _register_apply_proposal(server, service, execution_gate)

    return server


def _register_apply_proposal(server, service: DelegationService, execution_gate: _AsyncExecutionGate) -> None:
    @server.tool(
        name="apply_proposal",
        description=(
            "Apply a previously accepted proposal to its workspace after explicit "
            "confirmation. Revalidates the patch, applies it, runs allowlisted "
            "checks and rolls back on failure. Confirmation includes test_edits/"
            "test_files, patch_masked/patch_note and checks_redacted; redacted "
            "checks fail with checks_unavailable and require re-submitting the raw request."
        ),
    )
    async def apply_proposal(
        request_id: str,
        workspace_ref: str,
        confirmation: Annotated[ElicitationResult[ApplyConfirmation], Resolve(_resolve_apply)],
    ) -> CallToolResult:
        if isinstance(confirmation, DeclinedElicitation):
            result = {"status": "rejected", "error": {"kind": "apply_declined", "message": "apply was declined"}}
        elif isinstance(confirmation, CancelledElicitation):
            result = {"status": "rejected", "error": {"kind": "apply_cancelled", "message": "apply was cancelled"}}
        elif isinstance(confirmation, AcceptedElicitation) and confirmation.data.confirm is True:
            preview_version: str | None = None
            try:
                preview = _require_apply_preview(
                    service.proposal_preview(_CALLER_ID, workspace_ref, request_id), request_id, workspace_ref
                )
                expected_digest = _proposal_digest(preview)
                preview_version = preview["version"]
            except (AttributeError, TypeError, ValueError) as error:
                result = {
                    "status": "failed",
                    "error": {"kind": "apply_confirmation_mismatch", "message": str(error)},
                    "applied": False,
                }
            else:
                if (
                    confirmation.data.proposal_digest != expected_digest
                    and preview.get("freshness") == "stale"
                    and confirmation.data.proposal_id == request_id
                    and confirmation.data.workspace_ref == workspace_ref
                ):
                    result = {
                        "status": "failed",
                        "error": {
                            "kind": "stale_workspace",
                            "message": "workspace inputs changed since the proposal was previewed",
                        },
                        "workspace_state": "original",
                        "outcome": "unchanged",
                        "applied": False,
                    }
                elif (
                    confirmation.data.proposal_id != request_id
                    or confirmation.data.workspace_ref != workspace_ref
                    or confirmation.data.proposal_digest != expected_digest
                ):
                    result = {
                        "status": "failed",
                        "error": {
                            "kind": "apply_confirmation_mismatch",
                            "message": (
                                "confirmation does not match the current proposal preview; "
                                "request a new confirmation"
                            ),
                        },
                        "applied": False,
                    }
                else:
                    try:
                        result = await execution_gate.run(
                            service.apply, _CALLER_ID, workspace_ref, request_id,
                            expected_version=preview_version,
                        )
                    except ExecutionOverload:
                        result = {
                            "status": "failed",
                            "error": {"kind": "queue_overload", "message": "bounded execution queue is full"},
                            "applied": False,
                        }
        else:
            result = {"status": "rejected", "error": {"kind": "apply_declined", "message": "apply was not confirmed"}}
        result = _result_defaults(result)
        text = _json(result)
        return CallToolResult(
            content=[TextContent(type="text", text=text)],
            structured_content=result,
            is_error=result.get("status") == "failed",
        )


def _json(value: Any) -> str:
    import json

    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the proposal-only MCP stdio server")
    parser.add_argument("--workspace-ref", default="workspace")
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--enable-tasks", action="store_true", help="Mount the Tasks extension and apply_proposal")
    args = parser.parse_args(argv)
    from .service import DelegationService, default_idempotency_dir
    service = DelegationService(
        {args.workspace_ref: args.workspace},
        idempotency_dir=default_idempotency_dir(),
    )
    build_server(service, enable_tasks=args.enable_tasks).run(transport="stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
