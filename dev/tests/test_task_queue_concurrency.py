"""Cross-process task queue writers must serialize the whole read-modify-write."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from local_coding_agent.desktop.server import DesktopServer

ROOT = Path(__file__).resolve().parents[2]

_WORKER_SCRIPT = textwrap.dedent(
    """
    import json
    import sys
    import time
    from pathlib import Path

    workspace = Path(sys.argv[1]).resolve()
    mode = sys.argv[2]
    options = json.loads(sys.argv[3])
    started = Path(sys.argv[4])
    waiting = Path(sys.argv[5])
    release = Path(sys.argv[6])

    original_write = Path.write_text

    def wait_release():
        deadline = time.monotonic() + 25
        while not release.exists():
            if time.monotonic() > deadline:
                raise TimeoutError("release barrier did not open")
            time.sleep(0.01)

    paused_state = {"done": False}

    def pause_once_on_queue_write(self, *args, **kwargs):
        if (
            options.get("pause")
            and not paused_state["done"]
            and ".local_agent_tasks.json" in self.name
        ):
            paused_state["done"] = True
            original_write(waiting, "waiting", encoding="utf-8")
            wait_release()
        return original_write(self, *args, **kwargs)

    if mode in ("desktop_save", "desktop_update"):
        from local_coding_agent.desktop.server._server import DesktopServer

        original_write(started, "started", encoding="utf-8")
        server = DesktopServer(workspace=workspace)
        try:
            if options.get("pause"):
                Path.write_text = pause_once_on_queue_write
            if mode == "desktop_save":
                server.save_task(options["record"])
            else:
                updated = server.update_task(options["id"], **options["fields"])
                if updated is None:
                    raise RuntimeError("update target was not found")
        finally:
            try:
                server._httpd.server_close()
            except Exception:
                pass
    elif mode == "service_delegate":
        from local_coding_agent.service import DelegationRequest, DelegationService
        from local_coding_agent.task import TaskEnvelope

        patch = options["patch"]

        class Model:
            def chat(self, messages, *, tools=None, response_format=None):
                if options.get("lock_free_flag"):
                    from local_coding_agent.task_queue_store import task_queue_lock

                    with task_queue_lock(workspace / ".local_agent_tasks.json", timeout=0.5):
                        original_write(Path(options["lock_free_flag"]), "free", encoding="utf-8")
                return {
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(
                            {
                                "status": "candidate",
                                "summary": "update",
                                "patch": patch,
                                "checks": [],
                                "risks": [],
                            }
                        ),
                    }
                }

        original_write(started, "started", encoding="utf-8")
        service = DelegationService(
            {"fixture": workspace}, model_factory=lambda profile: Model()
        )
        if options.get("pause"):
            Path.write_text = pause_once_on_queue_write
        result = service.delegate(
            "caller",
            DelegationRequest(
                request_id=options["request_id"],
                workspace_ref="fixture",
                model_profile="qwen2.5-1.5b",
                task=TaskEnvelope(
                    id=options["request_id"], goal="update", files=("value.py",)
                ),
            ),
        )
        if result.get("status") != "accepted":
            raise RuntimeError(f"delegate did not accept: {result}")
    else:
        raise SystemExit(f"unknown mode {mode}")
    """
)

_PATCH = (
    "diff --git a/value.py b/value.py\n"
    "--- a/value.py\n"
    "+++ b/value.py\n"
    "@@ -1 +1 @@\n"
    "-VALUE = 1\n"
    "+VALUE = 2\n"
)


def _write_worker(tmp_path: Path) -> Path:
    script = tmp_path / "queue_worker.py"
    script.write_text(_WORKER_SCRIPT, encoding="utf-8")
    return script


def _worker_env() -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(ROOT) + ((os.pathsep + existing) if existing else "")
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _seed_queue(workspace: Path, records: list[dict]) -> None:
    server = DesktopServer(workspace=workspace)
    try:
        for record in reversed(records):
            server.save_task(record)
    finally:
        server._httpd.server_close()


def _wait_for_file(path: Path, proc: subprocess.Popen[str], timeout: float = 12.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        if proc.poll() is not None:
            out, err = proc.communicate(timeout=2)
            raise AssertionError(
                f"worker exited early ({proc.returncode}) before {path.name}: {out} {err}"
            )
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for worker signal {path.name}")


def _communicate(proc: subprocess.Popen[str], timeout: float = 20.0) -> tuple[int, str, str]:
    if proc.poll() is None:
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
            raise AssertionError(f"worker timed out: {out} {err}")
    else:
        out, err = proc.communicate()
    return proc.returncode or 0, out, err


def _run_paused_pair(
    tmp_path: Path,
    workspace: Path,
    first_mode: str,
    first_args: dict,
    second_mode: str,
    second_args: dict,
) -> None:
    script = _write_worker(tmp_path)
    barrier_dir = tmp_path / "barriers"
    barrier_dir.mkdir()
    paths = {}
    for name in ("first", "second"):
        paths[name] = {
            "started": barrier_dir / f"{name}.started",
            "waiting": barrier_dir / f"{name}.waiting",
            "release": barrier_dir / f"{name}.release",
        }
    runner_cwd = tmp_path / "cwd"
    runner_cwd.mkdir()
    env = _worker_env()

    def start(name: str, mode: str, args: dict) -> subprocess.Popen[str]:
        signals = paths[name]
        return subprocess.Popen(
            [
                sys.executable,
                str(script),
                str(workspace),
                mode,
                json.dumps(args),
                str(signals["started"]),
                str(signals["waiting"]),
                str(signals["release"]),
            ],
            cwd=str(runner_cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )

    procs: list[subprocess.Popen[str]] = []
    try:
        first = start("first", first_mode, {**first_args, "pause": True})
        procs.append(first)
        _wait_for_file(paths["first"]["waiting"], first)

        second = start("second", second_mode, {**second_args, "pause": False})
        procs.append(second)
        _wait_for_file(paths["second"]["started"], second)
        # Let a lockless second writer finish the race while the first is paused.
        deadline = time.monotonic() + 0.45
        while time.monotonic() < deadline and second.poll() is None:
            time.sleep(0.02)

        paths["first"]["release"].write_text("go", encoding="utf-8")
        for name, proc in (("first", first), ("second", second)):
            code, out, err = _communicate(proc)
            assert code == 0, f"{name} failed ({code}): {out} {err}"
    finally:
        for signals in paths.values():
            try:
                signals["release"].write_text("go", encoding="utf-8")
            except OSError:
                pass
        for proc in procs:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
            try:
                proc.communicate(timeout=2)
            except Exception:
                pass


def _existing_record() -> dict:
    return {
        "id": "existing",
        "goal": "existing api_key=existing-secret-value",
        "files": ["value.py"],
        "checks": [],
        "profile": "qwen2.5-coder",
        "status": "accepted",
        "created_at": 1.0,
        "started_at": 1.0,
        "finished_at": 2.0,
        "summary": "old summary",
        "patch": "old patch",
        "checks_results": [],
        "error": "",
        "outcome": "applied",
        "workspace_state": "modified",
        "snapshot": {"value.py": "seed-digest"},
        "custom_field": "keep-me",
        "version": "existing-version",
    }


def _desktop_record() -> dict:
    return {
        "id": "desktop-new",
        "goal": "desktop api_key=desktop-secret-value",
        "files": ["value.py"],
        "checks": [],
        "profile": "qwen2.5-coder",
        "status": "accepted",
        "created_at": 3.0,
        "started_at": 3.0,
        "finished_at": 4.0,
        "summary": "desktop summary",
        "patch": "desktop patch",
        "checks_results": [],
        "error": "",
        "version": "desktop-version",
    }


@pytest.mark.parametrize("first_kind", ["desktop", "service"])
def test_concurrent_desktop_and_service_writers_keep_both_records(tmp_path, first_kind):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
    _seed_queue(workspace, [_existing_record()])
    desktop_args = {"record": _desktop_record()}
    service_args = {"request_id": "mirror-new", "patch": _PATCH}
    if first_kind == "desktop":
        first_mode, first_args, second_mode, second_args = (
            "desktop_save",
            desktop_args,
            "service_delegate",
            service_args,
        )
        first_id, second_id = "desktop-new", "mirror-new"
    else:
        first_mode, first_args, second_mode, second_args = (
            "service_delegate",
            service_args,
            "desktop_save",
            desktop_args,
        )
        first_id, second_id = "mirror-new", "desktop-new"

    _run_paused_pair(tmp_path, workspace, first_mode, first_args, second_mode, second_args)

    tasks_file = workspace / ".local_agent_tasks.json"
    raw = tasks_file.read_text(encoding="utf-8")
    tasks = json.loads(raw)
    ids = [task["id"] for task in tasks]
    assert ids == [second_id, first_id, "existing"]
    assert ids.count(first_id) == 1 and ids.count(second_id) == 1
    by_id = {task["id"]: task for task in tasks}
    existing = by_id["existing"]
    assert "[REDACTED]" in existing["goal"] and existing.get("goal_redacted") is True
    assert existing["patch"] == "old patch"
    assert existing["summary"] == "old summary"
    assert existing["outcome"] == "applied" and existing["workspace_state"] == "modified"
    assert existing["snapshot"] == {"value.py": "seed-digest"}
    assert existing["custom_field"] == "keep-me"
    assert existing["version"] == "existing-version"
    desktop = by_id["desktop-new"]
    assert "[REDACTED]" in desktop["goal"] and desktop.get("goal_redacted") is True
    assert "existing-secret-value" not in raw and "desktop-secret-value" not in raw
    assert by_id["mirror-new"]["status"] == "accepted"
    assert isinstance(by_id["mirror-new"].get("version"), str) and by_id["mirror-new"]["version"]

    # A fresh server process (this test process never wrote the workers' queue) sees both ids.
    restarted = DesktopServer(workspace=workspace)
    try:
        loaded = restarted.load_tasks()
    finally:
        restarted._httpd.server_close()
    assert [task["id"] for task in loaded] == [second_id, first_id, "existing"]


@pytest.mark.parametrize("first_kind", ["desktop", "service"])
def test_concurrent_status_update_and_mirror_insert_preserve_updated_status(
    tmp_path, first_kind
):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
    _seed_queue(workspace, [_existing_record()])
    update_args = {
        "id": "existing",
        "fields": {
            "status": "failed",
            "finished_at": 123.0,
            "error": {"kind": "model_error", "message": "updated"},
        },
    }
    service_args = {"request_id": "mirror-new", "patch": _PATCH}
    if first_kind == "desktop":
        first_mode, first_args, second_mode, second_args = (
            "desktop_update",
            update_args,
            "service_delegate",
            service_args,
        )
    else:
        first_mode, first_args, second_mode, second_args = (
            "service_delegate",
            service_args,
            "desktop_update",
            update_args,
        )

    _run_paused_pair(tmp_path, workspace, first_mode, first_args, second_mode, second_args)

    tasks = json.loads((workspace / ".local_agent_tasks.json").read_text(encoding="utf-8"))
    assert [task["id"] for task in tasks] == ["mirror-new", "existing"]
    existing = next(task for task in tasks if task["id"] == "existing")
    assert existing["status"] == "failed"
    assert existing["finished_at"] == 123.0
    assert existing["error"] == {"kind": "model_error", "message": "updated"}
    assert existing["outcome"] == "applied"
    assert existing["custom_field"] == "keep-me"
    assert existing["version"] == "existing-version"
    assert "[REDACTED]" in existing["goal"]
    assert "existing-secret-value" not in json.dumps(tasks)


def test_queue_cap_order_and_masking_are_preserved_for_desktop_and_mirror(tmp_path):
    from local_coding_agent.service import DelegationRequest, DelegationService
    from local_coding_agent.task import TaskEnvelope

    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
    tasks_file = workspace / ".local_agent_tasks.json"
    seeded = [
        {
            "id": f"old-{99 - i}",
            "goal": f"old goal {i}",
            "files": ["value.py"],
            "checks": [],
            "status": "accepted",
            "patch": "",
            "checks_results": [],
            "error": "",
        }
        for i in range(100)
    ]
    tasks_file.write_text(json.dumps(seeded), encoding="utf-8")

    class _Model:
        def chat(self, messages, *, tools=None):
            return {
                "message": {
                    "role": "assistant",
                    "content": json.dumps({
                        "status": "candidate",
                        "summary": "update",
                        "patch": _PATCH,
                        "checks": [],
                        "risks": [],
                    }),
                }
            }

    server = DesktopServer(workspace=workspace)
    try:
        saved = server.save_task({
            "id": "desktop-newest",
            "goal": "key api_key=queue-secret-value",
            "files": ["value.py"],
            "checks": [],
            "status": "accepted",
            "patch": "",
            "checks_results": [],
            "error": "",
        })
        assert "[REDACTED]" in saved["goal"]
        assert len(server.load_tasks()) == 100
        assert [t["id"] for t in server.load_tasks()[:2]] == ["desktop-newest", "old-99"]
        service = DelegationService({"fixture": workspace}, model_factory=lambda profile: _Model())
        delegated = service.delegate(
            "caller",
            DelegationRequest(
                request_id="mirror-newest",
                workspace_ref="fixture",
                model_profile="qwen2.5-1.5b",
                task=TaskEnvelope(id="mirror-newest", goal="update", files=("value.py",)),
            ),
        )
        assert delegated["status"] == "accepted", delegated
    finally:
        server._httpd.server_close()

    raw = tasks_file.read_text(encoding="utf-8")
    tasks = json.loads(raw)
    assert len(tasks) == 100
    assert [t["id"] for t in tasks[:3]] == ["mirror-newest", "desktop-newest", "old-99"]
    assert "old-0" not in {t["id"] for t in tasks}
    assert "queue-secret-value" not in raw
    assert "[REDACTED]" in next(t for t in tasks if t["id"] == "desktop-newest")["goal"]


def test_service_does_not_hold_task_queue_lock_during_model_chat(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
    script = _write_worker(tmp_path)
    flag = tmp_path / "lock_free.flag"
    started = tmp_path / "started"
    waiting = tmp_path / "waiting"
    release = tmp_path / "release"
    runner_cwd = tmp_path / "cwd"
    runner_cwd.mkdir()
    proc = subprocess.Popen(
        [
            sys.executable,
            str(script),
            str(workspace),
            "service_delegate",
            json.dumps(
                {
                    "request_id": "chat-lock",
                    "patch": _PATCH,
                    "pause": False,
                    "lock_free_flag": str(flag),
                }
            ),
            str(started),
            str(waiting),
            str(release),
        ],
        cwd=str(runner_cwd),
        env=_worker_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        code, out, err = _communicate(proc, timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3)
        try:
            proc.communicate(timeout=2)
        except Exception:
            pass
    assert code == 0, f"worker failed ({code}): {out} {err}"
    assert flag.read_text(encoding="utf-8") == "free"
    tasks = json.loads((workspace / ".local_agent_tasks.json").read_text(encoding="utf-8"))
    assert [task["id"] for task in tasks] == ["chat-lock"]
