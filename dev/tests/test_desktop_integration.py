"""Wave 2 Desktop integration: S49 endpoints, S07 policy fields, S08 storage redaction."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from local_coding_agent.desktop.server import DesktopServer

PASS_CHECK = 'python -c "raise SystemExit(0)"'
DIFF = (
    "diff --git a/a.py b/a.py\n"
    "--- a/a.py\n"
    "+++ b/a.py\n"
    "@@ -1 +1 @@\n"
    "-x = 1\n"
    "+x = 2\n"
)

_LIVE_OLLAMA_ENV_NAMES = (
    "LOCAL_CODING_AGENT_OLLAMA_ENDPOINT",
    "OLLAMA_ENDPOINT",
    "OLLAMA_HOST",
)


def _live_ollama_endpoint(environ: dict[str, str] | None = None) -> str:
    """Resolve the opt-in live endpoint from env before any fixture clears it."""
    env = os.environ if environ is None else environ
    for name in _LIVE_OLLAMA_ENV_NAMES:
        value = str(env.get(name) or "").strip()
        if value:
            if "://" not in value:
                value = "http://" + value
            return value.rstrip("/")
    return "http://127.0.0.1:11434"


# Captured at import time: conftest's autouse fixture clears endpoint env vars before tests run.
_LIVE_OLLAMA_ENDPOINT = _live_ollama_endpoint()


def _headers(server: DesktopServer) -> dict[str, str]:
    return {"Content-Type": "application/json", "X-Desktop-Token": server.mutation_token}


def _post(server: DesktopServer, path: str, payload: dict) -> dict:
    req = urllib.request.Request(
        f"{server.url}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers=_headers(server),
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=8.0) as resp:
        assert resp.status == 200
        return json.loads(resp.read().decode("utf-8"))


def _get(server: DesktopServer, path: str) -> dict:
    with urllib.request.urlopen(f"{server.url}{path}", timeout=8.0) as resp:
        assert resp.status == 200
        return json.loads(resp.read().decode("utf-8"))


def _wait_task(server: DesktopServer, task_id: str, statuses: set[str], timeout: float = 8.0) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        for record in _get(server, "/api/tasks")["tasks"]:
            if record["id"] == task_id:
                last = record
                if record["status"] in statuses:
                    return record
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} did not reach {statuses}; last={last}")


def _git_repo(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=False)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=False)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base"],
        cwd=tmp_path,
        check=False,
    )


class _FakeBackend(BaseHTTPRequestHandler):
    """Tiny local HTTP backend recording every path it served."""

    responses: dict[str, tuple[int, object]] = {}
    requests: list[str] = []

    def do_GET(self):
        self.__class__.requests.append(self.path)
        status, body = self.__class__.responses.get(self.path, (404, {}))
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        self.__class__.requests.append(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        status, body = self.__class__.responses.get(self.path, (200, {"ok": True}))
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


def _start_backend(responses: dict[str, tuple[int, object]]) -> tuple[HTTPServer, str]:
    cls = type("FakeBackend", (_FakeBackend,), {"responses": responses, "requests": []})
    httpd = HTTPServer(("127.0.0.1", 0), cls)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


def test_s49_status_models_and_v1_proxy_use_selected_endpoints(monkeypatch, tmp_path):
    ollama_httpd, ollama_url = _start_backend({
        "/api/tags": (200, {"models": [{"name": "custom-ollama:latest"}]}),
        "/api/ps": (200, {"models": []}),
    })
    llama_httpd, llama_url = _start_backend({
        "/v1/models": (200, {"data": [{"id": "custom-llama"}]}),
        "/props": (200, {"default_generation_settings": {"n_ctx": 4096}}),
        "/v1/chat/completions": (
            200,
            {"choices": [{"index": 0, "message": {"role": "assistant", "content": "proxied"}}]},
        ),
    })
    try:
        monkeypatch.setenv("LOCAL_CODING_AGENT_OLLAMA_ENDPOINT", ollama_url)
        monkeypatch.setenv("LOCAL_CODING_AGENT_LLAMA_SERVER_ENDPOINT", llama_url)
        with DesktopServer(workspace=tmp_path) as server:
            assert server.ollama_endpoint == ollama_url
            assert server.llama_server_endpoint == llama_url

            status = _get(server, "/api/status")
            assert status["servers"]["ollama"]["endpoint"] == ollama_url
            assert status["servers"]["ollama"]["online"] is True
            assert status["servers"]["llama_server"]["endpoint"] == llama_url
            assert status["servers"]["llama_server"]["online"] is True

            models = _get(server, "/api/models")
            assert models["backends"]["ollama"]["endpoint"] == ollama_url
            assert models["backends"]["ollama"]["online"] is True
            assert "custom-ollama:latest" in models["backends"]["ollama"]["models"]
            assert models["backends"]["llama_server"]["endpoint"] == llama_url
            assert models["backends"]["llama_server"]["online"] is True
            assert models["backends"]["llama_server"]["models"] == ["custom-llama"]
            by_name = {p["name"]: p for p in models["profiles"]}
            assert by_name["qwen2.5-coder"]["endpoint"] == ollama_url
            assert by_name["ling-3.0-tiny-q6k"]["endpoint"] == llama_url

            proxied = _post(
                server,
                "/v1/chat/completions",
                {"model": "custom-llama", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert proxied["choices"][0]["message"]["content"] == "proxied"
    finally:
        for httpd in (ollama_httpd, llama_httpd):
            httpd.shutdown()
            httpd.server_close()


def test_s49_launch_commands_use_selected_endpoints(monkeypatch, tmp_path):
    import local_coding_agent.desktop.server._handlers as h

    ollama_url = "http://127.0.0.1:18114"
    llama_url = "http://127.0.0.1:18080"
    monkeypatch.setenv("LOCAL_CODING_AGENT_OLLAMA_ENDPOINT", ollama_url)
    monkeypatch.setenv("LOCAL_CODING_AGENT_LLAMA_SERVER_ENDPOINT", llama_url)

    popens: list[tuple[list[str], dict]] = []

    class _Proc:
        pid = 4321

        def poll(self):
            return None

    def fake_popen(cmd, **kwargs):
        popens.append((cmd, kwargs))
        return _Proc()

    monkeypatch.setattr(h.subprocess, "Popen", fake_popen)

    with DesktopServer(workspace=tmp_path) as server:
        handler = h.DesktopRequestHandler.__new__(h.DesktopRequestHandler)
        handler.server = server._httpd
        sent: list[dict] = []
        handler._send_json = lambda payload: sent.append(payload)
        ready_urls: list[str] = []
        probed: list[str] = []

        monkeypatch.setattr(handler, "_find_llama_server_bin", lambda custom=None: "llama-server")
        monkeypatch.setattr(handler, "_find_ollama_bin", lambda: "ollama")
        monkeypatch.setattr(handler, "_kill_llama_on_port", lambda port: probed.append(f"kill:{port}"))
        monkeypatch.setattr(
            handler,
            "_probe_models_loaded",
            lambda url: (probed.append(url), False)[1],
        )
        monkeypatch.setattr(
            handler,
            "_wait_for_ready",
            lambda url, proc, backend, timeout=30.0: (ready_urls.append(url), {"ok": True, "status": "started"})[1],
        )

        handler._read_json_body = lambda: {"backend": "llama_server"}
        handler._handle_server_start()
        assert sent[-1]["status"] == "started"
        assert sent[-1]["endpoint"] == llama_url
        llama_cmd = popens[-1][0]
        assert llama_cmd[llama_cmd.index("--port") + 1] == "18080"
        assert llama_cmd[llama_cmd.index("--host") + 1] == "127.0.0.1"
        assert f"{llama_url}/v1/models" in ready_urls
        assert "kill:18080" in probed
        server.spawned_processes.clear()

        handler._read_json_body = lambda: {"backend": "ollama"}
        handler._handle_server_start()
        assert sent[-1]["status"] == "started"
        assert sent[-1]["endpoint"] == ollama_url
        assert popens[-1][0] == ["ollama", "serve"]
        assert popens[-1][1]["env"]["OLLAMA_HOST"] == "127.0.0.1:18114"
        assert ready_urls[-1] == f"{ollama_url}/api/tags"
        server.spawned_processes.clear()

        probed.clear()
        (tmp_path / "model.gguf").write_bytes(b"GGUF")
        monkeypatch.setattr(
            handler,
            "_wait_for_model_loaded",
            lambda proc, backend, timeout=90.0: {"ok": True, "status": "started"},
        )
        monkeypatch.setattr(handler, "_read_effective_ctx", lambda port=None: (probed.append(f"props:{port}"), None)[1])
        launched = handler._launch_llama_model(str(tmp_path / "model.gguf"), "model")
        assert launched["status"] == "started"
        launch_cmd = popens[-1][0]
        assert launch_cmd[launch_cmd.index("--port") + 1] == "18080"
        assert "kill:18080" in probed
        assert "props:18080" in probed
        server.spawned_processes.clear()


def test_s04_explicit_profile_is_not_auto_replaced(monkeypatch, tmp_path):
    import local_coding_agent.desktop.server._handlers as h

    seen = []

    class _Client:
        def chat(self, messages):
            return {"message": {"content": "ok"}}

    def fake_build(profile):
        seen.append(profile)
        return _Client()

    def should_not_run(preferred):
        raise AssertionError("explicit profile must not call select_available_profile")

    monkeypatch.setattr(h, "build_client", fake_build)
    monkeypatch.setattr(h, "select_available_profile", should_not_run)
    with DesktopServer(workspace=tmp_path) as server:
        data = _post(
            server,
            "/api/chat",
            {"prompt": "hello", "profile": "qwen2.5-coder", "mode": "chat"},
        )
    assert data["status"] == "completed"
    assert seen and seen[-1].name == "qwen2.5-coder"


def test_s07_task_envelope_policy_and_result_fields_for_chat_apply_and_queue(monkeypatch, tmp_path):
    import local_coding_agent.desktop.server._handlers as h

    captured = []

    class _Client:
        def chat(self, messages):
            return {"message": {"content": "ok"}}

    class _Controller:
        def __init__(self, *a, **k):
            pass

        def run(self, task, **k):
            captured.append(task)
            return {
                "status": "accepted",
                "summary": "done",
                "patch": DIFF,
                "checks": [],
                "test_edits": True,
                "test_files": ["tests/test_a.py"],
                "redacted_secrets": 2,
            }

    monkeypatch.setattr(h, "build_client", lambda profile: _Client())
    monkeypatch.setattr("local_coding_agent.controller.Controller", _Controller)
    monkeypatch.setattr(h, "select_available_profile", lambda preferred: preferred)

    _git_repo(tmp_path)
    with DesktopServer(workspace=tmp_path) as server:
        chat = _post(
            server,
            "/api/chat",
            {
                "prompt": "edit a.py and its test",
                "profile": "qwen2.5-coder",
                "mode": "build",
                "files": ["a.py"],
                "checks": [PASS_CHECK],
                "allow_test_edits": True,
                "test_files": ["tests/test_a.py"],
            },
        )
        assert captured[-1].allow_test_edits is True
        assert captured[-1].test_files == ("tests/test_a.py",)
        assert chat["test_edits"] is True and chat["test_files"] == ["tests/test_a.py"]
        assert chat["redacted_secrets"] == 2

        bad_bool = _post(server, "/api/chat", {"prompt": "x", "mode": "build", "allow_test_edits": "yes"})
        assert bad_bool["status"] == "failed" and "allow_test_edits" in bad_bool["error"]
        bad_files = _post(server, "/api/chat", {"prompt": "x", "mode": "build", "test_files": "tests/a.py"})
        assert bad_files["status"] == "failed" and "test_files" in bad_files["error"]

        class _Accepted:
            def run(self, task):
                return {
                    "status": "accepted",
                    "summary": "ok",
                    "patch": DIFF,
                    "checks": [],
                    "test_edits": True,
                    "test_files": ["tests/test_a.py"],
                    "redacted_secrets": 1,
                }

        server.controller_factory = lambda *a, **k: _Accepted()
        queued = _post(
            server,
            "/api/tasks",
            {
                "goal": "queue with test edits",
                "files": ["a.py"],
                "checks": [PASS_CHECK],
                "allow_test_edits": True,
                "test_files": ["tests/test_a.py"],
            },
        )
        done = _wait_task(server, queued["task"]["id"], {"accepted"})
        assert done["allow_test_edits"] is True
        assert done["test_files_policy"] == ["tests/test_a.py"]
        assert done["test_edits"] is True and done["test_files"] == ["tests/test_a.py"]
        assert done["redacted_secrets"] == 1

        bad_queue = _post(server, "/api/tasks", {"goal": "bad", "files": ["a.py"], "test_files": [""]})
        assert bad_queue["status"] == "failed" and "test_files" in bad_queue["error"]

        # Delegated endpoint accepts the same TaskEnvelope fields.
        delegated = _post(
            server,
            "/api/delegate",
            {
                "profile": "qwen2.5-coder",
                "task": {
                    "id": "delegated-test-edits",
                    "goal": "edit test",
                    "files": ["tests/test_a.py"],
                    "checks": [PASS_CHECK],
                    "allow_test_edits": True,
                    "test_files": ["tests/test_a.py"],
                },
            },
        )
        assert delegated["status"] == "accepted"
        assert captured[-1].allow_test_edits is True
        assert captured[-1].test_files == ("tests/test_a.py",)

    stored_sessions = json.loads((tmp_path / ".local_agent_sessions.json").read_text(encoding="utf-8"))
    assert stored_sessions[0]["test_edits"] is True
    assert stored_sessions[0]["test_files"] == ["tests/test_a.py"]
    assert stored_sessions[0]["redacted_secrets"] == 2


def test_s07_apply_honors_allow_test_edits_and_reports_result(tmp_path):
    test_file = tmp_path / "tests" / "test_a.py"
    test_file.parent.mkdir()
    test_file.write_text("def test_a():\n    assert True\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=False)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=False)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base"],
        cwd=tmp_path,
        check=False,
    )
    patch = (
        "diff --git a/tests/test_a.py b/tests/test_a.py\n"
        "--- a/tests/test_a.py\n"
        "+++ b/tests/test_a.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def test_a():\n"
        "-    assert True\n"
        "+    assert 1 == 1\n"
    )
    with DesktopServer(workspace=tmp_path) as server:
        rejected = _post(
            server,
            "/api/apply",
            {"patch": patch, "files": ["tests/test_a.py"], "checks": [PASS_CHECK]},
        )
        assert rejected["status"] == "rejected"
        assert "allow_test_edits" in rejected.get("rejection", "") or "allow_test_edits" in rejected.get("error", "")

        applied = _post(
            server,
            "/api/apply",
            {
                "patch": patch,
                "files": ["tests/test_a.py"],
                "checks": [PASS_CHECK],
                "allow_test_edits": True,
                "test_files": ["tests/test_a.py"],
            },
        )
        assert applied["status"] == "applied"
        assert applied["test_edits"] is True
        assert applied["test_files"] == ["tests/test_a.py"]
        assert "assert 1 == 1" in test_file.read_text(encoding="utf-8")


def test_s08_task_storage_masks_goal_error_summary_and_checks_but_keeps_raw_patch_for_apply(tmp_path):
    _git_repo(tmp_path)
    secret = "supersecret123"
    raw_patch_token = "sk-rawpatchtoken1234567890"
    raw_patch = (
        "diff --git a/a.py b/a.py\n"
        "--- a/a.py\n"
        "+++ b/a.py\n"
        "@@ -1 +1 @@\n"
        "-x = 1\n"
        f'+API_KEY = "{raw_patch_token}"\n'
    )

    class _FailingController:
        def run(self, task):
            return {
                "status": "failed",
                "summary": f"summary api_key={secret}",
                "patch": "",
                "checks": [
                    {
                        "command": "pytest",
                        "passed": False,
                        "exit_code": 1,
                        "stdout": f"token={secret}",
                    }
                ],
                "error": {"kind": "model_error", "message": f"token={secret}"},
            }

    class _AcceptedController:
        def run(self, task):
            return {"status": "accepted", "summary": f"done api_key={secret}", "patch": raw_patch, "checks": []}

    with DesktopServer(workspace=tmp_path) as server:
        server.controller_factory = lambda *a, **k: _FailingController()
        failed_id = _post(
            server,
            "/api/tasks",
            {
                "goal": f"fix config api_key={secret}",
                "files": ["a.py"],
                "checks": [PASS_CHECK],
            },
        )["task"]["id"]
        failed = _wait_task(server, failed_id, {"failed"})
        assert secret not in json.dumps(failed)
        assert "[REDACTED]" in failed["checks_results"][0]["stdout"]

        server.controller_factory = lambda *a, **k: _AcceptedController()
        accepted_id = _post(
            server,
            "/api/tasks",
            {"goal": f"add key api_key={secret}", "files": ["a.py"], "checks": [PASS_CHECK]},
        )["task"]["id"]
        accepted = _wait_task(server, accepted_id, {"accepted"})
        assert secret not in json.dumps(accepted)
        assert accepted["patch"] == raw_patch
        raw_tasks_file = (tmp_path / ".local_agent_tasks.json").read_text(encoding="utf-8")
        assert secret not in raw_tasks_file
        assert "[REDACTED]" in raw_tasks_file
        assert raw_patch_token in raw_tasks_file  # raw patch stays applicable
        assert accepted["redacted_secrets"] >= 1

        applied = _post(
            server,
            "/api/apply",
            {
                "patch": accepted["patch"],
                "files": ["a.py"],
                "checks": [PASS_CHECK],
                "task_id": accepted_id,
                "version": accepted["version"],
            },
        )
        assert applied["status"] == "applied"
        assert (tmp_path / "a.py").read_text(encoding="utf-8") == f'API_KEY = "{raw_patch_token}"\n'
        stored = json.loads((tmp_path / ".local_agent_tasks.json").read_text(encoding="utf-8"))
        saved = next(t for t in stored if t["id"] == accepted_id)
        assert saved["patch"] == raw_patch
        assert secret not in json.dumps(saved)


def test_delegated_mirror_keeps_masked_journal_refuses_replay_and_applies_literal(tmp_path):
    from local_coding_agent.service import DelegationRequest, DelegationService
    from local_coding_agent.task import TaskEnvelope

    _git_repo(tmp_path)
    a_file = tmp_path / "a.py"
    test_file = tmp_path / "test_value.py"
    a_file.write_text("VALUE = 1\n", encoding="utf-8")
    test_file.write_text("VALUE = 1\n", encoding="utf-8")

    class _PatchModel:
        def __init__(self):
            self.patch = ""

        def chat(self, messages, *, tools=None, response_format=None):
            return {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "status": "candidate",
                            "summary": "update value",
                            "patch": self.patch,
                            "checks": [],
                            "risks": [],
                        }
                    ),
                }
            }

    model = _PatchModel()
    service = DelegationService({"fixture": tmp_path}, model_factory=lambda profile: model)
    q = "'"

    def diff(name, old, new):
        return (
            f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n"
            f"@@ -1 +1 @@\n-{old}\n+{new}\n"
        )

    pass_check = f'"{sys.executable}" -c "pass"'
    model.patch = diff("a.py", "VALUE = 1", 'PASSWORD = "example-test-value"')
    secret_result = service.delegate(
        "caller",
        DelegationRequest(
            request_id="mirror-secret",
            workspace_ref="fixture",
            model_profile="qwen2.5-1.5b",
            task=TaskEnvelope(
                id="t-secret",
                goal="set password",
                files=("a.py",),
                checks=(pass_check,),
                allow_test_edits=True,
                test_files=("qa/custom.py",),
            ),
        ),
    )
    assert secret_result["status"] == "accepted", secret_result

    masked_check = (
        f'"{sys.executable}" -c "PASSWORD={q}check-secret-value{q}; '
        f'from pathlib import Path; Path({q}check.marker{q}).write_text({q}1{q})"'
    )
    marker_check_path = tmp_path / "check.marker"
    model.patch = diff("a.py", "VALUE = 1", "VALUE = 3")
    check_result = service.delegate(
        "caller",
        DelegationRequest(
            request_id="mirror-check",
            workspace_ref="fixture",
            model_profile="qwen2.5-1.5b",
            task=TaskEnvelope(
                id="t-check",
                goal="masked command",
                files=("a.py",),
                checks=(masked_check,),
            ),
        ),
    )
    assert check_result["status"] == "accepted", check_result

    literal_check = (
        f'"{sys.executable}" -c "PASSWORD={q}[REDACTED]{q}; '
        f"from test_value import VALUE; assert VALUE == 2; "
        f'from pathlib import Path; Path({q}literal.marker{q}).write_text({q}1{q})"'
    )
    model.patch = diff("test_value.py", "VALUE = 1", "VALUE = 2")
    literal_result = service.delegate(
        "caller",
        DelegationRequest(
            request_id="mirror-literal",
            workspace_ref="fixture",
            model_profile="qwen2.5-1.5b",
            task=TaskEnvelope(
                id="t-literal",
                goal="edit test with literal marker",
                files=("test_value.py",),
                checks=(literal_check,),
                allow_test_edits=True,
                test_files=("qa/",),
            ),
        ),
    )
    assert literal_result["status"] == "accepted", literal_result
    assert literal_result["test_edits"] is True
    assert literal_result["test_files"] == ["test_value.py"]

    journal_text = (tmp_path / ".local_agent_tasks.json").read_text(encoding="utf-8")
    assert "example-test-value" not in journal_text
    assert "check-secret-value" not in journal_text
    records = {item["id"]: item for item in json.loads(journal_text)}
    assert records["mirror-secret"]["patch_masked"] is True
    assert "[REDACTED]" in records["mirror-secret"]["patch"]
    assert records["mirror-secret"]["checks_redacted"] is False
    assert records["mirror-secret"]["allow_test_edits"] is True
    assert records["mirror-secret"]["test_files_policy"] == ["qa/custom.py"]
    assert records["mirror-check"]["checks_redacted"] is True
    assert records["mirror-literal"]["patch_masked"] is False
    assert records["mirror-literal"]["checks_redacted"] is False
    assert records["mirror-literal"]["test_edits"] is True
    assert records["mirror-literal"]["test_files"] == ["test_value.py"]

    body_for = lambda card: {
        "patch": card["patch"],
        "files": card["files"],
        "checks": card["checks"],
        "task_id": card["id"],
        "version": card.get("version"),
        "allow_test_edits": card.get("allow_test_edits") is True,
        "test_files": card.get("test_files_policy") or [],
    }

    with DesktopServer(workspace=tmp_path) as server:
        cards = {item["id"]: item for item in _get(server, "/api/tasks")["tasks"]}
        assert cards["mirror-secret"]["patch_masked"] is True
        assert cards["mirror-secret"]["freshness"] == "current"
        assert cards["mirror-secret"]["allow_test_edits"] is True
        assert cards["mirror-secret"]["test_files_policy"] == ["qa/custom.py"]
        assert cards["mirror-check"]["checks_redacted"] is True
        before_a = a_file.read_bytes()
        masked_patch = _post(server, "/api/apply", body_for(cards["mirror-secret"]))
        assert masked_patch["status"] == "rejected" and masked_patch["error_kind"] == "patch_unavailable"
        assert a_file.read_bytes() == before_a
        masked_command = _post(server, "/api/apply", body_for(cards["mirror-check"]))
        assert masked_command["status"] == "rejected" and masked_command["error_kind"] == "checks_unavailable"
        assert a_file.read_bytes() == before_a
        assert not marker_check_path.exists()
        after_reject = {item["id"]: item for item in _get(server, "/api/tasks")["tasks"]}
        assert not after_reject["mirror-secret"].get("outcome")
        assert not after_reject["mirror-check"].get("outcome")
        assert not after_reject["mirror-literal"].get("outcome")

    # Restart: persisted masked records still refuse; literal [REDACTED] still applies exactly.
    with DesktopServer(workspace=tmp_path) as server:
        cards = {item["id"]: item for item in _get(server, "/api/tasks")["tasks"]}
        again = _post(server, "/api/apply", body_for(cards["mirror-secret"]))
        assert again["status"] == "rejected" and again["error_kind"] == "patch_unavailable"
        assert a_file.read_text(encoding="utf-8") == "VALUE = 1\n"

        retried = _post(server, "/api/tasks/retry", {"id": "mirror-check"})
        assert retried["status"] == "failed" and "redacted" in retried["error"]
        ids = {item["id"] for item in _get(server, "/api/tasks")["tasks"]}
        assert "mirror-check" in ids and len(ids) == 3

        applied = _post(server, "/api/apply", body_for(cards["mirror-literal"]))
        assert applied["status"] == "applied", applied
        assert applied["test_edits"] is True and applied["test_files"] == ["test_value.py"]
        assert test_file.read_text(encoding="utf-8") == "VALUE = 2\n"
        assert a_file.read_text(encoding="utf-8") == "VALUE = 1\n"
        assert (tmp_path / "literal.marker").exists()
        done = {item["id"]: item for item in _get(server, "/api/tasks")["tasks"]}
        assert done["mirror-literal"]["outcome"] == "applied"
        assert done["mirror-literal"]["test_edits"] is True
        assert done["mirror-literal"]["test_files"] == ["test_value.py"]
        assert not done["mirror-secret"].get("outcome")
        assert not done["mirror-check"].get("outcome")

        rolled = _post(server, "/api/rollback", {})
        assert rolled["status"] == "rolled_back"
        assert test_file.read_text(encoding="utf-8") == "VALUE = 1\n"


def test_desktop_apply_rejects_old_card_after_same_request_id_is_recreated(tmp_path):
    from local_coding_agent.service import DelegationRequest, DelegationService
    from local_coding_agent.task import TaskEnvelope

    _git_repo(tmp_path)
    target = tmp_path / "a.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")

    class _Model:
        patch = ""

        def chat(self, messages, *, tools=None, response_format=None):
            return {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "status": "candidate",
                            "summary": "update",
                            "patch": self.patch,
                            "checks": [],
                            "risks": [],
                        }
                    ),
                }
            }

    model = _Model()
    service = DelegationService(
        {"fixture": tmp_path}, model_factory=lambda profile: model, max_cached_results=1
    )
    check = f'"{sys.executable}" -c "pass"'

    def delegate(request_id: str, goal: str, value: int):
        model.patch = (
            "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n"
            f"-VALUE = 1\n+VALUE = {value}\n"
        )
        return service.delegate(
            "caller",
            DelegationRequest(
                request_id=request_id,
                workspace_ref="fixture",
                model_profile="qwen2.5-1.5b",
                task=TaskEnvelope(id=request_id, goal=goal, files=("a.py",), checks=(check,)),
            ),
        )

    assert delegate("reused-id", "update", 2)["status"] == "accepted"
    with DesktopServer(workspace=tmp_path) as server:
        old_card = {item["id"]: item for item in _get(server, "/api/tasks")["tasks"]}["reused-id"]
        body_for = lambda card: {
            "patch": card["patch"],
            "files": card["files"],
            "checks": card["checks"],
            "task_id": card["id"],
            "version": card.get("version"),
            "allow_test_edits": card.get("allow_test_edits") is True,
            "test_files": card.get("test_files_policy") or [],
        }
        assert delegate("other-id", "evict", 9)["status"] == "accepted"
        assert delegate("reused-id", "update v2", 3)["status"] == "accepted"
        new_card = {item["id"]: item for item in _get(server, "/api/tasks")["tasks"]}["reused-id"]
        assert old_card["patch"] != new_card["patch"]
        stale_card = _post(server, "/api/apply", body_for(old_card))
        assert stale_card["status"] == "rejected"
        assert stale_card["error_kind"] == "task_version_mismatch"
        assert target.read_text(encoding="utf-8") == "VALUE = 1\n"
        record = {item["id"]: item for item in _get(server, "/api/tasks")["tasks"]}["reused-id"]
        assert not record.get("outcome") and server.last_applied_task_id is None

        applied = _post(server, "/api/apply", body_for(new_card))
        assert applied["status"] == "applied"
        assert target.read_text(encoding="utf-8") == "VALUE = 3\n"
        rolled = _post(server, "/api/rollback", {})
        assert rolled["status"] == "rolled_back"
        assert target.read_text(encoding="utf-8") == "VALUE = 1\n"


def test_desktop_apply_version_binds_displayed_card_across_identical_recreated_proposal(tmp_path):
    from local_coding_agent.service import DelegationRequest, DelegationService
    from local_coding_agent.task import TaskEnvelope

    target = tmp_path / "a.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")
    context = tmp_path / "context.py"
    context.write_text("v=1\n", encoding="utf-8")
    check_script = tmp_path / "check_a.py"
    check_script.write_text(
        "from pathlib import Path\n"
        "import sys\n"
        "text = Path('a.py').read_text(encoding='utf-8')\n"
        "if 'VALUE = 2' not in text:\n"
        "    sys.exit(1)\n"
        "Path('apply.marker').write_text('ran', encoding='utf-8')\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=False)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=False)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base"],
        cwd=tmp_path,
        check=False,
    )

    patch = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
        "@@ -1 +1 @@\n-VALUE = 1\n+VALUE = 2\n"
    )
    check = f'"{sys.executable}" check_a.py'

    class _Model:
        def chat(self, messages, *, tools=None, response_format=None):
            return {
                "message": {
                    "role": "assistant",
                    "content": json.dumps({
                        "status": "candidate",
                        "summary": "update",
                        "patch": patch,
                        "checks": [],
                        "risks": [],
                    }),
                }
            }

    service = DelegationService(
        {"fixture": tmp_path}, model_factory=lambda profile: _Model(), max_cached_results=1
    )

    def delegate(request_id: str):
        return service.delegate(
            "caller",
            DelegationRequest(
                request_id=request_id,
                workspace_ref="fixture",
                model_profile="qwen2.5-1.5b",
                task=TaskEnvelope(
                    id=request_id,
                    goal="update value",
                    files=("a.py", "context.py"),
                    checks=(check,),
                    allow_test_edits=True,
                    test_files=("qa/",),
                ),
            ),
        )

    assert delegate("reused-id")["status"] == "accepted"
    with DesktopServer(workspace=tmp_path) as server:
        def body_for(card: dict) -> dict:
            return {
                "patch": card["patch"],
                "files": card["files"],
                "checks": card["checks"],
                "task_id": card["id"],
                "version": card.get("version"),
                "allow_test_edits": card.get("allow_test_edits") is True,
                "test_files": card.get("test_files_policy") or [],
            }

        old_card = {item["id"]: item for item in _get(server, "/api/tasks")["tasks"]}["reused-id"]
        assert delegate("other-id")["status"] == "accepted"
        context.write_text("v=2\n", encoding="utf-8")
        assert delegate("reused-id")["status"] == "accepted"
        new_card = {item["id"]: item for item in _get(server, "/api/tasks")["tasks"]}["reused-id"]

        assert old_card["snapshot"] != new_card["snapshot"]
        assert old_card["snapshot"]["context.py"] != new_card["snapshot"]["context.py"]
        assert old_card["patch"] == new_card["patch"]
        assert old_card["checks"] == new_card["checks"]
        assert old_card["files"] == new_card["files"]
        body_before = (target.read_bytes(), context.read_bytes(), check_script.read_bytes())

        stale = _post(server, "/api/apply", body_for(old_card))
        assert stale["status"] == "rejected", stale
        assert stale["error_kind"] == "task_version_mismatch", stale
        assert not (tmp_path / "apply.marker").exists()
        assert (target.read_bytes(), context.read_bytes(), check_script.read_bytes()) == body_before
        unchanged = {
            item["id"]: item for item in _get(server, "/api/tasks")["tasks"]
        }["reused-id"]
        other = {
            item["id"]: item for item in _get(server, "/api/tasks")["tasks"]
        }["other-id"]
        assert not unchanged.get("outcome") and not other.get("outcome")

        applied = _post(server, "/api/apply", body_for(new_card))
        assert applied["status"] == "applied", applied
        assert old_card["version"] and new_card["version"]
        assert old_card["version"] != new_card["version"]
        assert "VALUE = 2" in target.read_text(encoding="utf-8")
        assert (tmp_path / "apply.marker").exists()
        recorded = {
            item["id"]: item for item in _get(server, "/api/tasks")["tasks"]
        }["reused-id"]
        assert recorded["outcome"] == "applied"
        marker_before = (tmp_path / "apply.marker").read_bytes()
        target_before = target.read_bytes()

        stale_while_applied = _post(server, "/api/apply", body_for(old_card))
        assert stale_while_applied["status"] == "rejected"
        assert stale_while_applied["error_kind"] == "task_version_mismatch"
        assert target.read_bytes() == target_before
        assert (tmp_path / "apply.marker").read_bytes() == marker_before
        still_recorded = {
            item["id"]: item for item in _get(server, "/api/tasks")["tasks"]
        }["reused-id"]
        assert still_recorded["outcome"] == "applied"

        rolled = _post(server, "/api/rollback", {})
        assert rolled["status"] == "rolled_back", rolled
        assert target.read_text(encoding="utf-8") == "VALUE = 1\n"
        assert context.read_text(encoding="utf-8") == "v=2\n"
        after_rollback = {
            item["id"]: item for item in _get(server, "/api/tasks")["tasks"]
        }["reused-id"]
        assert after_rollback["outcome"] == "rolled_back"


def test_s08_session_storage_masks_transcript_but_preserves_raw_patch_for_apply(tmp_path):
    _git_repo(tmp_path)
    secret = "supersecret789"
    raw_patch = (
        "diff --git a/a.py b/a.py\n"
        "--- a/a.py\n"
        "+++ b/a.py\n"
        "@@ -1 +1 @@\n"
        "-x = 1\n"
        '+TOKEN = "rawsecretvalue"\n'
    )
    with DesktopServer(workspace=tmp_path) as server:
        created = _post(
            server,
            "/api/sessions",
            {
                "id": "sess-redact",
                "type": "user",
                "title": f"api_key={secret}",
                "prompt": f"use token={secret}",
                "message": f"result token={secret}",
                "thinking": f"thinking secret={secret}",
                "patch": raw_patch,
                "files": ["a.py"],
                "checks": [PASS_CHECK],
                "status": "Needs Review",
            },
        )
        assert created["session"]["title"] != f"api_key={secret}"
        raw_file = (tmp_path / ".local_agent_sessions.json").read_text(encoding="utf-8")
        assert secret not in raw_file
        assert "[REDACTED]" in raw_file
        assert "rawsecretvalue" in raw_file  # raw patch kept for Apply

        stored = json.loads(raw_file)[0]
        assert stored["patch"] == raw_patch
        assert stored["redacted_secrets"] >= 1
        applied = _post(
            server,
            "/api/apply",
            {
                "session_id": "sess-redact",
                "patch": stored["patch"],
                "files": ["a.py"],
                "checks": [PASS_CHECK],
            },
        )
        assert applied["status"] == "applied"
        assert (tmp_path / "a.py").read_text(encoding="utf-8") == 'TOKEN = "rawsecretvalue"\n'
        after = json.loads((tmp_path / ".local_agent_sessions.json").read_text(encoding="utf-8"))[0]
        assert after["patch"] == raw_patch
        assert secret not in json.dumps(after)


@pytest.mark.skipif(
    os.environ.get("LOCAL_CODING_AGENT_LIVE_OLLAMA") != "1",
    reason="live Ollama is opt-in via LOCAL_CODING_AGENT_LIVE_OLLAMA=1",
)
def test_live_ollama_endpoint_is_opt_in():
    with urllib.request.urlopen(f"{_LIVE_OLLAMA_ENDPOINT}/api/tags", timeout=3.0) as resp:
        assert resp.status == 200


def test_live_ollama_endpoint_helper_prefers_endpoint_env():
    assert _live_ollama_endpoint({}) == "http://127.0.0.1:11434"
    assert _live_ollama_endpoint({"OLLAMA_HOST": "127.0.0.1:18114"}) == "http://127.0.0.1:18114"
    assert _live_ollama_endpoint(
        {"OLLAMA_HOST": "h:1", "OLLAMA_ENDPOINT": "http://127.0.0.1:2"}
    ) == "http://127.0.0.1:2"
    assert _live_ollama_endpoint(
        {
            "OLLAMA_ENDPOINT": "http://127.0.0.1:2",
            "LOCAL_CODING_AGENT_OLLAMA_ENDPOINT": "http://127.0.0.1:3",
        }
    ) == "http://127.0.0.1:3"


def test_live_ollama_endpoint_is_captured_from_env_before_fixture_cleanup():
    env = dict(os.environ)
    for name in (
        "LOCAL_CODING_AGENT_OLLAMA_ENDPOINT",
        "OLLAMA_ENDPOINT",
        "LOCAL_CODING_AGENT_LIVE_OLLAMA",
    ):
        env.pop(name, None)
    env["OLLAMA_HOST"] = "127.0.0.1:18114"
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import importlib.util, sys; "
                "spec = importlib.util.spec_from_file_location('_live_probe', sys.argv[1]); "
                "mod = importlib.util.module_from_spec(spec); "
                "spec.loader.exec_module(mod); "
                "print(mod._LIVE_OLLAMA_ENDPOINT)"
            ),
            str(Path(__file__).resolve()),
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(Path(__file__).resolve().parents[2]),
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "http://127.0.0.1:18114"


def test_s49_ui_renders_configured_endpoints_from_status_and_models():
    import shutil

    from local_coding_agent.desktop.client_js import DESKTOP_CLIENT_JS

    if shutil.which("node") is None:
        pytest.skip("Node.js is not installed; desktop client JS tests need `node`")
    ollama_url = "http://127.0.0.1:18114"
    llama_url = "http://127.0.0.1:18080"
    models_payload = {
        "profiles": [
            {"name": "qwen2.5-coder", "provider": "ollama", "endpoint": ollama_url},
            {"name": "ling-3.0-tiny-q6k", "provider": "openai", "endpoint": llama_url},
        ],
        "backends": {
            "ollama": {"online": True, "endpoint": ollama_url, "models": ["qwen2.5-coder"]},
            "llama_server": {"online": True, "endpoint": llama_url, "models": ["ling-3.0-tiny-q6k"]},
            "local_gguf": {"models": []},
        },
    }
    status_payload = {
        "servers": {
            "ollama": {"online": True, "status": "ready", "endpoint": ollama_url},
            "llama_server": {"online": True, "status": "ready", "endpoint": llama_url},
        },
        "vram": {},
    }
    script = f"""
    const mk = (extra = {{}}) => {{
      const base = {{
        value: '', textContent: '', innerHTML: '', disabled: false, checked: false,
        dataset: {{}}, style: {{}}, classes: new Set(), children: [], options: [],
        tagName: 'DIV',
        focus() {{}}, addEventListener() {{}}, setAttribute() {{}}, getAttribute() {{ return ''; }},
        querySelectorAll() {{ return []; }}, querySelector() {{ return null; }},
        appendChild(c) {{ this.children.push(c); return c; }},
      }};
      base.classList = {{
        add(c) {{ base.classes.add(c); }}, remove(c) {{ base.classes.delete(c); }},
        toggle(c, f) {{ (f === undefined ? !base.classes.has(c) : f) ? base.classes.add(c) : base.classes.delete(c); }},
        contains(c) {{ return base.classes.has(c); }}
      }};
      return Object.assign(base, extra);
    }};
    const makeSelect = () => {{
      const s = mk({{ tagName: 'SELECT' }});
      let html = '';
      Object.defineProperty(s, 'innerHTML', {{ get: () => html, set(v) {{ html = v; s.options = []; s.children = []; }} }});
      s.appendChild = c => {{
        s.children.push(c);
        if (c.tagName === 'OPTGROUP') c.children.forEach(o => {{ if (o.tagName === 'OPTION') s.options.push(o); }});
        else if (c.tagName === 'OPTION') s.options.push(c);
        return c;
      }};
      return s;
    }};
    const elements = {{
      modalProfileSelect: makeSelect(),
      profEndpoint: mk(), profProvider: mk(), backendLabel: mk(), telemetryModel: mk(),
      welcomeModelLabel: mk(), labelOllamaStatus: mk(), labelLlamaStatus: mk(),
      ollamaEndpointLabel: mk(), llamaEndpointLabel: mk(), dotOllama: mk(), dotLlama: mk(),
      serverLiveDot: mk(), serverLiveText: mk(), toast: mk(), toastText: mk(),
    }};
    const createProxy = () => new Proxy(() => {{}}, {{
      get: (target, prop) => {{
        if (prop === Symbol.toPrimitive || prop === 'toString') return () => '';
        if (prop === 'innerHTML' || prop === 'textContent' || prop === 'value') return '';
        if (prop === 'dataset') return {{}};
        if (prop === 'classList') return {{ toggle: () => {{}}, add: () => {{}}, remove: () => {{}}, contains: () => false }};
        if (prop === 'querySelectorAll') return () => [];
        if (prop === 'querySelector') return () => createProxy();
        return createProxy();
      }},
      apply: () => createProxy()
    }});
    const dummy = createProxy();
    const window = dummy;
    const document = {{
      getElementById: id => elements[id] || dummy,
      createElement: tag => mk({{ tagName: String(tag).toUpperCase() }}),
      querySelector: () => dummy,
      querySelectorAll: () => [],
      addEventListener: () => {{}},
    }};
    const setInterval = () => {{}};
    let statusPayload = {json.dumps(status_payload)};
    const modelsPayload = {json.dumps(models_payload)};
    const fetch = async url => {{
      const path = String(url);
      if (path === '/api/sessions') return {{ ok: true, json: async () => ({{ sessions: [] }}) }};
      if (path === '/api/tasks') return {{ ok: true, json: async () => ({{ tasks: [] }}) }};
      if (path === '/api/models') return {{ ok: true, json: async () => modelsPayload }};
      if (path === '/api/status') return {{ ok: true, json: async () => statusPayload }};
      return {{ ok: true, json: async () => ({{ sessions: [], tasks: [] }}) }};
    }};

    {DESKTOP_CLIENT_JS}

    (async () => {{
      await new Promise(resolve => setTimeout(resolve, 0));
      await fetchAndPopulateModels();
      await pollStatus();
      const startup = {{
        profEndpoint: elements.profEndpoint.textContent,
        provider: elements.profProvider.textContent,
        ollamaEndpointLabel: elements.ollamaEndpointLabel.textContent,
        llamaEndpointLabel: elements.llamaEndpointLabel.textContent,
        labelOllama: elements.labelOllamaStatus.textContent,
        labelLlama: elements.labelLlamaStatus.textContent,
      }};
      changeProfile('ling-3.0-tiny-q6k', true);
      const switched = {{
        profEndpoint: elements.profEndpoint.textContent,
        provider: elements.profProvider.textContent,
      }};
      statusPayload.servers.llama_server.online = false;
      statusPayload.servers.llama_server.status = 'loading';
      await pollStatus();
      const loading = elements.labelLlamaStatus.textContent;
      console.log(JSON.stringify({{ startup, switched, loading }}));
      clearTimeout(toastTimer);
    }})();
    """
    completed = subprocess.run(
        ["node", "-"], input=script, capture_output=True, text=True, encoding="utf-8"
    )
    assert completed.returncode == 0, completed.stderr
    out = json.loads(completed.stdout)
    assert out["startup"]["profEndpoint"] == ollama_url
    assert out["startup"]["provider"] == "ollama"
    assert out["startup"]["ollamaEndpointLabel"] == ollama_url
    assert out["startup"]["llamaEndpointLabel"] == llama_url
    assert "18114" in out["startup"]["labelOllama"] and "11434" not in out["startup"]["labelOllama"]
    assert "18080" in out["startup"]["labelLlama"] and "127.0.0.1:8080" not in out["startup"]["labelLlama"]
    assert out["switched"]["profEndpoint"] == llama_url
    assert out["switched"]["provider"] == "llama-server"
    assert "Loading weights into VRAM (127.0.0.1:18080)" in out["loading"]


def test_s49_endpoint_normalization_edges_and_ipv6(monkeypatch, tmp_path):
    from local_coding_agent.desktop.server import _models
    from local_coding_agent.desktop.server._handlers import DesktopRequestHandler

    assert _models.normalize_endpoint("http://localhost", "http://127.0.0.1:11434") == "http://localhost:11434"
    assert _models.normalize_endpoint("http://", "http://127.0.0.1:11434") == "http://127.0.0.1:11434"
    assert _models.normalize_endpoint("http://localhost:notaport", "http://127.0.0.1:11434") == "http://127.0.0.1:11434"
    assert _models.normalize_endpoint("ftp://host:21", "http://127.0.0.1:8080") == "http://127.0.0.1:8080"
    assert _models.normalize_endpoint("http://0.0.0.0:11434", "http://127.0.0.1:11434") == "http://127.0.0.1:11434"
    assert _models.normalize_endpoint("http://[::1]:18114", "http://127.0.0.1:11434") == "http://[::1]:18114"
    assert _models.endpoint_host_port("http://localhost", 8080) == ("localhost", 8080)
    assert _models.endpoint_host_port("http://[::1]:18114", 11434) == ("::1", 18114)
    assert _models.endpoint_host_port("http://bad:port", 8080) == ("127.0.0.1", 8080)

    monkeypatch.setenv("OLLAMA_HOST", "0.0.0.0:11434")
    assert _models.configured_ollama_endpoint() == "http://127.0.0.1:11434"
    monkeypatch.setenv("LOCAL_CODING_AGENT_OLLAMA_ENDPOINT", "http://[::1]:18114")
    assert _models.configured_ollama_endpoint() == "http://[::1]:18114"

    with DesktopServer(workspace=tmp_path) as server:
        server.ollama_endpoint = "http://[::1]:18114"
        handler = DesktopRequestHandler.__new__(DesktopRequestHandler)
        handler.server = server._httpd
        assert handler._ollama_env()["OLLAMA_HOST"] == "[::1]:18114"


def test_s49_read_effective_ctx_preserves_configured_host_and_scheme(monkeypatch, tmp_path):
    import local_coding_agent.desktop.server._handlers as h

    captured: list[str] = []

    class _Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"default_generation_settings": {"n_ctx": 2048}}).encode("utf-8")

    def fake_urlopen(req, timeout=0):
        captured.append(req.full_url)
        return _Response()

    monkeypatch.setattr(h.urllib.request, "urlopen", fake_urlopen)
    with DesktopServer(workspace=tmp_path) as server:
        server.llama_server_endpoint = "https://192.168.1.50:18443"
        handler = h.DesktopRequestHandler.__new__(h.DesktopRequestHandler)
        handler.server = server._httpd
        assert handler._read_effective_ctx(port=18443) == 2048
        assert handler._read_effective_ctx() == 2048
    assert captured == [
        "https://192.168.1.50:18443/props",
        "https://192.168.1.50:18443/props",
    ]


def test_s04_ambient_endpoint_env_is_cleared_for_tests():
    import os

    from local_coding_agent.desktop.server import _models

    for name in (
        "LOCAL_CODING_AGENT_OLLAMA_ENDPOINT",
        "OLLAMA_ENDPOINT",
        "OLLAMA_HOST",
        "LOCAL_CODING_AGENT_LLAMA_SERVER_ENDPOINT",
        "LLAMA_SERVER_ENDPOINT",
        "LLAMA_ENDPOINT",
    ):
        assert name not in os.environ
    assert _models.configured_ollama_endpoint() == _models.DEFAULT_OLLAMA_ENDPOINT
    assert _models.configured_llama_server_endpoint() == _models.DEFAULT_LLAMA_SERVER_ENDPOINT


def test_s49_model_load_discovery_fallback_uses_profile_endpoint(monkeypatch, tmp_path):
    import local_coding_agent.desktop.server._handlers as h
    from local_coding_agent.ollama_adapter import OllamaError

    endpoint = "http://127.0.0.1:18114"
    monkeypatch.setenv("LOCAL_CODING_AGENT_OLLAMA_ENDPOINT", endpoint)
    calls: list[str] = []
    discovered: list[str | None] = []

    class _SwitchClient:
        def __init__(self):
            self.generate_calls = 0

        def _request_json(self, method, path, payload):
            if self.generate_calls == 0:
                self.generate_calls += 1
                calls.append(str(payload.get("model")))
                raise OllamaError("model not found", kind="http")
            calls.append(str(payload.get("model")))
            return {"ok": True}

        def available_models(self):
            raise RuntimeError("fallback to discovery")

    client = _SwitchClient()
    monkeypatch.setattr(h, "build_client", lambda profile: client)
    monkeypatch.setattr(h, "find_discovered_gguf", lambda name: None)
    monkeypatch.setattr(
        h,
        "discover_local_ollama_models",
        lambda ep=None: (discovered.append(ep), ["qwen2.5-coder:latest"])[1],
    )
    monkeypatch.setattr(
        h.DesktopRequestHandler,
        "_probe_server_status",
        lambda self, url: (True, "ready"),
    )
    with DesktopServer(workspace=tmp_path) as server:
        result = _post(server, "/api/model/load", {"model": "qwen2.5-coder"})
    assert result["status"] == "loaded"
    assert discovered == [endpoint]
    assert calls and all(call == "qwen2.5-coder:latest" for call in calls)


def test_s49_profile_endpoint_override_distinguishes_env_from_default_profile(monkeypatch, tmp_path):
    import local_coding_agent.desktop.server._handlers as h
    from local_coding_agent.ollama_adapter import ModelProfile

    custom_profile = ModelProfile(
        name="other", model="other", provider="openai", endpoint="http://127.0.0.1:19090"
    )
    with DesktopServer(workspace=tmp_path) as server:
        server.llama_server_endpoint = "http://127.0.0.1:18080"
        server._profile_llama_endpoint = "http://127.0.0.1:18080"
        server._llama_env_override = False
        handler = h.DesktopRequestHandler.__new__(h.DesktopRequestHandler)
        handler.server = server._httpd
        # A non-default default-profile endpoint must not override another profile.
        assert handler._effective_profile_endpoint(custom_profile) == "http://127.0.0.1:19090"
        # An explicit env override applies globally.
        server._llama_env_override = True
        assert handler._effective_profile_endpoint(custom_profile) == "http://127.0.0.1:18080"

        probed: list[str] = []
        monkeypatch.setattr(
            handler,
            "_probe_server_status",
            lambda url: (probed.append(url), (True, "ready"))[1],
        )
        assert handler._ensure_ollama_running("http://127.0.0.1:19999") is True
        assert probed == ["http://127.0.0.1:19999/api/tags"]


def test_s08_clean_task_result_preserves_prior_redacted_secret_count(tmp_path):
    class _CleanController:
        def run(self, task):
            return {"status": "accepted", "summary": "ok", "patch": "", "checks": []}

    with DesktopServer(workspace=tmp_path) as server:
        server.controller_factory = lambda *a, **k: _CleanController()
        task_id = _post(
            server,
            "/api/tasks",
            {"goal": "fix api_key=supersecret123", "files": ["a.py"], "checks": [PASS_CHECK]},
        )["task"]["id"]
        done = _wait_task(server, task_id, {"accepted"})
        assert "supersecret123" not in json.dumps(done)
        assert done["redacted_secrets"] >= 1
        stored = json.loads((tmp_path / ".local_agent_tasks.json").read_text(encoding="utf-8"))
        saved = next(t for t in stored if t["id"] == task_id)
        assert saved["redacted_secrets"] >= 1


def test_s08_legacy_task_file_is_sanitized_on_first_load(tmp_path):
    secret = "legacysecret123"
    legacy = [{
        "id": "legacy-secret",
        "goal": f"fix token={secret}",
        "summary": f"done token={secret}",
        "files": ["a.py"],
        "checks": [],
        "profile": "qwen2.5-coder",
        "status": "failed",
        "error": f"token={secret}",
    }]
    (tmp_path / ".local_agent_tasks.json").write_text(json.dumps(legacy), encoding="utf-8")
    with DesktopServer(workspace=tmp_path) as server:
        loaded = {t["id"]: t for t in _get(server, "/api/tasks")["tasks"]}["legacy-secret"]
    assert secret not in json.dumps(loaded)
    raw = (tmp_path / ".local_agent_tasks.json").read_text(encoding="utf-8")
    assert secret not in raw
    assert "[REDACTED]" in raw


def test_s07_chat_policy_validates_whitespace_and_paths_for_all_modes(monkeypatch, tmp_path):
    import local_coding_agent.desktop.server._handlers as h

    class _Client:
        def chat(self, messages):
            return {"message": {"content": "ok"}}

    monkeypatch.setattr(h, "build_client", lambda profile: _Client())
    with DesktopServer(workspace=tmp_path) as server:
        for payload in (
            {"prompt": "hi", "profile": "qwen2.5-coder", "mode": "chat", "test_files": [" "]},
            {"prompt": "hi", "profile": "qwen2.5-coder", "mode": "chat", "test_files": ["../secret.py"]},
            {"prompt": "hi", "profile": "qwen2.5-coder", "mode": "chat", "allow_test_edits": "true"},
        ):
            out = _post(server, "/api/chat", payload)
            assert out["status"] == "failed"
            assert any(word in out["error"] for word in ("test_files", "test_file", "allow_test_edits"))


def test_s07_ui_exposes_test_edits_and_redaction_fields():
    from local_coding_agent.desktop.client_js import DESKTOP_CLIENT_JS
    from local_coding_agent.desktop.ui import render_desktop_html

    html = render_desktop_html()
    for element_id in ("taskQueueAllowTestEdits", "delegatedTestEdits", "delegatedRedacted"):
        assert f'id="{element_id}"' in html, element_id
    for needle in (
        "TEST EDITS",
        "REDACTED",
        "allow_test_edits",
        "test_files_policy",
        "patch_masked",
        "checks_redacted",
        "data-task-masked-reason",
        "Apply unavailable",
    ):
        assert needle in DESKTOP_CLIENT_JS, needle
    # Warning/explanation strings are allowed; action availability is checked in the Node UI test.
