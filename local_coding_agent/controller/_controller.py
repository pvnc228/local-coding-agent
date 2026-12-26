from __future__ import annotations

import json
import re
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from threading import Event, Thread

from typing import Any

from ..atomizer import TaskBudget, preflight
from ..context_manager import compact_tool_exchanges, focus_large_read
from ..prescriptions import json_syntax_prescription, prescribe_all, tool_policy_prescription, test_failure_prescription
from ..prompt_boundary import (
    DATA_BOUNDARY_INSTRUCTION,
    mark_error_fields,
    mark_tool_result,
    wrap_untrusted,
)
from ..redaction import redact_data, redact_json_text, redact_result
from ..repository_tools import BoundedRepositoryTools, ToolCancelled, ToolPolicyError
from ..ollama_adapter import classify_diagnostic_error
from ..semantic_linter import lint_patch_in_memory
from ..task import TaskEnvelope
from ..test_policy import annotate_test_edits, check_target_issues, test_edit_issues
from ..tool_call_parser import extract_tool_calls
from ..validators import validate_candidate
from ._constants import SYSTEM_CONTRACT, TOOL_DEFINITIONS, ModelClient
from ._post_apply import run_post_apply_checks, mediated_apply
from ._scratch import verify_in_scratch, workspace_fingerprint


# Backend rejection when the prompt exceeds the model's context window
# (llama-server `exceed_context_size_error`, Ollama wording varies).
_CONTEXT_OVERFLOW_RE = re.compile(r"exceed_context_size_error|exceeds the available context size")
_OVERFLOW_NUMBERS_RE = re.compile(r"(\d+)\s*tokens\)?\s*exceeds the available context size \((\d+)")

_FINAL_RESULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "status": {"type": "string"},
        "summary": {"type": "string"},
        "patch": {"type": "string"},
        "checks": {"type": "array"},
        "risks": {"type": "array"},
    },
    "required": ["status", "summary", "patch", "checks", "risks"],
}


_DIRECT_EDITS_FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "name": "candidate",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["candidate"]},
                "summary": {"type": "string"},
                "edits": {
                    "type": "array", "minItems": 1,
                    "items": {
                        "type": "object",
                        "properties": {k: {"type": "string"} for k in ("file", "search", "replace")},
                        "required": ["file", "search", "replace"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["status", "summary", "edits"],
            "additionalProperties": False,
        },
    },
}


def _is_context_overflow(error: Exception) -> bool:
    return bool(_CONTEXT_OVERFLOW_RE.search(str(error)))


def _context_overflow_message(error: Exception) -> str:
    match = _OVERFLOW_NUMBERS_RE.search(str(error))
    if match:
        needed, allowed = match.group(1), match.group(2)
        return (
            f"model context too small: prompt needs ~{needed} tokens, model allows {allowed}. "
            "Remove files from the task scope or use a profile with a larger num_ctx."
        )
    return (
        "model context too small for this task's prompt. "
        "Remove files from the task scope or use a profile with a larger num_ctx."
    )


def _repair_json_control_chars(text: str) -> str:
    """Escape raw control characters inside JSON string literals."""
    out: list[str] = []
    in_string = False
    escaping = False
    for char in text:
        if not in_string:
            out.append(char)
            if char == '"':
                in_string = True
            continue
        if escaping:
            out.append(char)
            escaping = False
            continue
        if char == "\\":
            out.append(char)
            escaping = True
        elif char == '"':
            out.append(char)
            in_string = False
        elif char == "\n":
            out.append("\\n")
        elif char == "\r":
            out.append("\\r")
        elif char == "\t":
            out.append("\\t")
        elif ord(char) < 0x20:
            out.append(f"\\u{ord(char):04x}")
        else:
            out.append(char)
    return "".join(out)


def _repair_json_string_quotes(text: str) -> str:
    """Escape unescaped quotes that sit inside broken JSON string values."""
    out: list[str] = []
    in_string = False
    escaping = False
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if not in_string:
            out.append(char)
            if char == '"':
                in_string = True
            index += 1
            continue
        if escaping:
            out.append(char)
            escaping = False
            index += 1
            continue
        if char == "\\":
            out.append(char)
            escaping = True
            index += 1
            continue
        if char == '"':
            lookahead = index + 1
            while lookahead < length and text[lookahead] in " \t\r\n":
                lookahead += 1
            if lookahead >= length or text[lookahead] in ",}]:":
                out.append(char)
                in_string = False
            else:
                out.append('\\"')
            index += 1
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _recover_edits_json(content: Any) -> dict[str, Any] | None:
    """Remove one redundant patch label from an otherwise strict edits candidate."""
    if not isinstance(content, str) or not content.lstrip().startswith("{"):
        return None
    fixed, count = re.subn(r'"patch"\s*:\s*(?="edits"\s*:)', "", content)
    if count != 1:
        return None

    def unique_object(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate key")
        return obj

    try:
        obj = json.loads(fixed, object_pairs_hook=unique_object)
        if set(obj) != {"status", "summary", "edits"} or obj["status"] != "candidate":
            return None
        if not isinstance(obj["summary"], str) or not obj["summary"].strip():
            return None
        if not isinstance(obj["edits"], list) or not obj["edits"]:
            return None
        for edit in obj["edits"]:
            if not isinstance(edit, dict) or set(edit) != {"file", "search", "replace"}:
                return None
            if not all(isinstance(value, str) for value in edit.values()):
                return None
        json.dumps(obj, ensure_ascii=False).encode("utf-8")
        return obj
    except (ValueError, RecursionError):
        return None


def _parse_json_object_text(content: Any) -> tuple[dict[str, Any], bool]:
    """Parse a model JSON object, tolerating malformed string contents."""
    if not isinstance(content, str) or not content.strip():
        raise ValueError("final model response has no JSON content")
    cleaned = content.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    candidates = [cleaned]
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start and (start, end + 1) != (0, len(cleaned)):
        candidates.append(cleaned[start : end + 1])
    last_error: json.JSONDecodeError | None = None
    for candidate in candidates:
        fixed = _repair_json_control_chars(candidate)
        quoted = _repair_json_string_quotes(fixed)
        for variant in (candidate, fixed, quoted):
            try:
                value = json.loads(variant)
            except json.JSONDecodeError as error:
                last_error = error
                continue
            if not isinstance(value, dict):
                raise ValueError("final model response must be a JSON object")
            return value, variant != candidate
    if last_error is not None:
        raise last_error
    raise ValueError("final model response has no JSON content")


class Controller:
    def __init__(
        self,
        model: ModelClient,
        workspace_root: str,
        *,
        max_turns: int | None = None,
        max_same_call: int = 1,
        max_tool_result_bytes: int = 64_000,
        max_files: int = 5,
        max_patch_bytes: int = 128_000,
        max_patch_files: int = 2,
        max_context_bytes: int = 128_000,

        max_retries: int = 1,
        max_repair_rounds: int = 2,
        recover_edits_json: bool = False,
        recover_check_quotes: bool = False,
        direct_edits: bool = False,

        preflight_budget: TaskBudget = TaskBudget(),
        cancel_event: Event | None = None,
        system_contract: str | None = None,
        blocked_tools: set[str] | None = None,
    ) -> None:
        if max_turns is not None and (type(max_turns) is not int or max_turns <= 0):
            raise ValueError("controller limits are invalid")
        if max_same_call <= 0 or max_retries < 0:
            raise ValueError("controller limits are invalid")
        if max_retries > 10:
            raise ValueError("max_retries exceeds hard cap of 10")
        if type(max_repair_rounds) is not int or not 0 <= max_repair_rounds <= 5:
            raise ValueError('max_repair_rounds must be an integer between 0 and 5')
        if not isinstance(preflight_budget, TaskBudget):
            raise ValueError("preflight_budget must be a TaskBudget")
        self.model = model
        self._read_window = getattr(getattr(model, "profile", None), "num_ctx", None)
        self.workspace_root = workspace_root
        self.max_turns = max_turns
        self.max_same_call = max_same_call
        self.max_tool_result_bytes = max_tool_result_bytes
        self.max_files = max_files
        self.max_patch_bytes = max_patch_bytes
        self.max_patch_files = max_patch_files
        self.max_context_bytes = max_context_bytes
        self.max_retries = max_retries
        self.max_repair_rounds = max_repair_rounds
        self.recover_edits_json = recover_edits_json
        self.recover_check_quotes = recover_check_quotes
        self.direct_edits = direct_edits
        self._scratch_cache = None
        self.preflight_budget = preflight_budget
        self.cancel_event = cancel_event
        self.completion_event: Event | None = None
        self._tracks_completion = True
        self.system_contract = system_contract or SYSTEM_CONTRACT
        self.blocked_tools = set(blocked_tools or ())
        self._secrets_redacted = 0
        self._redacted_message_ids: dict[int, dict[str, Any]] = {}

    def _diagnostic_profile(self):
        model = self.model
        for _ in range(4):
            profile = getattr(model, "profile", None)
            if profile is not None:
                return profile
            model = getattr(model, "__wrapped__", None) or getattr(model, "_model", None)
            if model is None:
                return None
        return None

    def _finalize_result(self, result: dict[str, Any]) -> dict[str, Any]:
        finalized, count = redact_result(result)
        self._secrets_redacted += count
        finalized.setdefault("test_edits", False)
        finalized.setdefault("test_files", [])
        finalized["redacted_secrets"] = self._secrets_redacted
        return finalized

    def run(
        self,
        task: TaskEnvelope,
        *,
        cancel_event: Event | None = None,
        completion_event: Event | None = None,
        apply: bool = False,
    ) -> dict[str, Any]:
        audit: list[dict[str, Any]] = [{"event": "task_received", "task_id": task.id}]
        completion_event = completion_event or self.completion_event
        self._secrets_redacted = 0
        self._redacted_message_ids = {}
        try:
            report = preflight(task, self.preflight_budget)
            if not report.accepted:
                if completion_event is not None:
                    completion_event.set()
                return self._finalize_result(
                    self._failure(
                        "failed",
                        "preflight_rejected",
                        report.reason or "preflight_rejected",
                        audit,
                    )
                )
            before_redaction = self._secrets_redacted
            messages = self._initial_messages(task)
            if self._secrets_redacted > before_redaction:
                audit.append({
                    "event": "secrets_redacted",
                    "scope": "initial_context",
                    "count": self._secrets_redacted - before_redaction,
                })
        except ValueError as error:
            if completion_event is not None:
                completion_event.set()
            return self._finalize_result(
                self._failure("needs_context", "context_limit", str(error), audit)
            )

        executor: ThreadPoolExecutor | None = None
        try:
            active_cancel = cancel_event or self.cancel_event
            tools = BoundedRepositoryTools(
                self.workspace_root,
                task,
                max_tool_result_bytes=self.max_tool_result_bytes,
                max_files=self.max_files,
                max_patch_bytes=self.max_patch_bytes,
                max_patch_files=self.max_patch_files,
                cancel_event=active_cancel,
                blocked_tools=self.blocked_tools,
            )
            seen_calls: dict[str, int] = {}
            observed_checks: dict[str, dict[str, Any]] = {}
            attempts: list[dict[str, Any]] = []
            last_validation_issues: list[str] = []
            viewed_files: set[str] = set()
            last_patch: list[str] = []
            retries = 0
            executor = ThreadPoolExecutor(max_workers=1)
            result = self._run_turns(
                task,
                messages,
                tools,
                active_cancel,
                seen_calls,
                observed_checks,
                attempts,
                last_validation_issues,
                viewed_files,
                last_patch,
                retries,
                executor,
                audit,
                apply=apply,
            )
            result = self._finalize_result(result)
            result['model_calls'] = sum(e.get('event') == 'model_request' for e in audit)
            counts = [e.get('eval_tokens') for e in audit if e.get('event') == 'model_response']
            result['eval_count'] = sum(counts) if counts and all(type(n) is int for n in counts) else None
            return result
        finally:
            if executor is None:
                if completion_event is not None:
                    completion_event.set()
            else:
                executor.shutdown(wait=False, cancel_futures=True)
                if completion_event is not None:
                    Thread(
                        target=self._wait_for_executor,
                        args=(executor, completion_event),
                        daemon=True,
                    ).start()

    @staticmethod
    def _wait_for_executor(executor: ThreadPoolExecutor, completion_event: Event) -> None:
        try:
            executor.shutdown(wait=True)
        finally:
            completion_event.set()

    def _redact_outbound_messages(
        self, messages: list[dict[str, Any]], audit: list[dict[str, Any]], turn: int
    ) -> None:
        total = 0
        present = {id(message): message for message in messages if isinstance(message, dict)}
        # Hold references while deciding what was already redacted so a freed
        # dict cannot hand its id to a new message after compaction.
        self._redacted_message_ids = {
            key: value
            for key, value in self._redacted_message_ids.items()
            if present.get(key) is value
        }
        patch_keys = frozenset({"patch", "edits", "last_patch", "resolved_patch"})
        for message in messages:
            if not isinstance(message, dict):
                continue
            message_id = id(message)
            if self._redacted_message_ids.get(message_id) is message:
                continue
            self._redacted_message_ids[message_id] = message
            content = message.get("content")
            if isinstance(content, str):
                redacted, count = redact_json_text(content, preserve_keys=patch_keys)
                if count:
                    message["content"] = redacted
                    total += count
            if message.get("tool_calls"):
                redacted_calls, count = redact_data(
                    message["tool_calls"], preserve_keys=patch_keys
                )
                if count:
                    message["tool_calls"] = redacted_calls
                    total += count
        if total:
            self._secrets_redacted += total
            audit.append({
                "event": "secrets_redacted",
                "scope": "model_context",
                "turn": turn,
                "count": total,
            })

    def _render_tool_content(
        self,
        name: str,
        payload: Any,
        audit: list[dict[str, Any]],
        turn: int,
        *,
        mark_data: bool = False,
        text_read: bool = False,
    ) -> str:
        if mark_data:
            payload = mark_tool_result(name, payload)
        payload = mark_error_fields(payload)
        preserve = frozenset({"patch", "edits"}) if name == "propose_patch" else frozenset()
        display, count = redact_data(payload, preserve_keys=preserve)
        if count:
            self._secrets_redacted += count
            audit.append({
                "event": "secrets_redacted",
                "scope": "tool_result",
                "name": name,
                "turn": turn,
                "count": count,
            })
        if text_read:
            metadata = {k: v for k, v in display.items() if k != "content"}
            return json.dumps(metadata, ensure_ascii=False) + "\n" + display["content"]
        return json.dumps(display, ensure_ascii=False)

    def _call_model(
        self,
        messages: list[dict[str, Any]],
        menu: list[dict[str, Any]],
        response_format: dict[str, Any] | None,
    ) -> tuple[dict[str, Any], bool]:
        if response_format is None:
            return self.model.chat(messages, tools=menu), False
        try:
            return self.model.chat(messages, tools=menu, response_format=response_format), True
        except TypeError as error:
            if "response_format" not in str(error):
                raise
            return self.model.chat(messages, tools=menu), False

    def _run_turns(
        self,
        task: TaskEnvelope,
        messages: list[dict[str, Any]],
        tools: BoundedRepositoryTools,
        active_cancel: Event | None,
        seen_calls: dict[str, int],
        observed_checks: dict[str, dict[str, Any]],
        attempts: list[dict[str, Any]],
        last_validation_issues: list[str],
        viewed_files: set[str],
        last_patch: list[str],
        retries: int,
        executor: ThreadPoolExecutor,
        audit: list[dict[str, Any]],
        *,
        apply: bool = False,
    ) -> dict[str, Any]:
        last_invalid_candidate: dict[str, Any] | None = None
        repairs = 0
        verified_rounds = 0
        best_candidate = None
        best_failures = float('inf')
        initial_messages = list(messages)
        focused_read = False
        direct = False
        previous_failed_patch = None
        turn = 0
        forced_final_used = False
        force_final_reason: str | None = None
        while True:
            turn += 1
            if self.max_turns is not None and turn > self.max_turns + repairs:
                break
            if active_cancel is not None and active_cancel.is_set():
                return self._failure("failed", "cancelled", "task was cancelled", audit)
            forced_final_turn = False
            if force_final_reason is not None:
                reason = force_final_reason
                force_final_reason = None
                forced_final_messages = self._final_turn_messages(task, last_patch)
                if forced_final_messages is None:
                    return self._failure(
                        "failed",
                        "context_limit",
                        f"cumulative context exceeds max_context_bytes={self.max_context_bytes}",
                        audit,
                    )
                messages = forced_final_messages
                forced_final_used = True
                forced_final_turn = True
                audit.append({"event": "forced_final_turn", "reason": reason, "turn": turn})
            else:
                if self._messages_size(messages) > self.max_context_bytes:
                    messages = self._compact_messages(messages, audit=audit)
                if self._messages_size(messages) > self.max_context_bytes:
                    if forced_final_used:
                        return self._failure(
                            "failed",
                            "context_limit",
                            f"cumulative context exceeds max_context_bytes={self.max_context_bytes}",
                            audit,
                        )
                    forced_final_messages = self._final_turn_messages(task, last_patch)
                    if forced_final_messages is None:
                        return self._failure(
                            "failed",
                            "context_limit",
                            f"cumulative context exceeds max_context_bytes={self.max_context_bytes}",
                            audit,
                        )
                    messages = forced_final_messages
                    forced_final_used = True
                    forced_final_turn = True
                    audit.append({"event": "forced_final_turn", "reason": "context_limit", "turn": turn})
            audit.append({"event": "model_request", "turn": turn, "message_count": len(messages)})
            try:
                menu = [] if forced_final_turn else self._tools_for_task(task)
                if (
                    not forced_final_turn
                    and focused_read
                    and len(task.files) == 1
                    and not last_patch
                    and self.max_repair_rounds
                ):
                    menu = [d for d in menu if d["function"]["name"] in ("propose_patch", "search_text")]
                response_format = None
                if forced_final_turn:
                    response_format = {
                        "type": "json_schema",
                        "json_schema": {
                            "name": "final_result",
                            "strict": True,
                            "schema": _FINAL_RESULT_SCHEMA,
                        },
                    }
                elif direct:
                    menu = []
                    response_format = _DIRECT_EDITS_FORMAT
                self._redact_outbound_messages(messages, audit, turn)
                future = executor.submit(self._call_model, messages, menu, response_format)
                while True:
                    try:
                        response, schema_requested = future.result(timeout=0.05)
                        break
                    except (TimeoutError, FuturesTimeoutError):
                        if active_cancel is not None and active_cancel.is_set():
                            # ponytail: the abandoned chat thread keeps running
                            # until its own ~30s HTTP timeout.
                            return self._failure("failed", "cancelled", "task was cancelled", audit)

            except Exception as error:  # model boundary: normalize executor failures
                if getattr(error, 'kind', None) == 'model_call_budget_exhausted':
                    result = best_candidate if best_candidate is not None else {'status': 'failed'}
                    result['error'] = {'kind': 'model_call_budget_exhausted', 'message': 'max_model_calls exhausted'}
                    result['audit'] = audit
                    return result
                if getattr(error, 'kind', None) == 'thinking_truncated':
                    return self._failure('failed', 'thinking_truncated', str(error), audit)
                if best_candidate is not None:
                    best_candidate['error'] = {'kind': 'repair_interrupted', 'message': 'model failed during repair'}
                    best_candidate['audit'] = audit
                    return best_candidate
                if last_invalid_candidate is not None:
                    return last_invalid_candidate
                if _is_context_overflow(error):
                    if not forced_final_used:
                        force_final_reason = "context_overflow"
                        audit.append({"event": "context_overflow", "turn": turn, "action": "forced_final_turn"})
                        continue
                    failure = self._failure(
                        "failed", "context_overflow", _context_overflow_message(error), audit
                    )
                    diagnosis = classify_diagnostic_error(error, profile=self._diagnostic_profile(), stage="endpoint")
                    failure["error"]["hint"] = diagnosis.get("hint")
                    failure["error"]["stage"] = diagnosis.get("stage")
                    return failure
                diagnosis = classify_diagnostic_error(
                    error, profile=self._diagnostic_profile(), stage="endpoint"
                )
                failure = self._failure("failed", diagnosis["kind"], diagnosis["message"], audit)
                if diagnosis.get("hint"):
                    failure["error"]["hint"] = diagnosis["hint"]
                failure["error"]["stage"] = diagnosis.get("stage")
                return failure
            reason = None
            if isinstance(response, dict):
                reason = response.get("finish_reason") or response.get("done_reason")
            # Provider fields may contain arbitrary text. Keep only known labels.
            if reason not in (None, "stop", "length", "tool_calls", "content_filter", "unload"):
                reason = "other"
            audit.append({
                "event": "model_response",
                "finish_reason": reason,
                "schema_requested": schema_requested,
                "turn": turn,
                "eval_tokens": response.get('eval_count') if isinstance(response, dict) and type(response.get('eval_count')) is int else None,
                "eval_duration_ns": int(response.get("eval_duration") or 0) if isinstance(response, dict) else 0,
            })
            thinking = response.get('_thinking') if isinstance(response, dict) else None
            if isinstance(thinking, dict) and type(thinking.get('observed')) is bool:
                audit.append({'event': 'thinking_observation', 'observed': thinking['observed'], 'server_honored': None})
            message = response.get("message") if isinstance(response, dict) else None
            if not isinstance(message, dict):
                if retries < self.max_retries:
                    retries += 1
                    attempts.append({"attempt": retries, "reason": "invalid_response"})
                    messages.append({"role": "user", "content": "Верни только объект JSON результата задачи."})
                    audit.append({"event": "retry", "reason": "invalid_response"})
                    continue
                attempts.append({"attempt": retries + 1, "reason": "invalid_response"})
                return self._escalation(
                    task,
                    reason="invalid_response",
                    attempts=attempts,
                    validation_issues=last_validation_issues,
                    viewed_files=viewed_files,
                    last_patch=last_patch,
                    observed_checks=observed_checks,
                    audit=audit,
                )

            tool_calls = message.get("tool_calls") or []
            text_parse_errors: list[str] = []
            if not tool_calls:
                compatible_call = self._decode_content_tool_call(message.get("content"))
                if compatible_call is not None:
                    message = dict(message)
                    message["tool_calls"] = [compatible_call]
                    message["content"] = ""
                    tool_calls = message["tool_calls"]
                    audit.append({"event": "content_tool_call_compatibility", "turn": turn})
                else:
                    allowed = [d["function"]["name"] for d in menu]
                    found = extract_tool_calls(message.get("content") or "", allowed_names=allowed)
                    text_parse_errors = list(found.errors)
                    if found.errors:
                        audit.append({
                            "event": "text_tool_call_parse_errors",
                            "turn": turn,
                            "errors": list(found.errors),
                        })
                    if found.calls:
                        message = dict(message)
                        message["tool_calls"] = found.calls
                        message["content"] = found.remaining_text
                        tool_calls = message["tool_calls"]
                        audit.append({
                            "event": "text_tool_call_promoted",
                            "turn": turn,
                            "formats": found.formats_detected,
                        })
            if forced_final_turn and tool_calls:
                audit.append({"event": "forced_final_tool_calls_ignored", "turn": turn})
                if last_patch:
                    break
                return self._failure(
                    "failed",
                    "context_limit",
                    f"cumulative context exceeds max_context_bytes={self.max_context_bytes}",
                    audit,
                )
            if tool_calls:
                messages.append(message)
                scratch_check_passed = False
                start_direct = False
                for call in tool_calls:
                    name = None
                    call_id = None
                    try:
                        name, arguments, call_id = self._decode_tool_call(call)
                        arguments, arg_renames = self._heal_tool_arguments(name, arguments)
                        if arg_renames:
                            audit.append({
                                "event": "tool_arguments_healed",
                                "name": name,
                                "renames": arg_renames,
                                "turn": turn,
                            })
                        scratch_test = name == "run_tests" and self.max_repair_rounds > 0
                        if scratch_test:
                            # Scratch dispatch bypasses tools.execute on the original workspace.
                            tools.require_unblocked(name, arguments)
                        if scratch_test and self.recover_check_quotes and set(arguments) == {"command"}:
                            requested = arguments["command"]
                            if isinstance(requested, str) and requested not in task.checks:
                                # Match forward from trusted checks. Never unescape a shell command.
                                for check in task.checks:
                                    if requested == check.replace('"', '\\"'):
                                        arguments = {"command": check}
                                        audit.append({"event": "check_quotes_recovered", "turn": turn})
                                        break
                        signature_arguments = arguments
                        if scratch_test and self.recover_check_quotes and last_patch:
                            # The same command on a different proposed patch is a new check.
                            signature_arguments = {"arguments": arguments, "patch": last_patch[-1]}
                        if name == "list_files" and "path" not in signature_arguments:
                            signature_arguments = {**arguments, "path": "."}
                        signature = json.dumps(
                            {"name": name, "arguments": signature_arguments},
                            ensure_ascii=False,
                            sort_keys=True,
                        )
                        seen_calls[signature] = seen_calls.get(signature, 0) + 1
                        duplicate_skipped = False
                        if seen_calls[signature] > self.max_same_call:
                            if last_patch:
                                result = {
                                    "ok": True,
                                    "patch": last_patch[-1],
                                    "message": f"{name} already executed with valid patch. Conclude now.",
                                }
                                audit.append({"event": "tool_call_skipped_duplicate", "name": name, "turn": turn})
                                duplicate_skipped = True
                            elif seen_calls[signature] == self.max_same_call + 1:
                                result = {
                                    "ok": True,
                                    "repeated": True,
                                    "message": (
                                        f"{name} was already called with identical arguments; "
                                        "repeat gives no new information. Change the call or call propose_patch with edits."
                                    ),
                                }
                                audit.append({"event": "tool_call_repeat_instruction", "name": name, "turn": turn})
                                duplicate_skipped = True
                            else:
                                return self._failure(
                                    "failed",
                                    "duplicate_tool_call",
                                    f"repeated tool call: {name}",
                                    audit,
                                )
                        else:
                            audit.append({"event": "tool_call", "name": name, "arguments": arguments, "turn": turn})
                            if scratch_test:
                                from dataclasses import replace
                                command = arguments.get('command')
                                if command not in task.checks:
                                    raise ToolPolicyError('command is not allowlisted')
                                checked_task = replace(task, checks=(command,))
                                verdict = verify_in_scratch(self.workspace_root, last_patch[-1] if last_patch else '',
                                                            checked_task, cancel_event=active_cancel, audit=audit)
                                if verdict.state == 'cancelled':
                                    raise ToolCancelled('task was cancelled')
                                if not verdict.checks:
                                    raise ToolPolicyError(verdict.detail or 'scratch check unavailable')
                                check_result = verdict.checks[0]
                                if not last_patch and not verdict.passed:
                                    result = {
                                        "ok": False,
                                        "error_code": "propose_patch_first",
                                        "message": (
                                            "No patch has been proposed yet and the check failed on the "
                                            "unmodified workspace. Call propose_patch with edits; run_tests "
                                            "will verify the proposed patch."
                                        ),
                                        "command": check_result.get("command", command),
                                        "passed": False,
                                        "exit_code": check_result.get("exit_code"),
                                        "evidence": check_result.get("evidence", ""),
                                        "stdout": "",
                                        "stderr": "",
                                    }
                                    audit.append({"event": "run_tests_before_patch_failed", "turn": turn})
                                else:
                                    result = check_result
                                scratch_check_passed = bool(verdict.passed)
                            else:
                                result = tools.execute(name, arguments)
                        if not duplicate_skipped:
                            if name == "read_file":
                                if type(self._read_window) is int and self._read_window > 0:
                                    # Reserve most of the token window for tools, history and generation.
                                    result = focus_large_read(result, task.goal, self._read_window)
                                    focused_read = "start_line" in result
                                start_direct = (
                                    self.direct_edits and not direct and not last_patch
                                    and len(task.files) == 1 and len(tool_calls) == 1
                                    and bool(task.checks) and self.max_repair_rounds > 0
                                    and not text_parse_errors and result.get("truncated") is False
                                    and "start_line" not in result
                                )
                                path = arguments.get("path")
                                if isinstance(path, str):
                                    viewed_files.add(path)
                            elif name == "search_text":
                                for path in (arguments.get("paths") or list(task.files)):
                                    if isinstance(path, str):
                                        viewed_files.add(path)
                            elif name == "list_files":
                                for path in result.get("files", []):
                                    if isinstance(path, str):
                                        viewed_files.add(path)
                            elif name == "propose_patch":
                                if result.get("ok", True) is not False:
                                    patch = result.get("patch")
                                    if isinstance(patch, str):
                                        last_patch[:] = [patch]
                            if name == "run_tests" and "passed" in result:
                                observed_checks[arguments["command"]] = {
                                    "command": arguments["command"],
                                    "passed": result["passed"],
                                    "evidence": result["evidence"],
                                    "stdout": result.get("stdout", ""),
                                    "stderr": result.get("stderr", ""),
                                    "exit_code": result.get("exit_code"),
                                }
                        tool_message: dict[str, Any] = {
                            "role": "tool",
                            "tool_name": name,
                            "content": self._render_tool_content(
                                name, result, audit, turn, mark_data=not duplicate_skipped, text_read=start_direct
                            ),
                        }
                        if call_id is not None:
                            tool_message["tool_call_id"] = call_id
                        messages.append(tool_message)
                        audit.append({"event": "tool_result", "name": name, "turn": turn})
                    except ToolPolicyError as error:
                        audit.append({"event": "tool_policy_error", "name": name, "error": str(error), "turn": turn})
                        tool_payload = tool_policy_prescription(name, str(error))
                        tool_message = {
                            "role": "tool",
                            "tool_name": name,
                            "content": self._render_tool_content(name, tool_payload, audit, turn),
                        }
                        if call_id is not None:
                            tool_message["tool_call_id"] = call_id
                        messages.append(tool_message)
                        audit.append({"event": "tool_result", "name": name, "turn": turn})
                    except (ValueError, TypeError, json.JSONDecodeError) as error:
                        # Malformed tool-call arguments (e.g. truncated JSON) are
                        # fed back as a structured prescription so the model can
                        # re-issue a valid tool call within the turn budget,
                        # mirroring the ToolPolicyError branch above — never a
                        # raw parser error surfaced to the caller.
                        audit.append({
                            "event": "tool_json_error",
                            "name": name,
                            "error": str(error),
                            "turn": turn,
                        })
                        tool_payload = {
                            "ok": False,
                            "status": "error",
                            "error_code": "invalid_json",
                            "error": str(error),
                            "hint": (
                                "Твой tool-call не удалось разобрать как валидный JSON. "
                                'Верни аргументы как СТРОГО один JSON-объект, например '
                                '{"file": "src/main.py", "search": "...", "replace": "..."}. '
                                "Без текста до и после, без markdown-разметки."
                            ),
                        }
                        tool_message: dict[str, Any] = {
                            "role": "tool",
                            "tool_name": name or "unknown",
                            "content": self._render_tool_content(
                                name or "unknown", tool_payload, audit, turn
                            ),
                        }
                        if call_id is not None:
                            tool_message["tool_call_id"] = call_id
                        messages.append(tool_message)
                        audit.append({"event": "tool_result", "name": name or "unknown", "turn": turn})
                    except ToolCancelled:
                        return self._failure("failed", "cancelled", "task was cancelled", audit)
                if start_direct:
                    direct = True
                    audit.append({"event": "direct_edits", "turn": turn})
                    messages.append({
                        "role": "user",
                        "content": "The entire allowed file is above. Return a candidate JSON with minimal edits now. "
                                   "Copy search exactly. The controller will test the edits.",
                    })
                    # Preserve one complete read exchange and its instruction across repairs.
                    initial_messages.extend(messages[-3:])
                if scratch_check_passed and last_patch:
                    accepted = self._accept_verified_last_patch(
                        task,
                        last_patch,
                        observed_checks,
                        audit,
                        active_cancel=active_cancel,
                        apply=apply,
                        verified_rounds=verified_rounds,
                    )
                    if accepted is not None:
                        return accepted
                if text_parse_errors:
                    messages.append({
                        "role": "user",
                        "content": json.dumps(
                            {
                                "error": "TOOL_CALL_PARSE_FAILED",
                                "issues": text_parse_errors,
                                "instruction": "Исправь повреждённые элементы tool-call batch и повтори только их.",
                            },
                            ensure_ascii=False,
                        ),
                    })
                continue

            if text_parse_errors:
                messages.append(message)
                messages.append({
                    "role": "user",
                    "content": json.dumps(
                        {
                            "error": "TOOL_CALL_PARSE_FAILED",
                            "issues": text_parse_errors,
                            "instruction": "Исправь повреждённые элементы tool-call batch и повтори только их.",
                        },
                        ensure_ascii=False,
                    ),
                })
                if forced_final_turn:
                    if last_patch:
                        break
                    return self._failure(
                        "failed",
                        "context_limit",
                        f"cumulative context exceeds max_context_bytes={self.max_context_bytes}",
                        audit,
                    )
                continue

            content = message.get("content")
            recovered = None
            if self.recover_edits_json and reason == "stop" and task.checks and self.max_repair_rounds:
                recovered = _recover_edits_json(content)
            try:
                if recovered is None:
                    parsed_result, json_repaired = self._parse_final_result_checked(content)
                else:
                    parsed_result, json_repaired = recovered, False
                    audit.append({"event": "edits_json_recovered", "turn": turn})
            except (TypeError, ValueError, json.JSONDecodeError) as error:
                # The decoder position refers to the last attempted JSON variant.
                syntax = isinstance(error, json.JSONDecodeError)
                audit.append({
                    "event": "final_parse_error",
                    "turn": turn,
                    "kind": "json_syntax" if syntax else (
                        "empty" if not isinstance(content, str) or not content.strip() else "not_object"
                    ),
                    "content_chars": len(content) if isinstance(content, str) else 0,
                    "starts_with_object": isinstance(content, str) and content.lstrip().startswith("{"),
                    "position": error.pos if syntax else None,
                })
                if not forced_final_turn and retries < self.max_retries:
                    retries += 1
                    attempts.append({"attempt": retries, "reason": "invalid_json"})
                    messages.append(message)
                    messages.append({
                        "role": "user",
                        "content": json_syntax_prescription(str(error)),
                    })
                    audit.append({"event": "retry", "reason": "invalid_json"})
                    continue
                attempts.append({"attempt": retries + 1, "reason": "invalid_json"})
                if forced_final_turn and last_patch:
                    break
                return self._escalation(
                    task,
                    reason="invalid_json",
                    attempts=attempts,
                    validation_issues=last_validation_issues,
                    viewed_files=viewed_files,
                    last_patch=last_patch,
                    observed_checks=observed_checks,
                    audit=audit,
                )
            if json_repaired:
                audit.append({"event": "json_repaired_tolerant", "scope": "final_result"})
            result = dict(parsed_result)
            for controller_field in (
                "audit",
                "applied",
                "error",
                "post_apply_checks",
                "validation",
                "verification",
                "selection",
                "model_calls",
                "eval_count",
                "workspace_modified",
                "workspace_state",
                "rolled_back",
            ):
                result.pop(controller_field, None)
            if "status" not in result:
                result["status"] = "candidate"
            if "risks" not in result:
                result["risks"] = []

            lifted, nested_repaired = self._lift_embedded_edits(result)
            if lifted:
                audit.append({"event": "embedded_edits_json_normalized"})
                if nested_repaired:
                    audit.append({"event": "json_repaired_tolerant", "scope": "embedded_edits"})
            if result.get("edits") and result.get("patch"):
                result.pop("patch", None)
                audit.append({"event": "redundant_patch_normalized_to_edits"})
            if not result.get("patch") and not result.get("edits") and last_patch:
                result["patch"] = last_patch[-1]
                audit.append({"event": "patch_reused_from_tool_proposal"})


            result["checks"] = [
                dict(observed_checks[command])
                for command in task.checks
                if command in observed_checks and observed_checks[command].get("passed") is True
            ]
            report = validate_candidate(
                result,
                task,
                max_patch_bytes=self.max_patch_bytes,
                max_patch_files=self.max_patch_files,
                observed_checks=observed_checks,
                workspace_root=self.workspace_root,
            )

            # Semantic linter pre-gate (R18): catch syntax-level breakage before
            # the patch is accepted or applied, with a targeted prescription.
            lint_issues: list[str] = []
            gate_patch = report.resolved_patch or result.get("patch")
            if report.valid and isinstance(gate_patch, str) and gate_patch.strip():
                lint_report = lint_patch_in_memory(str(self.workspace_root), gate_patch)
                if not lint_report.valid:
                    lint_issues = [
                        f"{d.file}:{d.line}: {d.message}" for d in lint_report.diagnostics
                    ]

            result["validation"] = {
                "valid": report.valid,
                "changed_files": list(report.changed_files),
                "issues": list(report.issues),
                "lint_issues": lint_issues,
            }
            if report.resolved_patch:
                result["patch"] = report.resolved_patch
                result.pop("edits", None)

            annotate_test_edits(result, task, report.changed_files)
            # Explicit check targets are fixtures, even if a host accidentally
            # put one in task.files. Do not let a proposal repair its own judge.
            policy_issues = [
                *check_target_issues(task, report.changed_files),
                *test_edit_issues(task, report.changed_files),
            ]
            if policy_issues:
                report_issues = [*report.issues, *policy_issues]
                result['validation']['issues'] = report_issues
                result['validation']['valid'] = False
                lint_issues.extend(policy_issues)

            if not report.valid or lint_issues:
                last_invalid_candidate = dict(result)
                last_invalid_candidate["status"] = "rejected"
                last_invalid_candidate["audit"] = audit
                if forced_final_turn and last_patch:
                    break
                if (
                    not forced_final_turn
                    and (self.max_turns is None or turn < self.max_turns)
                    and retries < self.max_retries
                ):
                    retries += 1
                    all_issues = [*report.issues, *lint_issues]
                    last_validation_issues[:] = all_issues
                    prescription = prescribe_all(list(report.issues)) if not lint_issues else (
                        "Исправь синтаксические ошибки: " + "; ".join(lint_issues)
                    )
                    if direct and not lint_issues:
                        prescription = (
                            "Используй исходный файл выше. Каждый search должен точно совпадать "
                            "с одним блоком исходного текста. Верни исправленный массив edits."
                        )
                    feedback_msg = {
                        "role": "user",
                        "content": json.dumps(
                            {
                                "error": "CANDIDATE_VALIDATION_FAILED" if not lint_issues else "SEMANTIC_LINT_FAILED",
                                "issues": all_issues,
                                "instruction": f"ОШИБКА ВАЛИДАЦИИ: {prescription} Исправь эти поля и верни скорректированный JSON-объект.",
                            },
                            ensure_ascii=False,
                        ),
                    }
                    cleaned_assistant_message = dict(message)
                    try:
                        raw_content = message.get("content")
                        if isinstance(raw_content, str) and raw_content.strip():
                            parsed_c = json.loads(raw_content)
                            if isinstance(parsed_c, dict) and parsed_c.get("patch"):
                                parsed_c["patch"] = "<invalid_patch_omitted>"
                                cleaned_assistant_message["content"] = json.dumps(parsed_c, ensure_ascii=False)
                    except (json.JSONDecodeError, TypeError, KeyError, AttributeError):
                        pass
                    messages.append(cleaned_assistant_message)
                    messages.append(feedback_msg)
                    audit.append({
                        "event": "templated_feedback",
                        "reason": "semantic_lint_failed" if lint_issues else "candidate_validation_failed",
                        "issues": [*report.issues, *lint_issues],
                        "prescription": prescription,
                        "turn": turn,
                    })
                    continue

            candidate_valid = bool(report.valid) and not lint_issues
            result["status"] = "accepted" if candidate_valid else "rejected"
            result['verification'] = {'mode': 'none', 'rounds': 0}
            if candidate_valid and task.checks and self.max_repair_rounds:
                verified_rounds += 1
                verdict = self._verify_candidate(task, result.get('patch') or '', active_cancel, audit)
                result['checks'] = verdict.checks
                result['verification'] = {'mode': 'scratch', 'rounds': verified_rounds}
                if not verdict.passed:
                    result['status'] = 'rejected'
                    if verdict.state != 'failed':
                        result['verification']['mode'] = 'none'
                        result['error'] = {'kind': 'cancelled' if verdict.state == 'cancelled' else 'scratch_unavailable',
                                           'message': verdict.detail, 'state': verdict.state}
                        result['audit'] = audit
                        return result
                    failed = sum(c.get('passed') is not True for c in verdict.checks)
                    if failed < best_failures:
                        best_failures = failed
                        best_candidate = dict(result)
                    if repairs >= self.max_repair_rounds:
                        best_candidate['verification'] = {'mode': 'scratch', 'rounds': verified_rounds}
                        best_candidate['error'] = {'kind': 'repair_budget_exhausted',
                                                   'message': 'targeted checks failed after the repair budget'}
                        best_candidate['audit'] = audit
                        return best_candidate
                    repairs += 1
                    focused_read = False
                    feedback = test_failure_prescription(
                        verdict.checks, task.files, max_bytes=1250 if direct else 1500,
                        patch=result.get("patch", "") if direct else "",
                    )
                    # Keep one fixed baseline and only the latest candidate/failure.
                    previous = {'patch': result.get('patch', '')}
                    if direct and parsed_result.get("edits"):
                        previous = {"edits": [
                            {key: edit[key] for key in ("file", "search", "replace")}
                            for edit in parsed_result["edits"]
                        ]}
                        feedback["instruction"] += (
                            " The scratch copy was discarded. Use search from the ORIGINAL file, "
                            "not code from the failed replacement. Return the complete corrected edits."
                        )
                        if previous_failed_patch == result["patch"]:
                            feedback["instruction"] += " The patch is unchanged and failed. Choose a different implementation."
                        previous_failed_patch = result["patch"]
                    messages = [*initial_messages,
                                {'role': 'assistant', 'content': json.dumps(previous, ensure_ascii=False)},
                                {'role': 'user', 'content': json.dumps(feedback, ensure_ascii=False)}]
                    last_patch.clear()
                    seen_calls.clear()
                    observed_checks.clear()
                    audit.append({'event': 'repair_feedback', 'round': verified_rounds})
                    continue
            audit.append({"event": "candidate_validated", "valid": candidate_valid})
            if candidate_valid and apply:
                patch = report.resolved_patch or result.get("patch")
                if not isinstance(patch, str) or not patch.strip():
                    audit.append({"event": "apply_skipped", "reason": "candidate has no patch"})
                elif not task.checks:
                    result["status"] = "rejected"
                    self._add_risk(
                        result,
                        "apply_requires_checks",
                        "applying a non-empty patch requires at least one targeted check",
                    )
                    audit.append({"event": "apply_rejected", "reason": "apply_requires_checks"})
                else:
                    audit = self._apply_candidate(task, result, active_cancel, audit)
            elif apply:
                audit.append({"event": "apply_skipped", "reason": "candidate rejected"})
            if not report.valid or lint_issues:
                self._add_risk(
                    result,
                    "semantic_lint_failed" if lint_issues else "validation",
                    "; ".join(lint_issues) or "; ".join(report.issues),
                )
            result["audit"] = audit
            return result

        if best_candidate is not None:
            best_candidate['error'] = {'kind': 'repair_budget_exhausted', 'message': 'repair turn budget exhausted'}
            best_candidate['audit'] = audit
            return best_candidate
        if last_patch:
            candidate: dict[str, Any] = {
                "status": "candidate",
                "summary": "Propose patch completed before max turns",
                "patch": last_patch[-1],
                "checks": [
                    dict(observed_checks[command])
                    for command in task.checks
                    if command in observed_checks and observed_checks[command].get("passed") is True
                ],
                "risks": [],
            }
            report = validate_candidate(
                candidate,
                task,
                max_patch_bytes=self.max_patch_bytes,
                max_patch_files=self.max_patch_files,
                observed_checks=observed_checks,
                workspace_root=self.workspace_root,
            )
            annotate_test_edits(candidate, task, report.changed_files)
            # Same semantic lint gate as the in-loop path: a salvaged patch
            # must never be accepted with syntax errors.
            salvage_lint_issues: list[str] = []
            salvage_lint_issues.extend(check_target_issues(task, report.changed_files))
            salvage_lint_issues.extend(test_edit_issues(task, report.changed_files))
            if report.valid and isinstance(candidate.get("patch"), str) and candidate["patch"].strip():
                salvage_lint = lint_patch_in_memory(str(self.workspace_root), candidate["patch"])
                if not salvage_lint.valid:
                    salvage_lint_issues = [
                        f"{d.file}:{d.line}: {d.message}" for d in salvage_lint.diagnostics
                    ]
            candidate["validation"] = {
                "valid": report.valid,
                "changed_files": list(report.changed_files),
                "issues": list(report.issues),
                "lint_issues": salvage_lint_issues,
            }
            salvaged_valid = bool(report.valid) and not salvage_lint_issues
            candidate["status"] = "accepted" if salvaged_valid else "rejected"
            candidate['verification'] = {'mode': 'none', 'rounds': 0}
            if salvaged_valid and task.checks and self.max_repair_rounds:
                verdict = self._verify_candidate(task, candidate['patch'], active_cancel, audit)
                candidate['checks'] = verdict.checks
                candidate['verification'] = {'mode': 'scratch' if verdict.state in ('passed', 'failed') else 'none', 'rounds': 1}
                if not verdict.passed:
                    candidate['status'] = 'rejected'
                    candidate['error'] = {'kind': 'repair_budget_exhausted' if verdict.state == 'failed' else 'scratch_unavailable',
                                          'message': verdict.detail or 'salvaged patch failed checks'}
            if salvage_lint_issues:
                self._add_risk(candidate, "semantic_lint_failed", "; ".join(salvage_lint_issues))
            if apply and candidate['status'] == 'accepted' and candidate.get('patch'):
                audit = self._apply_candidate(task, candidate, active_cancel, audit)
            candidate["audit"] = audit
            audit.append({"event": "candidate_salvaged_from_last_patch", "valid": salvaged_valid})
            return candidate

        if attempts:
            return self._escalation(
                task,
                reason="max_turns",
                attempts=attempts,
                validation_issues=last_validation_issues,
                viewed_files=viewed_files,
                last_patch=last_patch,
                observed_checks=observed_checks,
                audit=audit,
            )
        return self._failure("failed", "max_turns", f"max_turns={self.max_turns} exceeded", audit)

    def _apply_candidate(self, task, result, cancel_event, audit):
        applied = mediated_apply(Path(self.workspace_root), result['patch'], task,
                                 cancel_event=cancel_event, audit=audit)
        result['post_apply_checks'] = applied.get('checks', [])
        result.setdefault('risks', []).extend(applied.pop('risks', []))
        error = applied.get('error')
        if isinstance(error, dict):
            self._add_risk(result, error['kind'], error.get('message', 'apply failed'))
        result.update(applied)
        return result.get('audit', audit)

    def _verify_candidate(self, task, patch, cancel_event, audit):
        key = None
        if self._scratch_cache is not None:
            fingerprint = workspace_fingerprint(self.workspace_root)
            if fingerprint is not None:
                key = (
                    str(self.workspace_root),
                    task.files,
                    task.checks,
                    task.allow_test_edits,
                    task.test_files,
                    fingerprint,
                    patch,
                )
        if key is not None and key in self._scratch_cache:
            audit.append({'event': 'scratch_duplicate_skipped'})
            return self._scratch_cache[key]
        verdict = verify_in_scratch(self.workspace_root, patch, task, cancel_event=cancel_event, audit=audit)
        if key is not None and verdict.state in ('passed', 'failed'):
            self._scratch_cache[key] = verdict
        return verdict

    def _accept_verified_last_patch(
        self,
        task: TaskEnvelope,
        last_patch: list[str],
        observed_checks: dict[str, dict[str, Any]],
        audit: list[dict[str, Any]],
        *,
        active_cancel: Event | None,
        apply: bool,
        verified_rounds: int,
    ) -> dict[str, Any] | None:
        # Early exit after a passing scratch check: only a fully validated and
        # independently re-verified tool-proposed patch may be accepted here.
        if not last_patch or not task.checks or not self.max_repair_rounds:
            return None
        patch = last_patch[-1]
        if not isinstance(patch, str) or not patch.strip():
            return None
        candidate: dict[str, Any] = {
            "status": "candidate",
            "summary": "Proposed patch verified by targeted scratch check",
            "patch": patch,
            "checks": [
                dict(observed_checks[command])
                for command in task.checks
                if command in observed_checks and observed_checks[command].get("passed") is True
            ],
            "risks": [],
        }
        report = validate_candidate(
            candidate,
            task,
            max_patch_bytes=self.max_patch_bytes,
            max_patch_files=self.max_patch_files,
            observed_checks=observed_checks,
            workspace_root=self.workspace_root,
        )
        lint_issues: list[str] = []
        gate_patch = report.resolved_patch or candidate.get("patch")
        if report.valid and isinstance(gate_patch, str) and gate_patch.strip():
            lint_report = lint_patch_in_memory(str(self.workspace_root), gate_patch)
            if not lint_report.valid:
                lint_issues = [
                    f"{d.file}:{d.line}: {d.message}" for d in lint_report.diagnostics
                ]
        candidate["validation"] = {
            "valid": report.valid,
            "changed_files": list(report.changed_files),
            "issues": list(report.issues),
            "lint_issues": lint_issues,
        }
        if report.resolved_patch:
            candidate["patch"] = report.resolved_patch
            candidate.pop("edits", None)
        annotate_test_edits(candidate, task, report.changed_files)
        policy_issues = [
            *check_target_issues(task, report.changed_files),
            *test_edit_issues(task, report.changed_files),
        ]
        if policy_issues:
            report_issues = [*report.issues, *policy_issues]
            candidate["validation"]["issues"] = report_issues
            candidate["validation"]["valid"] = False
            lint_issues.extend(policy_issues)
        if not report.valid or lint_issues:
            return None
        candidate["status"] = "accepted"
        candidate["verification"] = {"mode": "none", "rounds": 0}
        verdict = self._verify_candidate(task, candidate["patch"], active_cancel, audit)
        candidate["checks"] = verdict.checks
        candidate["verification"] = {"mode": "scratch", "rounds": verified_rounds + 1}
        if not verdict.passed:
            return None
        audit.append({"event": "candidate_validated", "valid": True})
        audit.append({"event": "early_accept_after_scratch_check", "turn_verified": verified_rounds + 1})
        if apply:
            audit = self._apply_candidate(task, candidate, active_cancel, audit)
        candidate["audit"] = audit
        return candidate

    def _final_turn_messages(
        self, task: TaskEnvelope, last_patch: list[str]
    ) -> list[dict[str, Any]] | None:
        instruction = (
            "Контекст почти заполнен. Не вызывай инструменты. Верни только финальный JSON "
            '{"status":"candidate","summary":"..."}; последний валидный патч подставит контроллер.'
        )
        detailed = {
            "error": "CONTEXT_LIMIT_REACHED",
            "instruction": instruction,
            "goal": task.goal,
            "files": list(task.files),
            "last_patch_available": bool(last_patch),
        }
        system = {"role": "system", "content": self.system_contract}
        short = {
            "role": "user",
            "content": json.dumps({"instruction": instruction}, ensure_ascii=False, separators=(",", ":")),
        }
        candidates = [
            [
                system,
                {
                    "role": "user",
                    "content": json.dumps(detailed, ensure_ascii=False, separators=(",", ":")),
                },
            ],
            [system, short],
            [short],
            [{"role": "user", "content": "Верни финальный JSON."}],
        ]
        for messages in candidates:
            if self._messages_size(messages) <= self.max_context_bytes:
                return messages
        return None

    def _run_post_apply_checks(
        self,
        task: TaskEnvelope,
        tools: BoundedRepositoryTools,
        active_cancel: Event | None,
        audit: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], bool]:
        return run_post_apply_checks(task, tools, active_cancel=active_cancel, audit=audit)

    @staticmethod
    def _add_risk(result: dict[str, Any], kind: str, message: str) -> None:
        risks = result.get("risks")
        if not isinstance(risks, list):
            risks = []
            result["risks"] = risks
        risks.append({"kind": kind, "message": message})

    @classmethod
    def _mark_rollback_failure(cls, result: dict[str, Any], detail: str) -> None:
        result["workspace_modified"] = True
        cls._add_risk(result, "rollback_failed", f"patch rollback failed: {detail}")

    def _messages_size(self, messages) -> int:
        return len(json.dumps(messages, ensure_ascii=False).encode("utf-8"))

    def _compact_messages(
        self, messages: list[dict[str, Any]], *, audit: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Compact messages by evicting historical tool-call exchanges older than 1 turn."""
        compacted, dropped = compact_tool_exchanges(messages, max_bytes=self.max_context_bytes)
        if dropped:
            tool_names = [m.get("tool_name") for m in dropped if m.get("role") == "tool"]
            audit.append({
                "event": "context_compacted",
                "dropped_messages_count": len(dropped),
                "dropped_tool_names": tool_names,
            })
        return compacted

    @staticmethod
    def _find_tool_exchange_blocks(messages: list[dict[str, Any]]) -> list[tuple[int, int]]:
        """Find atomic ranges [start, end) of assistant(tool_calls) and their corresponding tool results.

        Preserves messages[0] (system) and messages[1] (initial task envelope).
        """
        blocks: list[tuple[int, int]] = []
        i = 2
        n = len(messages)
        while i < n:
            msg = messages[i]
            if msg.get("role") == "assistant" and msg.get("tool_calls"):
                start = i
                j = i + 1
                while j < n and messages[j].get("role") == "tool":
                    j += 1
                blocks.append((start, j))
                i = j
            else:
                i += 1
        return blocks

    def _initial_messages(self, task: TaskEnvelope) -> list[dict[str, Any]]:
        payload = {
            "id": task.id,
            "goal": task.goal,
            "files": list(task.files),
            "context": wrap_untrusted(task.context) if task.context else "",
            "constraints": list(task.constraints),
            "checks": list(task.checks),
            "acceptance": list(task.acceptance),
            "data_boundary": DATA_BOUNDARY_INSTRUCTION,
            "limits": {
                "max_same_call": self.max_same_call,
                "max_tool_result_bytes": self.max_tool_result_bytes,
                "max_files": self.max_files,
                "max_patch_files": self.max_patch_files,
                **({"max_turns": self.max_turns} if self.max_turns is not None else {}),
            },
        }
        payload, redacted = redact_data(payload)
        self._secrets_redacted += redacted
        content = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(content.encode("utf-8")) > self.max_context_bytes:
            raise ValueError(f"task context exceeds max_context_bytes={self.max_context_bytes}")
        return [
            {"role": "system", "content": self.system_contract},
            {"role": "user", "content": content},
        ]

    @staticmethod
    def _decode_tool_call(call: Any) -> tuple[str, dict[str, Any], str | None]:
        if not isinstance(call, dict):
            raise ValueError("tool call must be an object")
        call_id = call.get("id")
        if call_id is not None and not isinstance(call_id, str):
            raise ValueError("tool call id must be a string")
        function = call.get("function")
        if not isinstance(function, dict):
            raise ValueError("tool call has no function object")
        name = function.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError("tool call has no function name")
        arguments = function.get("arguments", {})
        if isinstance(arguments, str):
            arguments = json.loads(arguments)
        if not isinstance(arguments, dict):
            raise ValueError("tool arguments must be an object")
        return name, arguments, call_id

    # Wrong-but-close argument names small models emit instead of the declared
    # schema properties (e.g. "filepath" for "path", "pattern" for "query").
    _TOOL_ARG_ALIASES = {
        "file": "path",
        "filename": "path",
        "filepath": "path",
        "pattern": "query",
        "text": "query",
        "cmd": "command",
        "diff": "patch",
    }

    @classmethod
    def _heal_tool_arguments(
        cls, name: str, arguments: dict[str, Any]
    ) -> tuple[dict[str, Any], list[str]]:
        """Repair wrong-but-close tool argument names against the tool schema.

        Matches a case/underscore-insensitive schema lookup plus an explicit
        alias map. Renames only when the candidate is a real property of this
        tool and not already present; ambiguous keys pass through unchanged so
        the normal error path still teaches the model the real schema.
        """
        if not isinstance(arguments, dict) or not arguments:
            return arguments, []
        definition = next(
            (d for d in TOOL_DEFINITIONS if d["function"]["name"] == name), None
        )
        if definition is None:
            return arguments, []
        properties = set(
            (definition["function"].get("parameters") or {}).get("properties") or ()
        )
        if not properties:
            return arguments, []

        def norm(key: str) -> str:
            return re.sub(r"[_\-\s]", "", key).lower()

        by_norm = {norm(k): k for k in properties}
        healed: dict[str, Any] = {}
        renames: list[str] = []
        for key, value in arguments.items():
            target = key
            if key not in properties:
                flat = norm(str(key))
                candidate = by_norm.get(flat)
                if candidate is None:
                    candidate = cls._TOOL_ARG_ALIASES.get(flat)
                if (
                    candidate is not None
                    and candidate in properties
                    and candidate not in arguments
                    and candidate not in healed
                ):
                    renames.append(f"{key} -> {candidate}")
                    target = candidate
            healed[target] = value
        return healed, renames

    @staticmethod
    def _decode_content_tool_call(content: Any) -> dict[str, Any] | None:
        if not isinstance(content, str) or not content.strip():
            return None
        try:
            payload = json.loads(content)
        except json.JSONDecodeError:
            return None
        if not isinstance(payload, dict):
            return None
        name = payload.get("name")
        arguments = payload.get("arguments")
        if not isinstance(name, str) or not name or not isinstance(arguments, (dict, str)):
            return None
        return {"function": {"name": name, "arguments": arguments}}

    def _tools_for_task(self, task: TaskEnvelope) -> list[dict[str, Any]]:
        if task.checks:
            candidates = TOOL_DEFINITIONS
        else:
            candidates = [
                definition
                for definition in TOOL_DEFINITIONS
                if definition["function"]["name"] != "run_tests"
            ]
        # Don't advertise tools that read-only/plan mode blocks — saves the model
        # from wasting turns on calls that are guaranteed to raise ToolPolicyError.
        if self.blocked_tools:
            candidates = [
                definition
                for definition in candidates
                if definition["function"]["name"] not in self.blocked_tools
            ]
        return candidates

    @staticmethod
    def _parse_final_result_checked(content: Any) -> tuple[dict[str, Any], bool]:
        return _parse_json_object_text(content)

    @staticmethod
    def _parse_final_result(content: Any) -> dict[str, Any]:
        return _parse_json_object_text(content)[0]

    @staticmethod
    def _lift_embedded_edits(result: dict[str, Any]) -> tuple[bool, bool]:
        patch = result.get("patch")
        if not isinstance(patch, str):
            return False, False
        stripped = patch.strip()
        if not stripped.startswith(("{", "```")):
            return False, False
        try:
            nested, repaired = _parse_json_object_text(patch)
        except (TypeError, ValueError, json.JSONDecodeError):
            return False, False
        edits = nested.get("edits")
        if not isinstance(edits, list) or not edits:
            if all(key in nested for key in ("file", "search", "replace")):
                edits = [{"file": nested["file"], "search": nested["search"], "replace": nested["replace"]}]
            else:
                return False, False
        if not result.get("edits"):
            result["edits"] = edits
        result.pop("patch", None)
        return True, repaired

    @staticmethod
    def _failure(status: str, kind: str, message: str, audit: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "status": status,
            "summary": message,
            "patch": "",
            "checks": [],
            "risks": [{"kind": kind, "message": message}],
            "error": {"kind": kind, "message": message},
            "audit": audit,
        }

    def _escalation(
        self,
        task: TaskEnvelope,
        *,
        reason: str,
        attempts: list[dict[str, Any]],
        validation_issues: list[str] | None = None,
        viewed_files: set[str],
        last_patch: list[str],
        observed_checks: dict[str, dict[str, Any]],
        audit: list[dict[str, Any]],
    ) -> dict[str, Any]:
        audit.append({"event": "escalation", "reason": reason, "attempts": len(attempts)})
        return {
            "status": "failed",
            "summary": f"retry budget exhausted: {reason}",
            "patch": "",
            "checks": [],
            "risks": [],
            "error": {"kind": "retry_budget_exhausted", "message": reason},
            "escalation": {
                "reason": reason,
                "task": {
                    "id": task.id,
                    "goal": task.goal,
                    "files": list(task.files),
                    "context": task.context,
                    "constraints": list(task.constraints),
                    "checks": list(task.checks),
                    "acceptance": list(task.acceptance),
                    "allow_test_edits": task.allow_test_edits,
                    "test_files": list(task.test_files),
                },
                "attempts": list(attempts),
                "viewed_files": sorted(viewed_files),
                "last_patch": last_patch[-1] if last_patch else "",
                "validation_issues": list(validation_issues or ()),
                "external_evidence": dict(observed_checks),
                "risks": [],
            },
            "audit": audit,
        }
