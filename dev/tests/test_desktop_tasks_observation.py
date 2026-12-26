"""S57/S58: observable delegated task stages, slot/cancel split and retry with diagnosis."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from local_coding_agent.desktop.server import DesktopServer
from local_coding_agent.desktop.server._server import PersistenceError

PASS_CHECK = 'python -c "raise SystemExit(0)"'
DIFF = (
    "diff --git a/a.py b/a.py\n"
    "--- a/a.py\n"
    "+++ b/a.py\n"
    "@@ -1 +1 @@\n"
    "-x = 1\n"
    "+x = 2\n"
)
DIFF_B = (
    "diff --git a/a.py b/a.py\n"
    "--- a/a.py\n"
    "+++ b/a.py\n"
    "@@ -1 +1 @@\n"
    "-x = 2\n"
    "+x = 3\n"
)
VALUE_PATCH = (
    "diff --git a/value.py b/value.py\n"
    "--- a/value.py\n"
    "+++ b/value.py\n"
    "@@ -1 +1 @@\n"
    "-VALUE = 1\n"
    "+VALUE = 2\n"
)


def _headers(server: DesktopServer) -> dict[str, str]:
    return {"Content-Type": "application/json", "X-Desktop-Token": server.mutation_token}


def _post_json(server: DesktopServer, path: str, payload: dict) -> dict:
    req = urllib.request.Request(
        f"{server.url}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers=_headers(server),
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5.0) as resp:
        assert resp.status == 200
        return json.loads(resp.read().decode("utf-8"))


def _get_json(server: DesktopServer, path: str) -> dict:
    with urllib.request.urlopen(f"{server.url}{path}", timeout=5.0) as resp:
        assert resp.status == 200
        return json.loads(resp.read().decode("utf-8"))


def _wait_for_task(server: DesktopServer, task_id: str, statuses: set[str], timeout: float = 8.0) -> dict:
    deadline = time.monotonic() + timeout
    last: dict | None = None
    while time.monotonic() < deadline:
        for record in _get_json(server, "/api/tasks")["tasks"]:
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


def _mirror_via_service_process(workspace: Path, request_id: str, patch: str) -> None:
    import tempfile

    from dev.tests.test_task_queue_concurrency import _worker_env, _write_worker

    with tempfile.TemporaryDirectory() as temp:
        tools = Path(temp)
        script = _write_worker(tools)
        runner_cwd = tools / "cwd"
        runner_cwd.mkdir()
        signals = tools / "signals"
        signals.mkdir()
        done = subprocess.run(
            [
                sys.executable,
                str(script),
                str(workspace),
                "service_delegate",
                json.dumps({"request_id": request_id, "patch": patch}),
                str(signals / "started"),
                str(signals / "waiting"),
                str(signals / "release"),
            ],
            cwd=str(runner_cwd),
            env=_worker_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=25,
        )
        assert done.returncode == 0, f"mirror worker failed: {done.stdout}\n{done.stderr}"


def test_task_queue_reports_stage_backend_slot_and_cancel_scope(tmp_path):
    gate = threading.Event()
    ran: list[str] = []

    class _BlockingController:
        def run(self, task):
            ran.append(task.id)
            gate.wait(timeout=10)
            return {"status": "accepted", "summary": "ok", "patch": DIFF, "checks": []}

    with DesktopServer(workspace=tmp_path) as server:
        server.controller_factory = lambda *a, **k: _BlockingController()
        first = _post_json(
            server,
            "/api/tasks",
            {"goal": "first", "files": ["a.py"], "checks": [PASS_CHECK], "profile": "qwen2.5-coder"},
        )
        assert first["status"] == "queued"
        assert first["task"]["stage"] == "queued" and first["task"]["slot"] == "waiting"
        assert first["task"]["backend"] == "ollama"
        first_id = first["task"]["id"]
        _wait_for_task(server, first_id, {"running"})

        # /api/tasks/submit stays a synonym of the existing submit endpoint.
        second = _post_json(server, "/api/tasks/submit", {"goal": "second", "files": ["b.py"]})
        assert second["status"] == "queued"
        second_id = second["task"]["id"]

        data = _get_json(server, "/api/tasks")
        by_id = {t["id"]: t for t in data["tasks"]}
        assert data["queue"] == {"running": first_id, "queued": [second_id], "slot": "held"}
        assert by_id[first_id]["stage"] == "running" and by_id[first_id]["slot"] == "held"
        assert by_id[second_id]["stage"] == "queued"
        assert by_id[second_id]["slot"] == "waiting"
        assert by_id[second_id]["queue_position"] == 1

        # Cancelling waiting removes it from the queue; no backend slot was ever held.
        out = _post_json(server, "/api/tasks/cancel", {"id": second_id})
        assert out["status"] == "cancelled"
        assert out["cancel_mode"] == "queued"
        assert out["slot_held"] is False and out["slot_released"] is False
        assert out["task"]["stage"] == "cancelled_queued" and out["task"]["slot"] == "not_acquired"
        assert _get_json(server, "/api/tasks")["queue"]["queued"] == []

        # Cancelling the running task requests cooperation; the slot stays held until it stops.
        out = _post_json(server, "/api/tasks/cancel", {"id": first_id})
        assert out["status"] == "cancelling"
        assert out["cancel_mode"] == "running"
        assert out["slot_held"] is True and out["slot_released"] is False
        assert out["task"]["status"] == "running" and out["task"]["cancelling"] is True
        current = {t["id"]: t for t in _get_json(server, "/api/tasks")["tasks"]}[first_id]
        assert current["status"] == "running" and current["slot"] == "held" and current["cancelling"] is True

        gate.set()
        done = _wait_for_task(server, first_id, {"cancelled"})
        assert done["stage"] == "cancelled_running" and done["slot"] == "released"
        assert done["slot_released_at"] is not None
        queue = _get_json(server, "/api/tasks")["queue"]
        assert queue == {"running": None, "queued": [], "slot": "free"}

    assert ran == [first_id]  # queue-cancelled task never occupied the slot


def test_cancel_running_holds_slot_until_model_call_finishes(tmp_path, monkeypatch):
    import local_coding_agent.desktop.server._server as server_module
    from local_coding_agent.controller import Controller

    # Shrink only the poll interval so pytest crosses several timeout boundaries
    # while the real Controller's model call is still blocked.
    monkeypatch.setattr(server_module, "_TASK_COMPLETION_WAIT_SECONDS", 0.05)
    entered, release, finished, second_entered = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    calls: list[int] = []
    call_lock = threading.Lock()
    order: list[str] = []

    class _Model:
        def chat(self, messages, *, tools=None, response_format=None):
            with call_lock:
                calls.append(1)
                call_number = len(calls)
            if call_number == 1:
                order.append("first_entered")
                entered.set()
                release.wait(timeout=10)
                finished.set()
                order.append("first_finished")
            else:
                order.append("second_entered")
                second_entered.set()
            return {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {"status": "candidate", "summary": "ok", "patch": "", "checks": [], "risks": []}
                    ),
                }
            }

    try:
        with DesktopServer(workspace=tmp_path) as server:
            server.controller_factory = lambda profile, ws, cancel_event=None: Controller(
                _Model(), ws, cancel_event=cancel_event
            )
            first_id = _post_json(
                server, "/api/tasks", {"goal": "one", "files": ["a.py"]}
            )["task"]["id"]
            assert entered.wait(timeout=4)
            second_id = _post_json(
                server, "/api/tasks", {"goal": "two", "files": ["a.py"]}
            )["task"]["id"]
            cancelled = _post_json(server, "/api/tasks/cancel", {"id": first_id})
            assert cancelled["status"] == "cancelling" and cancelled["slot_held"] is True
            # The abandoned model call still owns the slot: the next task must not enter chat.
            # Observe across at least two wait-interval expiries without releasing the model.
            deadline = time.monotonic() + 0.24
            while time.monotonic() < deadline:
                assert not second_entered.is_set()
                assert not finished.is_set()
                current = {t["id"]: t for t in _get_json(server, "/api/tasks")["tasks"]}
                assert current[first_id]["status"] == "running"
                assert current[first_id]["stage"] == "cancelling" and current[first_id]["slot"] == "held"
                assert current[second_id]["status"] == "queued"
                assert _get_json(server, "/api/tasks")["queue"]["slot"] == "held"
                assert len(calls) == 1
                time.sleep(0.02)
            release.set()
            done_first = _wait_for_task(server, first_id, {"cancelled"}, timeout=8)
            assert done_first["stage"] == "cancelled_running" and done_first["slot"] == "released"
            done_second = _wait_for_task(server, second_id, {"accepted"}, timeout=8)
            assert done_second["status"] == "accepted"
            assert order == ["first_entered", "first_finished", "second_entered"]
            assert len(calls) == 2
    finally:
        release.set()


def test_cancel_queued_task_never_enters_chat_under_real_controller(tmp_path):
    from local_coding_agent.controller import Controller

    entered, release = threading.Event(), threading.Event()
    calls: list[str] = []

    class _Model:
        def chat(self, messages, *, tools=None, response_format=None):
            calls.append("chat")
            entered.set()
            release.wait(timeout=10)
            return {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {"status": "candidate", "summary": "ok", "patch": "", "checks": [], "risks": []}
                    ),
                }
            }

    with DesktopServer(workspace=tmp_path) as server:
        server.controller_factory = lambda profile, ws, cancel_event=None: Controller(
            _Model(), ws, cancel_event=cancel_event
        )
        first_id = _post_json(
            server, "/api/tasks", {"goal": "one", "files": ["a.py"]}
        )["task"]["id"]
        assert entered.wait(timeout=4)
        second_id = _post_json(
            server, "/api/tasks", {"goal": "two", "files": ["a.py"]}
        )["task"]["id"]
        cancelled = _post_json(server, "/api/tasks/cancel", {"id": second_id})
        assert cancelled["status"] == "cancelled" and cancelled["cancel_mode"] == "queued"
        release.set()
        _wait_for_task(server, first_id, {"accepted"}, timeout=8)
        time.sleep(0.5)
        second = {t["id"]: t for t in _get_json(server, "/api/tasks")["tasks"]}[second_id]
        assert second["status"] == "cancelled" and second["stage"] == "cancelled_queued"
        assert calls == ["chat"]


def test_task_persistence_failures_are_reported_and_preserve_existing_queue(tmp_path):
    marker_check = PASS_CHECK
    with DesktopServer(workspace=tmp_path) as server:
        server._task_stop.set()
        if server._task_thread is not None:
            server._task_thread.join(timeout=2.0)
            server._task_thread = None
        queued = _post_json(
            server, "/api/tasks", {"goal": "queued", "files": ["a.py"], "checks": [marker_check]}
        )
        assert queued["status"] == "queued"
        queued_id = queued["task"]["id"]
        with server.task_queue_lock:
            server.save_task({
                "id": "task-failed-old",
                "goal": "old failure",
                "files": ["a.py"],
                "checks": [marker_check],
                "profile": "qwen2.5-coder",
                "status": "failed",
                "created_at": time.time(),
                "started_at": time.time(),
                "finished_at": time.time(),
                "summary": "",
                "patch": "",
                "checks_results": [],
                "error": "boom",
            })
        baseline = server.tasks_file.read_bytes()
        original_write = server._atomic_write_json

        def fail_write(path, value):
            raise PersistenceError("synthetic disk unavailable")

        server._atomic_write_json = fail_write

        submitted = _post_json(
            server, "/api/tasks", {"goal": "new", "files": ["a.py"], "checks": [marker_check]}
        )
        assert submitted["status"] == "failed" and "persist" in submitted["error"].lower()
        assert server.tasks_file.read_bytes() == baseline
        assert len(server.load_tasks()) == 2

        retried = _post_json(server, "/api/tasks/retry", {"id": "task-failed-old"})
        assert retried["status"] == "failed" and "persist" in retried["error"].lower()
        assert server.tasks_file.read_bytes() == baseline
        assert len(server.load_tasks()) == 2

        cancelled = _post_json(server, "/api/tasks/cancel", {"id": queued_id})
        assert cancelled["status"] == "failed" and "persist" in cancelled["error"].lower()
        assert server.tasks_file.read_bytes() == baseline
        assert server.get_task(queued_id)["status"] == "queued"
        with pytest.raises(PersistenceError):
            server.update_task(queued_id, outcome="applied")
        assert server.tasks_file.read_bytes() == baseline

        # A directory in place of the task file must not produce a phantom queued record.
        server.tasks_file = tmp_path / "tasks-dir"
        server.tasks_file.mkdir()
        server._atomic_write_json = original_write
        rejected = _post_json(
            server, "/api/tasks", {"goal": "cannot store", "files": ["a.py"], "checks": [marker_check]}
        )
        assert rejected["status"] == "failed"
        with pytest.raises(PersistenceError):
            server.get_task(rejected.get("task", {}).get("id", ""))


def test_task_store_read_parse_and_shape_failures_are_explicit_and_preserve_bytes(
    tmp_path, monkeypatch
):
    with DesktopServer(workspace=tmp_path) as server:
        server._task_stop.set()
        if server._task_thread is not None:
            server._task_thread.join(timeout=2.0)
            server._task_thread = None
        server.save_task({
            "id": "existing",
            "goal": "old",
            "files": ["a.py"],
            "checks": [PASS_CHECK],
            "profile": "qwen2.5-coder",
            "status": "accepted",
            "created_at": time.time(),
            "patch": "",
            "checks_results": [],
        })
        original = server.tasks_file.read_bytes()
        real_read = Path.read_text

        def fail_read(self, *args, **kwargs):
            if self == server.tasks_file:
                raise PermissionError("synthetic read failure")
            return real_read(self, *args, **kwargs)

        with monkeypatch.context() as patch_ctx:
            patch_ctx.setattr(Path, "read_text", fail_read)
            listed = _get_json(server, "/api/tasks")
            assert listed.get("status") == "failed"
            assert "error" in listed and "read" in listed["error"].lower()
            submitted = _post_json(
                server, "/api/tasks", {"goal": "another", "files": ["a.py"], "checks": [PASS_CHECK]}
            )
            assert submitted["status"] == "failed" and "persist" in submitted["error"].lower()
            retried = _post_json(server, "/api/tasks/retry", {"id": "existing"})
            assert retried["status"] == "failed" and "task queue" in retried["error"].lower()
            cancelled = _post_json(server, "/api/tasks/cancel", {"id": "existing"})
            assert cancelled["status"] == "failed" and "read" in cancelled["error"].lower()
            with pytest.raises(PersistenceError):
                server.load_tasks()
            with pytest.raises(PersistenceError):
                server.update_task("existing", status="failed")
            applied = _post_json(
                server,
                "/api/apply",
                {"patch": DIFF, "files": ["a.py"], "checks": [PASS_CHECK], "task_id": "existing", "version": "v"},
            )
            assert applied["status"] == "rejected" and "task_store" in applied["error_kind"]
            assert server.tasks_file.read_bytes() == original

        assert [t["id"] for t in server.load_tasks()] == ["existing"]
        added = _post_json(
            server, "/api/tasks", {"goal": "after recovery", "files": ["a.py"], "checks": [PASS_CHECK]}
        )
        assert added["status"] == "queued"
        stored = json.loads(server.tasks_file.read_text(encoding="utf-8"))
        assert [t["id"] for t in stored] == [added["task"]["id"], "existing"]

        for broken in (
            b"[{",
            b'{"not": "list"}',
            b"[1, 2]",
            b'[{"id": "x"}, 3]',
            b'[{"status": "queued", "goal": "missing id", "files": ["a.py"]}]',
            b'[{"id": "", "status": "queued"}]',
            b'[{"id": "   ", "status": "queued"}]',
            b'[{"id": 7, "status": "queued"}]',
            b"\xff\xfe",
        ):
            server.tasks_file.write_bytes(broken)
            listed = _get_json(server, "/api/tasks")
            assert listed.get("status") == "failed", broken
            assert listed.get("error"), broken
            rejected = _post_json(
                server, "/api/tasks", {"goal": "cannot store", "files": ["a.py"], "checks": [PASS_CHECK]}
            )
            assert rejected["status"] == "failed", broken
            cancelled = _post_json(server, "/api/tasks/cancel", {"id": "existing"})
            assert cancelled["status"] == "failed" and cancelled.get("error"), broken
            retried = _post_json(server, "/api/tasks/retry", {"id": "existing"})
            assert retried["status"] == "failed" and retried.get("error"), broken
            assert server.tasks_file.read_bytes() == broken, broken
        server.tasks_file.write_bytes(original)
        assert [t["id"] for t in server.load_tasks()] == ["existing"]


def test_task_store_missing_file_is_empty_and_first_write_creates_queue(tmp_path):
    workspace = tmp_path / "fresh"
    workspace.mkdir()
    with DesktopServer(workspace=workspace) as server:
        server._task_stop.set()
        if server._task_thread is not None:
            server._task_thread.join(timeout=2.0)
            server._task_thread = None
        assert not server.tasks_file.exists()
        assert server.load_tasks() == []
        submitted = _post_json(
            server, "/api/tasks", {"goal": "first", "files": ["a.py"], "checks": [PASS_CHECK]}
        )
        assert submitted["status"] == "queued"
        stored = json.loads(server.tasks_file.read_text(encoding="utf-8"))
        assert [t["id"] for t in stored] == [submitted["task"]["id"]]


def test_task_worker_survives_read_failure_and_resumes_after_recovery(tmp_path, monkeypatch):
    class _AcceptedController:
        def run(self, task):
            return {"status": "accepted", "summary": "done", "patch": "", "checks": []}

    real_read = Path.read_text
    with DesktopServer(workspace=tmp_path) as server:
        server.controller_factory = lambda *a, **k: _AcceptedController()
        server.save_task({
            "id": "existing",
            "goal": "old",
            "files": ["a.py"],
            "checks": [PASS_CHECK],
            "profile": "qwen2.5-coder",
            "status": "accepted",
            "created_at": time.time(),
            "patch": "",
            "checks_results": [],
        })
        original = server.tasks_file.read_bytes()

        def fail_read(self, *args, **kwargs):
            if self == server.tasks_file:
                raise PermissionError("synthetic read failure")
            return real_read(self, *args, **kwargs)

        with monkeypatch.context() as patch_ctx:
            patch_ctx.setattr(Path, "read_text", fail_read)
            time.sleep(0.45)  # at least one worker poll while the queue is unreadable
            assert server._task_thread is not None and server._task_thread.is_alive()
            assert server.tasks_file.read_bytes() == original
        submitted = _post_json(
            server, "/api/tasks", {"goal": "recovered", "files": ["a.py"], "checks": [PASS_CHECK]}
        )
        assert submitted["status"] == "queued"
        done = _wait_for_task(server, submitted["task"]["id"], {"accepted"}, timeout=8)
        assert done["status"] == "accepted"
        ids = [t["id"] for t in _get_json(server, "/api/tasks")["tasks"]]
        assert ids[0] == submitted["task"]["id"] and "existing" in ids


def test_malformed_queue_record_id_is_reported_without_overwrite_and_recovers(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    tasks_file = tmp_path / ".local_agent_tasks.json"
    legacy_base = {
        "goal": "legacy card",
        "files": ["a.py"],
        "checks": [PASS_CHECK],
        "profile": "qwen2.5-coder",
        "created_at": 1.0,
        "summary": "",
        "patch": "",
        "checks_results": [],
        "error": "",
    }
    legacy_accepted = {
        **legacy_base,
        "id": "legacy-accepted",
        "status": "accepted",
        "started_at": 1.0,
        "finished_at": 2.0,
    }
    legacy_queued = {
        **legacy_base,
        "id": "legacy-queued",
        "goal": "run legacy queued",
        "status": "queued",
        "started_at": None,
        "finished_at": None,
    }
    malformed = {"status": "queued", "goal": "missing id", "files": ["a.py"]}
    raw = json.dumps([malformed, legacy_queued, legacy_accepted]).encode("utf-8")
    tasks_file.write_bytes(raw)
    runs: list[str] = []

    class _AcceptedController:
        def run(self, task):
            runs.append(task.id)
            return {"status": "accepted", "summary": "done", "patch": "", "checks": []}

    with DesktopServer(workspace=tmp_path) as server:
        server.controller_factory = lambda *a, **k: _AcceptedController()
        listed = _get_json(server, "/api/tasks")
        assert listed.get("status") == "failed"
        assert "id" in listed["error"].lower()
        submitted = _post_json(
            server,
            "/api/tasks",
            {"goal": "cannot enqueue", "files": ["a.py"], "checks": [PASS_CHECK]},
        )
        assert submitted["status"] == "failed" and "persist" in submitted["error"].lower()
        time.sleep(0.45)
        assert runs == []
        assert server._task_thread is not None and server._task_thread.is_alive()
        assert tasks_file.read_bytes() == raw

        tasks_file.write_text(json.dumps([legacy_queued, legacy_accepted]), encoding="utf-8")
        done = _wait_for_task(server, "legacy-queued", {"accepted"}, timeout=8)
        assert done["status"] == "accepted" and runs == ["legacy-queued"]
        listed = {t["id"]: t for t in _get_json(server, "/api/tasks")["tasks"]}
        assert listed["legacy-queued"]["status"] == "accepted"
        assert listed["legacy-accepted"]["status"] == "accepted"
        assert "version" not in listed["legacy-accepted"]


@pytest.mark.parametrize(
    "raw",
    [
        b"[{",
        b'{"not": "list"}',
        b"[1, 2]",
        b'[{"id": "x"}, 3]',
        b'[{"status": "queued", "goal": "missing id", "files": ["value.py"]}]',
        b'[{"id": "", "status": "queued"}]',
    ],
)
def test_service_mirror_does_not_replace_unreadable_task_queue(tmp_path, raw):
    from local_coding_agent.service import DelegationRequest, DelegationService
    from local_coding_agent.task import TaskEnvelope

    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
    tasks_file = workspace / ".local_agent_tasks.json"
    tasks_file.write_bytes(raw)

    class _Model:
        def chat(self, messages, *, tools=None):
            return {
                "message": {
                    "role": "assistant",
                    "content": json.dumps({
                        "status": "candidate",
                        "summary": "update",
                        "patch": (
                            "diff --git a/value.py b/value.py\n--- a/value.py\n+++ b/value.py\n"
                            "@@ -1 +1 @@\n-VALUE = 1\n+VALUE = 2\n"
                        ),
                        "checks": [],
                        "risks": [],
                    }),
                }
            }

    service = DelegationService({"fixture": workspace}, model_factory=lambda profile: _Model())
    result = service.delegate(
        "caller",
        DelegationRequest(
            request_id="mirror",
            workspace_ref="fixture",
            model_profile="qwen2.5-1.5b",
            task=TaskEnvelope(id="mirror", goal="update", files=("value.py",)),
        ),
    )
    assert result["status"] == "accepted", result
    assert tasks_file.read_bytes() == raw


def test_service_mirror_does_not_overwrite_queue_on_read_permission_error(tmp_path, monkeypatch):
    from local_coding_agent.service import DelegationRequest, DelegationService
    from local_coding_agent.task import TaskEnvelope

    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
    tasks_file = workspace / ".local_agent_tasks.json"
    original = b'[{"id": "existing", "status": "accepted", "files": ["value.py"]}]'
    tasks_file.write_bytes(original)

    class _Model:
        def chat(self, messages, *, tools=None):
            return {
                "message": {
                    "role": "assistant",
                    "content": json.dumps({
                        "status": "candidate",
                        "summary": "update",
                        "patch": "",
                        "checks": [],
                        "risks": [],
                    }),
                }
            }

    real_read = Path.read_text

    def fail_read(self, *args, **kwargs):
        if self == tasks_file:
            raise PermissionError("synthetic read failure")
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_read)
    service = DelegationService({"fixture": workspace}, model_factory=lambda profile: _Model())
    result = service.delegate(
        "caller",
        DelegationRequest(
            request_id="mirror",
            workspace_ref="fixture",
            model_profile="qwen2.5-1.5b",
            task=TaskEnvelope(id="mirror", goal="update", files=("value.py",)),
        ),
    )
    assert result["status"] == "accepted", result
    assert tasks_file.read_bytes() == original


def test_task_retry_refuses_goal_masked_by_desktop_storage(tmp_path):
    calls = []

    class _AcceptedController:
        def run(self, task):
            calls.append(task.goal)
            return {"status": "accepted", "summary": "done", "patch": DIFF, "checks": []}

    with DesktopServer(workspace=tmp_path) as server:
        server.controller_factory = lambda *a, **k: _AcceptedController()
        submitted = _post_json(
            server,
            "/api/tasks",
            {
                "goal": "fix config api_key=example-goal-secret",
                "files": ["a.py"],
                "checks": [PASS_CHECK],
            },
        )
        task_id = submitted["task"]["id"]
        record = _wait_for_task(server, task_id, {"accepted"})
        assert "[REDACTED]" in record["goal"]
        assert record["goal_redacted"] is True
        assert calls == ["fix config api_key=[REDACTED]"]
        retried = _post_json(server, "/api/tasks/retry", {"id": task_id})
        assert retried["status"] == "failed"
        assert "redacted goal or checks" in retried["error"]
        assert len(calls) == 1
        assert len(_get_json(server, "/api/tasks")["tasks"]) == 1


def test_legacy_task_migration_write_failure_is_explicit_and_leaves_file_intact(tmp_path, monkeypatch):
    legacy = [{
        "id": "legacy-running",
        "goal": "fix API_KEY=legacy-super-secret",
        "summary": "token=legacy-summary-secret",
        "files": ["a.py"],
        "checks": [PASS_CHECK],
        "profile": "qwen2.5-coder",
        "status": "running",
        "created_at": time.time(),
        "started_at": time.time(),
        "finished_at": None,
        "patch": "",
        "checks_results": [],
        "error": "",
    }]
    tasks_file = tmp_path / ".local_agent_tasks.json"
    tasks_file.write_text(json.dumps(legacy), encoding="utf-8")
    original = tasks_file.read_bytes()

    def fail_write(path, value):
        raise PersistenceError("synthetic read-only legacy store")

    monkeypatch.setattr(DesktopServer, "_atomic_write_json", staticmethod(fail_write))
    with pytest.raises(PersistenceError):
        DesktopServer(workspace=tmp_path)
    assert tasks_file.read_bytes() == original  # no silent corruption or partial migration
    assert "legacy-super-secret" in original.decode("utf-8")

    monkeypatch.undo()
    with DesktopServer(workspace=tmp_path) as server:
        loaded = _get_json(server, "/api/tasks")["tasks"]
        raw = tasks_file.read_text(encoding="utf-8")
    assert "legacy-super-secret" not in raw and "legacy-summary-secret" not in raw
    record = loaded[0]
    assert record["id"] == "legacy-running"
    assert record["status"] == "failed"
    assert record["slot_released_at"] is not None
    assert record["goal_redacted"] is True
    assert "[REDACTED]" in record["goal"]


def test_task_snapshot_for_sensitive_filename_survives_storage_redaction(tmp_path):
    (tmp_path / "secret.py").write_text("VALUE = 1\n", encoding="utf-8")
    patch = (
        "diff --git a/secret.py b/secret.py\n--- a/secret.py\n+++ b/secret.py\n"
        "@@ -1 +1 @@\n-VALUE = 1\n+VALUE = 2\n"
    )

    class _AcceptedController:
        def run(self, task):
            return {"status": "accepted", "summary": "done", "patch": patch, "checks": []}

    with DesktopServer(workspace=tmp_path) as server:
        server.controller_factory = lambda *a, **k: _AcceptedController()
        task_id = _post_json(
            server, "/api/tasks", {"goal": "edit secret.py", "files": ["secret.py"], "checks": [PASS_CHECK]}
        )["task"]["id"]
        record = _wait_for_task(server, task_id, {"accepted"})
        assert isinstance(record["snapshot"], dict)
        assert record["snapshot"]["secret.py"] not in (None, "unreadable", "unsafe_link")
        assert record["snapshot"]["secret.py"] != "[REDACTED]"
        applied = _post_json(
            server,
            "/api/apply",
            {"patch": patch, "files": ["secret.py"], "checks": [PASS_CHECK], "task_id": task_id, "version": record["version"]},
        )
        assert applied["status"] == "applied"
        assert (tmp_path / "secret.py").read_text(encoding="utf-8") == "VALUE = 2\n"


def test_task_submit_aliases_and_tasks_route(tmp_path):
    class _AcceptedController:
        def run(self, task):
            return {"status": "accepted", "summary": "ok", "patch": DIFF, "checks": []}

    with DesktopServer(workspace=tmp_path) as server:
        server.controller_factory = lambda *a, **k: _AcceptedController()
        ids = []
        for path in ("/api/tasks/submit", "/tasks/submit"):
            out = _post_json(server, path, {"goal": f"via {path}", "files": ["a.py"], "checks": [PASS_CHECK]})
            assert out["status"] == "queued"
            ids.append(out["task"]["id"])
        for task_id in ids:
            _wait_for_task(server, task_id, {"accepted"})


def test_task_list_marks_accepted_patch_awaiting_verification_and_keeps_outcome(tmp_path):
    _git_repo(tmp_path)

    class _AcceptedController:
        def run(self, task):
            return {"status": "accepted", "summary": "done", "patch": DIFF, "checks": []}

    with DesktopServer(workspace=tmp_path) as server:
        server.controller_factory = lambda *a, **k: _AcceptedController()
        task_id = _post_json(
            server, "/api/tasks", {"goal": "apply me", "files": ["a.py"], "checks": [PASS_CHECK]}
        )["task"]["id"]
        record = _wait_for_task(server, task_id, {"accepted"})
        assert record["stage"] == "awaiting_verification"
        assert record["slot"] == "released"

        applied = _post_json(
            server,
            "/api/apply",
            {"patch": DIFF, "files": ["a.py"], "checks": [PASS_CHECK], "task_id": task_id, "version": record["version"]},
        )
        assert applied["status"] == "applied" and applied["outcome"] == "applied"
        after_apply = {t["id"]: t for t in _get_json(server, "/api/tasks")["tasks"]}[task_id]
        assert after_apply["outcome"] == "applied"
        assert after_apply["stage"] == "applied"
        assert after_apply["workspace_state"] == applied["workspace_state"]

        rolled = _post_json(server, "/api/rollback", {})
        assert rolled["status"] == "rolled_back" and rolled["outcome"] == "rolled_back"
        after_rollback = {t["id"]: t for t in _get_json(server, "/api/tasks")["tasks"]}[task_id]
        assert after_rollback["outcome"] == "rolled_back"
        assert after_rollback["stage"] == "rolled_back"
        assert after_rollback["workspace_state"] == "original"
        assert after_rollback["freshness"] == "current"

        # Freshness is recomputed from recorded inputs: change the file on disk without update_task.
        (tmp_path / "a.py").write_text("x = 99\n", encoding="utf-8")
        listed = {t["id"]: t for t in _get_json(server, "/api/tasks")["tasks"]}[task_id]
        assert listed["freshness"] == "stale"
        rejected = _post_json(
            server,
            "/api/apply",
            {"patch": DIFF, "files": ["a.py"], "checks": [PASS_CHECK], "task_id": task_id, "version": record["version"]},
        )
        assert rejected["status"] == "rejected" and rejected["error_kind"] == "stale_workspace"
        assert (tmp_path / "a.py").read_text(encoding="utf-8") == "x = 99\n"
        after_reject = {t["id"]: t for t in _get_json(server, "/api/tasks")["tasks"]}[task_id]
        assert after_reject["outcome"] == "rolled_back"


def test_apply_with_ghost_task_id_does_not_mark_previous_task_rolled_back(tmp_path):
    _git_repo(tmp_path)

    class _AcceptedController:
        def run(self, task):
            return {"status": "accepted", "summary": "done", "patch": DIFF, "checks": []}

    with DesktopServer(workspace=tmp_path) as server:
        server.controller_factory = lambda *a, **k: _AcceptedController()
        task_id = _post_json(
            server, "/api/tasks", {"goal": "task A", "files": ["a.py"], "checks": [PASS_CHECK]}
        )["task"]["id"]
        accepted = _wait_for_task(server, task_id, {"accepted"})
        applied_a = _post_json(
            server,
            "/api/apply",
            {"patch": DIFF, "files": ["a.py"], "checks": [PASS_CHECK], "task_id": task_id, "version": accepted["version"]},
        )
        assert applied_a["status"] == "applied"
        before = {t["id"]: t for t in _get_json(server, "/api/tasks")["tasks"]}[task_id]
        assert before["outcome"] == "applied" and before["stage"] == "applied"

        ghost = _post_json(
            server,
            "/api/apply",
            {"patch": DIFF_B, "files": ["a.py"], "checks": [PASS_CHECK], "task_id": "task-ghost", "version": "ghost"},
        )
        assert ghost["status"] == "rejected" and ghost["error_kind"] == "unknown_task"
        assert "Unknown task id" in ghost["error"]
        assert (tmp_path / "a.py").read_text(encoding="utf-8") == "x = 2\n"
        assert server.last_applied_task_id == task_id
        assert "task-ghost" not in {t["id"] for t in _get_json(server, "/api/tasks")["tasks"]}

        after = {t["id"]: t for t in _get_json(server, "/api/tasks")["tasks"]}[task_id]
        assert after["outcome"] == "applied" and after["stage"] == "applied"
        assert after["workspace_state"] == before["workspace_state"]

        rolled = _post_json(server, "/api/rollback", {})
        assert rolled["status"] == "rolled_back" and rolled["outcome"] == "rolled_back"
        assert (tmp_path / "a.py").read_text(encoding="utf-8") == "x = 1\n"


def test_apply_with_running_task_id_does_not_record_outcome(tmp_path):
    _git_repo(tmp_path)
    gate = threading.Event()
    marker = "ran.marker"
    marker_check = (
        f'"{sys.executable}" -c "from pathlib import Path; Path(\'{marker}\').write_text(\'1\')"'
    )

    class _BlockingController:
        def run(self, task):
            gate.wait(timeout=10)
            return {"status": "accepted", "summary": "done", "patch": DIFF, "checks": []}

    with DesktopServer(workspace=tmp_path) as server:
        server.controller_factory = lambda *a, **k: _BlockingController()
        task_id = _post_json(
            server,
            "/api/tasks",
            {"goal": "busy", "files": ["a.py"], "checks": [marker_check]},
        )["task"]["id"]
        _wait_for_task(server, task_id, {"running"})
        applied = _post_json(
            server,
            "/api/apply",
            {"patch": DIFF, "files": ["a.py"], "checks": [marker_check], "task_id": task_id, "version": "some"},
        )
        assert applied["status"] == "rejected" and applied["error_kind"] == "task_not_ready"
        assert "still running" in applied["error"]
        assert (tmp_path / "a.py").read_text(encoding="utf-8") == "x = 1\n"
        assert not (tmp_path / marker).exists()
        assert server.last_applied_task_id is None
        record = {t["id"]: t for t in _get_json(server, "/api/tasks")["tasks"]}[task_id]
        assert record["status"] == "running" and not record.get("outcome")
        gate.set()
        finished = _wait_for_task(server, task_id, {"accepted"})
        assert not finished.get("outcome")
        assert not (tmp_path / marker).exists()


def test_task_apply_rejects_substituted_inputs_policy_and_out_of_hunk_changes(tmp_path):
    _git_repo(tmp_path)
    (tmp_path / "a.py").write_text("x = 1\nkeep = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=False)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base2"],
        cwd=tmp_path,
        check=False,
    )
    marker = "check.marker"
    marker_check = (
        f'"{sys.executable}" -c "from pathlib import Path; Path(\'{marker}\').write_text(\'1\')"'
    )
    patch = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
        "@@ -1 +1 @@\n-x = 1\n+x = 2\n"
    )

    class _AcceptedController:
        def run(self, task):
            return {"status": "accepted", "summary": "done", "patch": patch, "checks": []}

    with DesktopServer(workspace=tmp_path) as server:
        server.controller_factory = lambda *a, **k: _AcceptedController()
        task_id = _post_json(
            server,
            "/api/tasks",
            {"goal": "change x", "files": ["a.py"], "checks": [marker_check]},
        )["task"]["id"]
        accepted = _wait_for_task(server, task_id, {"accepted"})
        base_body = {
            "patch": patch,
            "files": ["a.py"],
            "checks": [marker_check],
            "task_id": task_id,
            "version": accepted["version"],
        }
        cases = [
            ("files", {**base_body, "files": ["a.py", "other.py"]}, "task_version_mismatch"),
            ("checks", {**base_body, "checks": [PASS_CHECK]}, "task_version_mismatch"),
            ("patch", {**base_body, "patch": patch.replace("+x = 2", "+x = 9")}, "task_version_mismatch"),
            (
                "policy",
                {**base_body, "allow_test_edits": True, "test_files": ["tests/test_a.py"]},
                "task_policy_mismatch",
            ),
        ]
        before = (tmp_path / "a.py").read_bytes()
        for name, body, kind in cases:
            rejected = _post_json(server, "/api/apply", body)
            assert rejected["status"] == "rejected", name
            assert rejected["error_kind"] == kind, (name, rejected)
            assert (tmp_path / "a.py").read_bytes() == before, name
            assert not (tmp_path / marker).exists(), name
            assert server.last_applied_task_id is None, name
            current = {t["id"]: t for t in _get_json(server, "/api/tasks")["tasks"]}[task_id]
            assert not current.get("outcome"), name

        # Input change outside the hunk context invalidates the recorded proposal version.
        (tmp_path / "a.py").write_text("x = 1\nkeep = 2\n", encoding="utf-8")
        stale = _post_json(server, "/api/apply", base_body)
        assert stale["status"] == "rejected" and stale["error_kind"] == "stale_workspace"
        assert (tmp_path / "a.py").read_text(encoding="utf-8") == "x = 1\nkeep = 2\n"
        assert not (tmp_path / marker).exists()

        # Direct apply without task_id remains available and verified.
        direct = _post_json(
            server,
            "/api/apply",
            {"patch": patch, "files": ["a.py"], "checks": [marker_check]},
        )
        assert direct["status"] == "applied"
        assert (tmp_path / "a.py").read_text(encoding="utf-8").startswith("x = 2\n")
        assert (tmp_path / marker).exists()


def test_apply_with_task_id_requires_current_card_version_and_restart_keeps_it(tmp_path):
    _git_repo(tmp_path)
    target = tmp_path / "a.py"
    marker = "check.marker"
    marker_check = (
        f'"{sys.executable}" -c "from pathlib import Path; Path(\'{marker}\').write_text(\'1\')"'
    )

    class _AcceptedController:
        def run(self, task):
            return {"status": "accepted", "summary": "done", "patch": DIFF, "checks": []}

    with DesktopServer(workspace=tmp_path) as server:
        server.controller_factory = lambda *a, **k: _AcceptedController()
        task_id = _post_json(
            server, "/api/tasks", {"goal": "apply me", "files": ["a.py"], "checks": [marker_check]}
        )["task"]["id"]
        accepted = _wait_for_task(server, task_id, {"accepted"})
        assert {t["id"]: t for t in _get_json(server, "/api/tasks")["tasks"]}[task_id]["version"] == accepted["version"]
    first_version = accepted.get("version")
    assert isinstance(first_version, str) and first_version.strip()

    with DesktopServer(workspace=tmp_path) as server:
        card = {t["id"]: t for t in _get_json(server, "/api/tasks")["tasks"]}[task_id]
        assert card["version"] == first_version
        base_body = {
            "patch": DIFF,
            "files": ["a.py"],
            "checks": [marker_check],
            "task_id": task_id,
        }
        before = target.read_bytes()
        invalid_versions = [None, "", "   ", "stale-version"]
        for version in invalid_versions:
            body = {**base_body, "version": version}
            rejected = _post_json(server, "/api/apply", body)
            assert rejected["status"] == "rejected", version
            assert rejected["error_kind"] == "task_version_mismatch", (version, rejected)
            assert target.read_bytes() == before and not (tmp_path / marker).exists()
            current = {t["id"]: t for t in _get_json(server, "/api/tasks")["tasks"]}[task_id]
            assert not current.get("outcome") and server.last_applied_task_id is None
        missing = _post_json(server, "/api/apply", base_body)
        assert missing["status"] == "rejected"
        assert missing["error_kind"] == "task_version_mismatch"
        assert target.read_bytes() == before and not (tmp_path / marker).exists()

        applied = _post_json(server, "/api/apply", {**base_body, "version": first_version})
        assert applied["status"] == "applied"
        assert target.read_text(encoding="utf-8") == "x = 2\n"
        assert (tmp_path / marker).exists()
        recorded = {t["id"]: t for t in _get_json(server, "/api/tasks")["tasks"]}[task_id]
        assert recorded["outcome"] == "applied" and recorded["version"] == first_version

        rolled_response = _post_json(server, "/api/rollback", {})
        assert rolled_response["status"] == "rolled_back"
        assert target.read_text(encoding="utf-8") == "x = 1\n"
        rolled = {t["id"]: t for t in _get_json(server, "/api/tasks")["tasks"]}[task_id]
        assert rolled["outcome"] == "rolled_back" and rolled["version"] == first_version


def test_apply_replacement_during_apply_does_not_mark_new_card_and_keeps_rollback(
    tmp_path, monkeypatch
):
    import local_coding_agent.desktop.server._handlers as handler_module

    _git_repo(tmp_path)
    target = tmp_path / "a.py"

    class _AcceptedController:
        def run(self, task):
            return {"status": "accepted", "summary": "done", "patch": DIFF, "checks": []}

    real_mediated_apply = handler_module.mediated_apply
    with DesktopServer(workspace=tmp_path) as server:
        server.controller_factory = lambda *a, **k: _AcceptedController()
        task_id = _post_json(
            server, "/api/tasks", {"goal": "apply me", "files": ["a.py"], "checks": [PASS_CHECK]}
        )["task"]["id"]
        card = _wait_for_task(server, task_id, {"accepted"})
        old_version = card["version"]

        def replace_card_after_write(workspace, patch_str, task, **kwargs):
            result = real_mediated_apply(workspace, patch_str, task, **kwargs)
            with server.task_queue_lock:
                replacement = dict(server.get_task(task_id))
                replacement["version"] = "replacement-version"
                replacement.pop("outcome", None)
                server.save_task(replacement)
            return result

        monkeypatch.setattr(handler_module, "mediated_apply", replace_card_after_write)
        response = _post_json(
            server,
            "/api/apply",
            {
                "patch": DIFF,
                "files": ["a.py"],
                "checks": [PASS_CHECK],
                "task_id": task_id,
                "version": old_version,
            },
        )
        assert response["status"] == "applied", response
        assert response["outcome"] == "applied" and response["workspace_state"] == "original"
        assert response.get("task_update_error")
        assert target.read_text(encoding="utf-8") == "x = 2\n"
        replacement = {t["id"]: t for t in _get_json(server, "/api/tasks")["tasks"]}[task_id]
        assert replacement["version"] == "replacement-version"
        assert not replacement.get("outcome")
        assert server.last_applied_task_id is None

        rolled = _post_json(server, "/api/rollback", {})
        assert rolled["status"] == "rolled_back" and rolled["outcome"] == "rolled_back"
        assert target.read_text(encoding="utf-8") == "x = 1\n"
        after_rollback = {t["id"]: t for t in _get_json(server, "/api/tasks")["tasks"]}[task_id]
        assert after_rollback["version"] == "replacement-version"
        assert not after_rollback.get("outcome")
        assert after_rollback.get("workspace_state") != "original"


@pytest.mark.parametrize("stage", ["apply", "rollback"])
def test_apply_and_rollback_result_do_not_mark_replacement_card_across_processes(
    tmp_path, monkeypatch, stage
):
    from concurrent.futures import ThreadPoolExecutor

    import local_coding_agent.desktop.server._handlers as handler_module
    from local_coding_agent.controller._post_apply import files_snapshot

    _git_repo(tmp_path)
    (tmp_path / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
    task_id = "task-race"
    old_version = "old-version"
    with DesktopServer(workspace=tmp_path) as server:
        server._task_stop.set()
        if server._task_thread is not None:
            server._task_thread.join(timeout=2.0)
            server._task_thread = None
        server.save_task({
            "id": task_id,
            "goal": "first",
            "files": ["a.py"],
            "checks": [PASS_CHECK],
            "profile": "qwen2.5-coder",
            "status": "accepted",
            "created_at": time.time(),
            "started_at": time.time(),
            "finished_at": time.time(),
            "summary": "first",
            "patch": DIFF,
            "checks_results": [],
            "error": "",
            "version": old_version,
            "snapshot": files_snapshot(tmp_path, ["a.py"]),
        })
        body = {
            "task_id": task_id,
            "version": old_version,
            "files": ["a.py"],
            "checks": [PASS_CHECK],
            "patch": DIFF,
        }
        if stage == "rollback":
            applied = _post_json(server, "/api/apply", body)
            assert applied["status"] == "applied", applied
        entered, release = threading.Event(), threading.Event()
        real_time = handler_module.time

        class _PausedTime:
            def __getattr__(self, name):
                return getattr(real_time, name)

            def time(self):
                entered.set()
                if not release.wait(25):
                    raise TimeoutError("time barrier did not release")
                return real_time.time()

        with monkeypatch.context() as patch_ctx:
            patch_ctx.setattr(handler_module, "time", _PausedTime())
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(
                    _post_json, server, "/api/" + stage, body if stage == "apply" else {}
                )
                assert entered.wait(10)
                try:
                    _mirror_via_service_process(tmp_path, task_id, VALUE_PATCH)
                    replacement = server.get_task(task_id)
                    assert replacement is not None
                    assert replacement["version"] != old_version
                    assert replacement["files"] == ["value.py"]
                    assert not replacement.get("outcome")
                finally:
                    release.set()
                result = future.result(timeout=15)
        after = server.get_task(task_id)
        assert result.get("task_update_error"), result
        assert after["version"] == replacement["version"]
        assert after["files"] == ["value.py"]
        assert after["goal"] == "update"
        assert after["patch"] == VALUE_PATCH
        assert after.get("outcome") is None
        assert after.get("workspace_state") is None
        assert after.get("last_apply_at") is None
        assert after.get("last_rollback_at") is None
        if stage == "apply":
            assert result["status"] == "applied" and result["outcome"] == "applied"
            assert (tmp_path / "a.py").read_text(encoding="utf-8") == "x = 2\n"
            assert (tmp_path / "value.py").read_text(encoding="utf-8") == "VALUE = 1\n"
            rolled = _post_json(server, "/api/rollback", {})
            assert rolled["status"] == "rolled_back" and rolled["outcome"] == "rolled_back"
            assert (tmp_path / "a.py").read_text(encoding="utf-8") == "x = 1\n"
            assert server.get_task(task_id)["version"] == replacement["version"]
            assert server.get_task(task_id).get("outcome") is None
        else:
            assert result["status"] == "rolled_back" and result["outcome"] == "rolled_back"
            assert (tmp_path / "a.py").read_text(encoding="utf-8") == "x = 1\n"


@pytest.mark.parametrize("branch", ["result", "error"])
def test_stale_worker_completion_does_not_overwrite_replacement_card(tmp_path, branch):
    from local_coding_agent.controller import Controller

    _git_repo(tmp_path)
    (tmp_path / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
    entered, release = threading.Event(), threading.Event()

    class _BlockingModel:
        def chat(self, messages, *, tools=None, response_format=None):
            entered.set()
            if not release.wait(25):
                raise TimeoutError("release barrier did not open")
            return {
                "message": {
                    "role": "assistant",
                    "content": json.dumps({
                        "status": "candidate",
                        "summary": "desktop",
                        "patch": DIFF,
                        "checks": [],
                        "risks": [],
                    }),
                }
            }

    class _RaisingController:
        def run(self, task):
            entered.set()
            if not release.wait(25):
                raise TimeoutError("release barrier did not open")
            raise RuntimeError("old worker failed")

    with DesktopServer(workspace=tmp_path) as server:
        if branch == "error":
            server.controller_factory = lambda *a, **k: _RaisingController()
        else:
            server.controller_factory = lambda profile, ws, cancel_event=None: Controller(
                _BlockingModel(), ws, cancel_event=cancel_event
            )
        first = _post_json(
            server, "/api/tasks", {"goal": "first", "files": ["a.py"], "checks": [PASS_CHECK]}
        )["task"]
        task_id = first["id"]
        old_version = first["version"]
        assert entered.wait(8), "worker did not enter model/controller"
        _mirror_via_service_process(tmp_path, task_id, VALUE_PATCH)
        replacement = server.get_task(task_id)
        assert replacement is not None
        assert replacement["version"] != old_version
        assert replacement["files"] == ["value.py"]
        assert replacement["goal"] == "update"
        assert replacement["status"] == "accepted" and not replacement.get("outcome")
        release.set()
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline and task_id in server._task_events:
            time.sleep(0.03)
        assert task_id not in server._task_events
        final = server.get_task(task_id)
        assert final["version"] == replacement["version"]
        assert final["files"] == ["value.py"]
        assert final["goal"] == "update"
        assert final["checks"] == []
        assert final["patch"] == VALUE_PATCH
        assert final["status"] == "accepted"
        assert not final.get("outcome")
        assert final.get("error") in ("", None)
        assert (tmp_path / "a.py").read_text(encoding="utf-8") == "x = 1\n"
        assert (tmp_path / "value.py").read_text(encoding="utf-8") == "VALUE = 1\n"


def test_task_retry_reuses_checks_and_preserves_previous_diagnosis(tmp_path):
    class _FailingController:
        def run(self, task):
            return {
                "status": "failed",
                "summary": "",
                "patch": "",
                "checks": [{"command": PASS_CHECK, "passed": False, "exit_code": 1}],
                "error": {"kind": "model_error", "message": "boom"},
            }

    class _AcceptedController:
        def run(self, task):
            return {"status": "accepted", "summary": "retried", "patch": DIFF, "checks": []}

    with DesktopServer(workspace=tmp_path) as server:
        server.controller_factory = lambda *a, **k: _FailingController()
        prev_id = _post_json(
            server,
            "/api/tasks/submit",
            {"goal": "fix a.py", "files": ["a.py"], "checks": [PASS_CHECK], "profile": "qwen2.5-coder"},
        )["task"]["id"]
        previous = _wait_for_task(server, prev_id, {"failed"})
        assert previous["error"] == {"kind": "model_error", "message": "boom"}

        server.controller_factory = lambda *a, **k: _AcceptedController()
        out = _post_json(
            server,
            "/api/tasks/retry",
            {"id": prev_id, "files": ["a.py", "b.py"], "profile": "qwen3-8b-llama"},
        )
        assert out["status"] == "queued" and out["retry_of"] == prev_id
        retried = out["task"]
        assert retried["id"] != prev_id
        assert retried["goal"] == "fix a.py"
        assert retried["checks"] == [PASS_CHECK]  # saved check reused
        assert retried["files"] == ["a.py", "b.py"]
        assert retried["profile"] == "qwen3-8b-llama"
        assert retried["backend"] == "llama_server"

        finished = _wait_for_task(server, retried["id"], {"accepted"})
        diagnosis = finished["previous_attempt"]
        assert finished["retry_of"] == prev_id
        assert diagnosis["id"] == prev_id
        assert diagnosis["status"] == "failed"
        assert diagnosis["error"] == {"kind": "model_error", "message": "boom"}
        assert diagnosis["checks"] == [PASS_CHECK]
        assert diagnosis["checks_results"][0]["passed"] is False
        assert diagnosis["profile"] == "qwen2.5-coder"
        assert diagnosis["started_at"] is not None
        assert diagnosis["outcome"] is None and diagnosis["freshness"] is None

        original = {t["id"]: t for t in _get_json(server, "/api/tasks")["tasks"]}[prev_id]
        assert original["status"] == "failed"
        assert original["error"] == {"kind": "model_error", "message": "boom"}
        assert "retry_of" not in original

        # `scope` alias works and caller-supplied `checks` are ignored in favor of saved checks.
        scoped = _post_json(
            server,
            "/tasks/retry",
            {"id": prev_id, "scope": ["c.py"], "checks": ["caller-supplied"]},
        )
        assert scoped["status"] == "queued"
        assert scoped["task"]["files"] == ["c.py"]
        assert scoped["task"]["checks"] == [PASS_CHECK]
        assert scoped["task"]["profile"] == "qwen2.5-coder"
        _wait_for_task(server, scoped["task"]["id"], {"accepted"})

        # Omitting files/profile keeps the previous scope and profile; checks stay saved.
        again = _post_json(server, "/api/tasks/retry", {"id": prev_id})
        assert again["status"] == "queued"
        assert again["task"]["files"] == ["a.py"]
        assert again["task"]["profile"] == "qwen2.5-coder"
        assert again["task"]["checks"] == [PASS_CHECK]
        _wait_for_task(server, again["task"]["id"], {"accepted"})

        bad = _post_json(server, "/api/tasks/retry", {"id": "task-missing"})
        assert bad["status"] == "failed" and "Unknown task id" in bad["error"]
        bad_files = _post_json(server, "/api/tasks/retry", {"id": prev_id, "files": [""]})
        assert bad_files["status"] == "failed" and "files" in bad_files["error"]
        bad_profile = _post_json(server, "/api/tasks/retry", {"id": prev_id, "profile": 123})
        assert bad_profile["status"] == "failed" and "profile" in bad_profile["error"]


def test_legacy_task_record_without_new_fields_lists_and_retries(tmp_path):
    class _AcceptedController:
        def run(self, task):
            return {"status": "accepted", "summary": "retried legacy", "patch": DIFF, "checks": []}

    with DesktopServer(workspace=tmp_path) as server:
        legacy = {
            "id": "legacy-1",
            "goal": "old task",
            "files": ["a.py"],
            "checks": [PASS_CHECK],
            "profile": "qwen2.5-coder",
            "status": "failed",
            "created_at": time.time(),
            "started_at": time.time(),
            "finished_at": time.time(),
            "summary": "old summary",
            "patch": "",
            "checks_results": [{"command": PASS_CHECK, "passed": False, "exit_code": 1}],
            "error": "old error",
        }
        with server.task_queue_lock:
            server.save_task(legacy)
        listed = {t["id"]: t for t in _get_json(server, "/api/tasks")["tasks"]}["legacy-1"]
        assert listed["stage"] == "failed" and listed["slot"] == "released"
        assert listed["cancelling"] is False
        assert listed.get("backend") is None  # missing field stays unknown, not fabricated

        server.controller_factory = lambda *a, **k: _AcceptedController()
        out = _post_json(server, "/tasks/retry", {"id": "legacy-1"})
        assert out["status"] == "queued"
        completed = _wait_for_task(server, out["task"]["id"], {"accepted"})
        assert completed["checks"] == [PASS_CHECK]
        diagnosis = completed["previous_attempt"]
        assert diagnosis["error"] == "old error"
        assert diagnosis["checks_results"][0]["passed"] is False
        assert diagnosis["profile"] == "qwen2.5-coder"
        assert diagnosis["started_at"] is not None


def test_task_retry_rejects_active_task(tmp_path):
    gate = threading.Event()

    class _BlockingController:
        def run(self, task):
            gate.wait(timeout=10)
            return {"status": "accepted", "summary": "ok", "patch": DIFF, "checks": []}

    with DesktopServer(workspace=tmp_path) as server:
        server.controller_factory = lambda *a, **k: _BlockingController()
        task_id = _post_json(server, "/api/tasks", {"goal": "busy", "files": ["a.py"]})["task"]["id"]
        _wait_for_task(server, task_id, {"running"})
        out = _post_json(server, "/api/tasks/retry", {"id": task_id})
        assert out["status"] == "failed" and "still running" in out["error"]
        gate.set()
        _wait_for_task(server, task_id, {"accepted"})


def test_task_final_status_and_cancel_event_are_decided_under_queue_lock(monkeypatch, tmp_path):
    """The worker checks cancel_event while holding task_queue_lock, closing the cancel/finish race."""
    import local_coding_agent.desktop.server._server as server_module

    with DesktopServer(workspace=tmp_path) as server:
        server._task_stop.set()
        if server._task_thread is not None:
            server._task_thread.join(timeout=2.0)
            server._task_thread = None
        record = {
            "id": "task-race",
            "goal": "race",
            "files": ["a.py"],
            "checks": [],
            "profile": "qwen2.5-coder",
            "status": "queued",
            "created_at": time.time(),
            "started_at": None,
            "finished_at": None,
            "summary": "",
            "patch": "",
            "checks_results": [],
            "error": "",
        }
        with server.task_queue_lock:
            server.save_task(record)

        class _Controller:
            def run(self, task):
                return {"status": "accepted", "summary": "ok", "patch": DIFF, "checks": []}

        server.controller_factory = lambda *a, **k: _Controller()
        original_event = threading.Event
        probe: dict[str, bool | None] = {}

        class _ObservedEvent(original_event):
            def is_set(self):
                result: dict[str, bool] = {}

                def check_lock():
                    got = server.task_queue_lock.acquire(blocking=False)
                    result["free"] = got
                    if got:
                        server.task_queue_lock.release()

                checker = threading.Thread(target=check_lock)
                checker.start()
                checker.join(timeout=2.0)
                probe["lock_free_during_is_set"] = result.get("free")
                return super().is_set()

        monkeypatch.setattr(server_module, "_make_cancel_event", lambda: _ObservedEvent())
        server._execute_task(server.get_task("task-race"))

        assert probe.get("lock_free_during_is_set") is False
        assert server.get_task("task-race")["status"] == "accepted"


def test_delegated_task_ui_exposes_observations_retry_form_and_diagnosis():
    from local_coding_agent.desktop.client_js import DESKTOP_CLIENT_JS
    from local_coding_agent.desktop.ui import render_desktop_html

    html = render_desktop_html()
    for element_id in (
        "taskQueueSummary",
        "taskQueueRetryNote",
        "btnCancelTaskRetry",
        "delegatedStage",
        "delegatedBackend",
        "delegatedQueue",
        "delegatedOutcome",
        "delegatedPrevious",
    ):
        assert f'id="{element_id}"' in html, element_id
    for label_for in ("taskQueueGoal", "taskQueueChecks"):
        assert f'<label class="label" for="{label_for}">' in html, label_for
    for needle in (
        "/api/tasks/retry",
        "startRetryTask",
        "cancelTaskRetry",
        "previous_attempt",
        "cancel_mode",
        "awaiting verification",
        "Backend slot held",
        "handleTaskQueueClick",
        "data-task-select",
    ):
        assert needle in DESKTOP_CLIENT_JS, needle

    if shutil.which("node") is None:
        pytest.skip("Node.js is not installed; desktop client JS tests need `node`")
    xss_id = 'x" onmouseover="alert(1)\' onclick=\'alert(2)'
    script = f"""
    const mk = () => ({{
      value: '', textContent: '', innerHTML: '', readOnly: false, disabled: false,
      dataset: {{}}, style: {{}}, classes: new Set(),
      classList: {{
        add(c) {{ this._el.classes.add(c); }},
        remove(c) {{ this._el.classes.delete(c); }},
        toggle(c, f) {{ (f === undefined ? !this._el.classes.has(c) : f) ? this._el.classes.add(c) : this._el.classes.delete(c); }},
        contains(c) {{ return this._el.classes.has(c); }}
      }},
      focus() {{}}, addEventListener() {{}}, setAttribute() {{}}, getAttribute() {{ return ''; }},
      querySelectorAll() {{ return []; }}, querySelector() {{ return null; }}
    }});
    const make = extra => {{
      const base = mk();
      base.classList._el = base;
      return Object.assign(base, extra || {{}});
    }};
    const elements = {{
      taskQueueGoal: make(), taskQueueFiles: make(), taskQueueChecks: make(), taskQueueProfile: make(),
      taskQueueRetryNote: make(), btnSubmitTask: make({{ textContent: 'Queue task' }}),
      btnCancelTaskRetry: make(), taskQueueList: make(), taskQueueSummary: make(),
      taskQueueAllowTestEdits: make({{ checked: false }}),
      delegatedBadgeCount: make(), toast: make(), toastText: make(),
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
      createElement: () => dummy,
      querySelector: () => dummy,
      querySelectorAll: () => [],
      addEventListener: () => {{}},
    }};
    const setInterval = () => {{}};
    let applyReply = null;
    let rollbackReply = null;
    const fetchCalls = [];
    const fetch = async (url, options = {{}}) => {{
      fetchCalls.push({{ url: String(url), body: options.body ? JSON.parse(options.body) : null }});
      const path = String(url);
      if (path === '/api/sessions') return {{ ok: true, json: async () => ({{ sessions: [] }}) }};
      if (path === '/api/tasks/retry') return {{ ok: true, json: async () => ({{ status: 'queued', task: {{ id: 'task-new' }} }}) }};
      if (path === '/api/tasks') return {{ ok: true, json: async () => ({{ tasks: [], queue: {{ running: null, queued: [], slot: 'free' }} }}) }};
      if (path === '/api/apply') return {{ ok: true, json: async () => (applyReply || {{ ok: true, checks: [] }}) }};
      if (path === '/api/rollback') return {{ ok: true, json: async () => (rollbackReply || {{ status: 'rolled_back', restored: [], outcome: 'rolled_back', workspace_state: 'original' }}) }};
      return {{ ok: true, json: async () => ({{ ok: true, checks: [] }}) }};
    }};

    {DESKTOP_CLIENT_JS}

    (async () => {{
      await new Promise(resolve => setTimeout(resolve, 0));
      const failedTask = {{
        id: 'task-prev', goal: 'fix a.py', files: ['a.py'], checks: ['python -c pass'],
        profile: 'qwen2.5-coder', backend: 'ollama', status: 'failed', error: 'boom',
        checks_results: [{{ command: 'python -c pass', passed: false, exit_code: 1 }}],
        previous_attempt: {{ id: 'task-origin', status: 'rejected', error: 'old diagnosis',
          profile: 'qwen2.5-coder',
          checks_results: [{{ command: 'python -c pass', passed: false, exit_code: 1 }}] }},
      }};
      const awaitingTask = {{
        id: 'task-await', goal: 'await checks', files: ['a.py'], checks: ['pytest'],
        profile: 'qwen2.5-coder', backend: 'ollama', status: 'accepted', slot: 'released',
        stage: 'awaiting_verification',
        patch: '--- a/a.py\\n+++ b/a.py\\n@@ -1 +1 @@\\n-x\\n+y\\n',
      }};
      const acceptedTask = {{
        id: 'task-done', goal: 'add y', files: ['a.py'], checks: ['pytest'], profile: 'qwen3-8b-llama',
        backend: 'llama_server', status: 'accepted', patch: '--- a/a.py\\n+++ b/a.py\\n@@ -1 +1 @@\\n-x\\n+y\\n',
        stage: 'applied', slot: 'released', outcome: 'applied', freshness: 'current',
        test_edits: true, test_files: ['tests/test_a.py'], redacted_secrets: 3,
      }};
      const cancellingTask = {{
        id: 'task-cancel', goal: 'stop me', files: ['a.py'], checks: [], profile: 'qwen2.5-coder',
        backend: 'ollama', status: 'running', stage: 'cancelling', slot: 'held', cancelling: true,
        started_at: 1,
      }};
      const maskedTask = {{
        id: 'task-masked', goal: 'masked patch', files: ['a.py'], checks: ['pytest'],
        profile: 'qwen2.5-coder', status: 'accepted', slot: 'released', stage: 'awaiting_verification',
        patch_masked: true, patch: '--- a/a.py\\n+++ b/a.py\\n@@ -1 +1 @@\\n-x\\n+[REDACTED]\\n',
      }};
      const redactedChecksTask = {{
        id: 'task-redacted-checks', goal: 'masked command', files: ['a.py'], checks: ['API_KEY=[REDACTED]'],
        profile: 'qwen2.5-coder', status: 'accepted', slot: 'released', stage: 'awaiting_verification',
        checks_redacted: true, patch: '--- a/a.py\\n+++ b/a.py\\n@@ -1 +1 @@\\n-x\\n+y\\n',
      }};
      const xssTask = {{
        id: {json.dumps(xss_id)}, goal: 'xss', files: ['a.py'], checks: [], profile: 'qwen2.5-coder',
        status: 'failed', error: 'nope',
      }};
      TASKS = [failedTask, awaitingTask, acceptedTask, cancellingTask, maskedTask, redactedChecksTask, xssTask];
      TASK_QUEUE = {{ running: 'task-cancel', queued: [], slot: 'held' }};
      renderTaskQueue();
      const listHtml = elements.taskQueueList.innerHTML;
      TASKS = [maskedTask, redactedChecksTask];
      await applyQueuedTask('task-masked');
      const maskedToast = elements.toastText.textContent;
      await applyQueuedTask('task-redacted-checks');
      const redactedToast = elements.toastText.textContent;
      const guardedApplies = fetchCalls.filter(c => c.url === '/api/apply').length;

      const versionCard = {{
        id: 'task-ver', goal: 'versioned apply', files: ['a.py'], checks: ['python -c pass'],
        profile: 'qwen2.5-coder', status: 'accepted', version: 'v1-seen',
        patch: '--- a/a.py\\n+++ b/a.py\\n@@ -1 +1 @@\\n-x\\n+y\\n',
      }};
      TASKS = [versionCard];
      let refreshedDuringDialog = false;
      askDialog = async () => {{
        TASKS = [{{ ...versionCard, version: 'v2-new', patch: '--- a/a.py\\n+++ b/a.py\\n@@ -1 +1 @@\\n-x\\n+z\\n' }}];
        refreshedDuringDialog = true;
        return true;
      }};
      await applyQueuedTask('task-ver');
      const versionApply = fetchCalls.filter(c => c.url === '/api/apply').pop();
      const noVersionCard = {{ ...versionCard, id: 'task-no-ver', version: '' }};
      TASKS = [noVersionCard];
      renderTaskQueue();
      const noVersionHtml = elements.taskQueueList.innerHTML;
      const appliesBeforeNoVersion = fetchCalls.filter(c => c.url === '/api/apply').length;
      await applyQueuedTask('task-no-ver');
      const noVersionToast = elements.toastText.textContent;
      const appliesAfterNoVersion = fetchCalls.filter(c => c.url === '/api/apply').length;

      applyReply = {{
        status: 'applied', outcome: 'applied', workspace_state: 'original',
        task_update_error: 'Task task-replaced changed while apply was running; outcome not recorded',
      }};
      const replacedTask = {{
        id: 'task-replaced', goal: 'replaced card', files: ['a.py'], checks: ['python -c pass'],
        profile: 'qwen2.5-coder', status: 'accepted', version: 'v-replacement',
        patch: '--- a/a.py\\n+++ b/a.py\\n@@ -1 +1 @@\\n-x\\n+y\\n',
      }};
      TASKS = [replacedTask];
      askDialog = async () => true;
      await applyQueuedTask('task-replaced');
      const replacedApplyToast = elements.toastText.textContent;
      const replacedApplyOutcome = replacedTask.outcome || '';
      const replacedApplyWorkspace = replacedTask.workspace_state || '';
      rollbackReply = {{
        status: 'rolled_back', restored: ['a.py'], session_id: null, outcome: 'rolled_back',
        workspace_state: 'original',
      }};
      await rollbackQueuedTask();
      const replacedRollbackToast = elements.toastText.textContent;
      const replacedRollbackOutcome = replacedTask.outcome || '';
      const replacedRollbackWorkspace = replacedTask.workspace_state || '';
      applyReply = null;
      rollbackReply = null;
      askDialog = async () => true;

      const retryTask = {{
        id: 'task-prev', goal: 'fix a.py', files: ['a.py'], checks: ['python -c pass'],
        profile: 'qwen2.5-coder', status: 'failed', error: 'boom',
        allow_test_edits: true, test_files_policy: ['tests/test_retry.py'],
        checks_results: [{{ command: 'python -c pass', passed: false, exit_code: 1 }}],
      }};
      TASKS = [retryTask];
      handleTaskQueueClick({{
        target: {{ closest: sel => sel === '[data-task-action]'
          ? {{ dataset: {{ taskAction: 'retry', taskId: 'task-prev' }} }} : null }},
        stopPropagation() {{}},
      }});
      const form = {{
        goal: elements.taskQueueGoal.value,
        goalReadOnly: elements.taskQueueGoal.readOnly,
        checks: elements.taskQueueChecks.value,
        checksReadOnly: elements.taskQueueChecks.readOnly,
        files: elements.taskQueueFiles.value,
        profile: elements.taskQueueProfile.value,
        button: elements.btnSubmitTask.textContent,
        note: elements.taskQueueRetryNote.textContent,
        noteHidden: elements.taskQueueRetryNote.classes.has('hidden'),
        allowTestEdits: elements.taskQueueAllowTestEdits.checked,
      }};
      elements.taskQueueFiles.value = 'a.py, b.py';
      elements.taskQueueProfile.value = 'qwen3-8b-llama';
      await submitQueuedTask({{ preventDefault() {{}} }});
      const retryCall = fetchCalls.filter(c => c.url === '/api/tasks/retry').pop();
      const reset = {{
        button: elements.btnSubmitTask.textContent,
        goalReadOnly: elements.taskQueueGoal.readOnly,
        checksReadOnly: elements.taskQueueChecks.readOnly,
        noteHidden: elements.taskQueueRetryNote.classes.has('hidden'),
        allowTestEdits: elements.taskQueueAllowTestEdits.checked,
      }};

      await new Promise(resolve => setTimeout(resolve, 0));  // let submitQueuedTask's pollTasks settle
      askDialog = async () => true;
      rollbackAvailable = true;
      lastAppliedId = 'task-done';
      const rollbackTask = {{ id: 'task-done', status: 'accepted', outcome: 'applied', workspace_state: 'modified',
        patch: '--- a/a.py\\n+++ b/a.py\\n@@ -1 +1 @@\\n-x\\n+y\\n', files: ['a.py'], checks: ['pytest'] }};
      TASKS = [rollbackTask];
      await rollbackQueuedTask();
      const emptyRollback = {{
        outcome: rollbackTask.outcome,
        workspace_state: rollbackTask.workspace_state,
      }};

      console.log(JSON.stringify({{
        listHtml, form, retryCall, reset, emptyRollback, maskedToast, redactedToast, guardedApplies,
        versionApply, refreshedDuringDialog, noVersionHtml, noVersionToast,
        appliesBeforeNoVersion, appliesAfterNoVersion,
        replacedApplyToast, replacedApplyOutcome, replacedApplyWorkspace,
        replacedRollbackToast, replacedRollbackOutcome, replacedRollbackWorkspace,
        observation: taskObservationText(acceptedTask),
        previous: previousAttemptHtml({{ previous_attempt: {{ id: 'task-prev', status: 'failed', error: 'boom', profile: 'qwen2.5-coder', checks_results: [{{ command: 'pytest', passed: false, exit_code: 1 }}] }} }}),
      }}));
      clearTimeout(toastTimer);
    }})();
    """
    completed = subprocess.run(
        ["node", "-"], input=script, capture_output=True, text=True, encoding="utf-8"
    )
    assert completed.returncode == 0, completed.stderr
    out = json.loads(completed.stdout)
    html_list = out["listHtml"]
    assert "Retry of task-origin" in html_list and "old diagnosis" in html_list
    assert "Retry</button>" in html_list
    assert "awaiting verification" in html_list
    assert "Applied (checks passed)" in html_list
    assert "backend llama_server" in html_list and "outcome applied" in html_list and "freshness current" in html_list
    assert "test edits: tests/test_a.py" in html_list and "redacted secrets 3" in html_list
    assert 'aria-label="Retry task task-done"' in html_list
    assert 'data-task-action="cancel" data-task-id="task-cancel" class="btn" disabled>Cancelling…' in html_list
    assert "Patch is masked in storage; the exact original is unavailable." in html_list
    assert "Checks are redacted; masked commands cannot be executed." in html_list
    assert 'data-task-action="apply" data-task-id="task-masked" class="btn btn--pass" disabled' in html_list
    assert 'data-task-action="apply" data-task-id="task-redacted-checks" class="btn btn--pass" disabled' in html_list
    assert out["guardedApplies"] == 0
    assert "patch is masked" in out["maskedToast"].lower()
    assert "checks are redacted" in out["redactedToast"].lower()
    assert out["refreshedDuringDialog"] is True
    assert out["versionApply"]["body"]["task_id"] == "task-ver"
    assert out["versionApply"]["body"]["version"] == "v1-seen"
    assert out["versionApply"]["body"]["patch"] == (
        "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+y\n"
    )
    assert out["appliesAfterNoVersion"] == out["appliesBeforeNoVersion"]
    assert "proposal version is unavailable" in out["noVersionHtml"].lower()
    assert "proposal version is unavailable" in out["noVersionToast"].lower()
    assert out["replacedApplyOutcome"] == "" and out["replacedApplyWorkspace"] == ""
    assert "not updated" in out["replacedApplyToast"].lower()
    assert "verified" not in out["replacedApplyToast"].lower()
    assert out["replacedRollbackOutcome"] == "" and out["replacedRollbackWorkspace"] == ""
    assert "restored 1 file" in out["replacedRollbackToast"].lower()
    assert "not updated" in out["replacedRollbackToast"].lower()
    assert "verified" not in out["replacedRollbackToast"].lower()
    tags = re.findall(r"<[^>]+>", html_list)
    assert not any(re.search(r"""\son(?:click|mouseover|onerror)\s*=\s*["']""", tag) for tag in tags)
    expected_attr = xss_id.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;").replace("'", "&#39;")
    assert f'data-task-select="{expected_attr}"' in html_list
    assert f'data-task-id="{expected_attr}"' in html_list
    assert out["form"]["goal"] == "fix a.py" and out["form"]["goalReadOnly"] is True
    assert out["form"]["checks"] == "python -c pass" and out["form"]["checksReadOnly"] is True
    assert out["form"]["button"] == "Retry task"
    assert out["form"]["noteHidden"] is False and "boom" in out["form"]["note"]
    assert out["form"]["allowTestEdits"] is True
    assert out["retryCall"]["body"] == {
        "id": "task-prev",
        "files": ["a.py", "b.py"],
        "profile": "qwen3-8b-llama",
        "allow_test_edits": True,
    }
    assert out["reset"]["button"] == "Queue task" and out["reset"]["noteHidden"] is True
    assert out["reset"]["allowTestEdits"] is False
    assert out["emptyRollback"] == {"outcome": "applied", "workspace_state": "modified"}
    assert "Applied (checks passed)" in out["observation"]
    assert "backend llama_server (qwen3-8b-llama)" in out["observation"]
    assert "outcome applied" in out["observation"] and "freshness current" in out["observation"]
    assert "test edits: tests/test_a.py" in out["observation"] and "redacted secrets 3" in out["observation"]
    assert "Retry of task-prev" in out["previous"] and "pytest: failed exit 1" in out["previous"]
    assert "profile qwen2.5-coder" in out["previous"]
