"""Opt-in recovery must keep the same scope and runner gates as ordinary edits."""
import json

import pytest

from local_coding_agent.cli import build_parser
from local_coding_agent.controller import Controller
from local_coding_agent.task import TaskEnvelope


CHECK = 'python -B -c "from value import VALUE; assert VALUE == 2"'
EDIT = {"file": "value.py", "search": "VALUE = 1", "replace": "VALUE = 2"}
RAW = '{"status":"candidate","summary":"change","patch":"edits": [' + json.dumps(EDIT) + ']}'


def run(tmp_path, text=RAW, *, finish="stop", checks=(CHECK,), rounds=1, **options):
    class Replay:
        def chat(self, messages, *, tools=None):
            return {"message": {"role": "assistant", "content": text}, "finish_reason": finish}

    path = tmp_path / "value.py"
    path.write_text("VALUE = 1\n")
    task = TaskEnvelope(id="recover", goal="change value", files=("value.py",), checks=checks)
    result = Controller(Replay(), str(tmp_path), max_retries=0, max_turns=1,
                        max_repair_rounds=rounds, **options).run(task)
    assert path.read_text() == "VALUE = 1\n"
    return result


def test_recovery_is_explicit(tmp_path):
    parser = build_parser()
    assert not parser.parse_args(["delegate"]).recover_edits_json
    assert parser.parse_args(["delegate", "--recover-edits-json"]).recover_edits_json
    assert run(tmp_path)["status"] == "failed"


def test_recovery_needs_real_runner(tmp_path):
    result = run(tmp_path, recover_edits_json=True)
    assert result["status"] == "accepted", result
    assert result["verification"]["mode"] == "scratch"
    assert result["checks"][0]["exit_code"] == 0
    assert result["model_calls"] == 1
    assert [e["turn"] for e in result["audit"] if e["event"] == "edits_json_recovered"] == [1]
    assert "+VALUE = 2" in result["patch"]


@pytest.mark.parametrize("kwargs", [{"finish": "length"}, {"finish": None}, {"checks": ()}, {"rounds": 0}])
def test_recovery_refuses_incomplete_or_unverified(tmp_path, kwargs):
    result = run(tmp_path, recover_edits_json=True, **kwargs)
    assert result["status"] == "failed"
    assert not any(e["event"] == "edits_json_recovered" for e in result["audit"])


@pytest.mark.parametrize("text", [
    RAW[:-1], "prose " + RAW, RAW + " trailing",
    RAW.replace('"patch":', '"patch":"diff","patch":'),
    RAW.replace('"patch":', '"edits":[],"patch":'),
    RAW.replace('"patch":', '"checks":[{"passed":true}],"patch":'),
    RAW.replace('"file":', '"file":"secret.py","file":'),
    RAW.replace('"file":', '"extra":0,"file":'),
    RAW.replace('"edits":', '"patch":"edits":'),
    RAW.replace('"candidate"', '"accepted"'),
    RAW.replace(json.dumps(EDIT), ""),
    RAW.replace('"change"', '""'),
])
def test_no_guessing_or_combined_repairs(tmp_path, text):
    result = run(tmp_path, text, recover_edits_json=True)
    assert result["status"] != "accepted"
    assert not any(e["event"] in ("edits_json_recovered", "post_apply_check") for e in result["audit"])


def test_recovered_scope_violation_never_runs(tmp_path):
    result = run(tmp_path, RAW.replace("value.py", "secret.py"), recover_edits_json=True)
    assert result["status"] == "rejected"
    assert "allowlist" in str(result["validation"]["issues"])
    assert not any(e["event"] == "post_apply_check" for e in result["audit"])


def test_failed_runner_rejects_recovered_edit(tmp_path):
    result = run(tmp_path, RAW.replace("VALUE = 2", "VALUE = 3"), recover_edits_json=True)
    assert result["status"] == "rejected"
    assert any(e["event"] == "post_apply_check" and e["exit_code"] == 1 for e in result["audit"])


def test_valid_edits_keep_normal_path(tmp_path):
    result = run(tmp_path, RAW.replace('"patch":', ''), recover_edits_json=True)
    assert result["status"] == "accepted"
    assert not any(e["event"] == "edits_json_recovered" for e in result["audit"])


@pytest.mark.parametrize("extra", [["--repair-rounds", "0"], ["--strategy", "plan"], []])
def test_cli_requires_verified_single_strategy(tmp_path, monkeypatch, capsys, extra):
    from local_coding_agent.cli import handle_subcommand

    def unexpected_client(profile):
        pytest.fail("invalid options should fail before a model request")

    monkeypatch.setattr("local_coding_agent.cli._handlers.build_client", unexpected_client)
    task = {"id": "recover", "goal": "change", "files": ["value.py"], "checks": [CHECK] if extra else []}
    args = build_parser().parse_args(["delegate", "--task", json.dumps(task), "--workspace", str(tmp_path),
                                      "--recover-edits-json", "--json", *extra])
    assert handle_subcommand(args) == 1
    assert "--recover-edits-json" in json.loads(capsys.readouterr().out)["error"]["message"]


def test_cli_delegation_recovers_and_checks(tmp_path, monkeypatch, capsys):
    from local_coding_agent.cli import handle_subcommand

    class Model:
        def chat(self, messages, *, tools=None):
            return {"message": {"role": "assistant", "content": RAW}, "finish_reason": "stop"}

    monkeypatch.setattr("local_coding_agent.cli._handlers.build_client", lambda profile: Model())
    monkeypatch.setattr("local_coding_agent.cli._handlers.append_stats", lambda *args, **kwargs: None)
    monkeypatch.setattr("local_coding_agent.cli._handlers._persist_proposal", lambda *args: None)
    (tmp_path / "value.py").write_text("VALUE = 1\n")
    task = {"id": "recover", "goal": "change", "files": ["value.py"], "checks": [CHECK]}
    args = build_parser().parse_args(["delegate", "--task", json.dumps(task), "--workspace", str(tmp_path),
                                      "--recover-edits-json", "--json"])
    assert handle_subcommand(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["checks"][0]["exit_code"] == 0
    assert any(e["event"] == "edits_json_recovered" for e in result["audit"])
    assert (tmp_path / "value.py").read_text() == "VALUE = 1\n"
