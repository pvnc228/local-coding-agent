"""Shared test isolation: never depend on a running Ollama or local model endpoints."""

from __future__ import annotations

from pathlib import Path

import pytest

_ENDPOINT_ENV_VARS = (
    "LOCAL_CODING_AGENT_OLLAMA_ENDPOINT",
    "OLLAMA_ENDPOINT",
    "OLLAMA_HOST",
    "LOCAL_CODING_AGENT_LLAMA_SERVER_ENDPOINT",
    "LLAMA_SERVER_ENDPOINT",
    "LLAMA_ENDPOINT",
)


@pytest.fixture(autouse=True)
def _clean_desktop_endpoint_env(monkeypatch):
    for name in _ENDPOINT_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _isolated_desktop_runtime(request, monkeypatch):
    """Keep ordinary Desktop tests offline; S49 endpoint tests manage their own fakes."""
    if Path(str(request.path)).name == "test_desktop_integration.py":
        return
    import local_coding_agent.desktop.server as server_pkg
    import local_coding_agent.desktop.server._handlers as h
    import local_coding_agent.mode_router as mode_router

    monkeypatch.setattr(mode_router, "build_mode_router", lambda *a, **k: (lambda recent_prompts=None: None))
    monkeypatch.setattr(h, "select_available_profile", lambda preferred: preferred)
    monkeypatch.setattr(h, "discover_local_ollama_models", lambda endpoint=None: [])
    monkeypatch.setattr(server_pkg, "discover_local_ollama_models", lambda endpoint=None: [])
    monkeypatch.setattr(
        h.DesktopRequestHandler,
        "_probe_server_status",
        lambda self, url: (False, "offline"),
    )
