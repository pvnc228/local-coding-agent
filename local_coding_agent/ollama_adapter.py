"""Small, transport-independent adapter for the Ollama HTTP API."""

from __future__ import annotations

import codecs
import json
import re
import time
from dataclasses import dataclass
from typing import Any, Iterator, Protocol
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


_MAX_STREAM_FRAME_BYTES = 4 * 1024 * 1024
_THINK_BLOCK_RE = re.compile(r"<think\b[^>]*>.*?</think>", re.IGNORECASE | re.DOTALL)


def _iter_stream_lines(chunks: Iterator[bytes]) -> Iterator[str]:
    """Frame arbitrary transport chunks into complete UTF-8 lines.

    HTTP ``read`` boundaries are not protocol boundaries.  Keep incomplete
    JSON/SSE lines across reads, decode UTF-8 incrementally, and fail closed on
    invalid/truncated frames instead of silently discarding parse errors.
    """
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    pending = ""
    try:
        for chunk in chunks:
            if not isinstance(chunk, (bytes, bytearray)):
                raise OllamaError("stream returned a non-byte frame", kind="stream_protocol")
            try:
                pending += decoder.decode(bytes(chunk), final=False)
            except UnicodeDecodeError as error:
                raise OllamaError("stream contained invalid UTF-8", kind="stream_protocol") from error
            while "\n" in pending:
                line, pending = pending.split("\n", 1)
                if len(line.encode("utf-8")) > _MAX_STREAM_FRAME_BYTES:
                    raise OllamaError("stream frame exceeds the 4 MiB limit", kind="stream_protocol")
                yield line.rstrip("\r")
            if len(pending.encode("utf-8")) > _MAX_STREAM_FRAME_BYTES:
                raise OllamaError("stream frame exceeds the 4 MiB limit", kind="stream_protocol")
        try:
            pending += decoder.decode(b"", final=True)
        except UnicodeDecodeError as error:
            raise OllamaError("stream ended in an incomplete UTF-8 sequence", kind="stream_protocol") from error
    except OllamaError:
        raise
    if pending:
        if len(pending.encode("utf-8")) > _MAX_STREAM_FRAME_BYTES:
            raise OllamaError("stream frame exceeds the 4 MiB limit", kind="stream_protocol")
        yield pending.rstrip("\r")


class OllamaError(RuntimeError):
    """A normalized error returned by the Ollama adapter."""

    def __init__(self, message: str, *, kind: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.status_code = status_code


def classify_backend_error(error: Exception) -> str | None:
    """Classify a backend error by normalized kind instead of OS-specific text."""
    if isinstance(error, OllamaError):
        if error.kind == "transport":
            return "offline"
        if error.kind == "http":
            return "server_error"
    return None


BACKEND_OFFLINE_HINT = (
    "Local model backend appears to be offline. "
    "Start it with `ollama serve` (or launch llama-server for llama.cpp/OpenAI-compatible profiles), then retry."
)

DIAGNOSTIC_HINTS = {
    "backend_offline": BACKEND_OFFLINE_HINT,
    "backend_error": "The model backend returned an error. Check backend logs or verify the model is installed (`ollama list` or llama.cpp /v1/models).",
    "backend_timeout": "The model backend did not respond before the timeout. Check that it is running and not busy loading a model.",
    "endpoint_mismatch": (
        "The endpoint does not match the configured provider. Ollama uses http://127.0.0.1:11434 (/api/*); "
        "llama.cpp/OpenAI-compatible servers use http://127.0.0.1:8080 (/v1/*)."
    ),
    "model_alias_missing": (
        "The configured model alias is not served by the backend. Check `ollama list` or llama-server `--alias`, "
        "or update `--model-alias`/`--endpoint`."
    ),
    "protocol_error": "The backend returned an invalid or incomplete response. Check the server log and version.",
    "context_overflow": "The model context window is too small for the prompt. Reduce scope/context or raise num_ctx within the model limit.",
    "runtime_missing": "A required runtime or package is missing. Install the dependency or check PATH.",
    "text_response_instead_of_tool_call": (
        "The model answered with plain text instead of a native tool call. Check the chat template "
        "(llama-server: `--jinja`), verify the model supports tools, or choose a tool-capable profile."
    ),
    "empty_model_response": "The model returned neither text nor a tool call. Check backend logs and the prompt/context budget.",
    "unknown": "Unexpected failure. Check the backend and MCP logs.",
}


def diagnostic_hint(kind: str | None) -> str | None:
    if not isinstance(kind, str):
        return None
    return DIAGNOSTIC_HINTS.get(kind)


def diagnostic_result(
    kind: str,
    *,
    message: str,
    stage: str = "endpoint",
    runtime: str | None = None,
    endpoint: str | None = None,
    alias: str | None = None,
) -> dict[str, Any]:
    return {
        "kind": kind,
        "stage": stage,
        "message": message,
        "hint": diagnostic_hint(kind),
        "runtime": runtime,
        "endpoint": endpoint,
        "alias": alias,
    }


def _looks_like_missing_model(message: str) -> bool:
    lower = message.lower()
    if "model" in lower and any(
        word in lower for word in ("not found", "unknown", "does not exist", "no such", "missing", "not available", "failed to load", "404")
    ):
        return True
    if "alias" in lower and any(word in lower for word in ("not found", "unknown", "missing", "not available")):
        return True
    return False


def classify_diagnostic_error(
    error: Exception,
    *,
    profile: Any | None = None,
    endpoint: str | None = None,
    stage: str | None = None,
) -> dict[str, Any]:
    """Classify a backend/transport failure for diagnostics and CLI payloads.

    Keeps ``classify_backend_error`` unchanged for the controller loop while
    exposing one stable kind/hint vocabulary for doctor, CLI and MCP verify.
    """
    runtime = getattr(profile, "provider", None)
    target_endpoint = endpoint or getattr(profile, "endpoint", None)
    alias = getattr(profile, "model", None)
    chosen_stage = stage or "endpoint"
    message = str(error) or type(error).__name__

    if isinstance(error, OllamaError):
        if error.kind == "transport":
            kind = "backend_offline"
        elif error.kind == "timeout":
            kind = "backend_timeout"
        elif error.kind == "http":
            if _looks_like_missing_model(message):
                kind = "model_alias_missing"
                chosen_stage = stage or "alias"
            elif error.status_code in (404, 405):
                kind = "endpoint_mismatch"
            elif "exceed_context_size_error" in message or "exceeds the available context size" in message:
                kind = "context_overflow"
            else:
                kind = "backend_error"
        elif error.kind == "invalid_json" or error.kind == "stream_protocol" or error.kind == "stream_closed":
            kind = "protocol_error"
        elif error.kind == "unsupported":
            kind = "backend_error"
        elif error.kind == "thinking_truncated":
            kind = "context_overflow"
        else:
            kind = "backend_error"
    elif isinstance(error, (ModuleNotFoundError, ImportError)):
        kind = "runtime_missing"
        chosen_stage = stage or "runtime"
    elif isinstance(error, FileNotFoundError):
        kind = "runtime_missing"
        chosen_stage = stage or "runtime"
    elif isinstance(error, TimeoutError):
        kind = "backend_timeout"
    elif "exceed_context_size_error" in message or "exceeds the available context size" in message:
        kind = "context_overflow"
    else:
        kind = "backend_error" if chosen_stage in ("endpoint", "backend", "tool_call") else "unknown"

    return diagnostic_result(
        kind,
        message=message,
        stage=chosen_stage,
        runtime=runtime,
        endpoint=target_endpoint,
        alias=alias,
    )


def model_alias_served(expected: str, models: Any, provider: str = "ollama") -> bool:
    """Check whether a configured model/alias is present in a served-model list."""
    if not isinstance(expected, str) or not expected.strip():
        return False
    names = [name for name in models if isinstance(name, str)] if isinstance(models, (list, tuple, set)) else []
    if expected in names:
        return True
    if expected.lower().endswith(".gguf") and expected[:-5] in names:
        return True
    if provider == "ollama" and ":" not in expected and f"{expected}:latest" in names:
        return True
    return False


def classify_missing_alias(profile: Any, served_models: Any) -> dict[str, Any]:
    names = [name for name in served_models if isinstance(name, str)] if isinstance(served_models, (list, tuple)) else []
    examples = ", ".join(names[:8]) if names else "(none)"
    message = (
        f"model alias {getattr(profile, 'model', None)!r} is not served at "
        f"{getattr(profile, 'endpoint', None)}; available: {examples}"
    )
    return diagnostic_result(
        "model_alias_missing",
        message=message,
        stage="alias",
        runtime=getattr(profile, "provider", None),
        endpoint=getattr(profile, "endpoint", None),
        alias=getattr(profile, "model", None),
    )


def _valid_native_tool_call(call: Any) -> bool:
    if not isinstance(call, dict):
        return False
    function = call.get("function")
    if not isinstance(function, dict):
        return False
    name = function.get("name")
    if not isinstance(name, str) or not name.strip():
        return False
    arguments = function.get("arguments", {})
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except (TypeError, ValueError):
            return False
    return isinstance(arguments, dict)


def classify_model_response(response: Any) -> dict[str, Any]:
    """Diagnose whether a tool-enabled reply used a native tool call or plain text."""
    message = response.get("message") if isinstance(response, dict) else None
    if not isinstance(message, dict):
        return diagnostic_result("protocol_error", message="model response has no message object", stage="tool_call")
    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list) and tool_calls:
        if not all(_valid_native_tool_call(call) for call in tool_calls):
            return diagnostic_result(
                "protocol_error",
                message="model returned a native tool call with malformed function arguments",
                stage="tool_call",
            )
        return diagnostic_result(
            "native_tool_call",
            message=f"model returned {len(tool_calls)} native tool call(s)",
            stage="tool_call",
        )
    content = message.get("content")
    text = content.strip() if isinstance(content, str) else ""
    if not text:
        return diagnostic_result("empty_model_response", message="model returned an empty message without tool calls", stage="tool_call")
    return diagnostic_result(
        "text_response_instead_of_tool_call",
        message=f"model returned {len(text)} characters of text without native tool_calls",
        stage="tool_call",
    )


def backend_error_payload(
    error: Exception,
    *,
    profile: Any | None = None,
    endpoint: str | None = None,
) -> dict[str, Any]:
    diagnosis = classify_diagnostic_error(error, profile=profile, endpoint=endpoint)
    error_payload: dict[str, Any] = {
        "kind": diagnosis["kind"],
        "message": diagnosis["message"],
        "stage": diagnosis.get("stage"),
    }
    if diagnosis.get("hint"):
        error_payload["hint"] = diagnosis["hint"]
    return {"status": "failed", "error": error_payload}


def _strip_reasoning_text(content: str) -> str:
    """Remove model-internal ``<think>`` blocks before history is reused."""
    return _THINK_BLOCK_RE.sub("", content)


def _sanitize_message(message: dict[str, Any], *, strip_reasoning: bool = True) -> dict[str, Any]:
    """Copy a message without provider-specific reasoning fields."""
    cleaned = dict(message)
    cleaned.pop("thinking", None)
    cleaned.pop("reasoning_content", None)
    content = cleaned.get("content")
    if strip_reasoning and isinstance(content, str):
        cleaned["content"] = _strip_reasoning_text(content)
    return cleaned


def _sanitize_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [_sanitize_message(message, strip_reasoning=message.get('role') == 'assistant') for message in messages]


def _raise_if_thinking_truncated(profile: ModelProfile, response: dict[str, Any]) -> None:
    if profile.think is not True:
        return
    finish_reason = response.get("finish_reason")
    done_reason = response.get("done_reason")
    if finish_reason == "length" or done_reason == "length":
        raise OllamaError(
            "thinking response was truncated at the output budget; increase thinking_num_predict or num_ctx",
            kind="thinking_truncated",
        )


def _sanitize_response(profile: ModelProfile, response: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(response)
    message = response.get("message")
    if isinstance(message, dict):
        normalized["message"] = _sanitize_message(message)
    if profile.think is not False:
        observed = bool(normalized.get('_reasoning_observed')) or isinstance(message, dict) and bool(
            message.get('thinking') or message.get('reasoning_content') or
            _THINK_BLOCK_RE.search(str(message.get('content', ''))))
        normalized['_thinking'] = {'requested': profile.think, 'observed': observed, 'server_honored': None}
    normalized.pop('_reasoning_observed', None)
    _raise_if_thinking_truncated(profile, normalized)
    return normalized


@dataclass(frozen=True)
class ModelProfile:
    name: str
    model: str
    endpoint: str = "http://127.0.0.1:11434"
    provider: str = "ollama"
    # ``None`` leaves the backend/model default untouched.  Existing named
    # profiles intentionally use an explicit False for compatibility.
    think: bool | None = False
    temperature: float = 0
    num_ctx: int = 4096
    num_predict: int = 256
    keep_alive: str = "10m"
    timeout_seconds: float = 30
    # Historical field retained as a policy/recommendation cap.  It is not
    # evidence of the installed model's runtime limit; use
    # ``model_context_limit`` only when the backend has verified that value.
    max_context_length: int | None = None
    model_context_limit: int | None = None
    top_p: float | None = None
    top_k: int | None = None
    min_p: float | None = None
    presence_penalty: float | None = None
    frequency_penalty: float | None = None
    repeat_penalty: float | None = None
    seed: int | None = None
    stop: tuple[str, ...] | None = None
    system_contract: str | None = None
    stream_idle_timeout_seconds: float = 300.0
    # Thinking consumes output tokens before the final answer.  The adapter
    # caps this value to ``num_ctx`` so an opt-in profile cannot request an
    # output budget larger than its configured context budget.
    thinking_num_predict: int | None = None

    def __post_init__(self) -> None:
        if self.stream_idle_timeout_seconds <= 0:
            raise ValueError("stream_idle_timeout_seconds must be positive")
        if self.num_ctx <= 0:
            raise ValueError("num_ctx must be positive")
        if self.thinking_num_predict is not None and self.thinking_num_predict <= 0:
            raise ValueError("thinking_num_predict must be positive")
        if self.provider not in ("ollama", "openai"):
            raise ValueError(f"unsupported provider {self.provider!r}; expected 'ollama' or 'openai'")
        if self.max_context_length is not None:
            if self.max_context_length <= 0:
                raise ValueError("max_context_length policy cap must be positive")
        if self.model_context_limit is not None:
            if self.model_context_limit <= 0:
                raise ValueError("model_context_limit must be positive")
            if self.num_ctx > self.model_context_limit:
                raise ValueError(
                    f"num_ctx={self.num_ctx} exceeds verified model context limit {self.model_context_limit}"
                )

    @property
    def output_num_predict(self) -> int:
        """Return the bounded output budget for this profile."""
        requested = self.num_predict
        if self.think is True:
            requested = self.thinking_num_predict or max(self.num_predict * 2, self.num_predict, 1)
            return min(requested, self.num_ctx)
        return requested


class Transport(Protocol):
    def request(
        self,
        method: str,
        path: str,
        body: bytes | None,
        headers: dict[str, str],
        timeout: float,
    ) -> tuple[int, bytes]: ...


class UrllibTransport:
    def __init__(self, endpoint: str) -> None:
        self._endpoint = endpoint.rstrip("/")

    def request(
        self,
        method: str,
        path: str,
        body: bytes | None,
        headers: dict[str, str],
        timeout: float,
    ) -> tuple[int, bytes]:
        request = Request(
            f"{self._endpoint}{path}",
            data=body,
            headers=headers,
            method=method,
        )
        try:
            with urlopen(request, timeout=timeout) as response:
                return response.status, response.read()
        except HTTPError as error:
            return error.code, error.read()
        except URLError as error:
            raise OllamaError(f"Ollama transport error: {error.reason}", kind="transport") from error
        except TimeoutError as error:
            raise OllamaError("Ollama request timed out", kind="timeout") from error

    def stream(
        self,
        method: str,
        path: str,
        body: bytes | None,
        headers: dict[str, str],
        timeout: float,
    ) -> Iterator[bytes]:
        request = Request(
            f"{self._endpoint}{path}",
            data=body,
            headers=headers,
            method=method,
        )
        try:
            with urlopen(request, timeout=timeout) as response:
                if response.status < 200 or response.status >= 300:
                    raise OllamaError(
                        f"Ollama HTTP {response.status}: {response.read().decode('utf-8', errors='replace')[:500]}",
                        kind="http",
                        status_code=response.status,
                    )
                while True:
                    chunk = response.read(8192)
                    if not chunk:
                        break
                    yield chunk
        except HTTPError as error:
            raise OllamaError(
                f"Ollama HTTP {error.code}: {error.read().decode('utf-8', errors='replace')[:500]}",
                kind="http",
                status_code=error.code,
            ) from error
        except URLError as error:
            raise OllamaError(f"Ollama transport error: {error.reason}", kind="transport") from error
        except TimeoutError as error:
            raise OllamaError("Ollama request timed out", kind="timeout") from error


class OllamaClient:
    def __init__(self, profile: ModelProfile, *, transport: Transport | None = None) -> None:
        self.profile = profile
        self._transport = transport or UrllibTransport(profile.endpoint)

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        options: dict[str, Any] = {
            "temperature": self.profile.temperature,
            "num_ctx": self.profile.num_ctx,
            "num_predict": self.profile.output_num_predict,
        }
        if self.profile.top_p is not None:
            options["top_p"] = self.profile.top_p
        if self.profile.top_k is not None:
            options["top_k"] = self.profile.top_k
        if self.profile.min_p is not None:
            options["min_p"] = self.profile.min_p
        if self.profile.presence_penalty is not None:
            options["presence_penalty"] = self.profile.presence_penalty
        if self.profile.frequency_penalty is not None:
            options["frequency_penalty"] = self.profile.frequency_penalty
        if self.profile.repeat_penalty is not None:
            options["repeat_penalty"] = self.profile.repeat_penalty
        if self.profile.seed is not None:
            options["seed"] = self.profile.seed
        if self.profile.stop is not None:
            options["stop"] = list(self.profile.stop)

        payload: dict[str, Any] = {
            "model": self.profile.model,
            "messages": _sanitize_messages(messages),
            "stream": False,
            "keep_alive": self.profile.keep_alive,
            "options": options,
        }
        if self.profile.think is not None:
            payload["think"] = self.profile.think
        if tools is not None:
            payload["tools"] = tools
        if response_format is not None:
            schema = None
            json_schema = response_format.get("json_schema") if isinstance(response_format, dict) else None
            if isinstance(json_schema, dict):
                schema = json_schema.get("schema")
            if isinstance(schema, dict):
                payload["format"] = schema
            elif isinstance(response_format, dict) and response_format.get("type") == "json_object":
                payload["format"] = "json"
        if not hasattr(self._transport, "stream"):
            return _sanitize_response(self.profile, self._request_json("POST", "/api/chat", payload))

        payload["stream"] = True
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"}
        chunks = self._transport.stream(
            "POST",
            "/api/chat",
            body,
            headers,
            self.profile.stream_idle_timeout_seconds,
        )
        content_parts: list[str] = []
        reasoning_observed = False
        tool_calls: dict[int, dict[str, Any]] = {}
        stats: dict[str, Any] = {
            "prompt_eval_count": 0,
            "eval_count": 0,
            "prompt_eval_duration": 0,
            "eval_duration": 0,
            "total_duration": 0,
            "load_duration": 0,
        }
        done_reason: str | None = None
        idle = self.profile.stream_idle_timeout_seconds
        last = time.monotonic()
        done = False
        for line in _iter_stream_lines(chunks):
            now = time.monotonic()
            if now - last > idle:
                raise OllamaError("Ollama stream idle timeout", kind="timeout")
            last = now
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as error:
                raise OllamaError("Ollama stream contained an invalid JSON frame", kind="stream_protocol") from error
            if not isinstance(obj, dict):
                raise OllamaError("Ollama stream frame must be a JSON object", kind="stream_protocol")
            message = obj.get("message")
            if isinstance(message, dict):
                reasoning_observed = reasoning_observed or bool(message.get('thinking'))
                content = message.get("content")
                if isinstance(content, str) and content:
                    content_parts.append(content)
                for call in message.get("tool_calls") or []:
                    if isinstance(call, dict):
                        idx = call.get("index")
                        if idx is None:
                            continue
                        idx = int(idx)
                        if idx in tool_calls:
                            self._merge_ollama_tool_call(tool_calls[idx], call)
                        else:
                            tool_calls[idx] = self._make_ollama_tool_call(call)
            for key in stats:
                value = obj.get(key)
                if value is not None:
                    stats[key] = value
            if isinstance(obj.get("done_reason"), str):
                done_reason = obj["done_reason"]
            if obj.get("done"):
                done = True
                break
            if done:
                break
        if not done:
            raise OllamaError("Ollama stream closed before completion", kind="stream_closed")
        response = {
            "message": {
                "role": "assistant",
                "content": "".join(content_parts),
                "tool_calls": [tool_calls[i] for i in sorted(tool_calls)],
            },
            **stats,
            '_reasoning_observed': reasoning_observed,
        }
        if done_reason is not None:
            response["done_reason"] = done_reason
        return _sanitize_response(self.profile, response)

    @staticmethod
    def _make_ollama_tool_call(call: dict[str, Any]) -> dict[str, Any]:
        function = call.get("function") if isinstance(call.get("function"), dict) else {}
        return {
            "index": call.get("index"),
            "id": call.get("id"),
            "type": call.get("type", "function"),
            "function": {"name": function.get("name", ""), "arguments": function.get("arguments", "")},
        }

    @staticmethod
    def _merge_ollama_tool_call(acc: dict[str, Any], call: dict[str, Any]) -> None:
        function = call.get("function") if isinstance(call.get("function"), dict) else {}
        name = function.get("name")
        if isinstance(name, str) and name:
            acc["function"]["name"] = name
        args = function.get("arguments")
        if isinstance(args, str) and args:
            acc["function"]["arguments"] += args


    def loaded_models(self) -> dict[str, Any]:
        return self._request_json("GET", "/api/ps")

    def available_models(self) -> dict[str, Any]:
        return self._request_json("GET", "/api/tags")

    def unload_model(self, model: str | None = None) -> dict[str, Any]:
        target = model or self.profile.model
        if not isinstance(target, str) or not target.strip():
            raise ValueError("model must be a non-empty string")
        return self._request_json(
            "POST",
            "/api/generate",
            {"model": target, "stream": False, "keep_alive": 0},
        )

    def _request_json(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = None if payload is None else json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {} if body is None else {"Content-Type": "application/json; charset=utf-8"}
        status, raw_body = self._transport.request(
            method,
            path,
            body,
            headers,
            self.profile.timeout_seconds,
        )
        if status < 200 or status >= 300:
            detail = self._error_detail(raw_body)
            suffix = f": {detail}" if detail else ""
            raise OllamaError(f"Ollama HTTP {status}{suffix}", kind="http", status_code=status)
        try:
            decoded = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise OllamaError("Ollama returned invalid JSON", kind="invalid_json") from error
        if not isinstance(decoded, dict):
            raise OllamaError("Ollama returned a non-object JSON value", kind="invalid_json")
        return decoded

    @staticmethod
    def _error_detail(raw_body: bytes) -> str:
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return raw_body.decode("utf-8", errors="replace").strip()[:500]
        detail = payload.get("error") if isinstance(payload, dict) else None
        return detail if isinstance(detail, str) else ""


class OpenAICompatibleClient:
    """Adapter for OpenAI-compatible backends (e.g. llama-server `/v1`).

    The controller speaks a neutral message/tool vocabulary (the same one
    ``OllamaClient`` produces). This adapter maps it onto the OpenAI chat
    completions wire format and normalizes the response back so callers see no
    difference. Tool calls arrive as JSON strings in the OpenAI payload and are
    parsed to objects for the controller.
    """

    def __init__(self, profile: ModelProfile, *, transport: Transport | None = None) -> None:
        self.profile = profile
        self._transport = transport or UrllibTransport(profile.endpoint)
        self._active_model_name: str | None = None

    def complete(self, prompt: str, *, system: str = "", max_tokens: int | None = None) -> dict[str, Any]:
        """Convenience completion method for compatibility with controller / warmup callers."""
        messages: list[dict[str, Any]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        return self.chat(messages)

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        openai_messages: list[dict[str, Any]] = []
        pending_call_ids: list[str] = []
        for message in _sanitize_messages(messages):
            role = message.get("role")
            content = message.get("content", "")
            converted: dict[str, Any] = {"role": role, "content": content or ""}
            tool_calls = message.get("tool_calls")
            if isinstance(tool_calls, list) and tool_calls:
                normalized_calls = []
                for index, call in enumerate(tool_calls):
                    if not isinstance(call, dict):
                        continue
                    function = call.get("function") if isinstance(call.get("function"), dict) else {}
                    call_id = call.get("id") or f"call_{len(openai_messages)}_{index}"
                    arguments = function.get("arguments", {})
                    if not isinstance(arguments, str):
                        arguments = json.dumps(arguments, ensure_ascii=False)
                    normalized_calls.append(
                        {
                            "id": call_id,
                            "type": call.get("type") or "function",
                            "function": {"name": function.get("name", ""), "arguments": arguments},
                        }
                    )
                    pending_call_ids.append(call_id)
                if normalized_calls:
                    converted["tool_calls"] = normalized_calls
            if role == "tool":
                call_id = message.get("tool_call_id")
                if not call_id and pending_call_ids:
                    call_id = pending_call_ids.pop(0)
                converted["tool_call_id"] = call_id or "call_0"
            elif "tool_calls" not in converted:
                pending_call_ids.clear()
            if "name" in message:
                converted["name"] = message["name"]
            openai_messages.append(converted)

        model_name = self._active_model_name or self.profile.model
        payload: dict[str, Any] = {
            "model": model_name,
            "messages": openai_messages,
            "temperature": self.profile.temperature,
            "max_tokens": self.profile.output_num_predict,
        }
        if self.profile.think is not None:
            payload["chat_template_kwargs"] = {
                "thinking_option": "on" if self.profile.think else "off",
                "enable_thinking": self.profile.think,
            }
        if self.profile.top_p is not None:
            payload["top_p"] = self.profile.top_p
        if self.profile.seed is not None:
            payload["seed"] = self.profile.seed
        if self.profile.stop:
            payload["stop"] = list(self.profile.stop)
        if tools is not None:
            payload["tools"] = tools
        if response_format is not None:
            payload["response_format"] = response_format

        try:
            return self._chat_once(payload)
        except OllamaError as err:
            # Only retry when the backend rejected the model name (404, or 400 that mentions the model).
            # ponytail: single retry with a name-prefix heuristic; extend if multi-model resolution needed.
            if not _is_model_resolvable_error(err):
                raise
            avail = self.available_models()
            models_list = [
                m["name"]
                for m in avail.get("models", [])
                if isinstance(m, dict) and isinstance(m.get("name"), str) and m["name"]
            ]
            resolved = _resolve_model_id(models_list, self.profile.model)
            if not resolved:
                raise err
            self._active_model_name = resolved
            payload["model"] = self._active_model_name
            try:
                return self._chat_once(payload)
            except OllamaError:
                raise err from None

    def _chat_once(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not hasattr(self._transport, "stream"):
            decoded = self._request_json("POST", "/v1/chat/completions", payload)
            choice = _first_choice(decoded)
            message = choice.get("message") if isinstance(choice, dict) else None
            content = (message or {}).get("content") or ""
            raw_calls = (message or {}).get("tool_calls") or []
            tool_calls = [_normalize_tool_call(call) for call in raw_calls if isinstance(call, dict)]

            usage = decoded.get("usage") if isinstance(decoded.get("usage"), dict) else {}
            timings = decoded.get("timings") if isinstance(decoded.get("timings"), dict) else {}
            prompt_ms = _as_float(timings.get("prompt_ms", 0))
            predicted_ms = _as_float(timings.get("predicted_ms", 0))
            response = {
                '_reasoning_observed': bool((message or {}).get('reasoning_content') or _THINK_BLOCK_RE.search(content)),
                "message": _sanitize_message(
                    {"role": "assistant", "content": content, "tool_calls": tool_calls}
                ),
                "requested_model": self.profile.model,
                "resolved_model": decoded.get("model") if isinstance(decoded.get("model"), str) else payload.get("model"),
                "prompt_eval_count": _as_int(usage.get("prompt_tokens", 0)),
                "eval_count": _as_int(usage.get("completion_tokens", 0)),
                "prompt_eval_duration": _as_nanos_ms(timings.get("prompt_ms", 0)),
                "eval_duration": _as_nanos_ms(timings.get("predicted_ms", 0)),
                "total_duration": _as_nanos_ms(prompt_ms + predicted_ms),
                "load_duration": 0,
            }
            if isinstance(choice.get("finish_reason"), str):
                response["finish_reason"] = choice["finish_reason"]
            return _sanitize_response(self.profile, response)

        payload = dict(payload)
        payload["stream"] = True
        payload["stream_options"] = {"include_usage": True}
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"}
        chunks = self._transport.stream(
            "POST",
            "/v1/chat/completions",
            body,
            headers,
            self.profile.stream_idle_timeout_seconds,
        )
        content_parts: list[str] = []
        reasoning_observed = False
        tool_calls: dict[int, dict[str, Any]] = {}
        usage: dict[str, Any] = {}
        timings: dict[str, Any] = {}
        response_model: str | None = None
        finish_reason: str | None = None
        done = False
        idle = self.profile.stream_idle_timeout_seconds
        last = time.monotonic()
        for line in _iter_stream_lines(chunks):
            now = time.monotonic()
            if now - last > idle:
                raise OllamaError("backend stream idle timeout", kind="timeout")
            last = now
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                done = True
                break
            if not data:
                continue
            try:
                obj = json.loads(data)
            except json.JSONDecodeError as error:
                raise OllamaError("backend stream contained an invalid JSON frame", kind="stream_protocol") from error
            if not isinstance(obj, dict):
                raise OllamaError("backend stream frame must be a JSON object", kind="stream_protocol")
            if isinstance(obj.get("model"), str) and obj["model"]:
                response_model = obj["model"]
            if isinstance(obj.get("usage"), dict):
                usage = obj["usage"]
            if isinstance(obj.get("timings"), dict):
                timings = obj["timings"]
            choices = obj.get("choices")
            if not isinstance(choices, list) or not choices:
                continue
            choice = choices[0]
            if not isinstance(choice, dict):
                continue
            if isinstance(choice.get("finish_reason"), str):
                finish_reason = choice["finish_reason"]
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                continue
            reasoning_observed = reasoning_observed or bool(delta.get('reasoning_content'))
            content = delta.get("content")
            if isinstance(content, str) and content:
                content_parts.append(content)
            for call in delta.get("tool_calls") or []:
                if isinstance(call, dict):
                    idx = int(call.get("index", 0))
                    if idx in tool_calls:
                        self._merge_openai_tool_call(tool_calls[idx], call)
                    else:
                        tool_calls[idx] = self._make_openai_tool_call(call)
        if not done:
            raise OllamaError("backend stream closed before [DONE]", kind="stream_closed")
        prompt_ms = _as_float(timings.get("prompt_ms", 0))
        predicted_ms = _as_float(timings.get("predicted_ms", 0))
        response = {
            "message": {
                "role": "assistant",
                "content": "".join(content_parts),
                "tool_calls": [_normalize_tool_call(tool_calls[i]) for i in sorted(tool_calls)],
            },
            "requested_model": self.profile.model,
            '_reasoning_observed': reasoning_observed,
            "resolved_model": response_model or payload.get("model"),
            "prompt_eval_count": _as_int(usage.get("prompt_tokens", 0)),
            "eval_count": _as_int(usage.get("completion_tokens", 0)),
            "prompt_eval_duration": _as_nanos_ms(timings.get("prompt_ms", 0)),
            "eval_duration": _as_nanos_ms(timings.get("predicted_ms", 0)),
            "total_duration": _as_nanos_ms(prompt_ms + predicted_ms),
            "load_duration": 0,
        }
        if finish_reason is not None:
            response["finish_reason"] = finish_reason
        return _sanitize_response(self.profile, response)

    @staticmethod
    def _make_openai_tool_call(call: dict[str, Any]) -> dict[str, Any]:
        function = call.get("function") if isinstance(call.get("function"), dict) else {}
        return {
            "id": call.get("id") or f"call_{int(time.time() * 1000)}",
            "type": call.get("type", "function"),
            "function": {"name": function.get("name", ""), "arguments": function.get("arguments", "")},
        }

    @staticmethod
    def _merge_openai_tool_call(acc: dict[str, Any], call: dict[str, Any]) -> None:
        function = call.get("function") if isinstance(call.get("function"), dict) else {}
        name = function.get("name")
        if isinstance(name, str) and name:
            acc["function"]["name"] = name
        args = function.get("arguments")
        if isinstance(args, str) and args:
            acc["function"]["arguments"] += args

    def available_models(self) -> dict[str, Any]:
        decoded = self._request_json("GET", "/v1/models", None)
        data = decoded.get("data") if isinstance(decoded, dict) else None
        models = []
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and isinstance(item.get("id"), str):
                    models.append({"name": item["id"]})
        return {"models": models}

    def loaded_models(self) -> dict[str, Any]:
        raise OllamaError(
            "the openai provider does not expose loaded-model/VRAM introspection",
            kind="unsupported",
        )

    def unload_model(self, model: str | None = None) -> dict[str, Any]:
        raise OllamaError(
            "the openai provider does not support unloading models",
            kind="unsupported",
        )

    def _request_json(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = None if payload is None else json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {} if body is None else {"Content-Type": "application/json; charset=utf-8"}
        status, raw_body = self._transport.request(
            method,
            path,
            body,
            headers,
            self.profile.timeout_seconds,
        )
        if status < 200 or status >= 300:
            detail = _openai_error_detail(raw_body)
            suffix = f": {detail}" if detail else ""
            raise OllamaError(f"backend HTTP {status}{suffix}", kind="http", status_code=status)
        try:
            decoded = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise OllamaError("backend returned invalid JSON", kind="invalid_json") from error
        if not isinstance(decoded, dict):
            raise OllamaError("backend returned a non-object JSON value", kind="invalid_json")
        return decoded


_MODEL_HINT_WORDS = ("model", "not found", "unknown", "does not exist", "no such")


def _is_model_resolvable_error(err: OllamaError) -> bool:
    """True when an http error plausibly means the model name was rejected."""
    if err.kind != "http":
        return False
    if err.status_code == 404:
        return True
    if err.status_code == 400:
        lower = str(err).lower()
        return any(word in lower for word in _MODEL_HINT_WORDS)
    return False


def _model_base(model_id: str) -> str:
    # strip a :tag, a /path, or a .gguf suffix — whichever comes first
    for sep in (":", "/", ".gguf"):
        idx = model_id.find(sep)
        if idx != -1:
            return model_id[:idx]
    return model_id


def _resolve_model_id(models: list[str], requested: str) -> str | None:
    """Resolve only an exact id or an unambiguous explicit file-suffix alias.

    A rejected model name must never silently turn into the first available
    model or a same-prefix model from another namespace/quantization.
    """
    if not models or requested in models:
        return requested if requested in models else None
    alias = requested[:-5] if requested.lower().endswith(".gguf") else None
    if alias is None:
        return None
    matches = [model for model in models if model == alias]
    return matches[0] if len(matches) == 1 else None


def _openai_error_detail(raw_body: bytes) -> str:
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return raw_body.decode("utf-8", errors="replace").strip()[:500]
    if not isinstance(payload, dict):
        return ""
    error = payload.get("error")
    if isinstance(error, str):
        return error
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        return error["message"]
    return ""


def _first_choice(decoded: dict[str, Any]) -> dict[str, Any]:
    choices = decoded.get("choices")
    if not isinstance(choices, list) or not choices:
        raise OllamaError("backend returned no choices", kind="invalid_json")
    first = choices[0]
    if not isinstance(first, dict):
        raise OllamaError("backend returned an invalid choice", kind="invalid_json")
    return first


def _normalize_tool_call(call: dict[str, Any]) -> dict[str, Any]:
    function = call.get("function")
    if isinstance(function, dict) and isinstance(function.get("arguments"), str):
        try:
            function = dict(function)
            function["arguments"] = json.loads(function["arguments"])
        except json.JSONDecodeError:
            pass
    call_id = call.get("id") or f"call_{int(time.time() * 1000)}"
    return {**call, "id": call_id, "function": function}


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return 0


def _as_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _as_nanos_ms(value: Any) -> int:
    try:
        return int(_as_float(value) * 1_000_000)
    except (TypeError, ValueError, OverflowError):
        return 0


def build_client(profile: ModelProfile, *, transport: Transport | None = None) -> OllamaClient | OpenAICompatibleClient:
    """Return the transport matching the profile's declared provider."""
    if profile.provider == "openai":
        return OpenAICompatibleClient(profile, transport=transport)
    return OllamaClient(profile, transport=transport)
