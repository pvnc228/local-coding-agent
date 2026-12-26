"""Red tests for the controller-owned mediated apply seam (v1.1 step 1).

`mediated_apply` is the single shared implementation behind the service, CLI
and desktop apply paths. These tests pin its contract with real git workspaces
and real subprocess checks, so no self-reported model evidence is trusted.
"""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from unittest.mock import patch as mock_patch

from local_coding_agent.controller import mediated_apply
from local_coding_agent.task import TaskEnvelope
from local_coding_agent.validators import apply_patch, check_patch_applies

PASS_CHECK = 'python -c "raise SystemExit(0)"'
FAIL_CHECK = 'python -c "raise SystemExit(1)"'


def _git_repo(path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=path, check=False)
    subprocess.run(["git", "add", "."], cwd=path, check=False)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base"],
        cwd=path,
        check=False,
    )


def _modify_patch(name: str, old: str, new: str) -> str:
    return (
        f"diff --git a/{name} b/{name}\n"
        f"--- a/{name}\n"
        f"+++ b/{name}\n"
        "@@ -1 +1 @@\n"
        f"-{old}\n"
        f"+{new}\n"
    )


def _create_patch(name: str, content: str) -> str:
    return (
        f"diff --git a/{name} b/{name}\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        f"+++ b/{name}\n"
        "@@ -0,0 +1 @@\n"
        f"+{content}\n"
    )


def _task(files: tuple[str, ...], checks: tuple[str, ...]) -> TaskEnvelope:
    return TaskEnvelope(id="t", goal="apply reviewed patch", files=files, checks=checks)


def test_rejects_empty_checks(tmp_path):
    (tmp_path / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git_repo(tmp_path)
    patch = _modify_patch("a.py", "VALUE = 1", "VALUE = 2")

    result = mediated_apply(tmp_path, patch, _task(("a.py",), ()))

    assert result["status"] != "applied"
    assert result["status"] == "failed"
    assert result["error"]["kind"] == "apply_requires_checks"
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "VALUE = 1\n"


def test_rejects_out_of_scope_patch(tmp_path):
    (tmp_path / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("OTHER = 1\n", encoding="utf-8")
    _git_repo(tmp_path)
    patch = _modify_patch("b.py", "OTHER = 1", "OTHER = 2")

    result = mediated_apply(tmp_path, patch, _task(("a.py",), (PASS_CHECK,)))

    assert result["status"] == "failed"
    assert result["error"]["kind"] == "patch_outside_scope"
    assert (tmp_path / "b.py").read_text(encoding="utf-8") == "OTHER = 1\n"


def test_applies_when_checks_pass(tmp_path):
    (tmp_path / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git_repo(tmp_path)
    patch = _modify_patch("a.py", "VALUE = 1", "VALUE = 2")

    result = mediated_apply(tmp_path, patch, _task(("a.py",), (PASS_CHECK,)))

    assert result.get("applied") is True
    assert result["outcome"] == "applied"
    checked = next(e for e in result["audit"] if e["event"] == "post_apply_check")
    assert checked["patch_sha256"] == hashlib.sha256(patch.encode()).hexdigest()
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "VALUE = 2\n"
    observed = result["checks"][0]
    assert observed["command"] == PASS_CHECK
    assert observed["passed"] is True
    assert observed["exit_code"] == 0
    assert "stdout" in observed and "stderr" in observed


def test_rolls_back_when_check_fails(tmp_path):
    (tmp_path / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git_repo(tmp_path)
    patch = _modify_patch("a.py", "VALUE = 1", "VALUE = 2")

    result = mediated_apply(tmp_path, patch, _task(("a.py",), (FAIL_CHECK,)))

    assert result["status"] == "rejected"
    assert result["error"]["kind"] == "post_apply_check_failed"
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "VALUE = 1\n"


def test_rollback_removes_created_file(tmp_path):
    (tmp_path / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git_repo(tmp_path)
    patch = _create_patch("new.py", "CREATED = 1")

    result = mediated_apply(tmp_path, patch, _task(("new.py",), (FAIL_CHECK,)))

    assert result["status"] == "rejected"
    assert not (tmp_path / "new.py").exists()


def test_detects_unverified_rollback(tmp_path):
    (tmp_path / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git_repo(tmp_path)
    patch = _modify_patch("a.py", "VALUE = 1", "VALUE = 2")

    from local_coding_agent.controller import _post_apply

    real_apply_patch = _post_apply.apply_patch

    def apply_then_skip_reverse(root, candidate, *, reverse=False):
        if reverse:
            return True, ""
        return real_apply_patch(root, candidate)

    with mock_patch.object(_post_apply, "apply_patch", side_effect=apply_then_skip_reverse):
        result = mediated_apply(tmp_path, patch, _task(("a.py",), (FAIL_CHECK,)))

    assert result["workspace_modified"] is True
    assert result["workspace_state"] == "unknown"
    assert result["outcome"] == "unknown"
    assert any(risk["kind"] == "rollback_failed" for risk in result["risks"])
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "VALUE = 2\n"


def test_reports_distinct_outcomes_for_refusal_and_rollback(tmp_path):
    (tmp_path / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git_repo(tmp_path)
    patch = _modify_patch("a.py", "VALUE = 1", "VALUE = 2")

    refused = mediated_apply(tmp_path, patch, _task(("a.py",), ()))
    rolled_back = mediated_apply(tmp_path, patch, _task(("a.py",), (FAIL_CHECK,)))

    assert refused["outcome"] == "unchanged"
    assert rolled_back["status"] == "rejected"
    assert rolled_back["outcome"] == "rolled_back"
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "VALUE = 1\n"


def test_rejects_changed_inputs_even_when_patch_still_applies(tmp_path):
    from local_coding_agent.controller._post_apply import files_snapshot

    (tmp_path / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "support.py").write_text("FLAG = 0\n", encoding="utf-8")
    _git_repo(tmp_path)
    patch = _modify_patch("a.py", "VALUE = 1", "VALUE = 2")
    snapshot = files_snapshot(tmp_path, ("a.py", "support.py"))
    (tmp_path / "support.py").write_text("FLAG = 1\n", encoding="utf-8")

    result = mediated_apply(
        tmp_path, patch, _task(("a.py", "support.py"), (PASS_CHECK,)), expected_snapshot=snapshot
    )

    assert result["status"] == "failed"
    assert result["error"]["kind"] == "stale_workspace"
    assert "support.py" in result["error"]["message"]
    assert result["outcome"] == "unchanged"
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "VALUE = 1\n"


def test_restored_check_reports_line_ending_drift_without_writing(tmp_path):
    from local_coding_agent.controller._post_apply import _baseline, _restored

    target = tmp_path / "a.py"
    target.write_bytes(b"VALUE = 1\n")
    baseline = _baseline(tmp_path, ("a.py",))
    target.write_bytes(b"VALUE = 1\r\n")

    assert _restored(tmp_path, baseline) is False
    assert target.read_bytes() == b"VALUE = 1\r\n"


def test_rollback_restores_exact_bytes_on_crlf_and_lf(tmp_path):
    crlf_file = tmp_path / "crlf.py"
    crlf_bytes = b"def add(a, b):\r\n    return a + b\r\n"
    crlf_file.write_bytes(crlf_bytes)

    lf_file = tmp_path / "lf.py"
    lf_bytes = b"def sub(a, b):\n    return a - b\n"
    lf_file.write_bytes(lf_bytes)

    _git_repo(tmp_path)

    patch = (
        "diff --git a/crlf.py b/crlf.py\n"
        "--- a/crlf.py\n"
        "+++ b/crlf.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def add(a, b):\n"
        "-    return a + b\n"
        "+    return a * b\n"
        "diff --git a/lf.py b/lf.py\n"
        "--- a/lf.py\n"
        "+++ b/lf.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def sub(a, b):\n"
        "-    return a - b\n"
        "+    return a / b\n"
    )

    result = mediated_apply(tmp_path, patch, _task(("crlf.py", "lf.py"), (FAIL_CHECK,)))

    assert result["status"] == "rejected"
    assert result["rolled_back"] is True
    assert result["workspace_state"] == "original"
    assert crlf_file.read_bytes() == crlf_bytes
    assert lf_file.read_bytes() == lf_bytes


def test_lf_patch_applies_to_crlf_file_without_host_autocrlf(tmp_path, monkeypatch):
    # Linux and macOS git has no core.autocrlf; Git for Windows sets it system-wide.
    empty = tmp_path / "empty.gitconfig"
    empty.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "value.py"
    original = b"# value\r\nVALUE = 1\r\n"
    target.write_bytes(original)
    patch = "--- a/value.py\n+++ b/value.py\n@@ -1,2 +1,2 @@\n # value\n-VALUE = 1\n+VALUE = 2\n"

    assert check_patch_applies(workspace, patch) == (True, "")
    assert apply_patch(workspace, patch) == (True, "")
    assert target.read_bytes() == b"# value\r\nVALUE = 2\r\n"
    assert apply_patch(workspace, patch, reverse=True) == (True, "")
    assert target.read_bytes() == original
