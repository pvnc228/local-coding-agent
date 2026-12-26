from dataclasses import replace
import json
import tempfile
import unittest
from pathlib import Path
from threading import Event, Thread
from unittest.mock import patch

from local_coding_agent.atomizer import TaskBudget
from local_coding_agent.service import DelegationRequest, DelegationService
from local_coding_agent.task import TaskEnvelope


class FakeModel:
    def __init__(self, response):
        self.response = response
        self.calls = 0

    def chat(self, messages, *, tools=None):
        self.calls += 1
        return self.response


class BlockingFakeModel(FakeModel):
    def __init__(self, response, entered, release):
        super().__init__(response)
        self.entered = entered
        self.release = release

    def chat(self, messages, *, tools=None):
        self.calls += 1
        self.entered.set()
        self.release.wait(timeout=5)
        return self.response


class SequenceModel:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def chat(self, messages, *, tools=None):
        self.calls += 1
        return self.responses.pop(0)


class DelegationServiceTests(unittest.TestCase):
    def _request(self, *, request_id="request-1", goal="прочитать файл", profile="qwen2.5-1.5b"):
        return DelegationRequest(
            request_id=request_id,
            workspace_ref="fixture",
            model_profile=profile,
            task=TaskEnvelope(id="task-1", goal=goal, files=("allowed.py",)),
        )

    def _candidate(self, *, patch=""):
        return {
            "message": {
                "role": "assistant",
                "content": json.dumps(
                    {
                        "status": "candidate",
                        "summary": "готово",
                        "patch": patch,
                        "checks": [],
                        "risks": [],
                        "audit": [{"event": "forged"}],
                        "applied": True,
                    },
                    ensure_ascii=False,
                ),
            }
        }

    def test_delegates_registered_workspace_proposal_only_and_caches_idempotently(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            target = workspace / "allowed.py"
            target.write_text("VALUE = 1\n", encoding="utf-8")
            patch = (
                "diff --git a/allowed.py b/allowed.py\n"
                "--- a/allowed.py\n"
                "+++ b/allowed.py\n"
                "@@ -1 +1 @@\n"
                "-VALUE = 1\n"
                "+VALUE = 2\n"
            )
            model = FakeModel(self._candidate(patch=patch))
            service = DelegationService(
                {"fixture": workspace},
                model_factory=lambda profile: model,
            )

            first = service.delegate("caller-a", self._request())
            second = service.delegate("caller-a", self._request())
            unchanged = target.read_text(encoding="utf-8")

        self.assertEqual(first["status"], "accepted")
        self.assertFalse(first.get("applied", False))
        self.assertNotIn({"event": "forged"}, first["audit"])
        self.assertEqual(unchanged, "VALUE = 1\n")
        self.assertEqual(model.calls, 1)
        self.assertEqual(first, second)

    def test_rejects_unregistered_workspace_and_unknown_profile_without_model_call(self):
        calls = []
        with tempfile.TemporaryDirectory() as temp_dir:
            service = DelegationService(
                {"fixture": temp_dir},
                model_factory=lambda profile: calls.append(profile),
            )
            unknown_workspace = service.delegate(
                "caller-a",
                DelegationRequest(
                    request_id="request-1",
                    workspace_ref="unknown",
                    model_profile="qwen2.5-1.5b",
                    task=TaskEnvelope(id="task-1", goal="read", files=("allowed.py",)),
                ),
            )
            unknown_profile = service.delegate(
                "caller-a",
                self._request(request_id="request-2", profile="http://untrusted.invalid"),
            )

        self.assertEqual(unknown_workspace["error"]["kind"], "unknown_workspace")
        self.assertEqual(unknown_profile["error"]["kind"], "unknown_model_profile")
        self.assertEqual(calls, [])

    def test_endpoint_override_applies_to_resolved_profile(self):
        profiles = []
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
            model = FakeModel(self._candidate())
            service = DelegationService(
                {"fixture": workspace},
                model_factory=lambda profile: profiles.append(profile) or model,
                endpoint="http://127.0.0.1:8080",
            )

            result = service.delegate("caller-a", self._request())

        self.assertEqual(result["status"], "accepted")
        self.assertEqual([profile.endpoint for profile in profiles], ["http://127.0.0.1:8080"])

    def test_rejects_reused_request_id_with_a_different_payload(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
            model = FakeModel(self._candidate())
            service = DelegationService(
                {"fixture": workspace},
                model_factory=lambda profile: model,
            )

            service.delegate("caller-a", self._request())
            conflict = service.delegate("caller-a", self._request(goal="другая задача"))

        self.assertEqual(conflict["status"], "failed")
        self.assertEqual(conflict["error"]["kind"], "idempotency_conflict")
        self.assertEqual(model.calls, 1)

    def test_rejects_wide_task_before_model_execution(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            for index in range(6):
                (workspace / f"allowed-{index}.py").write_text("VALUE = 1\n", encoding="utf-8")
            model = FakeModel(self._candidate())
            service = DelegationService(
                {"fixture": workspace},
                model_factory=lambda profile: model,
            )
            request = DelegationRequest(
                request_id="too-many-files",
                workspace_ref="fixture",
                model_profile="qwen2.5-1.5b",
                task=TaskEnvelope(
                    id="wide-task",
                    goal="read",
                    files=tuple(f"allowed-{index}.py" for index in range(6)),
                ),
            )
            result = service.delegate("caller-a", request)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"]["kind"], "preflight_rejected")
        self.assertFalse(result["applied"])
        self.assertEqual(model.calls, 0)

    def test_unexpected_model_factory_error_completes_and_caches_terminal_result(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
            factory_calls = []

            def broken_factory(profile):
                factory_calls.append(profile.name)
                raise RuntimeError("simulated infrastructure failure")

            service = DelegationService({"fixture": workspace}, model_factory=broken_factory)
            first = service.delegate("caller-a", self._request())
            second = service.delegate("caller-a", self._request())

        self.assertEqual(first["status"], "failed")
        self.assertEqual(first["error"]["kind"], "controller_error")
        self.assertEqual(first, second)
        self.assertEqual(factory_calls, ["qwen2.5-1.5b"])

    def test_concurrent_duplicate_requests_share_one_controller_execution(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
            entered, release = Event(), Event()
            model = BlockingFakeModel(self._candidate(), entered, release)
            service = DelegationService(
                {"fixture": workspace},
                model_factory=lambda profile: model,
            )
            results = []
            first = Thread(target=lambda: results.append(service.delegate("caller-a", self._request())))
            second = Thread(target=lambda: results.append(service.delegate("caller-a", self._request())))
            first.start()
            self.assertTrue(entered.wait(timeout=2))
            second.start()
            release.set()
            first.join(timeout=3)
            second.join(timeout=3)

        self.assertEqual(model.calls, 1)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], results[1])

    def test_completed_idempotency_results_are_bounded_and_evictable(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
            model = FakeModel(self._candidate())
            service = DelegationService(
                {"fixture": workspace},
                model_factory=lambda profile: model,
                max_cached_results=1,
            )
            service.delegate("caller-a", self._request(request_id="one"))
            service.delegate("caller-a", self._request(request_id="two"))
            service.delegate("caller-a", self._request(request_id="one"))

        self.assertEqual(model.calls, 3)

    def test_persisted_idempotency_survives_restart_without_second_model_call(self):
        with tempfile.TemporaryDirectory() as temp_dir, tempfile.TemporaryDirectory() as store_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
            first_model = FakeModel(self._candidate())
            first_service = DelegationService(
                {"fixture": workspace},
                model_factory=lambda profile: first_model,
                idempotency_dir=store_dir,
            )
            first = first_service.delegate("caller-a", self._request())

            second_model = FakeModel(self._candidate())
            second_service = DelegationService(
                {"fixture": workspace},
                model_factory=lambda profile: second_model,
                idempotency_dir=store_dir,
            )
            replayed = second_service.delegate("caller-a", self._request())
            conflict = second_service.delegate("caller-a", self._request(goal="different goal"))
            preview = second_service.proposal_preview("caller-a", "fixture", "request-1")

        self.assertEqual(first, replayed)
        self.assertEqual(first_model.calls, 1)
        self.assertEqual(second_model.calls, 0)
        self.assertEqual(conflict["error"]["kind"], "idempotency_conflict")
        self.assertEqual(preview["status"], "accepted")

    def test_preflight_budget_rejects_overwide_task_without_model_call(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
            calls = []
            service = DelegationService(
                {"fixture": workspace},
                model_factory=lambda profile: calls.append(profile),
                preflight_budget=TaskBudget(max_files=2),
            )
            request = DelegationRequest(
                request_id="over-wide",
                workspace_ref="fixture",
                model_profile="qwen2.5-1.5b",
                task=TaskEnvelope(
                    id="wide-task",
                    goal="read",
                    files=("a.py", "b.py", "c.py"),
                ),
            )
            result = service.delegate("caller-a", request)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"]["kind"], "preflight_rejected")
        self.assertEqual(result["error"]["message"], "too_many_files")
        self.assertFalse(result["applied"])
        self.assertEqual(calls, [])

    def test_default_preflight_budget_rejects_overwide_task_without_model_call(self):
        calls = []
        with tempfile.TemporaryDirectory() as temp_dir:
            service = DelegationService(
                {"fixture": temp_dir},
                model_factory=lambda profile: calls.append(profile),
            )
            request = DelegationRequest(
                request_id="wide-default",
                workspace_ref="fixture",
                model_profile="qwen2.5-1.5b",
                task=TaskEnvelope(
                    id="wide-default",
                    goal="широкая задача",
                    files=tuple(f"file-{index}.py" for index in range(6)),
                ),
            )
            result = service.delegate("caller-a", request)

        self.assertEqual(result["error"]["kind"], "preflight_rejected")
        self.assertIn("too_many_files", result["error"]["message"])
        self.assertEqual(calls, [])

    def test_request_rejects_blank_transport_identifiers(self):
        task = TaskEnvelope(id="task-1", goal="read", files=("allowed.py",))
        with self.assertRaises(ValueError):
            DelegationRequest("", "fixture", "qwen2.5-1.5b", task)
        with self.assertRaises(ValueError):
            DelegationRequest("request-1", "", "qwen2.5-1.5b", task)
        with self.assertRaises(ValueError):
            DelegationRequest("request-1", "fixture", "", task)


_PATCH = (
    "diff --git a/value.py b/value.py\n"
    "--- a/value.py\n"
    "+++ b/value.py\n"
    "@@ -1 +1 @@\n"
    "-VALUE = 1\n"
    "+VALUE = 2\n"
)


class DelegationServiceApplyTests(unittest.TestCase):
    def _request(self, *, checks=()):
        return DelegationRequest(
            request_id="request-1",
            workspace_ref="fixture",
            model_profile="qwen2.5-1.5b",
            task=TaskEnvelope(id="task-1", goal="change", files=("value.py",), checks=checks),
        )

    def _candidate(self, patch=_PATCH, checks=None):
        return {
            "message": {
                "role": "assistant",
                "content": json.dumps(
                    {
                        "status": "candidate",
                        "summary": "изменено значение",
                        "patch": patch,
                        "checks": checks if checks is not None else [],
                        "risks": [],
                    },
                    ensure_ascii=False,
                ),
            }
        }

    def test_apply_applies_stored_proposal_and_runs_checks(self):
        import sys

        command = f'"{sys.executable}" -B -c "pass"'
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
            model = SequenceModel(
                [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {"function": {"name": "run_tests", "arguments": {"command": command}}}
                            ],
                        }
                    },
                    self._candidate(
                        checks=[{"command": command, "passed": True, "evidence": "exit_code=0; passed=True"}]
                    ),
                ]
            )
            service = DelegationService({"fixture": workspace}, model_factory=lambda profile: model)
            delegated = service.delegate("caller-a", self._request(checks=(command,)))
            result = service.apply("caller-a", "fixture", "request-1")
            content = (workspace / "value.py").read_text(encoding="utf-8")

        self.assertEqual(delegated["status"], "accepted")
        self.assertEqual(result["status"], "accepted")
        self.assertTrue(result["applied"])
        self.assertEqual(content, "VALUE = 2\n")
        self.assertEqual(model.calls, 2)

    def test_apply_rejects_patch_without_targeted_checks(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            target = workspace / "value.py"
            target.write_text("VALUE = 1\n", encoding="utf-8")
            service = DelegationService(
                {"fixture": workspace},
                model_factory=lambda profile: FakeModel(self._candidate()),
            )
            delegated = service.delegate("caller-a", self._request())
            result = service.apply("caller-a", "fixture", "request-1")
            content = target.read_text(encoding="utf-8")

        self.assertEqual(delegated["status"], "accepted")
        self.assertEqual(result["error"]["kind"], "apply_requires_checks")
        self.assertEqual(content, "VALUE = 1\n")

    def test_apply_rolls_back_when_post_apply_check_fails(self):
        import sys

        # The check passes pre-apply (VALUE = 1) and fails post-apply, forcing rollback.
        command = (
            f'"{sys.executable}" -B -c "import pathlib; '
            "raise SystemExit(0 if pathlib.Path('value.py').read_text().strip() == "
            "'VALUE = 1' else 1)\""
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
            model = SequenceModel(
                [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {"function": {"name": "run_tests", "arguments": {"command": command}}}
                            ],
                        }
                    },
                    self._candidate(
                        checks=[{"command": command, "passed": True, "evidence": "exit_code=0; passed=True"}]
                    ),
                ]
            )
            service = DelegationService({"fixture": workspace}, model_factory=lambda profile: model)
            service.delegate("caller-a", replace(self._request(checks=(command,)), repair_rounds=0))
            result = service.apply("caller-a", "fixture", "request-1")
            content = (workspace / "value.py").read_text(encoding="utf-8")

        self.assertEqual(result["status"], "rejected")
        self.assertNotIn("applied", result)
        self.assertEqual(content, "VALUE = 1\n")
        self.assertEqual(result["error"]["kind"], "post_apply_check_failed")
        self.assertNotIn("workspace_modified", result)
        self.assertTrue(any(e["event"] == "patch_rolled_back" for e in result["audit"]))

    def test_apply_reports_workspace_modified_when_rollback_raises(self):
        import sys

        command = f'"{sys.executable}" -B -c "raise SystemExit(1)"'
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            target = workspace / "value.py"
            target.write_text("VALUE = 1\n", encoding="utf-8")
            model = SequenceModel(
                [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {"function": {"name": "run_tests", "arguments": {"command": command}}}
                            ],
                        }
                    },
                    self._candidate(
                        checks=[{"command": command, "passed": True, "evidence": "exit_code=0; passed=True"}]
                    ),
                ]
            )
            service = DelegationService({"fixture": workspace}, model_factory=lambda profile: model)
            service.delegate("caller-a", replace(self._request(checks=(command,)), repair_rounds=0))

            from local_coding_agent.controller import _post_apply

            real_apply_patch = _post_apply.apply_patch

            def apply_then_fail_reverse(root, patch, reverse=False):
                if reverse:
                    raise RuntimeError("rollback runner unavailable")
                return real_apply_patch(root, patch)

            with patch.object(_post_apply, "apply_patch", side_effect=apply_then_fail_reverse):
                result = service.apply("caller-a", "fixture", "request-1")

            self.assertEqual(result["status"], "rejected")
            self.assertTrue(result["workspace_modified"])
            self.assertTrue(any(r["kind"] == "rollback_failed" for r in result["risks"]))
            self.assertTrue(any(e["event"] == "rollback_failed" for e in result["audit"]))
            self.assertEqual(target.read_text(encoding="utf-8"), "VALUE = 2\n")


    def test_apply_unknown_proposal_fails_without_changes(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
            service = DelegationService({"fixture": workspace}, model_factory=lambda profile: FakeModel(self._candidate()))
            result = service.apply("caller-a", "fixture", "does-not-exist")
            content = (workspace / "value.py").read_text(encoding="utf-8")

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"]["kind"], "unknown_proposal")
        self.assertEqual(content, "VALUE = 1\n")

    def test_apply_rejects_non_accepted_proposal(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
            # A patch touching a file outside the task allowlist is rejected by
            # validation, so the stored proposal is never accepted.
            outside = (
                "diff --git a/other.py b/other.py\n"
                "--- a/other.py\n"
                "+++ b/other.py\n"
                "@@ -1 +1 @@\n"
                "-VALUE = 1\n"
                "+VALUE = 2\n"
            )
            model = FakeModel(self._candidate(patch=outside))
            service = DelegationService({"fixture": workspace}, model_factory=lambda profile: model)
            delegated = service.delegate("caller-a", self._request())
            result = service.apply("caller-a", "fixture", "request-1")

        self.assertEqual(delegated["status"], "rejected")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"]["kind"], "proposal_not_accepted")

    def test_preview_freshness_tracks_workspace_inputs_and_apply_rejects_stale(self):
        import sys

        command = f'"{sys.executable}" -B -c "pass"'
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            target = workspace / "value.py"
            target.write_text("VALUE = 1\n", encoding="utf-8")
            model = SequenceModel(
                [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {"function": {"name": "run_tests", "arguments": {"command": command}}}
                            ],
                        }
                    },
                    self._candidate(
                        checks=[{"command": command, "passed": True, "evidence": "exit_code=0; passed=True"}]
                    ),
                ]
            )
            service = DelegationService({"fixture": workspace}, model_factory=lambda profile: model)
            service.delegate("caller-a", self._request(checks=(command,)))
            fresh = service.proposal_preview("caller-a", "fixture", "request-1")
            target.write_text("VALUE = 1\n# host edit\n", encoding="utf-8")
            stale = service.proposal_preview("caller-a", "fixture", "request-1")
            result = service.apply("caller-a", "fixture", "request-1")
            content = target.read_text(encoding="utf-8")

        self.assertEqual(fresh["freshness"], "current")
        self.assertEqual(fresh["checks"], [command])
        self.assertEqual(stale["freshness"], "stale")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"]["kind"], "stale_workspace")
        self.assertEqual(result["outcome"], "unchanged")
        self.assertEqual(content, "VALUE = 1\n# host edit\n")

    def test_persisted_idempotency_keeps_snapshot_freshness(self):
        import sys

        command = f'"{sys.executable}" -B -c "pass"'
        with tempfile.TemporaryDirectory() as temp_dir, tempfile.TemporaryDirectory() as store_dir:
            workspace = Path(temp_dir)
            target = workspace / "value.py"
            target.write_text("VALUE = 1\n", encoding="utf-8")
            first_service = DelegationService(
                {"fixture": workspace},
                model_factory=lambda profile: FakeModel(self._candidate()),
                idempotency_dir=store_dir,
            )
            first_service.delegate("caller-a", self._request(checks=(command,)))

            target.write_text("VALUE = 1\n# changed\n", encoding="utf-8")
            second_service = DelegationService(
                {"fixture": workspace},
                model_factory=lambda profile: FakeModel(self._candidate()),
                idempotency_dir=store_dir,
            )
            preview = second_service.proposal_preview("caller-a", "fixture", "request-1")
            applied = second_service.apply("caller-a", "fixture", "request-1")
            content_after = target.read_text(encoding="utf-8")

        self.assertEqual(preview["freshness"], "stale")
        self.assertEqual(applied["status"], "failed")
        self.assertEqual(applied["error"]["kind"], "stale_workspace")
        self.assertEqual(applied["outcome"], "unchanged")
        self.assertEqual(content_after, "VALUE = 1\n# changed\n")

    def test_apply_serializes_mutation_pipeline_per_workspace(self):
        import sys

        command = f'"{sys.executable}" -B -c "pass"'
        first_check_entered = Event()
        release_first_check = Event()
        second_started = Event()
        second_finished = Event()
        state = {"active": 0, "max_active": 0}
        state_lock = __import__("threading").Lock()

        def blocking_check(workspace, patch_text):
            with state_lock:
                state["active"] += 1
                state["max_active"] = max(state["max_active"], state["active"])
            first_check_entered.set()
            release_first_check.wait(timeout=5)
            with state_lock:
                state["active"] -= 1
            return False, "held for serialization test"

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
            model = SequenceModel(
                [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {"function": {"name": "run_tests", "arguments": {"command": command}}}
                            ],
                        }
                    },
                    self._candidate(
                        checks=[{"command": command, "passed": True, "evidence": "exit_code=0; passed=True"}]
                    ),
                ]
            )
            service = DelegationService({"fixture": workspace}, model_factory=lambda profile: model)
            service.delegate("caller-a", self._request(checks=(command,)))
            results = []

            def apply_first():
                results.append(service.apply("caller-a", "fixture", "request-1"))

            def apply_second():
                second_started.set()
                results.append(service.apply("caller-a", "fixture", "request-1"))
                second_finished.set()

            with patch("local_coding_agent.controller._post_apply.check_patch_applies", side_effect=blocking_check):
                first = Thread(target=apply_first)
                second = Thread(target=apply_second)
                first.start()
                self.assertTrue(first_check_entered.wait(timeout=2))
                second.start()
                self.assertTrue(second_started.wait(timeout=2))
                self.assertFalse(second_finished.wait(timeout=0.1))
                with state_lock:
                    self.assertEqual(state["max_active"], 1)
                release_first_check.set()
                first.join(timeout=5)
                second.join(timeout=5)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(len(results), 2)
        self.assertTrue(all(result["error"]["kind"] == "stale_workspace" for result in results))

    def test_service_forwards_profile_system_contract_to_controller(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
            recorded_messages = []

            class RecordingModel:
                def chat(self, messages, *, tools=None):
                    recorded_messages.extend(messages)
                    return {"message": {"role": "assistant", "content": json.dumps({"status": "candidate", "summary": "done", "patch": "", "checks": [], "risks": []})}}

            service = DelegationService(
                {"fixture": workspace},
                model_factory=lambda profile: RecordingModel(),
            )
            with patch("local_coding_agent.service.get_profile") as mock_get_profile:
                from local_coding_agent.ollama_adapter import ModelProfile
                mock_get_profile.return_value = ModelProfile(
                    name="custom-p",
                    model="custom-m",
                    system_contract="Specialized System Contract",
                )
                service.delegate(
                    "caller-a",
                    DelegationRequest(
                        request_id="req-custom-contract",
                        workspace_ref="fixture",
                        model_profile="custom-p",
                        task=TaskEnvelope(id="task-1", goal="goal", files=("allowed.py",)),
                    ),
                )

            self.assertEqual(recorded_messages[0]["role"], "system")
            self.assertEqual(recorded_messages[0]["content"], "Specialized System Contract")


def test_delegate_snapshots_only_after_preflight_accepts(tmp_path):
    import local_coding_agent.service as service_module

    for name in ("one.py", "two.py", "three.py"):
        (tmp_path / name).write_text("VALUE = 1\n", encoding="utf-8")
    service = DelegationService(
        {"fixture": tmp_path},
        model_factory=lambda profile: FakeModel({}),
        preflight_budget=TaskBudget(max_files=2),
    )
    task = TaskEnvelope(id="t", goal="update", files=("one.py", "two.py", "three.py"))
    request = DelegationRequest(
        request_id="preflight-snapshot", workspace_ref="fixture", model_profile="qwen2.5-1.5b", task=task
    )
    with patch.object(service_module, "files_snapshot", wraps=service_module.files_snapshot) as snapshot:
        result = service.delegate("caller", request)
    assert result["status"] == "failed" and result["error"]["kind"] == "preflight_rejected"
    assert snapshot.call_count == 0
    preview = service.proposal_preview("caller", "fixture", "preflight-snapshot")
    assert preview["status"] == "failed"


def test_snapshot_failure_completes_reservation_and_notifies_waiters(tmp_path):
    import local_coding_agent.service as service_module

    (tmp_path / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
    model = FakeModel(
        {
            "message": {
                "role": "assistant",
                "content": json.dumps(
                    {"status": "candidate", "summary": "ok", "patch": "", "checks": [], "risks": []}
                ),
            }
        }
    )
    service = DelegationService(
        {"fixture": tmp_path}, model_factory=lambda profile: model, max_cached_results=1
    )
    original = service_module.files_snapshot
    entered, release = Event(), Event()
    state = {"fail_once": True}

    def flaky_snapshot(workspace, names):
        if state["fail_once"]:
            state["fail_once"] = False
            entered.set()
            release.wait(timeout=5)
            raise OSError("synthetic snapshot failure")
        return original(workspace, names)

    task = TaskEnvelope(id="t", goal="update", files=("allowed.py",))
    first_request = DelegationRequest(
        request_id="D", workspace_ref="fixture", model_profile="qwen2.5-1.5b", task=task
    )
    waiter_request = replace(first_request)
    first_completion, waiter_completion = Event(), Event()
    results: dict[str, dict] = {}

    def run_first():
        results["first"] = service.delegate(
            "caller", first_request, completion_event=first_completion
        )

    def run_waiter():
        results["waiter"] = service.delegate(
            "caller", waiter_request, completion_event=waiter_completion
        )

    with patch.object(service_module, "files_snapshot", side_effect=flaky_snapshot):
        first = Thread(target=run_first, daemon=True)
        waiter = Thread(target=run_waiter, daemon=True)
        first.start()
        assert entered.wait(timeout=3)
        waiter.start()
        # The duplicate request is parked on the active reservation instead of creating a second owner.
        import time as _time

        _time.sleep(0.1)
        assert "waiter" not in results
        release.set()
        first.join(timeout=5)
        waiter.join(timeout=5)
        assert not first.is_alive() and not waiter.is_alive()

    assert results["first"]["status"] == "failed"
    assert results["first"]["error"]["kind"] == "controller_error"
    assert results["waiter"]["status"] == "failed"
    assert model.calls == 0
    assert first_completion.is_set() and waiter_completion.is_set()
    preview = service.proposal_preview("caller", "fixture", "D")
    assert preview["status"] == "failed"
    assert preview["request_id"] == "D"

    follow_up = service.delegate(
        "caller",
        DelegationRequest(
            request_id="E", workspace_ref="fixture", model_profile="qwen2.5-1.5b", task=task
        ),
    )
    assert follow_up["status"] == "accepted", follow_up
    assert service.proposal_preview("caller", "fixture", "E")["status"] == "accepted"


def test_persisted_preview_version_is_stable_across_restart_until_recreated(tmp_path):
    import sys

    target = tmp_path / "value.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")
    check = f'"{sys.executable}" -B -c "pass"'
    patch = (
        "diff --git a/value.py b/value.py\n--- a/value.py\n+++ b/value.py\n"
        "@@ -1 +1 @@\n-VALUE = 1\n+VALUE = 2\n"
    )
    store_dir = tmp_path / "idempotency"
    response = {
        "message": {
            "role": "assistant",
            "content": json.dumps({
                "status": "candidate", "summary": "change", "patch": patch, "checks": [], "risks": []
            }),
        }
    }

    def service(max_cached: int = 8, store: Path = store_dir) -> DelegationService:
        return DelegationService(
            {"fixture": tmp_path},
            model_factory=lambda profile: FakeModel(response),
            max_cached_results=max_cached,
            idempotency_dir=store,
        )

    def request(key: str, goal: str = "change") -> DelegationRequest:
        return DelegationRequest(
            request_id=key,
            workspace_ref="fixture",
            model_profile="qwen2.5-1.5b",
            task=TaskEnvelope(id=key, goal=goal, files=("value.py",), checks=(check,)),
        )

    first = service()
    assert first.delegate("caller", request("A"))["status"] == "accepted"
    preview_before = first.proposal_preview("caller", "fixture", "A")
    assert isinstance(preview_before.get("version"), str) and preview_before["version"]

    restarted = service()
    preview_restarted = restarted.proposal_preview("caller", "fixture", "A")
    assert preview_restarted["version"] == preview_before["version"]
    applied = restarted.apply(
        "caller", "fixture", "A", expected_version=preview_restarted["version"]
    )
    assert applied.get("applied") is True, applied
    assert target.read_text(encoding="utf-8") == "VALUE = 2\n"

    # Recreating the same proposal after eviction, with identical diff and goal,
    # must produce a new non-empty version and reject the old confirmation.
    target.write_text("VALUE = 1\n", encoding="utf-8")
    evicting = service(max_cached=1, store=tmp_path / "idempotency-recreate")
    assert evicting.delegate("caller", request("A"))["status"] == "accepted"
    version_one = evicting.proposal_preview("caller", "fixture", "A")["version"]
    assert evicting.delegate("caller", request("B", "other"))["status"] == "accepted"
    assert evicting.delegate("caller", request("A"))["status"] == "accepted"
    version_two = evicting.proposal_preview("caller", "fixture", "A")["version"]
    assert version_two and version_two != version_one
    stale = evicting.apply("caller", "fixture", "A", expected_version=version_one)
    assert stale["status"] == "failed"
    assert stale["error"]["kind"] == "apply_confirmation_mismatch"
    assert target.read_text(encoding="utf-8") == "VALUE = 1\n"


def test_persisted_eviction_does_not_resurrect_old_version_on_restart(tmp_path):
    response = {
        "message": {
            "role": "assistant",
            "content": json.dumps(
                {"status": "candidate", "summary": "ok", "patch": "", "checks": [], "risks": []}
            ),
        }
    }
    store = tmp_path / "store"
    first_workspace = tmp_path / "a"
    second_workspace = tmp_path / "b"
    for workspace in (first_workspace, second_workspace):
        workspace.mkdir()
        (workspace / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")

    first = DelegationService(
        {"a": first_workspace, "b": second_workspace},
        model_factory=lambda profile: FakeModel(response),
        max_cached_results=2,
        idempotency_dir=store,
    )

    def request(workspace_ref: str) -> DelegationRequest:
        return DelegationRequest(
            request_id="same-request",
            workspace_ref=workspace_ref,
            model_profile="qwen2.5-1.5b",
            task=TaskEnvelope(
                id="t", goal="inspect", files=("allowed.py",)
            ),
        )

    assert first.delegate("caller", request("a"))["status"] == "accepted"
    old_version = first.proposal_preview("caller", "a", "same-request")["version"]
    assert first.delegate("caller", request("b"))["status"] == "accepted"

    calls = []
    second = DelegationService(
        {"a": first_workspace, "b": second_workspace},
        model_factory=lambda profile: calls.append(profile) or FakeModel(response),
        max_cached_results=1,
        idempotency_dir=store,
    )
    replayed = second.delegate("caller", request("a"))
    assert replayed["status"] == "accepted"
    assert len(calls) == 1
    new_version = second.proposal_preview("caller", "a", "same-request")["version"]
    assert new_version and new_version != old_version


def test_preview_version_changes_after_eviction_and_old_confirmation_is_rejected(tmp_path):
    import sys

    target = tmp_path / "value.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")
    check = f'"{sys.executable}" -B -c "pass"'
    model = FakeModel(None)

    def patch_with(secret: str) -> dict:
        return {
            "message": {
                "role": "assistant",
                "content": json.dumps(
                    {
                        "status": "candidate",
                        "summary": "change value",
                        "patch": (
                            "diff --git a/value.py b/value.py\n--- a/value.py\n+++ b/value.py\n"
                            "@@ -1 +1 @@\n-VALUE = 1\n"
                            f'+PASSWORD = "{secret}"\n'
                        ),
                        "checks": [],
                        "risks": [],
                    }
                ),
            }
        }

    service = DelegationService(
        {"fixture": tmp_path}, model_factory=lambda profile: model, max_cached_results=1
    )

    def delegate(key: str, secret: str) -> dict:
        model.response = patch_with(secret)
        return service.delegate(
            "caller",
            DelegationRequest(
                request_id=key,
                workspace_ref="fixture",
                model_profile="qwen2.5-1.5b",
                task=TaskEnvelope(id=key, goal="update", files=("value.py",), checks=(check,)),
            ),
        )

    assert delegate("A", "alpha-example")["status"] == "accepted"
    first = service.proposal_preview("caller", "fixture", "A")
    assert delegate("B", "third-example")["status"] == "accepted"
    assert delegate("A", "bravo-example")["status"] == "accepted"
    second = service.proposal_preview("caller", "fixture", "A")
    assert first["patch_masked"] and second["patch_masked"]
    assert first["patch"] == second["patch"]  # masked display is identical
    assert "alpha-example" not in json.dumps(first) and "bravo-example" not in json.dumps(second)
    assert first["version"] != second["version"]

    stale = service.apply("caller", "fixture", "A", expected_version=first["version"])
    assert stale["status"] == "failed" and stale["error"]["kind"] == "apply_confirmation_mismatch"
    assert target.read_text(encoding="utf-8") == "VALUE = 1\n"
    assert "bravo-example" not in json.dumps(stale)

    applied = service.apply("caller", "fixture", "A", expected_version=second["version"])
    assert applied["applied"] is True, applied
    assert target.read_text(encoding="utf-8") == 'PASSWORD = "bravo-example"\n'


def test_service_delegate_forwards_forced_final_schema_through_quality_wrapper(tmp_path, monkeypatch):
    from local_coding_agent.controller import Controller as RealController
    import local_coding_agent.service as service_module

    (tmp_path / "allowed.py").write_text("x" * 500, encoding="utf-8")

    class StructuredModel:
        def __init__(self, responses):
            self.responses = list(responses)
            self.response_formats = []
            self.tools_seen = []

        def chat(self, messages, *, tools=None, response_format=None):
            self.response_formats.append(response_format)
            self.tools_seen.append(tools)
            return self.responses.pop(0)

    model = StructuredModel(
        [
            {
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {"function": {"name": "read_file", "arguments": {"path": "allowed.py"}}}
                    ],
                }
            },
            {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {"status": "candidate", "summary": "done", "patch": "", "checks": [], "risks": []}
                    ),
                }
            },
        ]
    )

    def controller_factory(client, workspace, **kwargs):
        return RealController(client, workspace, max_context_bytes=2000, **kwargs)

    monkeypatch.setattr(service_module, "Controller", controller_factory)
    service = DelegationService({"fixture": tmp_path}, model_factory=lambda profile: model)
    result = service.delegate(
        "caller",
        DelegationRequest(
            request_id="service-schema",
            workspace_ref="fixture",
            model_profile="qwen2.5-1.5b",
            task=TaskEnvelope(id="schema", goal="read the file", files=("allowed.py",)),
        ),
    )
    assert result["status"] == "accepted", result
    assert result["model_calls"] == 2
    assert len(model.response_formats) == 2
    assert model.response_formats[0] is None
    schema = model.response_formats[1]
    assert schema["type"] == "json_schema"
    assert schema["json_schema"]["name"] == "final_result"
    assert set(schema["json_schema"]["schema"]["required"]) == {
        "status", "summary", "patch", "checks", "risks"
    }
    assert model.tools_seen[1] == []


if __name__ == "__main__":
    unittest.main()
