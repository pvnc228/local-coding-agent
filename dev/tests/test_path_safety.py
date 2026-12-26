"""Path containment must hold through junctions, symlinks and reparse points."""

from __future__ import annotations

import os
import shutil
import subprocess
from contextlib import contextmanager
from pathlib import Path

import pytest

from local_coding_agent.controller import mediated_apply
from local_coding_agent.controller._post_apply import _baseline, _restored, files_snapshot
from local_coding_agent.repository_tools import BoundedRepositoryTools, ToolPolicyError
from local_coding_agent.task import TaskEnvelope
from local_coding_agent.validators import apply_patch, check_patch_applies, validate_candidate

PASS_CHECK = 'python -c "raise SystemExit(0)"'


@contextmanager
def _junction(link: Path, target: Path):
    if os.name != "nt":
        pytest.skip("junctions are Windows-only")
    import _winapi

    _winapi.CreateJunction(str(target), str(link))
    try:
        yield link
    finally:
        os.rmdir(link)


@contextmanager
def _symlink(link: Path, target: Path, *, directory: bool):
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (OSError, NotImplementedError) as error:
        pytest.skip(f"symlink unavailable: {error}")
    try:
        yield link
    finally:
        if link.is_symlink():
            link.unlink()


@contextmanager
def _linked_workspace(tmp_path: Path, kind: str):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "allowed.py").write_text("SECRET = 1\n", encoding="utf-8")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    task = TaskEnvelope(id="t", goal="edit", files=("linked/allowed.py",))
    if kind == "junction":
        with _junction(workspace / "linked", outside):
            yield workspace, outside, task
    else:
        with _symlink(workspace / "linked", outside, directory=True):
            yield workspace, outside, task


def _git_repo(path: Path) -> None:
    git = shutil.which("git")
    if git is None:
        pytest.skip("git unavailable")
    for args in (
        ["init", "-q"],
        ["add", "."],
        ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base", "--allow-empty"],
    ):
        completed = subprocess.run([git, *args], cwd=path, capture_output=True)
        assert completed.returncode == 0, completed.stderr.decode("utf-8", errors="replace")


def _modify_patch(name: str, old: str = "SECRET = 1", new: str = "SECRET = 2") -> str:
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


def test_list_files_does_not_follow_junction_escape(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "allowed.py").write_text("SECRET = 1\n", encoding="utf-8")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    task = TaskEnvelope(id="t", goal="list", files=("linked/allowed.py",))
    with _junction(workspace / "linked", outside):
        tools = BoundedRepositoryTools(workspace, task)
        assert tools.execute("list_files", {"path": "."}) == {"files": [], "truncated": False}
        with pytest.raises(ToolPolicyError):
            tools.execute("list_files", {"path": "linked"})


def test_read_and_search_reject_junction_escape(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "allowed.py").write_text("SECRET = 1\n", encoding="utf-8")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    task = TaskEnvelope(id="t", goal="read", files=("linked/allowed.py",))
    with _junction(workspace / "linked", outside):
        tools = BoundedRepositoryTools(workspace, task)
        with pytest.raises(ToolPolicyError):
            tools.execute("read_file", {"path": "linked/allowed.py"})
        with pytest.raises(ToolPolicyError):
            tools.execute("search_text", {"query": "SECRET", "paths": ["linked/allowed.py"]})


def test_read_and_search_reject_symlink_escape(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "allowed.py"
    secret.write_text("SECRET = 1\n", encoding="utf-8")
    workspace = tmp_path / "ws"
    (workspace / "src").mkdir(parents=True)
    task = TaskEnvelope(id="t", goal="read", files=("src/allowed.py",))
    with _symlink(workspace / "src" / "allowed.py", secret, directory=False):
        tools = BoundedRepositoryTools(workspace, task)
        with pytest.raises(ToolPolicyError):
            tools.execute("read_file", {"path": "src/allowed.py"})
        with pytest.raises(ToolPolicyError):
            tools.execute("search_text", {"query": "SECRET", "paths": ["src/allowed.py"]})


@pytest.mark.parametrize("kind", ["junction", "symlink"])
def test_propose_patch_edits_reject_link_escape(tmp_path, kind):
    with _linked_workspace(tmp_path, kind) as (workspace, outside, task):
        tools = BoundedRepositoryTools(workspace, task)
        result = tools.execute(
            "propose_patch",
            {
                "edits": [
                    {
                        "file": "linked/allowed.py",
                        "search": "SECRET = 1",
                        "replace": "SECRET = 2",
                    }
                ]
            },
        )
        assert result.get("ok", True) is False
        assert "link or reparse point" in result["error"] or "escapes workspace" in result["error"]
        assert (outside / "allowed.py").read_text(encoding="utf-8") == "SECRET = 1\n"


@pytest.mark.parametrize("kind", ["junction", "symlink"])
def test_validate_candidate_edits_reject_link_escape(tmp_path, kind):
    with _linked_workspace(tmp_path, kind) as (workspace, outside, task):
        report = validate_candidate(
            {
                "status": "candidate",
                "summary": "escape",
                "edits": [
                    {
                        "file": "linked/allowed.py",
                        "search": "SECRET = 1",
                        "replace": "SECRET = 2",
                    }
                ],
                "checks": [],
                "risks": [],
            },
            task,
            workspace_root=workspace,
        )
        assert not report.valid
        assert any(
            "link or reparse point" in issue or "escapes workspace" in issue
            for issue in report.issues
        )
        assert (outside / "allowed.py").read_text(encoding="utf-8") == "SECRET = 1\n"


def test_mediated_apply_rejects_junction_escape(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "allowed.py"
    target.write_text("SECRET = 1\n", encoding="utf-8")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    with _junction(workspace / "linked", outside):
        _git_repo(workspace)
        patch = _modify_patch("linked/allowed.py")
        task = TaskEnvelope(
            id="t", goal="apply", files=("linked/allowed.py",), checks=(PASS_CHECK,)
        )
        result = mediated_apply(workspace, patch, task)
        assert result.get("applied") is not True
        assert result["status"] != "accepted"
        assert "unsafe patch path" in result["error"]["message"]
        assert "link or reparse point" in result["error"]["message"]
        assert target.read_text(encoding="utf-8") == "SECRET = 1\n"


def test_mediated_apply_rejects_new_file_through_junction(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    with _junction(workspace / "linked", outside):
        _git_repo(workspace)
        patch = _create_patch("linked/new.py", "CREATED = 1")
        task = TaskEnvelope(
            id="t", goal="apply", files=("linked/new.py",), checks=(PASS_CHECK,)
        )
        result = mediated_apply(workspace, patch, task)
        assert result.get("applied") is not True
        assert result["status"] != "accepted"
        assert "unsafe patch path" in result["error"]["message"]
        assert "link or reparse point" in result["error"]["message"]
        assert not (outside / "new.py").exists()


def test_mediated_apply_rejects_internal_junction_alias(tmp_path):
    workspace = tmp_path / "ws"
    (workspace / "real").mkdir(parents=True)
    real_target = workspace / "real" / "allowed.py"
    real_target.write_text("SECRET = 1\n", encoding="utf-8")
    with _junction(workspace / "alias", workspace / "real"):
        _git_repo(workspace)
        patch = _modify_patch("alias/allowed.py")
        task = TaskEnvelope(
            id="t", goal="apply", files=("alias/allowed.py",), checks=(PASS_CHECK,)
        )
        result = mediated_apply(workspace, patch, task)
        assert result.get("applied") is not True
        assert result["status"] != "accepted"
        assert "unsafe patch path" in result["error"]["message"]
        assert "link or reparse point" in result["error"]["message"]
        assert real_target.read_text(encoding="utf-8") == "SECRET = 1\n"


def test_check_and_apply_patch_reject_symlink_target(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "allowed.py"
    target.write_text("SECRET = 1\n", encoding="utf-8")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    with _symlink(workspace / "allowed.py", target, directory=False):
        _git_repo(workspace)
        patch = _modify_patch("allowed.py")
        check_ok, check_detail = check_patch_applies(workspace, patch)
        apply_ok, apply_detail = apply_patch(workspace, patch)
        assert check_ok is False and "link or reparse point" in check_detail
        assert apply_ok is False and "link or reparse point" in apply_detail
        assert target.read_text(encoding="utf-8") == "SECRET = 1\n"


def test_apply_patch_rejects_symlinked_directory(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "allowed.py"
    target.write_text("SECRET = 1\n", encoding="utf-8")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    with _symlink(workspace / "linked", outside, directory=True):
        _git_repo(workspace)
        patch = _modify_patch("linked/allowed.py")
        check_ok, check_detail = check_patch_applies(workspace, patch)
        apply_ok, apply_detail = apply_patch(workspace, patch)
        assert check_ok is False and "link or reparse point" in check_detail
        assert apply_ok is False and "link or reparse point" in apply_detail
        assert target.read_text(encoding="utf-8") == "SECRET = 1\n"


def test_quoted_patch_path_through_junction_is_rejected(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "evil.py"
    target.write_text("SECRET = 1\n", encoding="utf-8")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    with _junction(workspace / "linked", outside):
        _git_repo(workspace)
        patch = (
            '--- "a/linked/evil.py"\n'
            '+++ "b/linked/evil.py"\n'
            "@@ -1 +1 @@\n"
            "-SECRET = 1\n"
            "+SECRET = 2\n"
        )
        check_ok, check_detail = check_patch_applies(workspace, patch)
        apply_ok, apply_detail = apply_patch(workspace, patch)
        assert check_ok is False and "quoted" in check_detail
        assert apply_ok is False and "quoted" in apply_detail
        assert target.read_text(encoding="utf-8") == "SECRET = 1\n"


def test_mediated_apply_rejects_quoted_new_file_through_junction(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    with _junction(workspace / "linked", outside):
        _git_repo(workspace)
        patch = (
            'diff --git "a/linked/new.py" "b/linked/new.py"\n'
            "new file mode 100644\n"
            "--- /dev/null\n"
            '+++ "b/linked/new.py"\n'
            "@@ -0,0 +1 @@\n"
            "+CREATED = 1\n"
        )
        task = TaskEnvelope(
            id="t", goal="apply", files=('"b/linked/new.py"',), checks=(PASS_CHECK,)
        )
        result = mediated_apply(workspace, patch, task)
        assert result.get("applied") is not True
        assert result["status"] != "accepted"
        assert "quoted" in result["error"]["message"] or "invalid" in result["error"]["message"]
        assert not (outside / "new.py").exists()


def test_snapshots_and_baseline_refuse_junction_escape(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "allowed.py").write_text("SECRET = 1\n", encoding="utf-8")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    with _junction(workspace / "linked", outside):
        assert files_snapshot(workspace, ("linked/allowed.py",)) == {
            "linked/allowed.py": "unsafe_link"
        }
        baseline = _baseline(workspace, ("linked/allowed.py",))
        assert baseline == {"linked/allowed.py": ("unsafe_link", None)}
        assert _restored(workspace, baseline) is False
