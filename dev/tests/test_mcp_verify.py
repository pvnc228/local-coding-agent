"""Real stdio MCP verification: initialize, tools/list and backend alias checks."""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import pytest

from local_coding_agent import mcp_config
from local_coding_agent.cli import build_parser, handle_subcommand
from local_coding_agent.mcp_config import integrate_mcp_config, verify_mcp_config


def _pid_running(pid: int) -> bool:
    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        try:
            return stat.read_text().split()[2] != "Z"
        except OSError:
            pass
    return True


def _terminate_pid(pid: int) -> None:
    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x0001, False, int(pid))
        if handle:
            try:
                kernel32.TerminateProcess(handle, 1)
            finally:
                kernel32.CloseHandle(handle)
        return
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


@contextmanager
def _fake_backend(models: list[str]):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/api/tags":
                payload = {"models": [{"name": name} for name in models]}
            elif self.path == "/v1/models":
                payload = {"data": [{"id": name} for name in models]}
            else:
                self.send_response(404)
                self.end_headers()
                return
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _write_config(path: Path, workspace: Path, endpoint: str, *, profile: str = "qwen3-8b-q6k") -> bytes:
    result = integrate_mcp_config(
        client="claude",
        workspace=workspace,
        profile=profile,
        endpoint=endpoint,
        target_path=path,
        dry_run=False,
    )
    assert result["written"]
    data = json.loads(path.read_text(encoding="utf-8"))
    home = path.parent / "home"
    home.mkdir(exist_ok=True)
    data["mcpServers"]["local-coding-agent"]["env"] = {
        "HOME": str(home),
        "USERPROFILE": str(home),
    }
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path.read_bytes()


def test_verify_reports_missing_config_with_runtime_details(tmp_path):
    report = verify_mcp_config(
        client="claude",
        workspace=tmp_path,
        target_path=tmp_path / "missing.json",
    )

    assert report["ok"] is False
    assert report["stage"] == "config"
    assert report["error_kind"] == "mcp_config_error"
    assert report["verifier_python"] == sys.executable
    assert report["verifier_sdk"]
    assert report["cwd"] == str(tmp_path.resolve())
    assert "not found" in report["error"].lower()
    assert "missing" in report["hint"].lower()


def test_verify_launches_configured_server_and_lists_delegate_code(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
    config_path = tmp_path / "claude_desktop_config.json"
    with _fake_backend(["codex-qwen3-8b-q6k:latest"]) as endpoint:
        _write_config(config_path, workspace, endpoint)
        report = verify_mcp_config("claude", workspace=workspace, target_path=config_path, timeout=15)
        timing = report.get("stages", [])

    assert report["ok"] is True, report
    assert report["status"] == "ok"
    assert report["stage"] == "done"
    assert report["tools"] == ["delegate_code"]
    assert report["cwd"] == str(workspace.resolve())
    assert report["command"] == sys.executable
    assert "--profile" in report["args"]
    assert report["verifier_sdk"]
    stages = [item["stage"] for item in timing]
    assert stages[:4] == ["config", "initialize", "tools/list", "backend"]
    assert stages[-1] == "done"
    assert report["backend"]["status"] == "ok"
    assert report["backend"]["provider"] == "ollama"
    assert report["backend"]["model"] == "codex-qwen3-8b-q6k:latest"


def test_verify_reports_alias_missing_at_backend_stage(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_path = tmp_path / "claude_desktop_config.json"
    with _fake_backend(["some-other-model:latest"]) as endpoint:
        _write_config(config_path, workspace, endpoint)
        report = verify_mcp_config("claude", workspace=workspace, target_path=config_path, timeout=15)

    assert report["ok"] is False
    assert report["stage"] == "backend"
    assert report["error_kind"] == "model_alias_missing"
    assert "codex-qwen3-8b-q6k:latest" in report["error"]
    assert "some-other-model:latest" in report["error"]
    assert report["hint"]
    assert report["tools"] == ["delegate_code"]


def test_verify_reports_spawn_stage_for_missing_command(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "local-coding-agent": {
                        "command": "definitely-missing-python-xyz",
                        "args": ["-m", "local_coding_agent", "serve-mcp"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    report = verify_mcp_config(
        "claude",
        workspace=workspace,
        target_path=config_path,
        timeout=5,
        check_backend=False,
    )

    assert report["ok"] is False
    assert report["stage"] == "spawn"
    assert report["error_kind"] == "runtime_missing"
    assert "definitely-missing-python-xyz" in report["error"]


def test_verify_spawn_failure_masks_sensitive_args_in_report_and_cli(tmp_path, capsys):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "local-coding-agent": {
                        "command": "definitely-missing-python-xyz",
                        "args": [
                            "-m", "local_coding_agent", "serve-mcp",
                            "--token", "dummy-review-value",
                            "--api-key=inline-review-value",
                        ],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    report = verify_mcp_config(
        "claude", workspace=workspace, target_path=config_path, timeout=5, check_backend=False
    )
    assert report["ok"] is False and report["stage"] == "spawn"
    serialized = json.dumps(report)
    assert "dummy-review-value" not in serialized
    assert "inline-review-value" not in serialized
    assert "[REDACTED]" in report["args"]
    assert report["args"][:4] == ["-m", "local_coding_agent", "serve-mcp", "--token"]

    code_json = handle_subcommand(
        build_parser().parse_args(
            [
                "init-mcp", "--client", "claude", "--workspace", str(workspace),
                "--path", str(config_path), "--verify", "--json",
            ]
        )
    )
    out_json = capsys.readouterr()
    assert code_json == 1
    assert "dummy-review-value" not in out_json.out + out_json.err
    assert "inline-review-value" not in out_json.out + out_json.err

    code_text = handle_subcommand(
        build_parser().parse_args(
            [
                "init-mcp", "--client", "claude", "--workspace", str(workspace),
                "--path", str(config_path), "--verify",
            ]
        )
    )
    out_text = capsys.readouterr()
    assert code_text == 1
    assert "dummy-review-value" not in out_text.out + out_text.err
    assert "inline-review-value" not in out_text.out + out_text.err
    assert "[FAILED] MCP verification" in out_text.out


def test_verify_reports_initialize_stage_when_server_exits(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "local-coding-agent": {
                        "command": sys.executable,
                        "args": ["-c", "import sys; sys.exit(1)"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    report = verify_mcp_config(
        "claude",
        workspace=workspace,
        target_path=config_path,
        timeout=5,
        check_backend=False,
    )

    assert report["ok"] is False
    assert report["stage"] == "initialize"
    assert report["error_kind"] == "mcp_initialize_failed"


def test_verify_hint_for_corrupt_config_does_not_suggest_write(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_path = tmp_path / "config.json"
    config_path.write_text('{"mcpServers": {broken', encoding="utf-8")

    report = verify_mcp_config(
        "claude",
        workspace=workspace,
        target_path=config_path,
        timeout=5,
        check_backend=False,
    )

    assert report["ok"] is False
    assert report["stage"] == "config"
    assert report["error_kind"] == "mcp_config_error"
    assert "syntax" in report["hint"].lower()
    assert "overwrite corrupt" in report["hint"].lower()
    assert "run `local-agent init-mcp" not in report["hint"].lower()


def test_verify_without_profile_warns_that_backend_check_was_skipped(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "local-coding-agent": {
                        "command": sys.executable,
                        "args": ["-c", "pass"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    with mock.patch.object(mcp_config, "_run_mcp_handshake", return_value=_ok_handshake()):
        report = verify_mcp_config(
            "claude",
            workspace=workspace,
            target_path=config_path,
            timeout=5,
            check_backend=True,
        )

    assert report["ok"] is True
    assert report["backend"]["status"] == "skipped"
    assert report["warnings"]
    assert "--profile" in report["warnings"][0]
    backend_stage = next(stage for stage in report["stages"] if stage["stage"] == "backend")
    assert backend_stage["status"] == "warning"


def test_verify_times_out_hung_server_and_stops_child_process(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    pid_file = tmp_path / "child.pid"
    script = (
        "import os, sys, time; "
        "open(sys.argv[1], 'w').write(str(os.getpid())); "
        "time.sleep(30)"
    )
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "local-coding-agent": {
                        "command": sys.executable,
                        "args": ["-c", script, str(pid_file)],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    try:
        report = verify_mcp_config(
            "claude",
            workspace=workspace,
            target_path=config_path,
            timeout=1.5,
            check_backend=False,
        )
        assert report["ok"] is False
        assert report["stage"] == "initialize"
        assert "TimeoutError" in report["error"] or "timed out" in report["error"].lower()
        deadline = time.monotonic() + 3.0
        while pid_file.exists() and _pid_running(int(pid_file.read_text())) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert pid_file.exists(), "hung MCP child never started"
        pid = int(pid_file.read_text())
        assert not _pid_running(pid), f"hung MCP child process {pid} is still alive"
    finally:
        if pid_file.exists():
            try:
                pid = int(pid_file.read_text())
            except ValueError:
                pid = None
            if pid is not None and _pid_running(pid):
                _terminate_pid(pid)


def _ok_handshake(tools: list[str] | None = None) -> dict:
    names = tools or ["delegate_code"]
    return {
        "ok": True,
        "stage": "done",
        "stages": [
            {"stage": "initialize", "status": "ok", "detail": "server (1)"},
            {"stage": "tools/list", "status": "ok", "detail": ", ".join(names)},
        ],
        "tools": names,
        "server": "server",
        "protocol": "1",
    }


def test_verify_reads_codex_toml_config_and_reports_command(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[mcp_servers.local-coding-agent]\n'
        'command = "python"\n'
        'args = ["-m", "local_coding_agent", "serve-mcp", "--workspace", "."]\n'
        'cwd = "."\n'
        'enabled = true\n',
        encoding="utf-8",
    )
    with mock.patch.object(mcp_config, "_run_mcp_handshake", return_value=_ok_handshake()) as handshake:
        report = verify_mcp_config(
            "codex",
            workspace=workspace,
            target_path=config_path,
            timeout=5,
            check_backend=False,
        )

    assert report["ok"] is True
    assert report["command"] == "python"
    assert report["args"] == ["-m", "local_coding_agent", "serve-mcp", "--workspace", "."]
    assert report["cwd"] == str(workspace.resolve())
    assert report["stage"] == "done"
    assert handshake.call_count == 1


def test_verify_disabled_codex_entry_is_reported_without_launching_or_backend_check(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[mcp_servers.local-coding-agent]\n'
        'enabled = false\n'
        'command = "python"\n'
        'args = ["-m", "local_coding_agent", "serve-mcp", "--token", "dummy-review-value"]\n'
        '[mcp_servers.other.env]\n'
        'API_KEY = "neighbor-secret-value"\n',
        encoding="utf-8",
    )
    with mock.patch.object(mcp_config, "_run_mcp_handshake", side_effect=AssertionError("must not launch")) as handshake:
        report = verify_mcp_config(
            "codex",
            workspace=workspace,
            target_path=config_path,
            timeout=5,
            check_backend=True,
        )
    handshake.assert_not_called()
    assert report["ok"] is False
    assert report["stage"] == "disabled"
    assert report["error_kind"] == "mcp_server_disabled"
    assert report["disabled"] is True
    assert report["backend"] == {"status": "skipped", "reason": "server entry is disabled"}
    assert not any("--profile" in warning for warning in report.get("warnings", []))
    serialized = json.dumps(report)
    assert "dummy-review-value" not in serialized
    assert "neighbor-secret-value" not in serialized


def test_verify_disabled_opencode_entry_is_reported_without_launching(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_path = tmp_path / "opencode.jsonc"
    config_path.write_text(
        json.dumps(
            {
                "mcp": {
                    "local-coding-agent": {
                        "type": "local",
                        "command": ["python", "-m", "local_coding_agent", "serve-mcp", "--token", "dummy-review-value"],
                        "enabled": False,
                    },
                    "other": {"type": "local", "command": ["echo"], "environment": {"API_KEY": "neighbor-secret-value"}},
                }
            }
        ),
        encoding="utf-8",
    )
    with mock.patch.object(mcp_config, "_run_mcp_handshake", side_effect=AssertionError("must not launch")) as handshake:
        report = verify_mcp_config(
            "opencode",
            workspace=workspace,
            target_path=config_path,
            timeout=5,
            check_backend=True,
        )
    handshake.assert_not_called()
    assert report["ok"] is False
    assert report["stage"] == "disabled"
    assert report["error_kind"] == "mcp_server_disabled"
    assert report["backend"]["reason"] == "server entry is disabled"
    assert "dummy-review-value" not in json.dumps(report)


def test_init_mcp_dry_run_masks_neighbor_secrets_without_corrupting_config(tmp_path, capsys):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_path = tmp_path / "config.toml"
    initial = (
        '[mcp_servers.other.env]\n'
        'API_KEY = "neighbor-secret-value"\n'
        '[mcp_servers.other]\n'
        'command = "other-server"\n'
        'args = ["--token", "neighbor-args-secret-value"]\n'
    )
    config_path.write_text(initial, encoding="utf-8")

    code = handle_subcommand(
        build_parser().parse_args(
            [
                "init-mcp", "--client", "codex", "--workspace", str(workspace),
                "--path", str(config_path), "--dry-run", "--json",
            ]
        )
    )
    out_json = capsys.readouterr()
    assert code == 0
    assert "neighbor-secret-value" not in out_json.out + out_json.err
    assert "neighbor-args-secret-value" not in out_json.out + out_json.err
    assert "[REDACTED]" in out_json.out
    assert config_path.read_text(encoding="utf-8") == initial  # dry-run never writes

    text_code = handle_subcommand(
        build_parser().parse_args(
            [
                "init-mcp", "--client", "codex", "--workspace", str(workspace),
                "--path", str(config_path), "--dry-run",
            ]
        )
    )
    out_text = capsys.readouterr()
    assert text_code == 0
    assert "neighbor-secret-value" not in out_text.out + out_text.err
    assert "neighbor-args-secret-value" not in out_text.out + out_text.err
    assert "[REDACTED]" in out_text.out

    write_code = handle_subcommand(
        build_parser().parse_args(
            [
                "init-mcp", "--client", "codex", "--workspace", str(workspace),
                "--path", str(config_path), "--write", "--json",
            ]
        )
    )
    out_write = capsys.readouterr()
    assert write_code == 0
    assert "neighbor-secret-value" not in out_write.out + out_write.err
    assert "neighbor-args-secret-value" not in out_write.out + out_write.err
    written = config_path.read_text(encoding="utf-8")
    assert 'API_KEY = "neighbor-secret-value"' in written  # actual write must stay usable, not masked
    assert '"--token", "neighbor-args-secret-value"' in written
    assert "[mcp_servers.local-coding-agent]" in written

    # Successful verify with a sensitive arg masks report and text output as well.
    lines = written.splitlines()
    in_local = False
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("["):
            in_local = stripped == "[mcp_servers.local-coding-agent]"
        if in_local and line.startswith("args = ["):
            line = line.replace(
                "args = [", 'args = ["--token", "success-secret-value", ', 1
            )
            # Keep the smoke verify offline: omit --profile so backend probing is explicitly skipped.
            line = line.replace(', "--profile", "qwen3-8b-q6k"', "").replace(
                '"--profile", "qwen3-8b-q6k", ', ""
            )
            lines[index] = line
            break
    config_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert "success-secret-value" in config_path.read_text(encoding="utf-8")
    with mock.patch.object(mcp_config, "_run_mcp_handshake", return_value=_ok_handshake()):
        ok_code = handle_subcommand(
            build_parser().parse_args(
                [
                    "init-mcp", "--client", "codex", "--workspace", str(workspace),
                    "--path", str(config_path), "--verify", "--json",
                ]
            )
        )
    out_ok = capsys.readouterr()
    assert ok_code == 0
    payload = json.loads(out_ok.out)
    assert payload["ok"] is True
    assert "success-secret-value" not in out_ok.out + out_ok.err
    assert "[REDACTED]" in payload["args"]


@pytest.mark.parametrize(
    ("args_toml", "markers"),
    [
        ('["--token", "dummy-review-value"]', ["dummy-review-value"]),
        ('["--verbose", "--token", "dummy-review-value"]', ["dummy-review-value"]),
        ('["--token", "dummy review value"]', ["dummy review value"]),
        ('["--token", "dummy,review,value"]', ["dummy,review,value"]),
        ('["--token=dummy-equals-value"]', ["dummy-equals-value"]),
        (
            '["--api-key", "first-secret-value", "--verbose", '
            '"--password=second-secret-value", "--token", "third-secret-value"]',
            ["first-secret-value", "second-secret-value", "third-secret-value"],
        ),
        ('["--token", "-leading-dash-secret"]', ["-leading-dash-secret"]),
    ],
)
def test_init_mcp_cli_dry_run_masks_neighbor_args_for_json_and_text(
    tmp_path, args_toml, markers
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_path = tmp_path / "config.toml"
    raw = (
        "[mcp_servers.other]\n"
        'command = "other"\n'
        f"args = {args_toml}\n"
        'env = { API_KEY = "env-secret-value" }\n'
    )
    config_path.write_bytes(raw.encode("utf-8"))
    all_markers = [*markers, "env-secret-value"]
    for flags in (["--dry-run", "--json"], ["--dry-run"]):
        completed = subprocess.run(
            [
                sys.executable, "-m", "local_coding_agent", "init-mcp",
                "--client", "codex", "--workspace", str(workspace),
                "--path", str(config_path), *flags,
            ],
            capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        combined = completed.stdout + completed.stderr
        assert completed.returncode == 0, combined
        for marker in all_markers:
            assert marker not in combined, (flags, marker, combined[:500])
        assert "[REDACTED]" in completed.stdout
        assert "[mcp_servers.local-coding-agent]" in combined
        if "--json" in flags:
            payload = json.loads(completed.stdout)
            assert payload["dry_run"] is True and payload["written"] is False
            assert isinstance(payload["config"], str)
        assert config_path.read_bytes() == raw.encode("utf-8")


def test_init_mcp_cli_write_preserves_neighbor_values_and_hides_them_in_output(tmp_path):
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10
        import tomli as tomllib

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_path = tmp_path / "config.toml"
    neighbor_args = [
        "--verbose", "--token", "write-token-secret", "--token=write-equals-secret",
        "--normal", "value",
    ]
    raw = (
        "[mcp_servers.other]\n"
        'command = "other"\n'
        'args = ["--verbose", "--token", "write-token-secret", '
        '"--token=write-equals-secret", "--normal", "value"]\n'
        'env = { API_KEY = "write-env-secret" }\n'
    )
    config_path.write_bytes(raw.encode("utf-8"))
    completed = subprocess.run(
        [
            sys.executable, "-m", "local_coding_agent", "init-mcp",
            "--client", "codex", "--workspace", str(workspace),
            "--path", str(config_path), "--write", "--json",
        ],
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    combined = completed.stdout + completed.stderr
    assert completed.returncode == 0, combined
    for marker in ("write-token-secret", "write-equals-secret", "write-env-secret"):
        assert marker not in combined, (marker, combined[:500])
    assert json.loads(completed.stdout)["written"] is True
    written = config_path.read_text(encoding="utf-8")
    parsed = tomllib.loads(written)
    assert parsed["mcp_servers"]["other"]["command"] == "other"
    assert parsed["mcp_servers"]["other"]["args"] == neighbor_args
    assert parsed["mcp_servers"]["other"]["env"] == {"API_KEY": "write-env-secret"}
    assert "local-coding-agent" in parsed["mcp_servers"]


def test_init_mcp_cli_config_error_hides_markers_and_does_not_touch_file(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_path = tmp_path / "config.toml"
    raw = (
        "[mcp_servers.other]\n"
        'command = "other"\n'
        'args = ["--token", "dummy-error-marker"\n'
    )
    config_path.write_bytes(raw.encode("utf-8"))
    for flags in (["--dry-run", "--json"], ["--dry-run"]):
        completed = subprocess.run(
            [
                sys.executable, "-m", "local_coding_agent", "init-mcp",
                "--client", "codex", "--workspace", str(workspace),
                "--path", str(config_path), *flags,
            ],
            capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        combined = completed.stdout + completed.stderr
        assert completed.returncode != 0
        assert "dummy-error-marker" not in combined, combined[:500]
        assert combined.strip()
        if "--json" in flags:
            payload = json.loads(completed.stdout)
            assert payload["status"] == "failed" and payload["error"]
        else:
            assert "[ERROR]" in completed.stderr
        assert config_path.read_bytes() == raw.encode("utf-8")


def test_verify_reads_opencode_command_array_and_substitutes_workspace(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_path = tmp_path / "opencode.jsonc"
    config_path.write_text(
        json.dumps(
            {
                "mcp": {
                    "local-coding-agent": {
                        "type": "local",
                        "command": [
                            "python",
                            "-m",
                            "local_coding_agent",
                            "serve-mcp",
                            "--workspace",
                            "${workspaceFolder}",
                        ],
                        "enabled": True,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    with mock.patch.object(mcp_config, "_run_mcp_handshake", return_value=_ok_handshake()) as handshake:
        report = verify_mcp_config(
            "opencode",
            workspace=workspace,
            target_path=config_path,
            timeout=5,
            check_backend=False,
        )

    assert report["ok"] is True
    assert report["command"] == "python"
    assert str(workspace.resolve()) in report["args"]
    called_args = handshake.call_args.args[1]
    assert str(workspace.resolve()) in called_args


def test_verify_reports_missing_delegate_code_tool(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "local-coding-agent": {
                        "command": sys.executable,
                        "args": ["-c", "pass"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    fake_handshake = _ok_handshake(["other"])
    with mock.patch.object(mcp_config, "_run_mcp_handshake", return_value=fake_handshake):
        report = verify_mcp_config(
            "claude",
            workspace=workspace,
            target_path=config_path,
            timeout=5,
            check_backend=False,
        )

    assert report["ok"] is False
    assert report["stage"] == "tools/list"
    assert report["error_kind"] == "mcp_tool_missing"


def test_cli_init_mcp_gguf_selection_writes_provider_alias_endpoint_and_verifies(tmp_path, capsys, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    isolated_home = tmp_path / "home"
    isolated_home.mkdir()
    monkeypatch.setenv("HOME", str(isolated_home))
    monkeypatch.setenv("USERPROFILE", str(isolated_home))
    gguf = tmp_path / "Model-Q4_K_M.gguf"
    gguf.write_bytes(b"GGUF")
    config_path = tmp_path / "mcp.json"
    with _fake_backend(["Model-Q4_K_M"]) as endpoint:
        args = build_parser().parse_args(
            [
                "init-mcp",
                "--client", "claude",
                "--workspace", str(workspace),
                "--profile", "gemma4-e4b-128k",
                "--gguf", str(gguf),
                "--provider", "openai",
                "--endpoint", endpoint,
                "--write",
                "--verify",
                "--json",
                "--path", str(config_path),
            ]
        )
        assert handle_subcommand(args) == 0
        saved = json.loads(config_path.read_text(encoding="utf-8"))
        server_args = saved["mcpServers"]["local-coding-agent"]["args"]
        assert "--provider" in server_args and "openai" in server_args
        assert "--model-alias" in server_args and "Model-Q4_K_M" in server_args
        assert "--endpoint" in server_args and endpoint in server_args
        report = json.loads(capsys.readouterr().out)
        assert report["ok"] is True
        assert report["verifier_python"] == sys.executable
        assert report["backend"]["provider"] == "openai"
        assert report["backend"]["model"] == "Model-Q4_K_M"
        assert not (workspace / ".local_agent_tasks.json").exists()


def test_cli_init_mcp_verify_without_write_and_failure_exit_code(tmp_path, capsys, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    isolated_home = tmp_path / "home"
    isolated_home.mkdir()
    monkeypatch.setenv("HOME", str(isolated_home))
    monkeypatch.setenv("USERPROFILE", str(isolated_home))
    config_path = tmp_path / "claude.json"
    with _fake_backend(["codex-qwen3-8b-q6k:latest"]) as endpoint:
        _write_config(config_path, workspace, endpoint)
        report = verify_mcp_config("claude", workspace=workspace, target_path=config_path, timeout=15)
        assert report["ok"] is True
        code = handle_subcommand(
            build_parser().parse_args(
                [
                    "init-mcp",
                    "--client", "claude",
                    "--workspace", str(workspace),
                    "--path", str(config_path),
                    "--verify",
                    "--json",
                ]
            )
        )
        assert code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is True
        assert payload["verifier_python"] == sys.executable

    failed_code = handle_subcommand(
        build_parser().parse_args(
            [
                "init-mcp",
                "--client", "claude",
                "--workspace", str(workspace),
                "--path", str(tmp_path / "missing.json"),
                "--verify",
                "--json",
            ]
        )
    )
    assert failed_code == 1
    failed_payload = json.loads(capsys.readouterr().out)
    assert failed_payload["ok"] is False
    assert failed_payload["stage"] == "config"


def test_serve_mcp_provider_without_endpoint_matches_verify_effective_endpoint(tmp_path):
    from local_coding_agent.cli._handlers2 import _handle_serve_mcp
    from local_coding_agent.profiles import get_profile

    cases = (
        ("qwen3-8b-q6k", "openai", "http://127.0.0.1:8080"),
        ("gemma4-e4b-128k", "ollama", "http://127.0.0.1:11434"),
    )
    for profile_name, provider, expected_endpoint in cases:
        selection = mcp_config.resolve_mcp_backend(profile_name, provider=provider)
        assert selection["endpoint"] == expected_endpoint
        assert selection["provider"] == provider
        args = build_parser().parse_args(
            [
                "serve-mcp",
                "--workspace", str(tmp_path),
                "--profile", profile_name,
                "--provider", provider,
            ]
        )
        with mock.patch("local_coding_agent.mcp_server.build_server") as build_server:
            assert _handle_serve_mcp(args) == 0
        service = build_server.call_args.args[0]
        assert service.endpoint == expected_endpoint
        client = service._model_factory(get_profile(profile_name, endpoint=service.endpoint))
        assert client.profile.endpoint == expected_endpoint
        assert client.profile.provider == provider


def test_serve_mcp_without_backend_override_keeps_requested_profile_endpoint(tmp_path):
    from local_coding_agent.cli._handlers2 import _handle_serve_mcp
    from local_coding_agent.profiles import get_profile

    args = build_parser().parse_args(
        ["serve-mcp", "--workspace", str(tmp_path), "--profile", "qwen3-8b-q6k"]
    )
    with mock.patch("local_coding_agent.mcp_server.build_server") as build_server:
        assert _handle_serve_mcp(args) == 0
    service = build_server.call_args.args[0]
    assert service.endpoint is None
    default_client = service._model_factory(get_profile("qwen3-8b-q6k"))
    assert default_client.profile.provider == "ollama"
    assert default_client.profile.endpoint == "http://127.0.0.1:11434"
    requested = get_profile("gemma4-e4b-128k")
    other_client = service._model_factory(requested)
    assert other_client.profile.provider == "openai"
    assert other_client.profile.endpoint == "http://127.0.0.1:8080"
    assert other_client.profile.model == requested.model


def test_resolve_mcp_backend_without_profile_uses_provider_default_endpoint():
    selection = mcp_config.resolve_mcp_backend(None, provider="openai")
    assert selection["profile"] is None
    assert selection["provider"] == "openai"
    assert selection["endpoint"] == "http://127.0.0.1:8080"
    assert selection["model_alias"] is None


def test_run_mcp_handshake_does_not_swallow_cancelled_error(tmp_path):
    async def scenario():
        with mock.patch("mcp.client.stdio.stdio_client", side_effect=asyncio.CancelledError()):
            await mcp_config._run_mcp_handshake(sys.executable, [], tmp_path, None, 0.1)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(scenario())


def test_control_exception_detects_cancelled_error_in_later_group_leaf(tmp_path):
    class Group(Exception):
        def __init__(self, *children):
            super().__init__("nested group")
            self.exceptions = tuple(children)

    nested = Group(ValueError("first"), Group(RuntimeError("second"), asyncio.CancelledError()))
    assert mcp_config._is_control_exception(nested) is True
    assert mcp_config._is_control_exception(Group(ValueError("first"), RuntimeError("second"))) is False

    async def scenario():
        with mock.patch("mcp.client.stdio.stdio_client", side_effect=nested):
            await mcp_config._run_mcp_handshake(sys.executable, [], tmp_path, None, 0.1)

    with pytest.raises(Group):
        asyncio.run(scenario())


def test_handshake_passes_isolated_home_env_to_server_params(tmp_path, monkeypatch):
    isolated = tmp_path / "isolated-home"
    isolated.mkdir()
    monkeypatch.setenv("HOME", str(isolated))
    monkeypatch.setenv("USERPROFILE", str(isolated))
    monkeypatch.setenv("HOMEDRIVE", "Z:")
    monkeypatch.setenv("HOMEPATH", "\\isolated-home")
    captured = {}

    def fake_stdio(params, *args, **kwargs):
        captured["env"] = dict(params.env or {})
        raise RuntimeError("stop after capturing StdioServerParameters")

    with mock.patch("mcp.client.stdio.stdio_client", side_effect=fake_stdio):
        result = asyncio.run(
            mcp_config._run_mcp_handshake(sys.executable, ["-c", "pass"], tmp_path, None, 0.1)
        )

    assert result["ok"] is False
    env = captured["env"]
    assert env["HOME"] == str(isolated)
    assert env["USERPROFILE"] == str(isolated)
    assert env["HOMEDRIVE"] == "Z:"
    assert env["HOMEPATH"] == "\\isolated-home"

    config_home = tmp_path / "config-home"
    with mock.patch("mcp.client.stdio.stdio_client", side_effect=fake_stdio):
        asyncio.run(
            mcp_config._run_mcp_handshake(
                sys.executable,
                ["-c", "pass"],
                tmp_path,
                {"HOME": str(config_home)},
                0.1,
            )
        )
    assert captured["env"]["HOME"] == str(config_home)
    assert captured["env"]["USERPROFILE"] == str(isolated)


def test_resolve_mcp_backend_rejects_missing_or_non_gguf_file(tmp_path):
    missing = tmp_path / "missing.gguf"
    try:
        mcp_config.resolve_mcp_backend(gguf=missing)
    except ValueError as error:
        assert "not found" in str(error)
    else:
        raise AssertionError("missing GGUF must be rejected")

    text_file = tmp_path / "notes.txt"
    text_file.write_text("x", encoding="utf-8")
    try:
        mcp_config.resolve_mcp_backend(gguf=text_file)
    except ValueError as error:
        assert ".gguf" in str(error)
    else:
        raise AssertionError("non-GGUF file must be rejected")


def test_resolve_mcp_backend_derives_llama_cpp_defaults(tmp_path):
    gguf = tmp_path / "Demo-Q5_K_M.gguf"
    gguf.write_bytes(b"GGUF")
    selection = mcp_config.resolve_mcp_backend(gguf=gguf)
    assert selection["profile"] == "qwen3-8b-q6k"
    assert selection["provider"] == "openai"
    assert selection["provider_explicit"] is True
    assert selection["model_alias"] == "Demo-Q5_K_M"
    assert selection["endpoint"] == "http://127.0.0.1:8080"
    assert selection["endpoint_explicit"] is True
