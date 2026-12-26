import json
from unittest.mock import patch

from local_coding_agent.controller import Controller
from local_coding_agent.quality import run_quality
from local_coding_agent.task import TaskEnvelope


def setup(root, checks=()):
    (root / 'a.py').write_text('VALUE = 1\n')
    return TaskEnvelope(id='samples', goal='fix', files=('a.py',), checks=checks)


def factory(root, values, requests):
    def make(index):
        class Model:
            def chat(self, messages, **kwargs):
                requests.append(index)
                return {'message': {'role': 'assistant', 'content': json.dumps({
                    'summary': 'fix', 'patch': '', 'checks': [], 'risks': [],
                    'edits': [{'file': 'a.py', 'search': 'VALUE = 1\n', 'replace': f'VALUE = {values[index]}\n'}]})}}
        return Controller(Model(), root, max_turns=1, max_repair_rounds=0)
    return make


def test_samples_stop_at_first_tested_candidate(tmp_path):
    task = setup(tmp_path, ('python -c "from a import VALUE; assert VALUE == 3"',))
    requests = []
    result = run_quality(task, factory(tmp_path, [2, 3, 4], requests), samples=3)
    assert result['status'] == 'accepted'
    assert result['selection'] == 'tests'
    assert result['model_calls'] == 2
    assert requests == [0, 1]
    assert (tmp_path / 'a.py').read_text() == 'VALUE = 1\n'


def test_samples_without_checks_choose_majority(tmp_path):
    task = setup(tmp_path)
    result = run_quality(task, factory(tmp_path, [2, 3, 3], []), samples=3)
    assert result['selection'] == 'majority'
    assert 'VALUE = 3' in result['patch']
    assert result['verification']['mode'] == 'none'


def test_duplicate_patch_is_not_tested_twice(tmp_path):
    task = setup(tmp_path, ('python -c "raise SystemExit(1)"',))
    with patch('local_coding_agent.quality.verify_in_scratch') as verify:
        from local_coding_agent.controller._scratch import ScratchVerdict
        verify.return_value = ScratchVerdict(False, [{'passed': False}], 'failed')
        result = run_quality(task, factory(tmp_path, [2, 2, 3], []), samples=3)
    assert verify.call_count == 2
    assert result['status'] == 'rejected'
    assert result['duplicates'] == 1


def test_global_model_call_cap_stops_samples(tmp_path):
    task = setup(tmp_path)
    requests = []
    result = run_quality(task, factory(tmp_path, [2, 3, 4], requests), samples=3, max_model_calls=2)
    assert requests == [0, 1]
    assert result['model_calls'] == 2
    assert result['budget_exhausted']


def test_single_default_does_not_force_checks_with_explicit_zero(tmp_path):
    task = setup(tmp_path, ('python -c "raise SystemExit(1)"',))
    result = run_quality(task, factory(tmp_path, [2], []))
    assert result['status'] == 'accepted'
    assert result['verification']['mode'] == 'none'


def test_budget_exhaustion_inside_repair_has_distinct_error(tmp_path):
    task = setup(tmp_path, ('python -c "raise SystemExit(1)"',))
    build = factory(tmp_path, [2], [])
    def repairing(index):
        controller = build(index)
        controller.max_repair_rounds = 2
        return controller
    result = run_quality(task, repairing, max_model_calls=1)
    assert result['error']['kind'] == 'model_call_budget_exhausted'
    assert result['model_calls'] == 1
    assert result['budget_exhausted'] is True


def test_run_quality_rechecks_when_workspace_inputs_change_between_samples(tmp_path):
    import sys

    workspace = tmp_path / "ws"
    workspace.mkdir()
    counter = tmp_path / "runner_calls.txt"
    (workspace / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
    helper = workspace / "helper.py"
    helper.write_text("EXPECTED = 3\n", encoding="utf-8")
    (workspace / "check_runner.py").write_text(
        "from pathlib import Path\n"
        "import sys\n"
        f"with Path({counter.as_posix()!r}).open('a', encoding='utf-8') as fh:\n"
        "    fh.write('x')\n"
        "import helper\n"
        "text = Path('a.py').read_text(encoding='utf-8')\n"
        "sys.exit(0 if text == 'VALUE = 2\\n' and helper.EXPECTED == 2 else 1)\n",
        encoding="utf-8",
    )
    task = TaskEnvelope(
        id="quality-cache",
        goal="fix",
        files=("a.py",),
        checks=(f'"{sys.executable}" check_runner.py',),
    )
    calls = []

    class Model:
        def chat(self, messages, *, tools=None, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                helper.write_text("EXPECTED = 2\n", encoding="utf-8")
            return {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "summary": "fix",
                            "patch": "",
                            "checks": [],
                            "risks": [],
                            "edits": [{"file": "a.py", "search": "VALUE = 1\n", "replace": "VALUE = 2\n"}],
                        }
                    ),
                }
            }

    result = run_quality(
        task,
        lambda index: Controller(Model(), workspace, max_turns=1, max_repair_rounds=0),
        samples=2,
    )
    assert result["status"] == "accepted", result
    assert len(calls) == 2
    assert len(counter.read_text(encoding="utf-8")) == 2
    assert result["duplicates"] == 0
    assert result["verification"] == {"mode": "scratch", "rounds": 1}


def test_run_quality_second_cache_tracks_mode_change_and_matches_fresh_verdict(tmp_path):
    import os
    import stat
    import sys

    from local_coding_agent.controller._scratch import verify_in_scratch

    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
    helper = workspace / "helper.py"
    helper.write_text("WRONG\n", encoding="utf-8")
    if os.name == "nt":
        writable = stat.S_IWRITE | stat.S_IREAD
        read_only = stat.S_IREAD
        bit = "stat.S_IWRITE"
    else:
        writable = 0o755
        read_only = 0o644
        bit = "stat.S_IXUSR"
    helper.chmod(writable)
    counter = tmp_path / "runner_calls.txt"
    (workspace / "check_runner.py").write_text(
        "from pathlib import Path\n"
        "import stat, sys\n"
        f"with Path({counter.as_posix()!r}).open('a', encoding='utf-8') as fh:\n"
        "    fh.write('x')\n"
        f"mode_ok = bool(Path('helper.py').stat().st_mode & {bit})\n"
        "content_ok = Path('helper.py').read_text(encoding='utf-8') == 'MATCH'\n"
        "sys.exit(0 if mode_ok and content_ok else 1)\n",
        encoding="utf-8",
    )
    task = TaskEnvelope(
        id="quality-mode-cache",
        goal="fix",
        files=("a.py",),
        checks=(f'"{sys.executable}" check_runner.py',),
    )
    calls = []

    class Model:
        def chat(self, messages, *, tools=None, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                helper.chmod(read_only)
            return {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "summary": "fix",
                            "patch": "",
                            "checks": [],
                            "risks": [],
                            "edits": [
                                {"file": "a.py", "search": "VALUE = 1\n", "replace": "VALUE = 2\n"}
                            ],
                        }
                    ),
                }
            }

    try:
        result = run_quality(
            task,
            lambda index: Controller(Model(), workspace, max_turns=1, max_repair_rounds=0),
            samples=2,
        )
        assert len(calls) == 2
        assert counter.read_text(encoding="utf-8") == "xx"
        assert result["status"] == "rejected"
        assert result["duplicates"] == 0
        fresh = verify_in_scratch(workspace, result["patch"], task)
        assert fresh.passed is False
        assert counter.read_text(encoding="utf-8") == "xxx"
    finally:
        helper.chmod(writable)


def test_samples_vary_instruction_without_changing_model_scope(tmp_path):
    task = setup(tmp_path)
    build = factory(tmp_path, [2, 3, 3], [])
    controllers = []
    def record(index):
        controller = build(index)
        controllers.append(controller)
        return controller
    run_quality(task, record, samples=3)
    assert len({c.system_contract for c in controllers}) == 3
