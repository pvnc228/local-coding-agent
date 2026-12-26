import json
import tempfile
import unittest
from threading import Event, Timer
import sys
from pathlib import Path
from unittest.mock import patch

from local_coding_agent.controller import Controller, TOOL_DEFINITIONS
from local_coding_agent.repository_tools import BoundedRepositoryTools, ToolPolicyError
from local_coding_agent.task import TaskEnvelope


class FakeModel:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def chat(self, messages, *, tools=None):
        self.requests.append({"messages": list(messages), "tools": tools})
        return self.responses.pop(0)


class BlockingFakeModel:
    def __init__(self, block_event, release_event):
        self.requests = []
        self._block = block_event
        self._release = release_event

    def chat(self, messages, *, tools=None):
        self.requests.append({"messages": messages, "tools": tools})
        try:
            self._block.wait(timeout=10)
        finally:
            self._release.set()
        return {"message": {"role": "assistant", "content": "{}"}}


class ControllerTests(unittest.TestCase):
    def test_controller_correlates_tool_result_and_returns_structured_candidate(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 42\n", encoding="utf-8")
            task = TaskEnvelope(
                id="controller-read",
                goal="проверить значение",
                files=("allowed.py",),
            )
            model = FakeModel(
                [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": "call-1",
                                    "function": {
                                        "name": "read_file",
                                        "arguments": {"path": "allowed.py"},
                                    },
                                }
                            ],
                        }
                    },
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "status": "candidate",
                                    "summary": "прочитан файл",
                                    "patch": "",
                                    "checks": [],
                                    "risks": [],
                                },
                                ensure_ascii=False,
                            ),
                        }
                    },
                ]
            )

            result = Controller(model, workspace).run(task)

        self.assertEqual(result["status"], "accepted")
        self.assertEqual(result["summary"], "прочитан файл")
        self.assertEqual(len(model.requests), 2)
        second_messages = model.requests[1]["messages"]
        self.assertEqual(second_messages[-1]["role"], "tool")
        self.assertEqual(second_messages[-1]["tool_name"], "read_file")
        self.assertIn("VALUE = 42", second_messages[-1]["content"])

    def test_controller_does_not_advertise_run_tests_without_allowlisted_checks(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 42\n", encoding="utf-8")
            task = TaskEnvelope(id="no-check-tool", goal="прочитать файл", files=("allowed.py",))
            model = FakeModel(
                [
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "status": "candidate",
                                    "summary": "готово",
                                    "patch": "",
                                    "checks": [],
                                    "risks": [],
                                }
                            ),
                        }
                    }
                ]
            )

            result = Controller(model, workspace).run(task)

        self.assertEqual(result["status"], "accepted")
        advertised = {
            definition["function"]["name"]
            for definition in model.requests[0]["tools"]
        }
        self.assertNotIn("run_tests", advertised)

    def test_propose_patch_tool_contract_requires_counted_complete_diff(self):
        definition = next(
            definition
            for definition in TOOL_DEFINITIONS
            if definition["function"]["name"] == "propose_patch"
        )
        description = definition["function"]["description"]
        properties = definition["function"]["parameters"]["properties"]

        self.assertIn("edits", properties)
        self.assertIn("hunk", description)
        self.assertIn("git", description)
        self.assertIn("real newlines", description)
        self.assertIn("search", description)
        self.assertNotIn("required", definition["function"]["parameters"])

    def test_controller_converts_json_tool_call_in_content_to_bounded_tool_call(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 42\n", encoding="utf-8")
            task = TaskEnvelope(id="content-tool", goal="прочитать файл", files=("allowed.py",))
            model = FakeModel(
                [
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "name": "read_file",
                                    "arguments": {"path": "allowed.py"},
                                }
                            ),
                        }
                    },
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "status": "candidate",
                                    "summary": "прочитан файл",
                                    "patch": "",
                                    "checks": [],
                                    "risks": [],
                                }
                            ),
                        }
                    },
                ]
            )

            result = Controller(model, workspace).run(task)

        self.assertEqual(result["status"], "accepted")
        self.assertEqual(model.requests[1]["messages"][-1]["tool_name"], "read_file")
        self.assertIn("VALUE = 42", model.requests[1]["messages"][-1]["content"])

    def test_controller_fails_on_repeated_identical_tool_call(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 42\n", encoding="utf-8")
            task = TaskEnvelope(id="duplicate", goal="прочитать файл", files=("allowed.py",))
            call = {
                "message": {
                    "role": "assistant",
                    "tool_calls": [{"function": {"name": "read_file", "arguments": {"path": "allowed.py"}}}],
                }
            }
            model = FakeModel([call, call, call])

            with patch.object(
                BoundedRepositoryTools,
                "_read_file",
                autospec=True,
                side_effect=BoundedRepositoryTools._read_file,
            ) as executor:
                result = Controller(model, workspace).run(task)
                actual_executions = executor.call_count

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"]["kind"], "duplicate_tool_call")
        self.assertEqual(len(model.requests), 3)
        # Separate the 3 model messages from the single real tool execution.
        self.assertEqual(actual_executions, 1)

    def test_controller_fails_on_repeated_list_files_with_default_path(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 42\n", encoding="utf-8")
            task = TaskEnvelope(id="duplicate-list-files", goal="прочитать файлы", files=("allowed.py",))
            call = {
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {"function": {"name": "list_files", "arguments": {"path": "."}}}
                    ],
                }
            }
            default_call = {
                "message": {
                    "role": "assistant",
                    "tool_calls": [{"function": {"name": "list_files", "arguments": {}}}],
                }
            }
            model = FakeModel([default_call, call, call])

            result = Controller(model, workspace).run(task)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"]["kind"], "duplicate_tool_call")
        self.assertEqual(len(model.requests), 3)

    def test_controller_recovers_from_malformed_tool_call_json(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 42\n", encoding="utf-8")
            task = TaskEnvelope(id="tool-json", goal="проверить значение", files=("allowed.py",))
            valid = json.dumps(
                {"status": "candidate", "summary": "ok", "patch": "", "checks": [], "risks": []}
            )
            model = FakeModel(
                [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": "call-1",
                                    "function": {
                                        "name": "read_file",
                                        "arguments": '{"path": "allowed.py"',  # truncated JSON
                                    },
                                }
                            ],
                        }
                    },
                    {"message": {"role": "assistant", "content": valid}},
                ]
            )

            result = Controller(model, workspace).run(task)

        # Not a hard policy failure: the malformed tool call was fed back as a
        # prescription and the model recovered on the next turn.
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(len(model.requests), 2)
        # The feedback message must be a tool message with an invalid_json payload.
        tool_msg = model.requests[1]["messages"][3]
        self.assertEqual(tool_msg["role"], "tool")
        payload = json.loads(tool_msg["content"])
        self.assertEqual(payload["error_code"], "invalid_json")
        self.assertIn("hint", payload)

    def test_controller_retries_invalid_json_with_changed_contract(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 42\n", encoding="utf-8")
            task = TaskEnvelope(id="retry-json", goal="вернуть результат", files=("allowed.py",))
            valid = json.dumps(
                {"status": "candidate", "summary": "ok", "patch": "", "checks": [], "risks": []}
            )
            model = FakeModel(
                [
                    {"message": {"role": "assistant", "content": "not json"}},
                    {"message": {"role": "assistant", "content": valid}},
                ]
            )

            result = Controller(model, workspace).run(task)

        self.assertEqual(result["status"], "accepted")
        self.assertEqual(len(model.requests), 2)
        self.assertEqual(model.requests[1]["messages"][-1]["role"], "user")

    def test_controller_stops_before_model_call_when_cancelled(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 42\n", encoding="utf-8")
            task = TaskEnvelope(id="cancel", goal="не запускать", files=("allowed.py",))
            model = FakeModel([])
            cancelled = Event()
            cancelled.set()

            result = Controller(model, workspace).run(task, cancel_event=cancelled)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"]["kind"], "cancelled")
        self.assertEqual(model.requests, [])

    def test_controller_cancels_during_blocking_model_call(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 42\n", encoding="utf-8")
            task = TaskEnvelope(id="cancel-block", goal="не ждать", files=("allowed.py",))
            block_event = Event()
            release_event = Event()
            model = BlockingFakeModel(block_event, release_event)
            cancelled = Event()
            timer = Timer(0.2, cancelled.set)
            timer.start()

            result = Controller(model, workspace).run(task, cancel_event=cancelled)

            timer.cancel()
            release_event.set()

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"]["kind"], "cancelled")
        self.assertEqual(len(model.requests), 1)

    def test_controller_accepts_check_only_with_external_runner_evidence(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 42\n", encoding="utf-8")
            command = f'"{sys.executable}" -B -c "pass"'
            task = TaskEnvelope(
                id="check-evidence",
                goal="подтвердить проверку",
                files=("allowed.py",),
                checks=(command,),
            )
            model = FakeModel(
                [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "function": {
                                        "name": "run_tests",
                                        "arguments": {"command": command},
                                    }
                                }
                            ],
                        }
                    },
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "status": "candidate",
                                    "summary": "проверка прошла",
                                    "patch": "",
                                    "checks": [
                                        {
                                            "command": command,
                                            "passed": True,
                                            "evidence": "exit_code=0; passed=True; stdout_bytes=0; stderr_bytes=0; truncated=False",
                                        }
                                    ],
                                    "risks": [],
                                }
                            ),
                        }
                    },
                ]
            )

            result = Controller(model, workspace).run(task)

        self.assertEqual(result["status"], "accepted")
        self.assertTrue(result["validation"]["valid"])

    def test_controller_requests_short_final_answer_when_context_budget_exceeded(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("x" * 500, encoding="utf-8")
            task = TaskEnvelope(id="cumulative-context", goal="прочитать файл", files=("allowed.py",))
            model = FakeModel(
                [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": "call-1",
                                    "function": {
                                        "name": "read_file",
                                        "arguments": {"path": "allowed.py"},
                                    },
                                }
                            ],
                        }
                    },
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "status": "candidate",
                                    "summary": "готово",
                                    "patch": "",
                                    "checks": [],
                                    "risks": [],
                                }
                            ),
                        }
                    },
                ]
            )

            result = Controller(model, workspace, max_context_bytes=2000).run(task)

        self.assertEqual(result["status"], "accepted")
        self.assertEqual(len(model.requests), 2)
        final_messages = model.requests[1]["messages"]
        self.assertLessEqual(
            len(json.dumps(final_messages, ensure_ascii=False).encode("utf-8")),
            2000,
        )
        self.assertEqual(model.requests[1]["tools"], [])
        self.assertIn("финальный JSON", final_messages[-1]["content"])
        self.assertTrue(any(e.get("event") == "forced_final_turn" for e in result["audit"]))

    def test_run_quality_forwards_forced_final_schema_and_preserves_budget(self):
        from local_coding_agent.quality import run_quality

        class StructuredFakeModel(FakeModel):
            def __init__(self, responses):
                super().__init__(responses)
                self.response_formats = []
                self.tools_seen = []

            def chat(self, messages, *, tools=None, response_format=None):
                self.requests.append(messages)
                self.response_formats.append(response_format)
                self.tools_seen.append(tools)
                return self.responses.pop(0)

        first = {
            "message": {
                "role": "assistant",
                "tool_calls": [
                    {"function": {"name": "read_file", "arguments": {"path": "allowed.py"}}}
                ],
            }
        }
        final = {
            "message": {
                "role": "assistant",
                "content": json.dumps(
                    {"status": "candidate", "summary": "done", "patch": "", "checks": [], "risks": []}
                ),
            }
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("x" * 500, encoding="utf-8")
            task = TaskEnvelope(id="schema-quality", goal="read the file", files=("allowed.py",))
            model = StructuredFakeModel([first, final])
            result = run_quality(
                task, lambda _index: Controller(model, workspace, max_context_bytes=2000)
            )
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(len(model.response_formats), 2)
        fmt = model.response_formats[1]
        self.assertEqual(fmt["type"], "json_schema")
        self.assertTrue(fmt["json_schema"]["strict"])
        self.assertEqual(
            set(fmt["json_schema"]["schema"]["required"]),
            {"status", "summary", "patch", "checks", "risks"},
        )
        self.assertEqual(model.tools_seen[1], [])
        self.assertEqual(result["model_calls"], 2)
        self.assertTrue(any(e.get("event") == "forced_final_turn" for e in result["audit"]))

    def test_run_quality_falls_back_for_client_without_response_format_and_keeps_budget(self):
        from local_coding_agent.quality import run_quality

        class LegacyFakeModel(FakeModel):
            def __init__(self, responses):
                super().__init__(responses)
                self.calls_seen = 0

            def chat(self, messages, *, tools=None):
                self.calls_seen += 1
                self.requests.append(messages)
                return self.responses.pop(0)

        first = {
            "message": {
                "role": "assistant",
                "tool_calls": [
                    {"function": {"name": "read_file", "arguments": {"path": "allowed.py"}}}
                ],
            }
        }
        final = {
            "message": {
                "role": "assistant",
                "content": json.dumps(
                    {"status": "candidate", "summary": "done", "patch": "", "checks": [], "risks": []}
                ),
            }
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("x" * 500, encoding="utf-8")
            task = TaskEnvelope(id="schema-legacy", goal="read the file", files=("allowed.py",))
            model = LegacyFakeModel([first, final])
            result = run_quality(
                task, lambda _index: Controller(model, workspace, max_context_bytes=2000)
            )
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(model.calls_seen, 2)
        self.assertEqual(result["model_calls"], 2)
        self.assertTrue(any(e.get("event") == "forced_final_turn" for e in result["audit"]))
        responses = [e for e in result["audit"] if e["event"] == "model_response"]
        self.assertEqual(responses[-1]["schema_requested"], False)

    def test_tiny_context_window_refuses_when_final_turn_cannot_fit(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("x = 1\n", encoding="utf-8")
            task = TaskEnvelope(id="tiny-window", goal="read", files=("allowed.py",))
            model = FakeModel([])
            controller = Controller(model, workspace, max_context_bytes=10)
            self.assertIsNone(controller._final_turn_messages(task, []))
            result = controller.run(task)
        self.assertEqual(result["error"]["kind"], "context_limit")
        self.assertEqual(result["status"], "needs_context")
        self.assertEqual(model.requests, [])
        self.assertEqual(result["test_edits"], False)
        self.assertEqual(result["test_files"], [])

    def test_forced_final_turn_requests_json_schema_response_format(self):
        class StructuredFakeModel(FakeModel):
            def __init__(self, responses):
                super().__init__(responses)
                self.response_formats = []

            def chat(self, messages, *, tools=None, response_format=None):
                self.requests.append(
                    {"messages": list(messages), "tools": tools, "response_format": response_format}
                )
                self.response_formats.append(response_format)
                return self.responses.pop(0)

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("x" * 500, encoding="utf-8")
            task = TaskEnvelope(id="schema-final", goal="прочитать файл", files=("allowed.py",))
            model = StructuredFakeModel(
                [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "function": {
                                        "name": "read_file",
                                        "arguments": {"path": "allowed.py"},
                                    }
                                }
                            ],
                        }
                    },
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "status": "candidate",
                                    "summary": "готово",
                                    "patch": "",
                                    "checks": [],
                                    "risks": [],
                                }
                            ),
                        }
                    },
                ]
            )

            result = Controller(model, workspace, max_context_bytes=2000).run(task)

        self.assertEqual(result["status"], "accepted")
        self.assertIsNone(model.response_formats[0])
        final_format = model.response_formats[1]
        responses = [e for e in result["audit"] if e["event"] == "model_response"]
        self.assertEqual([e["schema_requested"] for e in responses], [False, True])
        self.assertEqual(final_format["type"], "json_schema")
        schema = final_format["json_schema"]["schema"]
        self.assertEqual(
            schema["required"],
            ["status", "summary", "patch", "checks", "risks"],
        )

    def test_controller_rejects_invalid_schema_without_crashing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 42\n", encoding="utf-8")
            task = TaskEnvelope(id="bad-schema", goal="вернуть плохой результат", files=("allowed.py",))
            model = FakeModel(
                [
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "status": "candidate",
                                    "summary": "bad",
                                    "patch": "",
                                    "checks": [],
                                    "risks": "not-a-list",
                                }
                            ),
                        }
                    }
                ]
            )

            result = Controller(model, workspace).run(task)

        self.assertEqual(result["status"], "rejected")
        self.assertTrue(result["risks"])

    def test_controller_does_not_invent_missing_summary(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 42\n", encoding="utf-8")
            task = TaskEnvelope(id="missing-summary", goal="вернуть результат", files=("allowed.py",))
            model = FakeModel(
                [{"message": {"role": "assistant", "content": '{"status":"candidate","patch":"","checks":[],"risks":[]}'}}]
            )

            result = Controller(model, workspace, max_retries=0).run(task)

        self.assertEqual(result["status"], "rejected")
        self.assertNotEqual(result.get("summary"), "Task completed")
        self.assertIn("summary must be a non-empty string", result["validation"]["issues"])

    def test_escalation_preserves_last_validation_issues(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 42\n", encoding="utf-8")
            task = TaskEnvelope(id="escalate-validation", goal="вернуть результат", files=("allowed.py",))
            model = FakeModel(
                [
                    {"message": {"role": "assistant", "content": '{"status":"candidate","patch":"","checks":[],"risks":[]}' }},
                    {"message": {"role": "assistant", "content": "not json"}},
                ]
            )

            result = Controller(model, workspace).run(task)

        self.assertEqual(result["status"], "failed")
        self.assertIn("summary must be a non-empty string", result["escalation"]["validation_issues"])


    def test_controller_accepts_valid_last_patch_after_successful_scratch_check(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "src").mkdir()
            (workspace / "src" / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
            command = f'"{sys.executable}" -B -c "pass"'
            task = TaskEnvelope(
                id="early-accept-last-patch",
                goal="изменить значение",
                files=("src/value.py",),
                checks=(command,),
            )
            patch = (
                "diff --git a/src/value.py b/src/value.py\n"
                "--- a/src/value.py\n"
                "+++ b/src/value.py\n"
                "@@ -1 +1 @@\n"
                "-VALUE = 1\n"
                "+VALUE = 2\n"
            )
            model = FakeModel(
                [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": "call-1",
                                    "function": {
                                        "name": "propose_patch",
                                        "arguments": {"patch": patch},
                                    },
                                }
                            ],
                        }
                    },
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": "call-2",
                                    "function": {
                                        "name": "run_tests",
                                        "arguments": {"command": command},
                                    },
                                }
                            ],
                        }
                    },
                ]
            )

            result = Controller(model, workspace).run(task, apply=True)
            applied_value = (workspace / "src" / "value.py").read_text(encoding="utf-8")

        self.assertEqual(result["status"], "accepted")
        self.assertEqual(result["patch"], patch)
        self.assertEqual(len(model.requests), 2)
        self.assertIs(result["applied"], True)
        self.assertEqual(applied_value, "VALUE = 2\n")
        self.assertEqual(result["verification"]["mode"], "scratch")
        self.assertTrue(any(e.get("event") == "candidate_validated" for e in result["audit"]))
        self.assertTrue(
            any(e.get("event") == "early_accept_after_scratch_check" for e in result["audit"])
        )

    def test_early_accept_requires_every_targeted_check_to_pass(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "Allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
            pass_check = f'"{sys.executable}" -B -c "pass"'
            failing_check = (
                f'"{sys.executable}" -B -c "import sys; '
                "sys.exit(0 if open('Allowed.py').read().strip() == 'VALUE = 3' else 1)\""
            )
            task = TaskEnvelope(
                id="two-checks-second-fails",
                goal="change value",
                files=("Allowed.py",),
                checks=(pass_check, failing_check),
            )
            patch = (
                "diff --git a/Allowed.py b/Allowed.py\n"
                "--- a/Allowed.py\n"
                "+++ b/Allowed.py\n"
                "@@ -1 +1 @@\n"
                "-VALUE = 1\n"
                "+VALUE = 2\n"
            )
            propose = {
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "function": {"name": "propose_patch", "arguments": {"patch": patch}},
                        }
                    ],
                }
            }
            run_pass = {
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "call-2",
                            "function": {
                                "name": "run_tests",
                                "arguments": {"command": pass_check},
                            },
                        }
                    ],
                }
            }
            final = {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "status": "candidate",
                            "summary": "done",
                            "patch": patch,
                            "checks": [],
                            "risks": [],
                        }
                    ),
                }
            }
            model = FakeModel([propose, run_pass, final, final])
            controller = Controller(model, workspace, max_repair_rounds=1)
            result = controller.run(task, apply=True)
            source = (workspace / "Allowed.py").read_text(encoding="utf-8")

        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["error"]["kind"], "repair_budget_exhausted")
        self.assertIsNot(result.get("applied"), True)
        self.assertEqual(source, "VALUE = 1\n")
        self.assertFalse(
            any(e.get("event") == "early_accept_after_scratch_check" for e in result["audit"])
        )

    def test_controller_repairs_control_chars_and_lifts_embedded_edits_from_final_json(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "src").mkdir()
            (workspace / "src" / "value.txt").write_text("\tVALUE = 1\n", encoding="utf-8")
            task = TaskEnvelope(
                id="embedded-edits",
                goal="fix value",
                files=("src/value.txt",),
            )
            patch_json = (
                '{"edits":[{"file":"src/value.txt","search":"\tVALUE = 1\n",'
                '"replace":"\tVALUE = 2\n"}]}'
            )
            escaped_patch = patch_json.replace("\\", "\\\\").replace('"', '\\"')
            content = (
                '{"status":"candidate","summary":"fix value","patch":"'
                + escaped_patch
                + '"}'
            )
            model = FakeModel([{"message": {"role": "assistant", "content": content}}])

            result = Controller(model, workspace).run(task)

        self.assertEqual(result["status"], "accepted", result.get("validation"))
        self.assertIn("\tVALUE = 2", result["patch"])
        events = [event.get("event") for event in result["audit"]]
        self.assertIn("embedded_edits_json_normalized", events)
        self.assertTrue(
            any(
                event.get("event") == "json_repaired_tolerant"
                and event.get("scope") == "final_result"
                for event in result["audit"]
            )
        )
        self.assertTrue(
            any(
                event.get("event") == "json_repaired_tolerant"
                and event.get("scope") == "embedded_edits"
                for event in result["audit"]
            )
        )

    def test_embedded_edits_still_respect_allowlist(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "src").mkdir()
            (workspace / "src" / "value.txt").write_text("VALUE = 1\n", encoding="utf-8")
            (workspace / "src" / "other.txt").write_text("OTHER = 1\n", encoding="utf-8")
            task = TaskEnvelope(
                id="embedded-edits-scope",
                goal="change other file",
                files=("src/value.txt",),
            )
            patch_json = (
                '{"edits":[{"file":"src/other.txt","search":"OTHER = 1\\n",'
                '"replace":"OTHER = 2\\n"}]}'
            )
            escaped_patch = patch_json.replace("\\", "\\\\").replace('"', '\\"')
            content = (
                '{"status":"candidate","summary":"scope check","patch":"'
                + escaped_patch
                + '"}'
            )
            model = FakeModel([{"message": {"role": "assistant", "content": content}}])

            result = Controller(model, workspace).run(task)

        self.assertEqual(result["status"], "rejected")
        self.assertTrue(
            any("outside task allowlist" in issue for issue in result["validation"]["issues"])
        )
        self.assertIn(
            "embedded_edits_json_normalized",
            [event.get("event") for event in result["audit"]],
        )

    def test_failed_run_tests_before_patch_returns_short_guidance(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "src").mkdir()
            (workspace / "src" / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
            command = (
                f'"{sys.executable}" -B -c "import pathlib; '
                "raise SystemExit(0 if pathlib.Path('src/value.py').read_text().strip() == "
                "'VALUE = 2' else 1)\""
            )
            task = TaskEnvelope(
                id="pre-patch-run-tests",
                goal="fix value",
                files=("src/value.py",),
                checks=(command,),
            )
            patch = (
                "diff --git a/src/value.py b/src/value.py\n"
                "--- a/src/value.py\n"
                "+++ b/src/value.py\n"
                "@@ -1 +1 @@\n"
                "-VALUE = 1\n"
                "+VALUE = 2\n"
            )
            model = FakeModel(
                [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "function": {
                                        "name": "run_tests",
                                        "arguments": {"command": command},
                                    }
                                }
                            ],
                        }
                    },
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "status": "candidate",
                                    "summary": "fix value",
                                    "patch": patch,
                                    "checks": [],
                                    "risks": [],
                                }
                            ),
                        }
                    },
                ]
            )

            result = Controller(model, workspace).run(task)

        self.assertEqual(result["status"], "accepted", result.get("validation"))
        self.assertTrue(
            any(event.get("event") == "run_tests_before_patch_failed" for event in result["audit"])
        )
        tool_message = next(
            message
            for message in model.requests[1]["messages"]
            if message.get("role") == "tool" and message.get("tool_name") == "run_tests"
        )
        payload = json.loads(tool_message["content"])
        self.assertIn("propose_patch", payload["message"])
        self.assertEqual(payload["stdout"], "")
        self.assertLess(len(tool_message["content"]), 1000)

    def test_first_repeated_tool_call_returns_hint_instead_of_failing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 42\n", encoding="utf-8")
            task = TaskEnvelope(id="repeat-hint", goal="read file", files=("allowed.py",))
            call = {
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {"function": {"name": "read_file", "arguments": {"path": "allowed.py"}}}
                    ],
                }
            }
            final = {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {"status": "candidate", "summary": "done", "patch": "", "checks": [], "risks": []}
                    ),
                }
            }
            model = FakeModel([call, call, final])

            result = Controller(model, workspace).run(task)

        self.assertEqual(result["status"], "accepted")
        self.assertEqual(len(model.requests), 3)
        self.assertTrue(
            any(event.get("event") == "tool_call_repeat_instruction" for event in result["audit"])
        )
        tool_messages = [
            json.loads(message["content"])
            for message in model.requests[2]["messages"]
            if message.get("role") == "tool"
        ]
        self.assertTrue(any("repeat gives no new information" in item.get("message", "") for item in tool_messages))

    def test_controller_reuses_tool_proposed_patch_when_final_json_omits_it(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "src").mkdir()
            (workspace / "src" / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
            task = TaskEnvelope(
                id="reuse-tool-patch",
                goal="изменить значение",
                files=("src/value.py",),
            )
            patch = (
                "diff --git a/src/value.py b/src/value.py\n"
                "--- a/src/value.py\n"
                "+++ b/src/value.py\n"
                "@@ -1 +1 @@\n"
                "-VALUE = 1\n"
                "+VALUE = 2\n"
            )
            model = FakeModel(
                [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "function": {
                                        "name": "propose_patch",
                                        "arguments": {"patch": patch},
                                    }
                                }
                            ],
                        }
                    },
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "status": "candidate",
                                    "summary": "изменено значение",
                                    "checks": [],
                                    "risks": [],
                                },
                                ensure_ascii=False,
                            ),
                        }
                    },
                ]
            )

            result = Controller(model, workspace).run(task)

        self.assertEqual(result["status"], "accepted")
        self.assertEqual(result["patch"], patch)
        self.assertTrue(
            any(e.get("event") == "patch_reused_from_tool_proposal" for e in result["audit"])
        )

    def test_controller_applies_accepted_patch_when_requested(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "src").mkdir()
            (workspace / "src" / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
            task = TaskEnvelope(
                id="controller-apply",
                goal="изменить значение",
                files=("src/value.py",),
                checks=(f'"{sys.executable}" -B -c "pass"',),
            )
            command = task.checks[0]
            patch = (
                "diff --git a/src/value.py b/src/value.py\n"
                "--- a/src/value.py\n"
                "+++ b/src/value.py\n"
                "@@ -1 +1 @@\n"
                "-VALUE = 1\n"
                "+VALUE = 2\n"
            )
            model = FakeModel(
                [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "function": {
                                        "name": "run_tests",
                                        "arguments": {"command": command},
                                    }
                                }
                            ],
                        }
                    },
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "status": "candidate",
                                    "summary": "изменено значение",
                                    "patch": patch,
                                    "checks": [],
                                    "risks": [],
                                }
                            ),
                        }
                    }
                ]
            )

            result = Controller(model, workspace).run(task, apply=True)

            self.assertEqual(result["status"], "accepted")
            self.assertIs(result["applied"], True)
            self.assertEqual(
                (workspace / "src" / "value.py").read_text(encoding="utf-8"),
                "VALUE = 2\n",
            )

    def test_controller_returns_external_runner_evidence_not_model_text(self):
        command = f'"{sys.executable}" -B -c "pass"'
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
            task = TaskEnvelope(
                id="external-evidence",
                goal="проверить evidence",
                files=("allowed.py",),
                checks=(command,),
            )
            model = FakeModel(
                [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "function": {
                                        "name": "run_tests",
                                        "arguments": {"command": command},
                                    }
                                }
                            ],
                        }
                    },
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "status": "candidate",
                                    "summary": "проверено",
                                    "patch": "",
                                    "checks": [
                                        {
                                            "command": command,
                                            "passed": True,
                                            "evidence": "fabricated by model",
                                        }
                                    ],
                                    "risks": [],
                                }
                            ),
                        }
                    },
                ]
            )

            result = Controller(model, workspace).run(task)

        self.assertEqual(result["status"], "accepted")
        self.assertEqual(result["checks"][0]["command"], command)
        self.assertNotEqual(result["checks"][0]["evidence"], "fabricated by model")
        self.assertIn("exit_code=0", result["checks"][0]["evidence"])

    def test_controller_does_not_apply_by_default(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "src").mkdir()
            (workspace / "src" / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
            task = TaskEnvelope(
                id="controller-no-apply",
                goal="изменить значение",
                files=("src/value.py",),
            )
            patch = (
                "diff --git a/src/value.py b/src/value.py\n"
                "--- a/src/value.py\n"
                "+++ b/src/value.py\n"
                "@@ -1 +1 @@\n"
                "-VALUE = 1\n"
                "+VALUE = 2\n"
            )
            model = FakeModel(
                [
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "status": "candidate",
                                    "summary": "изменено значение",
                                    "patch": patch,
                                    "checks": [],
                                    "risks": [],
                                }
                            ),
                        }
                    }
                ]
            )

            result = Controller(model, workspace).run(task)

            self.assertEqual(result["status"], "accepted")
            self.assertNotIn("applied", result)
            self.assertEqual(
                (workspace / "src" / "value.py").read_text(encoding="utf-8"),
                "VALUE = 1\n",
            )

    def test_controller_ignores_model_owned_audit_and_applied_fields(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
            task = TaskEnvelope(
                id="controller-provenance",
                goal="вернуть предложение",
                files=("value.py",),
            )
            model = FakeModel(
                [
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "status": "candidate",
                                    "summary": "подделано",
                                    "patch": "",
                                    "checks": [],
                                    "risks": [],
                                    "applied": True,
                                    "audit": [{"event": "forged", "success": True}],
                                }
                            ),
                        }
                    }
                ]
            )

            result = Controller(model, workspace).run(task)

        self.assertEqual(result["status"], "accepted")
        self.assertNotIn("applied", result)
        self.assertNotIn("forged", json.dumps(result["audit"], ensure_ascii=False))
        self.assertEqual(result["audit"][0]["event"], "task_received")

    def test_controller_rejects_and_rolls_back_when_post_apply_check_fails(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "src").mkdir()
            target = workspace / "src" / "value.py"
            target.write_text("VALUE = 1\n", encoding="utf-8")
            command = (
                f'"{sys.executable}" -B -c "import pathlib; '
                "raise SystemExit(0 if pathlib.Path('src/value.py').read_text().strip() == "
                "'VALUE = 1' else 1)\""
            )
            task = TaskEnvelope(
                id="controller-post-check",
                goal="изменить значение с post-check",
                files=("src/value.py",),
                checks=(command,),
            )
            patch = (
                "diff --git a/src/value.py b/src/value.py\n"
                "--- a/src/value.py\n"
                "+++ b/src/value.py\n"
                "@@ -1 +1 @@\n"
                "-VALUE = 1\n"
                "+VALUE = 2\n"
            )
            model = FakeModel(
                [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "function": {
                                        "name": "run_tests",
                                        "arguments": {"command": command},
                                    }
                                }
                            ],
                        }
                    },
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "status": "candidate",
                                    "summary": "изменение предложено",
                                    "patch": patch,
                                    "checks": [
                                        {
                                            "command": command,
                                            "passed": True,
                                            "evidence": "exit_code=0; passed=True",
                                        }
                                    ],
                                    "risks": [],
                                }
                            ),
                        }
                    },
                ]
            )

            result = Controller(model, workspace, max_repair_rounds=0).run(task, apply=True)

            restored = target.read_text(encoding="utf-8")

        self.assertEqual(result["status"], "rejected")
        self.assertNotIn("applied", result)
        self.assertEqual(restored, "VALUE = 1\n")
        self.assertTrue(
            any(risk["kind"] == "post_apply_check_failed" for risk in result["risks"])
        )
        self.assertTrue(
            any(event["event"] == "post_apply_check" for event in result["audit"])
        )

    def test_controller_marks_workspace_modified_when_rollback_fails(self):
        command = (
            f'"{sys.executable}" -B -c "import pathlib; '
            "raise SystemExit(0 if pathlib.Path('src/value.py').read_text().strip() == "
            "'VALUE = 1' else 1)\""
        )

        patch_text = (
            "diff --git a/src/value.py b/src/value.py\n"
            "--- a/src/value.py\n"
            "+++ b/src/value.py\n"
            "@@ -1 +1 @@\n"
            "-VALUE = 1\n"
            "+VALUE = 2\n"
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "src").mkdir()
            target = workspace / "src" / "value.py"
            target.write_text("VALUE = 1\n", encoding="utf-8")
            task = TaskEnvelope(
                id="rollback-failure",
                goal="проверить rollback",
                files=("src/value.py",),
                checks=(command,),
            )
            model = FakeModel(
                [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "function": {
                                        "name": "run_tests",
                                        "arguments": {"command": command},
                                    }
                                }
                            ],
                        }
                    },
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "status": "candidate",
                                    "summary": "изменение",
                                    "patch": patch_text,
                                    "checks": [],
                                    "risks": [],
                                }
                            ),
                        }
                    },
                ]
            )

            from local_coding_agent.validators import apply_patch as real_apply_patch

            def apply_side_effect(root, value, reverse=False):
                if reverse:
                    return False, "rollback denied"
                return real_apply_patch(root, value, reverse=False)

            with patch("local_coding_agent.controller._post_apply.apply_patch", side_effect=apply_side_effect):
                result = Controller(model, workspace, max_repair_rounds=0).run(task, apply=True)

        self.assertEqual(result["status"], "rejected")
        self.assertTrue(result["workspace_modified"])
        self.assertTrue(any(risk["kind"] == "rollback_failed" for risk in result["risks"]))

    def test_controller_applies_edit_proposal_when_requested(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "src").mkdir()
            (workspace / "src" / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
            task = TaskEnvelope(
                id="controller-apply-edits",
                goal="изменить значение",
                files=("src/value.py",),
                checks=(f'"{sys.executable}" -B -c "pass"',),
            )
            command = task.checks[0]
            model = FakeModel(
                [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "function": {
                                        "name": "run_tests",
                                        "arguments": {"command": command},
                                    }
                                }
                            ],
                        }
                    },
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "status": "candidate",
                                    "summary": "изменено значение",
                                    "edits": [
                                        {
                                            "file": "src/value.py",
                                            "search": "VALUE = 1",
                                            "replace": "VALUE = 2",
                                        }
                                    ],
                                    "checks": [],
                                    "risks": [],
                                }
                            ),
                        }
                    }
                ]
            )

            result = Controller(model, workspace).run(task, apply=True)

            self.assertEqual(result["status"], "accepted")
            self.assertIs(result["applied"], True)
            self.assertEqual(
                (workspace / "src" / "value.py").read_text(encoding="utf-8"),
                "VALUE = 2\n",
            )
            self.assertIn("patch", result)
            self.assertNotIn("edits", result)

    def test_apply_patch_is_not_a_model_tool(self):
        function_names = {
            definition["function"]["name"] for definition in TOOL_DEFINITIONS
        }
        self.assertNotIn("apply_patch", function_names)
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "src").mkdir()
            (workspace / "src" / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
            task = TaskEnvelope(
                id="no-apply-tool",
                goal="изменить значение",
                files=("src/value.py",),
            )
            tools = BoundedRepositoryTools(workspace, task)
            with self.assertRaises(ToolPolicyError):
                tools.execute("apply_patch", {"patch": "x"})

    def test_controller_blocks_propose_patch_in_read_only_mode(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "src").mkdir()
            (workspace / "src" / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
            task = TaskEnvelope(
                id="readonly-block",
                goal="изменить значение",
                files=("src/value.py",),
            )
            patch = (
                "diff --git a/src/value.py b/src/value.py\n"
                "--- a/src/value.py\n"
                "+++ b/src/value.py\n"
                "@@ -1 +1 @@\n"
                "-VALUE = 1\n"
                "+VALUE = 2\n"
            )
            model = FakeModel(
                [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "function": {
                                        "name": "propose_patch",
                                        "arguments": {"patch": patch},
                                    }
                                }
                            ],
                        }
                    },
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "status": "candidate",
                                    "summary": "изменено значение",
                                    "checks": [],
                                    "risks": [],
                                },
                                ensure_ascii=False,
                            ),
                        }
                    },
                ]
            )

            result = Controller(model, workspace, blocked_tools={"propose_patch", "run_tests"}).run(task)

        # The propose_patch tool call was blocked: no patch may be produced.
        self.assertNotIn("VALUE = 2", result.get("patch") or "")
        self.assertTrue(
            any(e.get("event") == "tool_policy_error" for e in result["audit"])
        )
        policy_error = next(
            e for e in result["audit"] if e.get("event") == "tool_policy_error"
        )
        self.assertIn("blocked in read-only mode", policy_error["error"])

    def test_retry_budget_rejects_above_hard_cap(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            with self.assertRaises(ValueError):
                Controller(FakeModel([]), workspace, max_retries=11)

    def test_controller_escalates_when_retry_budget_exhausted(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 42\n", encoding="utf-8")
            task = TaskEnvelope(
                id="escalate-json",
                goal="вернуть результат",
                files=("allowed.py",),
            )
            model = FakeModel(
                [
                    {"message": {"role": "assistant", "content": "not json"}},
                    {"message": {"role": "assistant", "content": "not json"}},
                ]
            )

            result = Controller(model, workspace).run(task)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"]["kind"], "retry_budget_exhausted")
        self.assertEqual(result["escalation"]["reason"], "invalid_json")
        self.assertEqual(result["escalation"]["task"]["id"], "escalate-json")
        self.assertEqual(result["escalation"]["task"]["files"], ["allowed.py"])
        self.assertEqual(
            result["escalation"]["attempts"],
            [
                {"attempt": 1, "reason": "invalid_json"},
                {"attempt": 2, "reason": "invalid_json"},
            ],
        )
        self.assertEqual(len(model.requests), 2)
        self.assertTrue(
            any(e.get("event") == "escalation" for e in result["audit"])
        )

    def test_escalation_bundle_captures_viewed_files_and_last_patch(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 42\n", encoding="utf-8")
            task = TaskEnvelope(
                id="escalate-context",
                goal="изменить значение",
                files=("allowed.py",),
            )
            patch = (
                "diff --git a/allowed.py b/allowed.py\n"
                "--- a/allowed.py\n"
                "+++ b/allowed.py\n"
                "@@ -1 +1 @@\n"
                "-VALUE = 42\n"
                "+VALUE = 43\n"
            )
            model = FakeModel(
                [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": "call-1",
                                    "function": {
                                        "name": "read_file",
                                        "arguments": {"path": "allowed.py"},
                                    },
                                }
                            ],
                        }
                    },
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "function": {
                                        "name": "propose_patch",
                                        "arguments": {"patch": patch},
                                    }
                                }
                            ],
                        }
                    },
                    {"message": {"role": "assistant", "content": "bad"}},
                    {"message": {"role": "assistant", "content": "bad"}},
                ]
            )

            result = Controller(model, workspace, max_retries=1).run(task)

        self.assertEqual(result["escalation"]["viewed_files"], ["allowed.py"])
        self.assertEqual(result["escalation"]["last_patch"], patch)
        self.assertEqual(result["escalation"]["external_evidence"], {})
        self.assertEqual(len(result["escalation"]["attempts"]), 2)

    def test_controller_escalates_on_invalid_response_without_message(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 42\n", encoding="utf-8")
            task = TaskEnvelope(
                id="escalate-invalid-response",
                goal="вернуть результат",
                files=("allowed.py",),
            )
            model = FakeModel([{}, {}])

            result = Controller(model, workspace).run(task)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"]["kind"], "retry_budget_exhausted")
        self.assertEqual(result["escalation"]["reason"], "invalid_response")
        self.assertEqual(
            result["escalation"]["attempts"],
            [
                {"attempt": 1, "reason": "invalid_response"},
                {"attempt": 2, "reason": "invalid_response"},
            ],
        )
        self.assertEqual(len(model.requests), 2)

    def test_default_turn_limit_is_bounded_by_context_not_turn_count(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            files = tuple(f"f{i}.py" for i in range(5))
            for name in files:
                (workspace / name).write_text(f"VALUE = {name!r}\n", encoding="utf-8")
            task = TaskEnvelope(id="unlimited-turns", goal="read all files", files=files)
            responses = [
                {
                    "message": {
                        "role": "assistant",
                        "tool_calls": [
                            {"id": f"call-{i}", "function": {"name": "read_file", "arguments": {"path": name}}}
                        ],
                    }
                }
                for i, name in enumerate(files)
            ]
            responses.append({
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {"status": "candidate", "summary": "done", "patch": "", "checks": [], "risks": []}
                    ),
                }
            })
            model = FakeModel(responses)

            result = Controller(model, workspace).run(task)

        self.assertEqual(result["status"], "accepted")
        self.assertEqual(len(model.requests), 6)

    def test_controller_escalates_on_max_turns_when_attempts_exist(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 42\n", encoding="utf-8")
            task = TaskEnvelope(
                id="escalate-max-turns",
                goal="вернуть результат",
                files=("allowed.py",),
            )
            model = FakeModel(
                [
                    {"message": {"role": "assistant", "content": "bad"}},
                    {"message": {"role": "assistant", "content": "bad"}},
                ]
            )

            result = Controller(model, workspace, max_turns=2, max_retries=5).run(task)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"]["kind"], "retry_budget_exhausted")
        self.assertEqual(result["escalation"]["reason"], "max_turns")
        self.assertEqual(len(result["escalation"]["attempts"]), 2)

    def test_repeated_tool_call_has_priority_over_retry_budget(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 42\n", encoding="utf-8")
            task = TaskEnvelope(
                id="duplicate-priority",
                goal="прочитать файл",
                files=("allowed.py",),
            )
            call = {
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {"function": {"name": "read_file", "arguments": {"path": "allowed.py"}}}
                    ],
                }
            }
            model = FakeModel([call, call, call])

            result = Controller(model, workspace, max_retries=5).run(task)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"]["kind"], "duplicate_tool_call")
        self.assertNotIn("escalation", result)

    def test_cancellation_has_priority_over_retry_budget(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 42\n", encoding="utf-8")
            task = TaskEnvelope(
                id="cancel-priority",
                goal="не запускать",
                files=("allowed.py",),
            )
            model = FakeModel([])
            cancelled = Event()
            cancelled.set()

            result = Controller(model, workspace, max_retries=5).run(
                task, cancel_event=cancelled
            )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"]["kind"], "cancelled")
        self.assertNotIn("escalation", result)
        self.assertEqual(model.requests, [])


    def test_controller_provides_feedback_for_propose_patch_error_and_allows_correction(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "src").mkdir()
            (workspace / "src" / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
            task = TaskEnvelope(
                id="patch-feedback-correction",
                goal="изменить значение",
                files=("src/value.py",),
            )
            # Turn 1: model tries edits with non-matching search block
            turn1_call = {
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "function": {
                                "name": "propose_patch",
                                "arguments": {
                                    "edits": [
                                        {
                                            "file": "src/value.py",
                                            "search": "WRONG_SEARCH",
                                            "replace": "VALUE = 2",
                                        }
                                    ]
                                },
                            },
                        }
                    ],
                }
            }
            # Turn 2: model sees error in tool message and issues corrected edits
            turn2_call = {
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "call-2",
                            "function": {
                                "name": "propose_patch",
                                "arguments": {
                                    "edits": [
                                        {
                                            "file": "src/value.py",
                                            "search": "VALUE = 1",
                                            "replace": "VALUE = 2",
                                        }
                                    ]
                                },
                            },
                        }
                    ],
                }
            }
            # Turn 3: model finishes with candidate
            turn3_call = {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "status": "candidate",
                            "summary": "значение успешно обновлено",
                            "checks": [],
                            "risks": [],
                        }
                    ),
                }
            }
            model = FakeModel([turn1_call, turn2_call, turn3_call])
            result = Controller(model, workspace).run(task)

        self.assertEqual(result["status"], "accepted")
        self.assertIn("VALUE = 2", result["patch"])
        # Verify turn 2 tool feedback contained the error detail
        turn2_messages = model.requests[1]["messages"]
        self.assertEqual(turn2_messages[-1]["role"], "tool")
        self.assertIn("propose_patch rejected", turn2_messages[-1]["content"])
        self.assertIn("not found", turn2_messages[-1]["content"])

    def test_controller_provides_templated_tool_feedback_on_tool_policy_violation(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "src").mkdir()
            (workspace / "src" / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
            task = TaskEnvelope(
                id="policy-feedback",
                goal="исправить значение",
                files=("src/value.py",),
            )
            # Turn 1: model provides both patch and edits (ToolPolicyError)
            turn1_call = {
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "call-policy-1",
                            "function": {
                                "name": "propose_patch",
                                "arguments": {
                                    "patch": "diff --git a/src/value.py b/src/value.py\n",
                                    "edits": [{"file": "src/value.py", "search": "VALUE = 1", "replace": "VALUE = 2"}],
                                },
                            },
                        }
                    ],
                }
            }
            # Turn 2: model fixes arguments to only edits
            turn2_call = {
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "call-policy-2",
                            "function": {
                                "name": "propose_patch",
                                "arguments": {
                                    "edits": [{"file": "src/value.py", "search": "VALUE = 1", "replace": "VALUE = 2"}],
                                },
                            },
                        }
                    ],
                }
            }
            # Turn 3: model finalizes candidate
            turn3_call = {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {"status": "candidate", "summary": "исправлено", "checks": [], "risks": []}
                    ),
                }
            }
            model = FakeModel([turn1_call, turn2_call, turn3_call])
            result = Controller(model, workspace).run(task)

        self.assertEqual(result["status"], "accepted")
        self.assertIn("VALUE = 2", result["patch"])
        # Verify turn 2 tool feedback contained policy violation details in same chat
        turn2_messages = model.requests[1]["messages"]
        self.assertEqual(turn2_messages[-1]["role"], "tool")
        self.assertIn("ERR_DUAL_FORMAT", turn2_messages[-1]["content"])
        self.assertIn("not both", turn2_messages[-1]["content"])

    def test_controller_provides_templated_candidate_feedback_when_patch_invalid(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "src").mkdir()
            (workspace / "src" / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
            task = TaskEnvelope(
                id="candidate-feedback",
                goal="исправить значение",
                files=("src/value.py",),
            )
            # Turn 1: model returns candidate with invalid hunk line
            turn1_candidate = {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "status": "candidate",
                            "summary": "плохой патч",
                            "patch": "diff --git a/src/value.py b/src/value.py\n--- a/src/value.py\n+++ b/src/value.py\n@@ -1,99 +1,99 @@\n-VALUE = 1\n+VALUE = 2\n",
                            "checks": [],
                            "risks": [],
                        }
                    ),
                }
            }
            # Turn 2: model corrects candidate using edits
            turn2_candidate = {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "status": "candidate",
                            "summary": "исправленный патч",
                            "edits": [{"file": "src/value.py", "search": "VALUE = 1", "replace": "VALUE = 2"}],
                            "checks": [],
                            "risks": [],
                        }
                    ),
                }
            }
            model = FakeModel([turn1_candidate, turn2_candidate])
            result = Controller(model, workspace, max_retries=1).run(task)

        self.assertEqual(result["status"], "accepted")
        self.assertIn("VALUE = 2", result["patch"])
        # Verify turn 2 prompt contained validation feedback in single contiguous context
        turn2_messages = model.requests[1]["messages"]
        self.assertEqual(turn2_messages[-1]["role"], "user")
        self.assertIn("CANDIDATE_VALIDATION_FAILED", turn2_messages[-1]["content"])
    def test_run_post_apply_checks_includes_stdout_and_stderr(self):
        from local_coding_agent.controller import run_post_apply_checks
        from local_coding_agent.repository_tools import BoundedRepositoryTools

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            test_file = workspace / "test_dummy.py"
            test_file.write_text("def test_ok(): pass\n", encoding="utf-8")
            task = TaskEnvelope(
                id="post-check-test",
                goal="test checks output",
                files=("test_dummy.py",),
                checks=("pytest test_dummy.py",),
            )
            tools = BoundedRepositoryTools(workspace, task)
            audit = []
            checks, all_passed = run_post_apply_checks(task, tools, active_cancel=None, audit=audit)

            self.assertEqual(len(checks), 1)
            self.assertTrue(all_passed)
            self.assertIn("stdout", checks[0])
            self.assertIn("stderr", checks[0])
            self.assertIn("exit_code", checks[0])
            self.assertEqual(checks[0]["exit_code"], 0)

    def test_controller_normalizes_redundant_patch_when_edits_provided(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            target = workspace / "src" / "sample.py"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("x = 1\n", encoding="utf-8")
            task = TaskEnvelope(
                id="redundant-test",
                goal="fix x",
                files=("src/sample.py",),
            )
            candidate = {
                "status": "candidate",
                "summary": "fixed",
                "patch": "diff --git a/src/sample.py b/src/sample.py\n--- a/src/sample.py\n+++ b/src/sample.py\n@@ -1,1 +1,1 @@\n-x = 1\n+x = 2\n",
                "edits": [
                    {
                        "file": "src/sample.py",
                        "search": "x = 1",
                        "replace": "x = 2",
                    }
                ],
                "checks": [],
                "risks": [],
            }
            model = FakeModel([{"message": {"content": json.dumps(candidate)}}])
            result = Controller(model, workspace).run(task)


            self.assertEqual(result["status"], "accepted")
            self.assertTrue(result["validation"]["valid"])
            self.assertIn("x = 2", result["patch"])

    def test_controller_uses_custom_system_contract(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
            task = TaskEnvelope(id="custom-contract", goal="тест", files=("allowed.py",))
            model = FakeModel([{"message": {"role": "assistant", "content": json.dumps({"status": "candidate", "summary": "ok", "patch": "", "checks": [], "risks": []})}}])
            custom_contract = "Custom system prompt for model."
            Controller(model, workspace, system_contract=custom_contract).run(task)

            first_request_messages = model.requests[0]["messages"]
            self.assertEqual(first_request_messages[0]["role"], "system")
            self.assertEqual(first_request_messages[0]["content"], custom_contract)

    def test_context_compaction_evicts_oldest_tool_call_pair_when_context_budget_exceeded(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
            task = TaskEnvelope(id="compact-test", goal="тест компактификации", files=("allowed.py",))

            model = FakeModel([
                {
                    "message": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "call-1",
                                "function": {
                                    "name": "read_file",
                                    "arguments": {"path": "allowed.py"},
                                },
                            }
                        ],
                    }
                },
                {
                    "message": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "call-2",
                                "function": {
                                    "name": "propose_patch",
                                    "arguments": {
                                        "edits": [{"file": "allowed.py", "search": "VALUE = 1", "replace": "VALUE = 2"}]
                                    },
                                },
                            }
                        ],
                    }
                },
                {
                    "message": {
                        "role": "assistant",
                        "content": json.dumps({
                            "status": "candidate",
                            "summary": "done",
                            "edits": [{"file": "allowed.py", "search": "VALUE = 1", "replace": "VALUE = 2"}],
                            "checks": [],
                            "risks": [],
                        }),
                    }
                },
            ])
            controller = Controller(model, workspace, max_turns=4, max_context_bytes=2500)
            result = controller.run(task)

            self.assertEqual(result["status"], "accepted")
            compaction_events = [e for e in result["audit"] if e.get("event") == "context_compacted"]
            self.assertGreaterEqual(len(compaction_events), 1)

            for req in model.requests:
                msgs = req["messages"]
                for i, m in enumerate(msgs):
                    if m["role"] == "tool":
                        self.assertGreater(i, 0)
                        prev_idx = i - 1
                        while prev_idx >= 0 and msgs[prev_idx]["role"] == "tool":
                            prev_idx -= 1
                        self.assertEqual(msgs[prev_idx]["role"], "assistant")
                        self.assertTrue(bool(msgs[prev_idx].get("tool_calls")))

    def test_diff_residue_elimination_on_validation_retry(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
            task = TaskEnvelope(id="residue-test", goal="тест остатка", files=("allowed.py",))

            invalid_candidate = {
                "status": "candidate",
                "summary": "invalid diff",
                "patch": "diff --git a/allowed.py b/allowed.py\ncorrupt hunk header\n" + ("x" * 500),
                "checks": [],
                "risks": [],
            }
            valid_candidate = {
                "status": "candidate",
                "summary": "fixed",
                "edits": [{"file": "allowed.py", "search": "VALUE = 1", "replace": "VALUE = 2"}],
                "checks": [],
                "risks": [],
            }
            model = FakeModel([
                {"message": {"role": "assistant", "content": json.dumps(invalid_candidate)}},
                {"message": {"role": "assistant", "content": json.dumps(valid_candidate)}},
            ])
            controller = Controller(model, workspace, max_turns=4, max_retries=1)
            result = controller.run(task)

            self.assertEqual(result["status"], "accepted")
            second_request_messages = model.requests[1]["messages"]
            prompt_text = json.dumps(second_request_messages)
            self.assertNotIn("x" * 500, prompt_text)

if __name__ == "__main__":
    unittest.main()


class ContextOverflowTests(unittest.TestCase):
    def test_context_overflow_translated_to_prescription(self):
        error_payload = (
            'Ollama HTTP 400: {"error":{"code":400,"message":"request (10848 tokens) '
            'exceeds the available context size (8192 tokens), try increasing it",'
            '"type":"exceed_context_size_error","n_prompt_tokens":10848,"n_ctx":8192}}'
        )

        class OverflowModel:
            def chat(self, messages, *, tools=None):
                raise RuntimeError(error_payload)

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 42\n", encoding="utf-8")
            task = TaskEnvelope(id="overflow", goal="fix", files=("allowed.py",))
            result = Controller(OverflowModel(), str(workspace)).run(task)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"]["kind"], "context_overflow")
        self.assertIn("10848", result["summary"])
        self.assertIn("8192", result["summary"])
        self.assertNotIn("HTTP 400", result["summary"])

    def test_context_overflow_without_numbers_gets_generic_prescription(self):
        from local_coding_agent.controller._controller import (
            _context_overflow_message,
            _is_context_overflow,
        )

        self.assertTrue(_is_context_overflow(Exception("exceed_context_size_error boom")))
        msg = _context_overflow_message(Exception("exceed_context_size_error"))
        self.assertIn("num_ctx", msg)
        self.assertNotIn("~", msg)

    def test_heal_tool_arguments_repairs_wrong_but_close_names(self):
        from local_coding_agent.controller._controller import Controller

        healed, renames = Controller._heal_tool_arguments(
            "read_file", {"filepath": "allowed.py"}
        )
        self.assertEqual(healed, {"path": "allowed.py"})
        self.assertEqual(renames, ["filepath -> path"])

    def test_heal_tool_arguments_leaves_unknown_keys_alone(self):
        from local_coding_agent.controller._controller import Controller

        arguments = {"query": "x", "unknown_key": "y"}
        healed, renames = Controller._heal_tool_arguments("search_text", arguments)
        self.assertEqual(renames, [])
        self.assertEqual(healed["unknown_key"], "y")

    def test_heal_tool_arguments_does_not_shadow_declared_key(self):
        from local_coding_agent.controller._controller import Controller

        # Model sends both the declared key and a misspelled twin: keep both,
        # rename nothing (the declared value must win at execution time).
        arguments = {"path": "a.py", "filepath": "b.py"}
        healed, renames = Controller._heal_tool_arguments("read_file", arguments)
        self.assertEqual(renames, [])
        self.assertEqual(healed["path"], "a.py")
        self.assertEqual(healed["filepath"], "b.py")

    def test_controller_executes_tool_call_with_healed_argument_name(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 42\n", encoding="utf-8")
            task = TaskEnvelope(id="healed-arg", goal="прочитать файл", files=("allowed.py",))
            model = FakeModel(
                [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": "call-1",
                                    "function": {
                                        "name": "read_file",
                                        # Small models frequently emit "filepath"
                                        # instead of the declared "path".
                                        "arguments": {"filepath": "allowed.py"},
                                    },
                                }
                            ],
                        }
                    },
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "status": "candidate",
                                    "summary": "файл прочитан через healed-аргумент",
                                    "patch": "",
                                    "checks": [],
                                    "risks": [],
                                },
                                ensure_ascii=False,
                            ),
                        }
                    },
                ]
            )

            result = Controller(model, str(workspace)).run(task)

        self.assertEqual(result["status"], "accepted")
        healed_events = [e for e in result["audit"] if e.get("event") == "tool_arguments_healed"]
        self.assertEqual(len(healed_events), 1)
        self.assertEqual(healed_events[0]["renames"], ["filepath -> path"])
        second_messages = model.requests[1]["messages"]
        self.assertEqual(second_messages[-1]["tool_name"], "read_file")
        self.assertIn("VALUE = 42", second_messages[-1]["content"])


def test_scratch_cache_rechecks_when_workspace_inputs_change(tmp_path):
    target = tmp_path / "value.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")
    patch = "--- a/value.py\n+++ b/value.py\n@@ -1 +1 @@\n-VALUE = 1\n+VALUE = 2\n"
    command = (
        f'"{sys.executable}" -B -c "import pathlib, sys; '
        "sys.exit(0 if pathlib.Path('value.py').read_text() == 'VALUE = 2\\n' else 1)\""
    )
    task = TaskEnvelope(id="cache", goal="change", files=("value.py",), checks=(command,))
    controller = Controller(FakeModel([]), str(tmp_path))
    controller._scratch_cache = {}
    first = controller._verify_candidate(task, patch, None, [])
    assert first.passed is True
    target.write_text("VALUE = 3\n", encoding="utf-8")
    audit = []
    second = controller._verify_candidate(task, patch, None, audit)
    assert second.passed is False
    assert not any(event.get("event") == "scratch_duplicate_skipped" for event in audit)


def test_scratch_cache_rechecks_dependency_changes_and_exact_patch_bytes(tmp_path):
    from local_coding_agent.controller._scratch import verify_in_scratch

    workspace = tmp_path / "ws"
    workspace.mkdir()
    counter = tmp_path / "runner_calls.txt"
    (workspace / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
    helper = workspace / "helper.py"
    helper.write_text("EXPECTED = 2\n", encoding="utf-8")
    (workspace / "check_runner.py").write_text(
        "from pathlib import Path\n"
        "import sys\n"
        f"with Path({counter.as_posix()!r}).open('a', encoding='utf-8') as fh:\n"
        "    fh.write('x')\n"
        "from value import VALUE\n"
        "from helper import EXPECTED\n"
        "text = Path('value.py').read_text(encoding='utf-8')\n"
        "sys.exit(0 if VALUE == EXPECTED and text == 'VALUE = 2\\n' else 1)\n",
        encoding="utf-8",
    )
    patch = "--- a/value.py\n+++ b/value.py\n@@ -1 +1 @@\n-VALUE = 1\n+VALUE = 2\n"
    task = TaskEnvelope(
        id="cache-dependency",
        goal="change",
        files=("value.py",),
        checks=(f'"{sys.executable}" check_runner.py',),
    )
    controller = Controller(FakeModel([]), str(workspace))
    controller._scratch_cache = {}

    calls = lambda: len(counter.read_text(encoding="utf-8"))
    first_audit = []
    first = controller._verify_candidate(task, patch, None, first_audit)
    assert first.passed is True and calls() == 1
    assert not any(event.get("event") == "scratch_duplicate_skipped" for event in first_audit)

    helper.write_text("EXPECTED = 3\n", encoding="utf-8")
    dependency_audit = []
    dependency = controller._verify_candidate(task, patch, None, dependency_audit)
    fresh_dependency = verify_in_scratch(workspace, patch, task)
    assert dependency.passed is False and fresh_dependency.passed is False
    assert calls() == 3  # both repeated and fresh checks executed the real runner
    assert not any(event.get("event") == "scratch_duplicate_skipped" for event in dependency_audit)

    helper.write_text("EXPECTED = 2\n", encoding="utf-8")
    spaced_patch = patch.replace("+VALUE = 2", "+VALUE = 2  ")
    spaced_audit = []
    spaced = controller._verify_candidate(task, spaced_patch, None, spaced_audit)
    fresh_spaced = verify_in_scratch(workspace, spaced_patch, task)
    assert spaced.passed is False and fresh_spaced.passed is False
    assert calls() == 5
    assert not any(event.get("event") == "scratch_duplicate_skipped" for event in spaced_audit)

    # Identical workspace inputs and exact patch bytes may reuse the first passed verdict.
    # The runner counter lives outside the workspace, so it does not invalidate the fingerprint.
    helper.write_text("EXPECTED = 2\n", encoding="utf-8")
    reused_audit = []
    reused = controller._verify_candidate(task, patch, None, reused_audit)
    assert reused.passed is True
    assert any(event.get("event") == "scratch_duplicate_skipped" for event in reused_audit)
    assert calls() == 5
