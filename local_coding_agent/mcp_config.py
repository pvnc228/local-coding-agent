"""MCP client configuration generator and integrator."""

from __future__ import annotations

import asyncio
import importlib.metadata
import json
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .redaction import REDACTED, is_sensitive_key, redact_data, redact_text


def _is_sensitive_flag(token: str) -> bool:
    if not token.startswith("-"):
        return False
    name = token.lstrip("-").replace("_", "-")
    return bool(name) and is_sensitive_key(name)


def mask_sensitive_args(args: Any) -> Any:
    """Mask values following sensitive CLI flags without touching the source list."""
    if not isinstance(args, (list, tuple)):
        return args
    masked: list[str] = []
    hide_next = False
    for item in args:
        text = str(item)
        if hide_next:
            masked.append(REDACTED)
            hide_next = False
            continue
        if text.startswith("-"):
            if "=" in text:
                flag, _value = text.split("=", 1)
                if _is_sensitive_flag(flag):
                    masked.append(f"{flag}={REDACTED}")
                    continue
            if _is_sensitive_flag(text):
                masked.append(text)
                hide_next = True
                continue
        redacted, _ = redact_text(text)
        masked.append(redacted)
    return masked


def _sensitive_arg_values(args: Any) -> list[str]:
    if not isinstance(args, (list, tuple)):
        return []
    values: list[str] = []
    hide_next = False
    for item in args:
        text = str(item)
        if hide_next:
            if len(text) >= 2:
                values.append(text)
            hide_next = False
            continue
        if text.startswith("-"):
            if "=" in text:
                flag, value = text.split("=", 1)
                if _is_sensitive_flag(flag) and len(value) >= 2:
                    values.append(value)
                    continue
            if _is_sensitive_flag(text):
                hide_next = True
    return values


_FLAG_VALUE_RE = re.compile(
    r"""(?P<flag>["']?--[A-Za-z0-9_-]+["']?)(?P<sep>\s*[,=]\s*|\s+)"""
    r"""(?P<quote>["']?)(?P<value>[^\s,"'\]]+)(?P=quote)"""
)


def _mask_flag_values_in_text(text: str) -> str:
    def sub(match: re.Match[str]) -> str:
        flag = match.group("flag").strip("\"'")
        if not _is_sensitive_flag(flag):
            return match.group(0)
        quote = match.group("quote")
        return f"{match.group('flag')}{match.group('sep')}{quote}{REDACTED}{quote}"

    return _FLAG_VALUE_RE.sub(sub, text)


def _sanitize_diagnostic_text(text: Any, args: Any = ()) -> str:
    rendered = redact_text(str(text))[0]
    for value in _sensitive_arg_values(args):
        rendered = rendered.replace(value, REDACTED)
    return _mask_flag_values_in_text(rendered)


def _mask_structured_config_entries(node: Any) -> Any:
    if isinstance(node, dict):
        masked: dict[Any, Any] = {}
        for key, item in node.items():
            if key in ("args", "command") and isinstance(item, list):
                masked[key] = mask_sensitive_args(item)
            else:
                masked[key] = _mask_structured_config_entries(item)
        return masked
    if isinstance(node, list):
        return [_mask_structured_config_entries(item) for item in node]
    return node


def _toml_display_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_display_value(item) for item in value) + "]"
    if isinstance(value, dict):
        pairs = ", ".join(
            f"{_toml_key(str(key))} = {_toml_display_value(item)}"
            for key, item in value.items()
        )
        return "{ " + pairs + " }"
    if hasattr(value, "isoformat"):
        return str(value.isoformat())
    return json.dumps(str(value), ensure_ascii=False)


def _render_masked_toml_table(table: dict[str, Any], path: list[str]) -> list[str]:
    lines: list[str] = []
    if path:
        lines.append("[" + ".".join(_toml_key(str(part)) for part in path) + "]")
    subtables: list[tuple[str, dict[str, Any]]] = []
    for key, value in table.items():
        if isinstance(value, dict):
            subtables.append((str(key), value))
        else:
            lines.append(f"{_toml_key(str(key))} = {_toml_display_value(value)}")
    if path:
        lines.append("")
    for key, value in subtables:
        lines.extend(_render_masked_toml_table(value, [*path, key]))
    return lines


def _mask_toml_config_text(text: str) -> str:
    """Parse TOML, mask structured args/env values, then render a display copy."""
    try:
        import tomllib
    except ImportError:  # Python 3.10
        try:
            import tomli as tomllib
        except ImportError:
            return REDACTED
    try:
        parsed = tomllib.loads(text)
    except Exception:
        return REDACTED
    masked = _mask_structured_config_entries(parsed)
    masked, _ = redact_data(masked)
    try:
        return "\n".join(_render_masked_toml_table(masked, [])) + "\n"
    except Exception:
        return REDACTED


def sanitize_mcp_display(value: Any) -> Any:
    """Return a secret-free copy of MCP config/report data for display only."""
    if isinstance(value, str):
        return _sanitize_diagnostic_text(value)
    masked_toml: dict[str, str] = {}

    def replace_toml_configs(node: Any) -> Any:
        if isinstance(node, dict):
            is_toml = (
                isinstance(node.get("config"), str)
                and str(node.get("path", "")).lower().endswith(".toml")
            )
            replaced: dict[Any, Any] = {}
            for key, item in node.items():
                if key == "config" and is_toml:
                    token = f"__LCA_TOML_DISPLAY_{len(masked_toml)}__"
                    masked_toml[token] = _mask_toml_config_text(item)
                    replaced[key] = token
                else:
                    replaced[key] = replace_toml_configs(item)
            return replaced
        if isinstance(node, list):
            return [replace_toml_configs(item) for item in node]
        return node

    redacted, _ = redact_data(replace_toml_configs(value))

    def restore(node: Any) -> None:
        if isinstance(node, dict):
            for key, item in list(node.items()):
                if isinstance(item, str) and item in masked_toml:
                    node[key] = masked_toml[item]
                elif key in ("args", "command") and isinstance(item, list):
                    node[key] = mask_sensitive_args(item)
                elif isinstance(item, str):
                    node[key] = _mask_flag_values_in_text(item)
                else:
                    restore(item)
        elif isinstance(node, list):
            for index, item in enumerate(node):
                if isinstance(item, str):
                    node[index] = _mask_flag_values_in_text(item)
                else:
                    restore(item)

    restore(redacted)
    return redacted


_CODEX_CLIENTS = frozenset(
    {
        "chatgpt",
        "chatgpt-desktop",
        "codex",
        "codex-desktop",
        "codex-cli",
        "openai",
    }
)


def get_client_config_path(client: str, workspace: str | Path = ".") -> Path:
    client_norm = client.lower().strip()
    home = Path.home()
    ws = Path(workspace).resolve()

    if client_norm in ("claude", "claude-desktop", "claudedesktop", "claude-code"):
        if sys.platform == "win32":
            appdata = os.environ.get("APPDATA")
            base = Path(appdata) if appdata else home / "AppData" / "Roaming"
            return base / "Claude" / "claude_desktop_config.json"
        if sys.platform == "darwin":
            return home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
        # Linux
        config_home = os.environ.get("XDG_CONFIG_HOME")
        base = Path(config_home) if config_home else home / ".config"
        return base / "Claude" / "claude_desktop_config.json"

    if client_norm in ("cursor", "cursor-ide"):
        return ws / ".cursor" / "mcp.json"

    if client_norm in ("windsurf", "codeium"):
        return home / ".codeium" / "windsurf" / "mcp_config.json"

    if client_norm in ("cline", "cline-desktop", "roo", "roo-code", "vscode"):
        # Check workspace .vscode/mcp.json or user-level .cline/mcp.json
        if (ws / ".vscode").is_dir():
            return ws / ".vscode" / "mcp.json"
        return home / ".cline" / "mcp.json"

    if client_norm in ("antigravity", "antigravity-desktop", "agy"):
        return home / ".gemini" / "config" / "mcp_config.json"

    if client_norm in ("opencode", "opencode-desktop", "opencode-cli"):
        return home / ".config" / "opencode" / "opencode.jsonc"

    if client_norm in _CODEX_CLIENTS:
        return home / ".codex" / "config.toml"

    raise ValueError(
        f"Unsupported MCP client: {client}. Supported: claude, cursor, windsurf, cline, antigravity, opencode, codex, chatgpt, vscode"
    )


def detect_installed_clients(workspace: str | Path = ".") -> list[str]:
    """Detect available IDE / MCP clients in workspace and host environment."""
    ws = Path(workspace).resolve()
    home = Path.home()
    detected: list[str] = []

    # Check workspace directories
    if (ws / ".cursor").is_dir():
        detected.append("cursor")
    if (ws / ".vscode").is_dir():
        detected.append("cline")

    # Check user-level configurations
    try:
        claude_path = get_client_config_path("claude", ws)
        if claude_path.parent.is_dir() or claude_path.exists():
            detected.append("claude")
    except Exception:
        pass

    try:
        windsurf_path = get_client_config_path("windsurf", ws)
        if windsurf_path.parent.is_dir() or windsurf_path.exists():
            detected.append("windsurf")
    except Exception:
        pass

    try:
        if (home / ".gemini").is_dir():
            detected.append("antigravity")
    except Exception:
        pass

    try:
        if (home / ".config" / "opencode").is_dir() or (home / ".opencode").is_dir():
            detected.append("opencode")
    except Exception:
        pass

    try:
        if (home / ".codex").is_dir():
            detected.append("codex")
    except Exception:
        pass

    return detected



def generate_mcp_config_dict(
    workspace: str | Path,
    profile: str = "qwen3-8b-q6k",
    endpoint: str | None = None,
    command: str | None = None,
    server_name: str = "local-coding-agent",
    client: str = "generic",
    provider: str | None = None,
    model_alias: str | None = None,
) -> dict[str, Any]:
    cmd = command or sys.executable
    args = [
        "-m", "local_coding_agent", "serve-mcp",
        "--workspace", str(Path(workspace).resolve()),
        "--profile", profile,
    ]
    if endpoint:
        args.extend(["--endpoint", endpoint])
    if provider:
        args.extend(["--provider", provider])
    if model_alias:
        args.extend(["--model-alias", model_alias])

    client_norm = client.lower().strip()
    if client_norm in ("opencode", "opencode-desktop", "opencode-cli"):
        return {
            "mcp": {
                server_name: {
                    "type": "local",
                    "command": [cmd, *args],
                    "enabled": True,
                }
            }
        }

    return {
        "mcpServers": {
            server_name: {
                "command": cmd,
                "args": args,
            }
        }
    }


def _toml_key(value: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_-]+", value):
        return value
    return json.dumps(value, ensure_ascii=False)


def _toml_table_name(server_name: str) -> str:
    return f"mcp_servers.{_toml_key(server_name)}"


def _render_codex_server_toml(server_name: str, server: dict[str, Any]) -> str:
    args = ", ".join(json.dumps(str(arg), ensure_ascii=False) for arg in server["args"])
    table = _toml_table_name(server_name)
    return (
        f"[{table}]\n"
        f"command = {json.dumps(str(server['command']), ensure_ascii=False)}\n"
        f"args = [{args}]\n"
    )


def _merge_codex_server_toml(existing: str, server_name: str, server: dict[str, Any]) -> str:
    """Edit only launch fields and verify the complete parsed result before writing."""
    rendered = _render_codex_server_toml(server_name, server)
    if not existing.strip():
        return rendered
    try:
        import tomllib
    except ImportError:  # Python 3.10
        try:
            import tomli as tomllib
        except ImportError:
            raise ValueError("Install tomli to safely update existing TOML on Python 3.10") from None

    expected = tomllib.loads(existing)
    servers = expected.setdefault("mcp_servers", {})
    if not isinstance(servers, dict) or not isinstance(servers.get(server_name, {}), dict):
        raise ValueError("Expected an MCP server table")
    target = servers.setdefault(server_name, {})
    target.update(server)
    lines = existing.splitlines(keepends=True)
    fields = dict(line.split(" = ", 1) for line in rendered.splitlines()[1:])
    for index, line in enumerate(lines):
        if not line.lstrip().startswith("["):
            continue
        try:
            header = tomllib.loads(line)
        except ValueError:
            continue
        if header != {"mcp_servers": {server_name: {}}}:
            continue
        pos = index + 1
        while pos < len(lines) and not lines[pos].lstrip().startswith("["):
            match = re.match(r"""^\s*(["']?)(command|args)\1\s*=""", lines[pos])
            if not match:
                pos += 1
                continue
            key = match.group(2)
            if key not in fields:
                raise ValueError("Ambiguous TOML launch fields")
            end = pos + 1
            while True:
                try:
                    tomllib.loads("".join(lines[pos:end]))
                    break
                except ValueError:
                    if end == len(lines):
                        raise
                    end += 1
            lines[pos:end] = [f"{key} = {fields.pop(key)}\n"]
            pos += 1
        if fields:
            lines[index] = lines[index].rstrip("\n") + "\n"
            lines[index + 1:index + 1] = [f"{k} = {v}\n" for k, v in fields.items()]
        merged = "".join(lines)
        break
    else:
        merged = existing.rstrip() + "\n\n" + rendered

    if tomllib.loads(merged) != expected:
        raise ValueError("Cannot safely update this TOML layout")
    return merged


def _strip_jsonc_text(raw: str) -> str:
    """Remove // and /* */ comments outside strings, then trailing commas."""
    without_comments: list[str] = []
    index = 0
    length = len(raw)
    in_string = False
    while index < length:
        char = raw[index]
        if in_string:
            without_comments.append(char)
            if char == "\\" and index + 1 < length:
                without_comments.append(raw[index + 1])
                index += 2
                continue
            if char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            without_comments.append(char)
            index += 1
            continue
        if char == "/" and index + 1 < length and raw[index + 1] == "/":
            index += 2
            while index < length and raw[index] not in "\r\n":
                index += 1
            continue
        if char == "/" and index + 1 < length and raw[index + 1] == "*":
            index += 2
            closed = False
            while index < length:
                if raw[index] == "*" and index + 1 < length and raw[index + 1] == "/":
                    index += 2
                    closed = True
                    break
                if raw[index] in "\r\n":
                    without_comments.append(raw[index])
                index += 1
            if not closed:
                raise ValueError("Unterminated JSONC block comment")
            without_comments.append(" ")
            continue
        without_comments.append(char)
        index += 1

    cleaned = "".join(without_comments)
    result: list[str] = []
    index = 0
    length = len(cleaned)
    in_string = False
    while index < length:
        char = cleaned[index]
        if in_string:
            result.append(char)
            if char == "\\" and index + 1 < length:
                result.append(cleaned[index + 1])
                index += 2
                continue
            if char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            result.append(char)
            index += 1
            continue
        if char == ",":
            lookahead = index + 1
            while lookahead < length and cleaned[lookahead] in " \t\r\n":
                lookahead += 1
            if lookahead < length and cleaned[lookahead] in "}]":
                index += 1
                continue
        result.append(char)
        index += 1
    return "".join(result)


def _read_json_config(path: Path) -> dict[str, Any]:
    """Read a JSON/JSONC config without treating corruption as empty data."""
    raw = path.read_text(encoding="utf-8-sig")
    # Keep # support for line comments in JSONC-like user files.
    cleaned_lines = [line for line in raw.splitlines() if not line.strip().startswith("#")]
    loaded = json.loads(_strip_jsonc_text("\n".join(cleaned_lines)))
    if not isinstance(loaded, dict):
        raise ValueError("MCP config root must be a JSON object")
    return loaded


def _atomic_write_text(path: Path, text: str) -> None:
    """Write a config through a same-directory temporary file and replace."""
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(path)
    except Exception:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


def _config_read_failure(client: str, path: Path, error: Exception, dry_run: bool) -> dict[str, Any]:
    return {
        "client": client,
        "path": str(path),
        "dry_run": dry_run,
        "written": False,
        "status": "failed",
        "error": f"Cannot read existing MCP config without risking data loss: {error}",
    }


def integrate_mcp_config(
    client: str,
    workspace: str | Path = ".",
    profile: str = "qwen3-8b-q6k",
    target_path: Path | None = None,
    dry_run: bool = False,
    endpoint: str | None = None,
    server_name: str = "local-coding-agent",
    provider: str | None = None,
    model_alias: str | None = None,
) -> dict[str, Any]:
    client_norm = client.lower().strip()

    if client_norm in ("auto", "all", "*"):
        targets = detect_installed_clients(workspace)
        sub_results = []
        all_written = True
        for tgt in targets:
            try:
                sub_res = integrate_mcp_config(
                    client=tgt,
                    workspace=workspace,
                    profile=profile,
                    dry_run=dry_run,
                    endpoint=endpoint,
                    server_name=server_name,
                    provider=provider,
                    model_alias=model_alias,
                )
            except Exception as error:
                try:
                    failed_path = str(get_client_config_path(tgt, workspace))
                except Exception:
                    failed_path = ""
                sub_res = {
                    "client": tgt,
                    "path": failed_path,
                    "dry_run": dry_run,
                    "written": False,
                    "status": "failed",
                    "error": str(error),
                }
            sub_results.append(sub_res)
            if not sub_res.get("written", False):
                all_written = False
        return {
            "client": client,
            "detected_clients": targets,
            "results": sub_results,
            "dry_run": dry_run,
            "written": all_written if not dry_run else False,
        }

    resolved_path = target_path if target_path is not None else get_client_config_path(client, workspace)
    is_opencode = client_norm in ("opencode", "opencode-desktop", "opencode-cli") or resolved_path.name.startswith("opencode.")
    is_toml = resolved_path.suffix.lower() == ".toml"

    snippet = generate_mcp_config_dict(
        workspace=workspace,
        profile=profile,
        endpoint=endpoint,
        server_name=server_name,
        client="opencode" if is_opencode else client_norm,
        provider=provider,
        model_alias=model_alias,
    )

    if is_toml:
        server = snippet["mcpServers"][server_name]
        if resolved_path.exists():
            try:
                existing = resolved_path.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeError) as error:
                return _config_read_failure(client, resolved_path, error, dry_run)
        else:
            existing = ""
        try:
            merged_text = _merge_codex_server_toml(existing, server_name, server)
        except ValueError as error:
            return _config_read_failure(client, resolved_path, error, dry_run)
        if dry_run:
            return {
                "client": client,
                "path": str(resolved_path),
                "dry_run": True,
                "written": False,
                "config": merged_text,
                "snippet": snippet,
            }

        resolved_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            _atomic_write_text(resolved_path, merged_text)
        except OSError as error:
            return {
                "client": client,
                "path": str(resolved_path),
                "dry_run": False,
                "written": False,
                "status": "failed",
                "error": f"Cannot write MCP config atomically: {error}",
            }
        return {
            "client": client,
            "path": str(resolved_path),
            "dry_run": False,
            "written": True,
            "config": merged_text,
            "snippet": snippet,
        }

    merged_data: dict[str, Any] = {}

    if resolved_path.exists():
        try:
            merged_data = _read_json_config(resolved_path)
        except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as error:
            return _config_read_failure(client, resolved_path, error, dry_run)

    if is_opencode:
        if "mcp" not in merged_data or not isinstance(merged_data["mcp"], dict):
            merged_data["mcp"] = {}
        # Clean up any errant mcpServers key in opencode config which violates opencode.json schema
        if "mcpServers" in merged_data:
            del merged_data["mcpServers"]
        merged_data["mcp"][server_name] = snippet["mcp"][server_name]
    else:
        if "mcpServers" not in merged_data or not isinstance(merged_data["mcpServers"], dict):
            merged_data["mcpServers"] = {}
        merged_data["mcpServers"][server_name] = snippet["mcpServers"][server_name]

    if dry_run:
        return {
            "client": client,
            "path": str(resolved_path),
            "dry_run": True,
            "written": False,
            "config": merged_data,
            "snippet": snippet,
        }

    # Ensure parent directory exists
    resolved_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        _atomic_write_text(resolved_path, json.dumps(merged_data, indent=2, ensure_ascii=False))
    except OSError as error:
        return {
            "client": client,
            "path": str(resolved_path),
            "dry_run": False,
            "written": False,
            "status": "failed",
            "error": f"Cannot write MCP config atomically: {error}",
        }

    return {
        "client": client,
        "path": str(resolved_path),
        "dry_run": False,
        "written": True,
        "config": merged_data,
        "snippet": snippet,
    }


DEFAULT_PROVIDER_ENDPOINTS = {
    "ollama": "http://127.0.0.1:11434",
    "openai": "http://127.0.0.1:8080",
}


def resolve_mcp_backend(
    profile: str | None = "qwen3-8b-q6k",
    *,
    provider: str | None = None,
    model_alias: str | None = None,
    endpoint: str | None = None,
    gguf: str | Path | None = None,
) -> dict[str, Any]:
    """Validate a provider/alias/endpoint selection for the MCP server.

    This is the single effective-endpoint rule shared by init-mcp, serve-mcp,
    verify and manual configs. ``gguf`` is a selection helper: it validates
    the file, derives the alias from the stem and selects llama.cpp's
    OpenAI-compatible provider.
    """
    from .profiles import get_profile

    parsed_profile = get_profile(profile) if profile is not None else None
    profile_provider = parsed_profile.provider if parsed_profile is not None else None
    profile_endpoint = parsed_profile.endpoint if parsed_profile is not None else None
    profile_model = parsed_profile.model if parsed_profile is not None else None

    gguf_path: Path | None = None
    alias_explicit = model_alias is not None
    if gguf is not None:
        gguf_path = Path(gguf).expanduser()
        if not gguf_path.is_file():
            raise ValueError(f"GGUF file not found: {gguf_path}")
        if gguf_path.suffix.lower() != ".gguf":
            raise ValueError(f"GGUF selection must point to a .gguf file: {gguf_path}")
        if provider is not None and provider.lower() != "openai":
            raise ValueError("GGUF selection is served by llama.cpp with --provider openai")
        if model_alias is None:
            model_alias = gguf_path.stem
        if endpoint is None and profile_provider != "openai":
            endpoint = DEFAULT_PROVIDER_ENDPOINTS["openai"]
        provider = provider or "openai"
        alias_explicit = True

    requested_provider = provider.lower() if provider is not None else None
    if requested_provider is not None and requested_provider not in ("ollama", "openai"):
        raise ValueError(f"unsupported provider {provider!r}; expected 'ollama' or 'openai'")
    effective_provider = requested_provider or profile_provider

    effective_endpoint = endpoint
    if effective_endpoint is None:
        if requested_provider is not None and requested_provider != profile_provider:
            effective_endpoint = DEFAULT_PROVIDER_ENDPOINTS[requested_provider]
        elif profile_endpoint is not None:
            effective_endpoint = profile_endpoint
    if effective_endpoint is not None:
        effective_endpoint = str(effective_endpoint).strip().rstrip("/")
        parsed_url = urlparse(effective_endpoint)
        if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
            raise ValueError(f"invalid endpoint URL {effective_endpoint!r}; expected http://host:port")

    effective_alias = model_alias
    if effective_alias is not None:
        effective_alias = str(effective_alias).strip()
        if not effective_alias:
            raise ValueError("model alias must be a non-empty string")

    endpoint_explicit = endpoint is not None or (
        profile_endpoint is not None and effective_endpoint is not None and effective_endpoint.rstrip("/") != profile_endpoint.rstrip("/")
    )
    return {
        "profile": profile,
        "profile_provider": profile_provider,
        "profile_endpoint": profile_endpoint,
        "profile_model": profile_model,
        "provider": effective_provider,
        "provider_explicit": requested_provider is not None,
        "model_alias": effective_alias,
        "alias_explicit": alias_explicit,
        "endpoint": effective_endpoint,
        "endpoint_explicit": endpoint_explicit,
        "gguf": str(gguf_path) if gguf_path is not None else None,
    }


def _sdk_version() -> str:
    try:
        return importlib.metadata.version("mcp")
    except Exception:
        return "unknown"


def _exception_leaves(error: BaseException):
    nested = getattr(error, "exceptions", None)
    if nested:
        children = [child for child in nested if isinstance(child, BaseException)]
        if children:
            for child in children:
                yield from _exception_leaves(child)
            return
    yield error


def _exception_leaf(error: BaseException) -> BaseException:
    for leaf in _exception_leaves(error):
        return leaf
    return error


def _exception_message(error: BaseException) -> str:
    leaf = _exception_leaf(error)
    text = str(leaf).strip()
    name = type(leaf).__name__
    return f"{name}: {text}" if text else name


def _substitute_workspace(value: str, workspace: Path) -> str:
    return value.replace("${workspaceFolder}", str(workspace))


def _is_control_exception(error: BaseException) -> bool:
    return any(
        isinstance(leaf, (KeyboardInterrupt, SystemExit, asyncio.CancelledError))
        for leaf in _exception_leaves(error)
    )


def _configured_entry(client: str, path: Path, server_name: str, workspace: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ValueError(
            f"MCP config not found: {path}. Run `local-agent init-mcp --write` first."
        )
    if path.suffix.lower() == ".toml":
        try:
            import tomllib
        except ImportError:  # Python 3.10
            try:
                import tomli as tomllib
            except ImportError:
                raise ValueError("Install tomli to verify a Codex TOML config on Python 3.10") from None
        data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
        container = data.get("mcp_servers")
        entry = container.get(server_name) if isinstance(container, dict) else None
        if not isinstance(entry, dict):
            raise ValueError(f"[mcp_servers.{server_name}] not found in {path}")
        command = entry.get("command")
        args = entry.get("args", [])
        env = entry.get("env")
        configured_cwd = entry.get("cwd")
        disabled = entry.get("enabled") is False or entry.get("disabled") is True
    else:
        data = _read_json_config(path)
        client_norm = client.lower().strip()
        is_opencode = client_norm in ("opencode", "opencode-desktop", "opencode-cli") or path.name.startswith("opencode.")
        container = data.get("mcp") if is_opencode else data.get("mcpServers")
        entry = container.get(server_name) if isinstance(container, dict) else None
        if not isinstance(entry, dict):
            key = "mcp" if is_opencode else "mcpServers"
            raise ValueError(f"{key}.{server_name} not found in {path}")
        command = entry.get("command")
        if is_opencode and isinstance(command, list):
            args = command[1:]
            command = command[0] if command else None
        else:
            args = entry.get("args", [])
        env = entry.get("env", entry.get("environment"))
        configured_cwd = entry.get("cwd")
        disabled = entry.get("enabled") is False or entry.get("disabled") is True

    if isinstance(command, list):
        args = [str(item) for item in command[1:]]
        command = str(command[0]) if command else ""
    if not isinstance(command, str) or not command.strip():
        raise ValueError(f"MCP server command is missing in {path}")
    if not isinstance(args, list) or not all(isinstance(item, (str, int, float)) for item in args):
        raise ValueError(f"MCP server args must be a list of strings in {path}")
    normalized_args = [_substitute_workspace(str(item), workspace) for item in args]
    normalized_env: dict[str, str] | None = None
    if isinstance(env, dict):
        normalized_env = {
            str(key): _substitute_workspace(str(value), workspace)
            for key, value in env.items()
            if isinstance(key, str) and isinstance(value, (str, int, float))
        }
    cwd: Path
    if isinstance(configured_cwd, str) and configured_cwd.strip():
        configured = Path(_substitute_workspace(configured_cwd, workspace)).expanduser()
        cwd = (configured if configured.is_absolute() else workspace / configured).resolve()
    else:
        cwd = workspace.resolve()
    return {
        "command": _substitute_workspace(command, workspace),
        "args": normalized_args,
        "env": normalized_env,
        "cwd": cwd,
        "disabled": disabled,
    }


async def _run_mcp_handshake(
    command: str,
    args: list[str],
    cwd: Path,
    env: dict[str, str] | None,
    timeout: float,
) -> dict[str, Any]:
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    stages: list[dict[str, str]] = []
    stage = "spawn"
    merged_env: dict[str, str] = {}
    for key in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH"):
        value = os.environ.get(key)
        if value:
            merged_env[key] = value
    if env:
        merged_env.update(env)
    try:
        params = StdioServerParameters(
            command=command,
            args=list(args),
            cwd=str(cwd),
            env=merged_env or None,
        )
        async with stdio_client(params) as (read, write):
            stage = "initialize"
            async with ClientSession(read, write) as session:
                try:
                    init = await asyncio.wait_for(session.initialize(), timeout=timeout)
                except BaseException as error:
                    if _is_control_exception(error):
                        raise
                    return {
                        "ok": False,
                        "stage": "initialize",
                        "error": _exception_message(error),
                        "exception_type": type(_exception_leaf(error)).__name__,
                        "stages": stages,
                    }
                server_name = getattr(getattr(init, "server_info", None), "name", getattr(init, "server_name", "unknown"))
                protocol = getattr(init, "protocol_version", getattr(init, "protocolVersion", "unknown"))
                stages.append({"stage": "initialize", "status": "ok", "detail": f"{server_name} ({protocol})"})
                stage = "tools/list"
                try:
                    tools_result = await asyncio.wait_for(session.list_tools(), timeout=timeout)
                except BaseException as error:
                    if _is_control_exception(error):
                        raise
                    return {
                        "ok": False,
                        "stage": "tools/list",
                        "error": _exception_message(error),
                        "exception_type": type(_exception_leaf(error)).__name__,
                        "stages": stages,
                    }
                names = [tool.name for tool in tools_result.tools]
                stages.append({"stage": "tools/list", "status": "ok", "detail": ", ".join(names) or "(none)"})
                return {
                    "ok": True,
                    "stage": "done",
                    "stages": stages,
                    "tools": names,
                    "server": server_name,
                    "protocol": protocol,
                }
    except BaseException as error:
        if _is_control_exception(error):
            raise
        message = _exception_message(error)
        if stage == "spawn":
            message = f"failed to launch {command!r}: {message}"
        return {
            "ok": False,
            "stage": stage,
            "error": message,
            "exception_type": type(_exception_leaf(error)).__name__,
            "stages": stages,
        }


def _parse_serve_mcp_args(args: list[str]) -> dict[str, str | None]:
    parsed: dict[str, str | None] = {}
    index = 0
    while index < len(args):
        item = args[index]
        if item in ("--profile", "--endpoint", "--provider", "--model-alias") and index + 1 < len(args):
            parsed[item[2:].replace("-", "_")] = args[index + 1]
            index += 2
            continue
        for flag in ("--profile", "--endpoint", "--provider", "--model-alias"):
            if item.startswith(flag + "="):
                parsed[flag[2:].replace("-", "_")] = item.split("=", 1)[1]
        index += 1
    return parsed


def _backend_verification(
    args: list[str],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    parsed = _parse_serve_mcp_args(args)
    profile_name = parsed.get("profile")
    if not profile_name:
        return {"status": "skipped", "reason": "--profile is not present in the configured server args"}, None
    try:
        selection = resolve_mcp_backend(
            profile_name,
            provider=parsed.get("provider"),
            model_alias=parsed.get("model_alias"),
            endpoint=parsed.get("endpoint"),
        )
    except ValueError as error:
        return (
            {"status": "failed", "error": str(error)},
            {"stage": "backend", "kind": "mcp_backend_config_error", "error": str(error), "hint": "Check --profile/--provider/--model-alias/--endpoint in the MCP config."},
        )

    from dataclasses import replace

    from .ollama_adapter import build_client, classify_diagnostic_error, classify_missing_alias, model_alias_served
    from .profiles import get_profile

    base = get_profile(profile_name, endpoint=selection["endpoint"])
    overrides: dict[str, Any] = {"provider": selection["provider"]}
    if selection["alias_explicit"]:
        overrides["model"] = selection["model_alias"]
    effective = replace(base, **overrides)
    try:
        data = build_client(effective).available_models()
        models = [
            item.get("name")
            for item in (data.get("models", []) if isinstance(data, dict) else [])
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        ]
    except Exception as error:
        diagnosis = classify_diagnostic_error(error, profile=effective, stage="endpoint")
        return (
            {
                "status": "failed",
                "provider": effective.provider,
                "endpoint": effective.endpoint,
                "model": effective.model,
                "error_kind": diagnosis["kind"],
            },
            {"stage": "backend", "kind": diagnosis["kind"], "error": diagnosis["message"], "hint": diagnosis.get("hint")},
        )

    if not model_alias_served(effective.model, models, effective.provider):
        diagnosis = classify_missing_alias(effective, models)
        return (
            {
                "status": "failed",
                "provider": effective.provider,
                "endpoint": effective.endpoint,
                "model": effective.model,
                "served_count": len(models),
                "error_kind": diagnosis["kind"],
            },
            {"stage": "backend", "kind": diagnosis["kind"], "error": diagnosis["message"], "hint": diagnosis.get("hint")},
        )

    return (
        {
            "status": "ok",
            "provider": effective.provider,
            "endpoint": effective.endpoint,
            "model": effective.model,
            "served_count": len(models),
        },
        None,
    )


def _verify_mcp_client(
    client: str,
    *,
    workspace: str | Path,
    target_path: Path | None,
    server_name: str,
    timeout: float,
    check_backend: bool,
) -> dict[str, Any]:
    workspace_path = Path(workspace).resolve()
    python_version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    report: dict[str, Any] = {
        "client": client,
        "status": "failed",
        "ok": False,
        "verifier_python": sys.executable,
        "verifier_python_version": python_version,
        "verifier_sdk": _sdk_version(),
        "cwd": str(workspace_path),
        "stages": [],
    }
    try:
        path = target_path if target_path is not None else get_client_config_path(client, workspace)
    except ValueError as error:
        report.update({"stage": "config", "error": str(error), "error_kind": "mcp_config_error", "hint": str(error)})
        return report
    report["path"] = str(path)
    try:
        entry = _configured_entry(client, path, server_name, workspace_path)
    except Exception as error:
        message = _exception_message(error)
        if not path.is_file():
            hint = "MCP config file is missing. Run `local-agent init-mcp ... --write` to create it, then verify again."
        elif "not found in" in message or "is missing in" in message:
            hint = "MCP server entry is missing. Run `local-agent init-mcp ... --write` to add it, then verify again."
        else:
            hint = "MCP config exists but cannot be parsed/read safely. Fix its JSON/JSONC/TOML syntax or entry, then verify again; `init-mcp --write` also refuses to overwrite corrupt configs."
        report.update({
            "stage": "config",
            "error": message,
            "error_kind": "mcp_config_error",
            "hint": hint,
            "stages": [{"stage": "config", "status": "failed", "detail": message}],
        })
        return report

    raw_args = entry["args"]
    report.update({
        "command": _sanitize_diagnostic_text(entry["command"], raw_args),
        "args": mask_sensitive_args(raw_args),
        "cwd": str(entry["cwd"]),
        "stages": [{"stage": "config", "status": "ok", "detail": str(path)}],
    })
    if entry.get("disabled"):
        message = f"MCP server entry {server_name!r} is disabled in {path}"
        report.update({
            "status": "disabled",
            "ok": False,
            "stage": "disabled",
            "disabled": True,
            "error": message,
            "error_kind": "mcp_server_disabled",
            "hint": (
                "Enable this MCP server entry (for example enabled=true) in the client config, "
                "then run verify again. The disabled server was not launched."
            ),
            "backend": {"status": "skipped", "reason": "server entry is disabled"},
        })
        report["stages"].extend([
            {"stage": "disabled", "status": "warning", "detail": "server entry is disabled; server was not launched"},
            {"stage": "backend", "status": "skipped", "detail": "backend check skipped because the server entry is disabled"},
        ])
        return report
    try:
        handshake = asyncio.run(_run_mcp_handshake(entry["command"], raw_args, entry["cwd"], entry["env"], timeout))
    except Exception as error:  # e.g. mcp SDK unavailable or an event loop ownership error
        message = _exception_message(error)
        handshake = {"ok": False, "stage": "spawn", "error": message, "exception_type": type(error).__name__, "stages": []}
    for stage_entry in handshake.get("stages") or []:
        if isinstance(stage_entry, dict):
            stage_entry = dict(stage_entry)
            for field in ("detail", "error"):
                if field in stage_entry:
                    stage_entry[field] = _sanitize_diagnostic_text(stage_entry[field], raw_args)
            report["stages"].append(stage_entry)
    if not handshake.get("ok"):
        stage = handshake.get("stage", "spawn")
        error_text = _sanitize_diagnostic_text(handshake.get("error", "MCP handshake failed"), raw_args)
        kinds = {"spawn": "mcp_spawn_failed", "initialize": "mcp_initialize_failed", "tools/list": "mcp_tools_list_failed"}
        kind = kinds.get(stage, "mcp_handshake_failed")
        if handshake.get("exception_type") in ("FileNotFoundError", "ModuleNotFoundError", "ImportError"):
            kind = "runtime_missing"
        hint = "Check the configured command, Python executable, MCP SDK and server logs."
        if stage in ("initialize", "tools/list"):
            hint = "Try running the configured command manually; check Python/SDK versions and server stderr."
        report["stages"].append({"stage": stage, "status": "failed", "detail": error_text})
        report.update({"stage": stage, "error": error_text, "error_kind": kind, "hint": hint})
        return report

    report["tools"] = handshake.get("tools", [])
    report["server"] = handshake.get("server")
    report["protocol"] = handshake.get("protocol")
    if "delegate_code" not in report["tools"]:
        message = f"tools/list succeeded but delegate_code is missing; tools: {report['tools'] or '(none)'}"
        report["stages"].append({"stage": "tools/list", "status": "failed", "detail": message})
        report.update({
            "stage": "tools/list",
            "error": message,
            "error_kind": "mcp_tool_missing",
            "hint": "Verify that serve-mcp is the configured command and that the MCP SDK loads the full server.",
        })
        return report

    if check_backend:
        backend, failure = _backend_verification(entry["args"])
        report["backend"] = backend
        if failure is not None:
            report["stages"].append({"stage": "backend", "status": "failed", "detail": failure["error"]})
            report.update({
                "stage": "backend",
                "error": failure["error"],
                "error_kind": failure["kind"],
                "hint": failure.get("hint"),
            })
            return report
        if backend.get("status") == "skipped":
            warning = f"backend check skipped: {backend.get('reason', 'profile missing')}"
            report.setdefault("warnings", []).append(warning)
            report["stages"].append({"stage": "backend", "status": "warning", "detail": warning})
            done_detail = "initialize + tools/list verified; backend check skipped"
        else:
            detail = f"{backend.get('provider')} {backend.get('endpoint')} alias {backend.get('model')}"
            report["stages"].append({"stage": "backend", "status": "ok", "detail": detail})
            done_detail = "initialize + tools/list + backend verified"
    else:
        done_detail = "initialize + tools/list verified"

    report["stages"].append({"stage": "done", "status": "ok", "detail": done_detail})
    report.update({"status": "ok", "ok": True, "stage": "done"})
    return report


def verify_mcp_config(
    client: str = "claude",
    workspace: str | Path = ".",
    target_path: Path | None = None,
    server_name: str = "local-coding-agent",
    timeout: float = 15.0,
    check_backend: bool = True,
) -> dict[str, Any]:
    """Launch the configured MCP server and verify initialize + tools/list (+ backend).

    For ``auto``/``all`` every detected client entry is verified and returned
    under ``results``; a single client returns one flat report.
    """
    client_norm = client.lower().strip()
    if client_norm in ("auto", "all", "*"):
        targets = detect_installed_clients(workspace)
        results = [
            _verify_mcp_client(
                target,
                workspace=workspace,
                target_path=None,
                server_name=server_name,
                timeout=timeout,
                check_backend=check_backend,
            )
            for target in targets
        ]
        return {
            "client": client,
            "detected_clients": targets,
            "results": results,
            "ok": bool(results) and all(item.get("ok") for item in results),
        }
    return _verify_mcp_client(
        client_norm,
        workspace=workspace,
        target_path=target_path,
        server_name=server_name,
        timeout=timeout,
        check_backend=check_backend,
    )
