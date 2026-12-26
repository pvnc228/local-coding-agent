"""Model discovery, profile resolution and availability checks for the Desktop Harness."""

from __future__ import annotations

import json
import os
import urllib.request
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ...model_scanner import get_model_registry
from ...ollama_adapter import OllamaError, OpenAICompatibleClient, classify_backend_error as _classify_backend_error
from ...profiles import ModelProfile, get_profile

DEFAULT_OLLAMA_ENDPOINT = "http://127.0.0.1:11434"
DEFAULT_LLAMA_SERVER_ENDPOINT = "http://127.0.0.1:8080"


def _canonical_endpoint(raw: str, default_port: int) -> str:
    text = str(raw or "").strip()
    if not text or text in {"http://", "https://"}:
        raise ValueError("endpoint URL is empty")
    if "://" not in text:
        text = "http://" + text
    parsed = urlparse(text)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"unsupported endpoint scheme: {parsed.scheme!r}")
    host = parsed.hostname
    if not host:
        raise ValueError("endpoint URL has no host")
    if parsed.path not in {"", "/"} or parsed.params or parsed.query or parsed.fragment:
        raise ValueError("endpoint URL must be scheme://host[:port] without a path")
    try:
        port = parsed.port
    except ValueError as error:
        raise ValueError(f"invalid endpoint port: {error}") from error
    if port is None:
        port = default_port
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("endpoint port must be between 1 and 65535")
    if host == "0.0.0.0":
        host = "127.0.0.1"
    elif host == "::":
        host = "::1"
    host_part = f"[{host}]" if ":" in host else host
    return f"{parsed.scheme}://{host_part}:{port}"


def normalize_endpoint(endpoint: str | None, default: str) -> str:
    default_text = str(default or "").strip()
    default_port = 443 if default_text.startswith("https://") else 80
    try:
        default_endpoint = _canonical_endpoint(default_text, default_port)
    except ValueError:
        fallback = default_text.rstrip("/") if default_text else DEFAULT_OLLAMA_ENDPOINT
        try:
            default_endpoint = _canonical_endpoint(fallback, default_port)
        except ValueError:
            default_endpoint = DEFAULT_OLLAMA_ENDPOINT
    raw = str(endpoint or "").strip()
    if not raw:
        return default_endpoint
    try:
        parsed_default = urlparse(default_endpoint)
        fallback_port = parsed_default.port or (443 if parsed_default.scheme == "https" else default_port)
        return _canonical_endpoint(raw, fallback_port)
    except ValueError:
        return default_endpoint


def _env_endpoint(*names: str) -> str | None:
    for name in names:
        value = os.environ.get(name)
        if value and value.strip():
            return value.strip()
    return None


def ollama_env_override() -> str | None:
    return _env_endpoint(
        "LOCAL_CODING_AGENT_OLLAMA_ENDPOINT",
        "OLLAMA_ENDPOINT",
        "OLLAMA_HOST",
    )


def llama_server_env_override() -> str | None:
    return _env_endpoint(
        "LOCAL_CODING_AGENT_LLAMA_SERVER_ENDPOINT",
        "LLAMA_SERVER_ENDPOINT",
        "LLAMA_ENDPOINT",
    )


def configured_ollama_endpoint(profile_endpoint: str | None = None) -> str:
    override = ollama_env_override()
    return normalize_endpoint(override if override is not None else profile_endpoint, DEFAULT_OLLAMA_ENDPOINT)


def configured_llama_server_endpoint(profile_endpoint: str | None = None) -> str:
    override = llama_server_env_override()
    return normalize_endpoint(
        override if override is not None else profile_endpoint,
        DEFAULT_LLAMA_SERVER_ENDPOINT,
    )


def endpoint_host_port(endpoint: str, default_port: int) -> tuple[str, int]:
    canonical = normalize_endpoint(endpoint, f"http://127.0.0.1:{default_port}")
    parsed = urlparse(canonical)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or default_port
    return host, port


def endpoint_with_port(endpoint: str, port: int) -> str:
    canonical = normalize_endpoint(endpoint, DEFAULT_LLAMA_SERVER_ENDPOINT)
    parsed = urlparse(canonical)
    host = parsed.hostname or "127.0.0.1"
    try:
        chosen = int(port)
    except (TypeError, ValueError):
        chosen = parsed.port or 8080
    if not 1 <= chosen <= 65535:
        chosen = parsed.port or 8080
    host_part = f"[{host}]" if ":" in host else host
    return f"{parsed.scheme}://{host_part}:{chosen}"

# NOTE: `discover_local_ollama_models` and `profile_model_is_available` are
# imported at call time from the `server` package (re-exports) so that tests
# that patch `local_coding_agent.desktop.server.<name>` take effect.


def discover_local_ollama_models(endpoint: str | None = None) -> list[str]:
    """Query live Ollama API and scan local disk manifests for installed models."""
    models: list[str] = []
    base = normalize_endpoint(endpoint, configured_ollama_endpoint())
    # 1. Probe live endpoint
    try:
        req = urllib.request.Request(f"{base}/api/tags")
        with urllib.request.urlopen(req, timeout=0.3) as resp:
            if resp.status == 200:
                tags_data = json.loads(resp.read().decode("utf-8"))
                for m in tags_data.get("models", []):
                    if isinstance(m, dict) and "name" in m:
                        models.append(m["name"])
                if models:
                    return sorted(list(set(models)))
    except Exception:
        pass

    # 2. Disk manifests inspection in ~/.ollama/models/manifests
    manifest_root = Path.home() / ".ollama" / "models" / "manifests"
    if manifest_root.exists():
        try:
            for reg in manifest_root.iterdir():
                if reg.is_dir():
                    for user_or_lib in reg.iterdir():
                        if user_or_lib.is_dir():
                            for model_dir in user_or_lib.iterdir():
                                if model_dir.is_dir():
                                    for tag_file in model_dir.iterdir():
                                        if tag_file.is_file():
                                            prefix = "" if user_or_lib.name == "library" else f"{user_or_lib.name}/"
                                            models.append(f"{prefix}{model_dir.name}:{tag_file.name}")
        except Exception:
            pass

    return sorted(list(set(models)))


def resolve_model_profile(name: str, registry: Any = None) -> ModelProfile:
    """Resolve a profile by known profile name, installed Ollama tag, or discovered GGUF model."""
    if registry is None:
        registry = get_model_registry()
    clean_name = name.strip()

    # 1. Exact known profile (carries correct provider/endpoint)
    try:
        profile = get_profile(clean_name)
    except ValueError:
        pass
    else:
        endpoint = (
            configured_llama_server_endpoint(profile.endpoint)
            if profile.provider == "openai"
            else configured_ollama_endpoint(profile.endpoint)
        )
        return replace(profile, endpoint=endpoint)

    ollama_endpoint = configured_ollama_endpoint()
    llama_endpoint = configured_llama_server_endpoint()

    # 2. Installed Ollama tag
    from ..server import discover_local_ollama_models
    ollama_models = discover_local_ollama_models(ollama_endpoint)
    if clean_name in ollama_models:
        matched = clean_name
        return ModelProfile(
            name=clean_name,
            model=matched,
            provider="ollama",
            endpoint=ollama_endpoint,
            num_ctx=8192,
        )
    # An untagged local name is an alias only when exactly one served tag has
    # that basename. Never select a similarly named namespace/tag implicitly.
    if ":" not in clean_name and "/" not in clean_name:
        aliases = [model for model in ollama_models if model.split(":", 1)[0] == clean_name]
        if len(aliases) == 1:
            matched = aliases[0]
        else:
            matched = None
    else:
        matched = None
    if matched is not None:
        return ModelProfile(
            name=clean_name,
            model=matched,
            provider="ollama",
            endpoint=ollama_endpoint,
            num_ctx=8192,
        )

    # 3. Discovered GGUF model — exact stable path-id wins over ambiguous basename
    for discovered in registry.get_models(auto_scan=True):
        if clean_name == discovered.to_dict().get("id"):
            return ModelProfile(
                name=clean_name,
                model=discovered.display_name,
                provider="openai",
                endpoint=llama_endpoint,
                num_ctx=8192,
            )
    for discovered in registry.get_models(auto_scan=True):
        if clean_name.lower() in (discovered.name.lower(), discovered.display_name.lower()):
            return ModelProfile(
                name=clean_name,
                model=discovered.display_name,
                provider="openai",
                endpoint=llama_endpoint,
                num_ctx=8192,
            )

    # 4. Fallback to Ollama profile using name as model
    return ModelProfile(
        name=clean_name,
        model=clean_name,
        provider="ollama",
        endpoint=ollama_endpoint,
        num_ctx=8192,
    )


def profile_model_is_available(profile: ModelProfile) -> bool:
    """Return True if the profile's model is actually installed/available on a live backend."""
    from ..server import discover_local_ollama_models
    try:
        if profile.provider == "ollama":
            ollama_models = discover_local_ollama_models(profile.endpoint)
            target = profile.model
            if target in ollama_models:
                return True
            if ":" in target or "/" in target:
                return False
            return sum(model.split(":", 1)[0] == target for model in ollama_models) == 1
        if profile.provider == "openai":
            try:
                avail = OpenAICompatibleClient(profile).available_models()
                live_names = {m["name"] for m in avail.get("models", []) if isinstance(m, dict) and "name" in m}
                if profile.model in live_names:
                    return True
            except Exception:
                pass
            gguf_names = {m.display_name for m in get_model_registry().get_models(auto_scan=True)}
            gguf_names.update(m.name for m in get_model_registry().get_models(auto_scan=True))
            return profile.model in gguf_names
        return False
    except Exception:
        return False


def select_available_profile(preferred: str) -> str:
    """Return a profile name whose model is actually installed, falling back to discovered models."""
    from ..server import discover_local_ollama_models, profile_model_is_available
    try:
        if _is_known_profile(preferred) and profile_model_is_available(resolve_model_profile(preferred)):
            return preferred
    except Exception:
        pass
    try:
        ollama_models = discover_local_ollama_models()
        if ollama_models:
            return ollama_models[0]
    except Exception:
        pass
    try:
        discovered = get_model_registry().get_models(auto_scan=True)
        if discovered:
            return discovered[0].display_name
    except Exception:
        pass
    return preferred


def _is_known_profile(name: str) -> bool:
    try:
        get_profile(name)
        return True
    except ValueError:
        return False


def find_discovered_gguf(name: str, registry: Any = None) -> dict[str, Any] | None:
    """Return the registry entry (incl. on-disk path) for a discovered GGUF model.

    Resolution order: exact stable path-id first (two models may share a
    basename), then legacy case-insensitive basename/display-name first-match.
    """
    if registry is None:
        registry = get_model_registry()
    clean = name.strip()
    discovered_list = registry.get_models(auto_scan=True)
    for discovered in discovered_list:
        if clean == discovered.to_dict().get("id"):
            return discovered.to_dict()
    for discovered in discovered_list:
        if clean.lower() in (discovered.name.lower(), discovered.display_name.lower()):
            return discovered.to_dict()
    return None
