"""S57/S58: observable delegated task stages, slot/cancel split and retry with diagnosis."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
import time
import urllib.request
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
DIFF_B = (
    "diff --git a/a.py b/a.py\n"
    "--- a/a.py\n"
    "+++ b/a.py\n"
    "@@ -1 +1 @@\n"
    "-x = 2\n"
    "+x = 3\n"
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
            {"patch": DIFF, "files": ["a.py"], "checks": [PASS_CHECK], "task_id": task_id},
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

        # Stored freshness is surfaced as observed, never invented.
        with server.task_queue_lock:
            server.update_task(task_id, freshness="stale")
        listed = {t["id"]: t for t in _get_json(server, "/api/tasks")["tasks"]}[task_id]
        assert listed["freshness"] == "stale"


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
        _wait_for_task(server, task_id, {"accepted"})

        applied_a = _post_json(
            server,
            "/api/apply",
            {"patch": DIFF, "files": ["a.py"], "checks": [PASS_CHECK], "task_id": task_id},
        )
        assert applied_a["status"] == "applied"
        before = {t["id"]: t for t in _get_json(server, "/api/tasks")["tasks"]}[task_id]
        assert before["outcome"] == "applied" and before["stage"] == "applied"

        ghost = _post_json(
            server,
            "/api/apply",
            {"patch": DIFF_B, "files": ["a.py"], "checks": [PASS_CHECK], "task_id": "task-ghost"},
        )
        assert ghost["status"] == "applied"
        assert "Unknown task id" in ghost["task_update_error"]
        assert server.last_applied_task_id is None

        rolled = _post_json(server, "/api/rollback", {})
        assert rolled["status"] == "rolled_back" and rolled["outcome"] == "rolled_back"
        assert (tmp_path / "a.py").read_text(encoding="utf-8") == "x = 2\n"

        after = {t["id"]: t for t in _get_json(server, "/api/tasks")["tasks"]}[task_id]
        assert after["outcome"] == "applied" and after["stage"] == "applied"
        assert after["workspace_state"] == before["workspace_state"]


def test_apply_with_running_task_id_does_not_record_outcome(tmp_path):
    _git_repo(tmp_path)
    gate = threading.Event()

    class _BlockingController:
        def run(self, task):
            gate.wait(timeout=10)
            return {"status": "accepted", "summary": "done", "patch": DIFF, "checks": []}

    with DesktopServer(workspace=tmp_path) as server:
        server.controller_factory = lambda *a, **k: _BlockingController()
        task_id = _post_json(server, "/api/tasks", {"goal": "busy", "files": ["a.py"]})["task"]["id"]
        _wait_for_task(server, task_id, {"running"})
        applied = _post_json(
            server,
            "/api/apply",
            {"patch": DIFF, "files": ["a.py"], "checks": [PASS_CHECK], "task_id": task_id},
        )
        assert applied["status"] == "applied"
        assert "still running" in applied["task_update_error"]
        assert server.last_applied_task_id is None
        record = {t["id"]: t for t in _get_json(server, "/api/tasks")["tasks"]}[task_id]
        assert not record.get("outcome")
        gate.set()
        finished = _wait_for_task(server, task_id, {"accepted"})
        assert not finished.get("outcome")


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
    const fetchCalls = [];
    const fetch = async (url, options = {{}}) => {{
      fetchCalls.push({{ url: String(url), body: options.body ? JSON.parse(options.body) : null }});
      const path = String(url);
      if (path === '/api/sessions') return {{ ok: true, json: async () => ({{ sessions: [] }}) }};
      if (path === '/api/tasks/retry') return {{ ok: true, json: async () => ({{ status: 'queued', task: {{ id: 'task-new' }} }}) }};
      if (path === '/api/tasks') return {{ ok: true, json: async () => ({{ tasks: [], queue: {{ running: null, queued: [], slot: 'free' }} }}) }};
      if (path === '/api/rollback') return {{ ok: true, json: async () => ({{ status: 'rolled_back', restored: [], outcome: 'rolled_back', workspace_state: 'original' }}) }};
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
      const xssTask = {{
        id: {json.dumps(xss_id)}, goal: 'xss', files: ['a.py'], checks: [], profile: 'qwen2.5-coder',
        status: 'failed', error: 'nope',
      }};
      TASKS = [failedTask, awaitingTask, acceptedTask, cancellingTask, xssTask];
      TASK_QUEUE = {{ running: 'task-cancel', queued: [], slot: 'held' }};
      renderTaskQueue();
      const listHtml = elements.taskQueueList.innerHTML;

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
        listHtml, form, retryCall, reset, emptyRollback,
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
