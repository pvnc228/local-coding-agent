"""Real subprocess evidence must come from patched bytes in a private copy."""
import hashlib
import os
import stat
import sys
from pathlib import Path
from threading import Event

import pytest

from local_coding_agent.controller._scratch import scratch_workspace, verify_in_scratch
from local_coding_agent.task import TaskEnvelope


PATCH = '--- a/value.py\n+++ b/value.py\n@@ -1 +1 @@\n-VALUE = 1\n+VALUE = 2\n'


def fixture(root, command='python -c "from value import VALUE; assert VALUE == 2"'):
    (root / 'value.py').write_bytes(b'VALUE = 1\r\n')
    return TaskEnvelope(id='scratch', goal='change value', files=('value.py',), checks=(command,))


def digest(root):
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob('*') if p.is_file()}


@pytest.mark.parametrize('command,state', [
    ('python -c "from value import VALUE; assert VALUE == 2"', 'passed'),
    ('python -c "print(123); raise SystemExit(7)"', 'failed'),
])
def test_scratch_runs_patched_bytes_and_preserves_original(tmp_path, command, state):
    task = fixture(tmp_path, command)
    before = digest(tmp_path)
    audit = []
    verdict = verify_in_scratch(tmp_path, PATCH, task, cancel_event=None, audit=audit)
    assert verdict.state == state
    assert verdict.passed == (state == 'passed')
    assert verdict.checks[0]['exit_code'] == (0 if state == 'passed' else 7)
    checked = next(e for e in audit if e['event'] == 'post_apply_check')
    assert checked['patch_sha256'] == hashlib.sha256(PATCH.encode()).hexdigest()
    assert digest(tmp_path) == before
    assert any(e['event'] == 'scratch_cleanup' for e in audit)


def test_bad_patch_and_no_checks_are_not_verified(tmp_path):
    task = fixture(tmp_path)
    assert verify_in_scratch(tmp_path, PATCH.replace('VALUE = 1', 'VALUE = 9'), task).state == 'apply_failed'
    empty = TaskEnvelope(id='x', goal='x', files=task.files)
    assert verify_in_scratch(tmp_path, PATCH, empty).state == 'unavailable'


def test_copy_limit_is_explicit_and_cleanup_always_runs(tmp_path):
    fixture(tmp_path)
    audit = []
    with pytest.raises(ValueError, match='limit'):
        with scratch_workspace(tmp_path, max_bytes=1, audit=audit):
            pytest.fail('copy should exceed limit')
    assert audit[-1]['event'] == 'scratch_cleanup'


def test_cancelled_copy_does_not_leave_temp_directory(tmp_path):
    task = fixture(tmp_path)
    event = Event(); event.set()
    result = verify_in_scratch(tmp_path, PATCH, task, cancel_event=event)
    assert result.state == 'cancelled'


def test_pythonpath_prefers_copy_over_parent_checkout(tmp_path, monkeypatch):
    task = fixture(tmp_path)
    monkeypatch.setenv('PYTHONPATH', str(tmp_path))
    assert verify_in_scratch(tmp_path, PATCH, task).passed


def test_copy_context_cleans_up_and_copies_bytes(tmp_path):
    fixture(tmp_path)
    with scratch_workspace(tmp_path) as copy:
        assert (copy / 'value.py').read_bytes() == b'VALUE = 1\r\n'
        assert copy != tmp_path
    assert not copy.exists()


def test_outside_scope_patch_is_rejected(tmp_path):
    task = fixture(tmp_path)
    (tmp_path / 'other.py').write_text('VALUE = 1\n')
    assert verify_in_scratch(tmp_path, PATCH.replace('value.py', 'other.py'), task).state == 'apply_failed'


def test_symlink_to_original_is_never_followed(tmp_path):
    task = fixture(tmp_path)
    try:
        (tmp_path / 'link').symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        pytest.skip('symlink privilege unavailable')
    verdict = verify_in_scratch(tmp_path, PATCH, task)
    assert verdict.state == 'unavailable'
    assert (tmp_path / 'value.py').read_bytes() == b'VALUE = 1\r\n'


def test_scratch_cache_tracks_file_mode_bits_for_controller_and_fresh_copy(tmp_path):
    from local_coding_agent.controller import Controller
    from local_coding_agent.controller._scratch import workspace_fingerprint

    helper = tmp_path / "helper.py"
    helper.write_text("v = 1\n", encoding="utf-8")
    if os.name == "nt":
        writable = stat.S_IWRITE | stat.S_IREAD
        read_only = stat.S_IREAD
        bit = "stat.S_IWRITE"
    else:
        writable = 0o755
        read_only = 0o644
        bit = "stat.S_IXUSR"
    helper.chmod(writable)
    (tmp_path / "check_mode.py").write_text(
        "from pathlib import Path\n"
        "import stat, sys\n"
        "mode = Path('helper.py').stat().st_mode\n"
        f"sys.exit(0 if mode & {bit} else 1)\n",
        encoding="utf-8",
    )
    task = fixture(tmp_path, f'"{sys.executable}" check_mode.py')
    controller = Controller(object(), str(tmp_path))
    controller._scratch_cache = {}
    try:
        first = controller._verify_candidate(task, PATCH, None, [])
        assert first.passed is True
        before = workspace_fingerprint(tmp_path)
        helper.chmod(read_only)
        after = workspace_fingerprint(tmp_path)
        assert before is not None and after is not None and before != after

        audit = []
        second = controller._verify_candidate(task, PATCH, None, audit)
        assert second.passed is False
        assert not any(event.get("event") == "scratch_duplicate_skipped" for event in audit)
        fresh = verify_in_scratch(tmp_path, PATCH, task)
        assert fresh.passed is False

        helper.chmod(writable)
        reuse_audit = []
        reused = controller._verify_candidate(task, PATCH, None, reuse_audit)
        assert reused.passed is True
        assert any(event.get("event") == "scratch_duplicate_skipped" for event in reuse_audit)
    finally:
        helper.chmod(writable)


def test_unverifiable_fingerprint_skips_controller_scratch_cache_reuse(
    tmp_path, monkeypatch
):
    from local_coding_agent.controller import Controller
    import local_coding_agent.controller._controller as controller_module

    task = fixture(tmp_path)
    controller = Controller(object(), str(tmp_path))
    controller._scratch_cache = {}
    fresh_calls = []
    real_verify = controller_module.verify_in_scratch

    def counting_verify(*args, **kwargs):
        fresh_calls.append(1)
        return real_verify(*args, **kwargs)

    monkeypatch.setattr(controller_module, "verify_in_scratch", counting_verify)
    monkeypatch.setattr(controller_module, "workspace_fingerprint", lambda *a, **k: None)
    assert controller._verify_candidate(task, PATCH, None, []).passed is True
    assert controller._verify_candidate(task, PATCH, None, []).passed is True
    assert len(fresh_calls) == 2


def test_junction_to_original_is_never_followed(tmp_path):
    if os.name != 'nt':
        pytest.skip('junctions are Windows-only')
    import _winapi
    task = fixture(tmp_path)
    link = tmp_path / 'link'
    _winapi.CreateJunction(str(tmp_path), str(link))
    try:
        verdict = verify_in_scratch(tmp_path, PATCH, task)
    finally:
        os.rmdir(link)
    assert verdict.state == 'unavailable'
    assert (tmp_path / 'value.py').read_bytes() == b'VALUE = 1\r\n'
