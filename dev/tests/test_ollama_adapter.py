import json
import time
import unittest

from local_coding_agent.ollama_adapter import (
    ModelProfile,
    OllamaClient,
    OllamaError,
)


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def request(self, method, path, body, headers, timeout):
        self.requests.append(
            {
                "method": method,
                "path": path,
                "body": body,
                "headers": headers,
                "timeout": timeout,
            }
        )
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class StreamingFakeTransport:
    """Transport with both request() and stream(); stream yields chunks."""

    def __init__(self, chunk_bytes):
        self.chunk_bytes = list(chunk_bytes)
        self.requests = []

    def request(self, method, path, body, headers, timeout):
        self.requests.append((method, path, body, headers, timeout))
        raise AssertionError("buffered request should not be called for streaming path")

    def stream(self, method, path, body, headers, timeout):
        self.requests.append((method, path, body, headers, timeout))
        for chunk in self.chunk_bytes:
            yield chunk


class OllamaClientTests(unittest.TestCase):
    def setUp(self):
        self.profile = ModelProfile(
            name="small-coder",
            model="qwen2.5:1.5b",
            endpoint="http://127.0.0.1:11434",
            think=False,
            temperature=0,
            num_ctx=4096,
            num_predict=256,
            keep_alive="10m",
            timeout_seconds=7,
        )

    def test_chat_sends_utf8_request_with_profile_limits(self):
        transport = FakeTransport(
            [
                (
                    200,
                    json.dumps(
                        {"message": {"role": "assistant", "content": "готово"}},
                        ensure_ascii=False,
                    ).encode("utf-8"),
                )
            ]
        )
        client = OllamaClient(self.profile, transport=transport)

        result = client.chat(
            [{"role": "user", "content": "Исправь русский текст"}],
            tools=[{"type": "function", "function": {"name": "read_file"}}],
        )

        self.assertEqual(result["message"]["content"], "готово")
        request = transport.requests[0]
        self.assertEqual(request["method"], "POST")
        self.assertEqual(request["path"], "/api/chat")
        self.assertEqual(request["headers"]["Content-Type"], "application/json; charset=utf-8")
        self.assertEqual(request["timeout"], 7)
        payload = json.loads(request["body"].decode("utf-8"))
        self.assertEqual(payload["model"], "qwen2.5:1.5b")
        self.assertFalse(payload["stream"])
        self.assertFalse(payload["think"])
        self.assertEqual(payload["keep_alive"], "10m")
        self.assertEqual(payload["options"], {"temperature": 0, "num_ctx": 4096, "num_predict": 256})
        self.assertEqual(payload["messages"][0]["content"], "Исправь русский текст")
        self.assertEqual(payload["tools"][0]["function"]["name"], "read_file")

    def test_chat_omits_think_when_profile_leaves_server_default(self):
        profile = ModelProfile(
            name="server-default",
            model="qwen3:8b",
            think=None,
        )
        transport = FakeTransport(
            [(200, b'{"message":{"role":"assistant","content":"ok"}}')]
        )

        OllamaClient(profile, transport=transport).chat([{"role": "user", "content": "hi"}])

        payload = json.loads(transport.requests[0]["body"].decode("utf-8"))
        self.assertNotIn("think", payload)

    def test_chat_uses_larger_bounded_budget_for_thinking(self):
        profile = ModelProfile(
            name="thinking",
            model="qwen3:8b",
            think=True,
            num_ctx=1024,
            num_predict=256,
            thinking_num_predict=2048,
        )
        transport = FakeTransport(
            [(200, b'{"message":{"role":"assistant","content":"ok"}}')]
        )

        OllamaClient(profile, transport=transport).chat([{"role": "user", "content": "hi"}])

        payload = json.loads(transport.requests[0]["body"].decode("utf-8"))
        self.assertTrue(payload["think"])
        self.assertEqual(payload["options"]["num_predict"], 1024)

    def test_chat_strips_reasoning_from_response_and_follow_up_history(self):
        transport = FakeTransport(
            [
                (
                    200,
                    json.dumps(
                        {
                            "message": {
                                "role": "assistant",
                                "thinking": "secret internal reasoning",
                                "content": '<think>secret tag</think>{"status":"candidate"}',
                            }
                        }
                    ).encode("utf-8"),
                ),
                (200, b'{"message":{"role":"assistant","content":"done"}}'),
            ]
        )
        client = OllamaClient(
            ModelProfile(name="small", model="qwen3:8b", think=True),
            transport=transport,
        )

        first = client.chat([{"role": "user", "content": "make a patch"}])
        client.chat([{"role": "user", "content": "continue"}, first["message"]])

        self.assertEqual(first["message"]["content"], '{"status":"candidate"}')
        self.assertNotIn("thinking", first["message"])
        follow_up = json.loads(transport.requests[1]["body"].decode("utf-8"))
        history = follow_up["messages"]
        self.assertNotIn("secret internal reasoning", json.dumps(history))
        self.assertNotIn("secret tag", json.dumps(history))

    def test_thinking_length_response_raises_explicit_error(self):
        transport = FakeTransport(
            [
                (
                    200,
                    b'{"message":{"role":"assistant","content":"{\\"status\\":"},"done":true,"done_reason":"length"}',
                )
            ]
        )

        with self.assertRaises(OllamaError) as ctx:
            OllamaClient(
                ModelProfile(name="thinking", model="qwen3:8b", think=True),
                transport=transport,
            ).chat([{"role": "user", "content": "return json"}])

        self.assertEqual(ctx.exception.kind, "thinking_truncated")

    def test_streaming_thinking_length_response_raises_explicit_error(self):
        profile = ModelProfile(name="thinking", model="qwen3:8b", think=True)
        chunks = [
            json.dumps(
                {"message": {"role": "assistant", "content": "partial"}}
            ).encode("utf-8")
            + b"\n",
            json.dumps(
                {
                    "message": {"role": "assistant", "content": ""},
                    "done": True,
                    "done_reason": "length",
                }
            ).encode("utf-8")
            + b"\n",
        ]

        with self.assertRaises(OllamaError) as ctx:
            OllamaClient(profile, transport=StreamingFakeTransport(chunks)).chat(
                [{"role": "user", "content": "return json"}]
            )

        self.assertEqual(ctx.exception.kind, "thinking_truncated")

    def test_loaded_models_uses_get_api_ps_and_returns_json(self):
        transport = FakeTransport([(200, b'{"models":[{"name":"qwen2.5:1.5b"}]}')])
        client = OllamaClient(self.profile, transport=transport)

        result = client.loaded_models()

        self.assertEqual(result["models"][0]["name"], "qwen2.5:1.5b")
        self.assertEqual(transport.requests[0]["method"], "GET")
        self.assertEqual(transport.requests[0]["path"], "/api/ps")
        self.assertIsNone(transport.requests[0]["body"])

    def test_available_models_uses_get_api_tags_and_returns_json(self):
        transport = FakeTransport([(200, b'{"models":[{"name":"qwen2.5:1.5b"}]}')])
        client = OllamaClient(self.profile, transport=transport)

        result = client.available_models()

        self.assertEqual(result["models"][0]["name"], "qwen2.5:1.5b")
        self.assertEqual(transport.requests[0]["method"], "GET")
        self.assertEqual(transport.requests[0]["path"], "/api/tags")
        self.assertIsNone(transport.requests[0]["body"])

    def test_unload_model_requests_zero_keep_alive(self):
        transport = FakeTransport([(200, b'{"done":true}')])
        client = OllamaClient(self.profile, transport=transport)

        result = client.unload_model()

        self.assertTrue(result["done"])
        request = transport.requests[0]
        self.assertEqual(request["method"], "POST")
        self.assertEqual(request["path"], "/api/generate")
        payload = json.loads(request["body"].decode("utf-8"))
        self.assertEqual(payload, {"model": "qwen2.5:1.5b", "stream": False, "keep_alive": 0})

    def test_http_and_invalid_json_fail_as_normalized_ollama_errors(self):
        http_transport = FakeTransport([(503, b'{"error":"model unavailable"}')])
        client = OllamaClient(self.profile, transport=http_transport)

        with self.assertRaisesRegex(OllamaError, "HTTP 503") as http_error:
            client.chat([])
        self.assertEqual(http_error.exception.kind, "http")

        invalid_transport = FakeTransport([(200, b"not-json")])
        client = OllamaClient(self.profile, transport=invalid_transport)

        with self.assertRaisesRegex(OllamaError, "invalid JSON") as json_error:
            client.loaded_models()
        self.assertEqual(json_error.exception.kind, "invalid_json")


    def test_chat_sends_sampling_options_when_configured(self):
        profile = ModelProfile(
            name="sampling-coder",
            model="local-qwen3-8b-q6k:latest",
            temperature=0.7,
            top_p=0.8,
            top_k=40,
            min_p=0.05,
            presence_penalty=1.5,
            frequency_penalty=0.5,
            repeat_penalty=1.1,
            seed=1234,
            stop=("</s>", "###"),
        )
        transport = FakeTransport(
            [
                (
                    200,
                    json.dumps(
                        {"message": {"role": "assistant", "content": "done"}},
                        ensure_ascii=False,
                    ).encode("utf-8"),
                )
            ]
        )
        client = OllamaClient(profile, transport=transport)
        client.chat([{"role": "user", "content": "hi"}])

        payload = json.loads(transport.requests[0]["body"].decode("utf-8"))
        options = payload["options"]
        self.assertEqual(options["temperature"], 0.7)
        self.assertEqual(options["top_p"], 0.8)
        self.assertEqual(options["top_k"], 40)
        self.assertEqual(options["min_p"], 0.05)
        self.assertEqual(options["presence_penalty"], 1.5)
        self.assertEqual(options["frequency_penalty"], 0.5)
        self.assertEqual(options["repeat_penalty"], 1.1)
        self.assertEqual(options["seed"], 1234)
        self.assertEqual(options["stop"], ["</s>", "###"])

    def test_streaming_accumulates_content_and_tool_calls(self):
        profile = ModelProfile(
            name="small-coder",
            model="qwen2.5:1.5b",
            stream_idle_timeout_seconds=5.0,
        )
        chunks = [
            json.dumps(
                {
                    "message": {
                        "role": "assistant",
                        "content": "Hel",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call-1",
                                "function": {"name": "read_file", "arguments": '{"pa'},
                            }
                        ],
                    }
                }
            ).encode("utf-8")
            + b"\n",
            json.dumps(
                {
                    "message": {
                        "role": "assistant",
                        "content": "lo",
                        "tool_calls": [
                            {
                                "index": 0,
                                "function": {"name": "", "arguments": 'th": "a.py"}'},
                            }
                        ],
                    }
                }
            ).encode("utf-8")
            + b"\n",
            json.dumps(
                {
                    "message": {"role": "assistant", "content": ""},
                    "prompt_eval_count": 10,
                    "eval_count": 20,
                    "prompt_eval_duration": 1000000,
                    "eval_duration": 2000000,
                    "total_duration": 3000000,
                    "load_duration": 500000,
                    "done": True,
                }
            ).encode("utf-8")
            + b"\n",
        ]
        transport = StreamingFakeTransport(chunks)
        client = OllamaClient(profile, transport=transport)

        result = client.chat([{"role": "user", "content": "hi"}])

        self.assertEqual(result["message"]["content"], "Hello")
        self.assertEqual(len(result["message"]["tool_calls"]), 1)
        call = result["message"]["tool_calls"][0]
        self.assertEqual(call["function"]["name"], "read_file")
        self.assertEqual(call["function"]["arguments"], '{"path": "a.py"}')
        self.assertEqual(result["prompt_eval_count"], 10)
        self.assertEqual(result["eval_count"], 20)
        self.assertEqual(result["prompt_eval_duration"], 1000000)
        self.assertEqual(result["eval_duration"], 2000000)
        self.assertEqual(result["total_duration"], 3000000)
        self.assertEqual(result["load_duration"], 500000)

        payload = json.loads(transport.requests[0][2].decode("utf-8"))
        self.assertTrue(payload["stream"])

    def test_streaming_without_done_raises_stream_closed(self):
        profile = ModelProfile(name="small-coder", model="qwen2.5:1.5b")
        chunks = [
            json.dumps({"message": {"role": "assistant", "content": "hi"}}).encode("utf-8")
            + b"\n"
        ]
        client = OllamaClient(profile, transport=StreamingFakeTransport(chunks))

        with self.assertRaises(OllamaError) as ctx:
            client.chat([{"role": "user", "content": "hi"}])
        self.assertEqual(ctx.exception.kind, "stream_closed")

    def test_streaming_idle_timeout_raises_timeout(self):
        profile = ModelProfile(
            name="small-coder",
            model="qwen2.5:1.5b",
            stream_idle_timeout_seconds=0.05,
        )

        class SlowTransport:
            def __init__(self):
                self.requests = []

            def request(self, method, path, body, headers, timeout):
                self.requests.append((method, path))
                raise AssertionError("buffered path should not be used")

            def stream(self, method, path, body, headers, timeout):
                self.requests.append((method, path))
                yield json.dumps({"message": {"role": "assistant", "content": "a"}}).encode("utf-8") + b"\n"
                time.sleep(0.2)
                yield json.dumps({"message": {"role": "assistant", "content": "b"}, "done": True}).encode("utf-8") + b"\n"

        client = OllamaClient(profile, transport=SlowTransport())

        with self.assertRaises(OllamaError) as ctx:
            client.chat([{"role": "user", "content": "hi"}])
        self.assertEqual(ctx.exception.kind, "timeout")

    def test_streaming_parses_multiple_ndjson_lines_in_one_chunk(self):
        profile = ModelProfile(name="small-coder", model="qwen2.5:1.5b")
        chunk = (
            json.dumps({"message": {"role": "assistant", "content": "Hel"}}).encode("utf-8")
            + b"\n"
            + json.dumps({"message": {"role": "assistant", "content": "lo"}}).encode("utf-8")
            + b"\n"
            + json.dumps(
                {"message": {"role": "assistant", "content": ""}, "done": True}
            ).encode("utf-8")
            + b"\n"
        )
        client = OllamaClient(profile, transport=StreamingFakeTransport([chunk]))

        result = client.chat([{"role": "user", "content": "hi"}])

        self.assertEqual(result["message"]["content"], "Hello")

    def test_streaming_reassembles_split_json_and_utf8_frames(self):
        profile = ModelProfile(name="small-coder", model="qwen2.5:1.5b")
        frame = json.dumps(
            {"message": {"role": "assistant", "content": "Привет"}, "done": True},
            ensure_ascii=False,
        ).encode("utf-8") + b"\n"
        split_at = frame.index("Пр".encode("utf-8")) + 1
        client = OllamaClient(
            profile,
            transport=StreamingFakeTransport([frame[:split_at], frame[split_at:]]),
        )

        result = client.chat([{"role": "user", "content": "hi"}])

        self.assertEqual(result["message"]["content"], "Привет")

    def test_streaming_invalid_complete_frame_is_protocol_error(self):
        profile = ModelProfile(name="small-coder", model="qwen2.5:1.5b")
        client = OllamaClient(profile, transport=StreamingFakeTransport([b"{broken}\n"]))

        with self.assertRaises(OllamaError) as ctx:
            client.chat([{"role": "user", "content": "hi"}])

        self.assertEqual(ctx.exception.kind, "stream_protocol")

    def test_streaming_uses_idle_timeout_as_socket_timeout(self):
        profile = ModelProfile(
            name="small-coder",
            model="qwen2.5:1.5b",
            timeout_seconds=7,
            stream_idle_timeout_seconds=5.0,
        )
        chunks = [
            json.dumps({"message": {"role": "assistant", "content": "ok"}, "done": True}).encode("utf-8")
            + b"\n"
        ]
        transport = StreamingFakeTransport(chunks)
        client = OllamaClient(profile, transport=transport)

        client.chat([{"role": "user", "content": "hi"}])

        method, path, body, headers, timeout = transport.requests[0]
        self.assertEqual(timeout, 5.0)
        self.assertNotEqual(timeout, 7)


    def test_run_quality_forced_final_schema_reaches_ollama_payload(self):
        import tempfile
        from pathlib import Path

        from local_coding_agent.controller import Controller
        from local_coding_agent.quality import run_quality
        from local_coding_agent.task import TaskEnvelope

        first = json.dumps(
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"function": {"name": "read_file", "arguments": {"path": "allowed.py"}}}
                    ],
                },
                "done": True,
            }
        ).encode("utf-8")
        final = json.dumps(
            {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "status": "candidate",
                            "summary": "done",
                            "patch": "",
                            "checks": [],
                            "risks": [],
                        }
                    ),
                },
                "done": True,
            }
        ).encode("utf-8")
        transport = FakeTransport([(200, first), (200, final)])
        client = OllamaClient(self.profile, transport=transport)
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("x" * 500, encoding="utf-8")
            task = TaskEnvelope(id="ollama-schema", goal="read the file", files=("allowed.py",))
            result = run_quality(
                task, lambda _index: Controller(client, workspace, max_context_bytes=2000)
            )
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(result["model_calls"], 2)
        self.assertEqual(len(transport.requests), 2)
        final_payload = json.loads(transport.requests[1]["body"].decode("utf-8"))
        self.assertEqual(final_payload["tools"], [])
        self.assertEqual(final_payload["format"]["type"], "object")
        self.assertEqual(
            set(final_payload["format"]["required"]),
            {"status", "summary", "patch", "checks", "risks"},
        )
        self.assertEqual(final_payload["model"], "qwen2.5:1.5b")

    def test_profile_controller_and_payload_agree_on_diagnostic_kind_stage_and_hint(self):
        import tempfile
        from pathlib import Path
        from unittest import mock

        from local_coding_agent.controller import Controller
        from local_coding_agent.doctor import check_profile_backend
        from local_coding_agent.task import TaskEnvelope

        profile = ModelProfile(
            name="diag",
            model="alias-x",
            endpoint="http://127.0.0.1:8080",
            provider="openai",
        )
        cases = [
            (OllamaError("connection refused", kind="transport"), "backend_offline"),
            (OllamaError("request timed out", kind="timeout"), "backend_timeout"),
            (OllamaError("bad json", kind="invalid_json"), "protocol_error"),
            (OllamaError("wrong route", kind="http", status_code=404), "endpoint_mismatch"),
            (OllamaError("server exploded", kind="http", status_code=500), "backend_error"),
        ]
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
            task = TaskEnvelope(id="diag", goal="read", files=("allowed.py",))
            for error, expected_kind in cases:
                with self.subTest(kind=expected_kind):
                    from local_coding_agent.ollama_adapter import backend_error_payload, classify_diagnostic_error

                    diagnosis = classify_diagnostic_error(error, profile=profile, stage="endpoint")
                    payload = backend_error_payload(error, profile=profile)
                    self.assertEqual(payload["error"]["kind"], expected_kind)

                    class ErrorModel:
                        def __init__(self):
                            self.profile = profile

                        def chat(self, messages, *, tools=None, **kwargs):
                            raise error

                    result = Controller(ErrorModel(), workspace).run(task)
                    self.assertEqual(result["status"], "failed")
                    self.assertEqual(result["error"]["kind"], expected_kind)
                    with mock.patch("local_coding_agent.doctor.build_client") as build_client:
                        build_client.return_value.available_models.side_effect = error
                        checks, _ = check_profile_backend(profile, probe_tools=False)
                    backend_check = checks[0]
                    self.assertEqual(backend_check.details["error_kind"], expected_kind)

                    self.assertEqual(result["error"]["kind"], diagnosis["kind"])
                    self.assertEqual(result["error"]["stage"], diagnosis["stage"])
                    self.assertEqual(result["error"]["hint"], diagnosis["hint"])
                    self.assertEqual(payload["error"]["kind"], diagnosis["kind"])
                    self.assertEqual(payload["error"]["stage"], diagnosis["stage"])
                    self.assertEqual(payload["error"]["hint"], diagnosis["hint"])
                    self.assertEqual(backend_check.details["hint"], diagnosis["hint"])
                    self.assertEqual(backend_check.details["stage"], diagnosis["stage"])
                    for failure in (result["error"], payload["error"]):
                        self.assertIn("hint", failure)
                        self.assertIn("stage", failure)

    def test_context_overflow_keeps_forced_final_recovery(self):
        import tempfile
        from pathlib import Path

        from local_coding_agent.controller import Controller
        from local_coding_agent.task import TaskEnvelope

        class OverflowThenFinal:
            def __init__(self):
                self.calls = 0

            def chat(self, messages, *, tools=None, response_format=None):
                self.calls += 1
                if self.calls == 1:
                    raise OllamaError(
                        "exceed_context_size_error: prompt (5000 tokens) exceeds the available context size (4096)",
                        kind="http",
                        status_code=400,
                    )
                return {
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(
                            {
                                "status": "candidate",
                                "summary": "done",
                                "patch": "",
                                "checks": [],
                                "risks": [],
                            }
                        ),
                    }
                }

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
            task = TaskEnvelope(id="overflow", goal="read", files=("allowed.py",))
            model = OverflowThenFinal()
            result = Controller(model, workspace).run(task)
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(model.calls, 2)
        self.assertTrue(any(e.get("event") == "forced_final_turn" for e in result["audit"]))

    def test_diagnostic_classifier_covers_runtime_endpoint_alias_and_protocol(self):
        from local_coding_agent.ollama_adapter import (
            BACKEND_OFFLINE_HINT,
            classify_diagnostic_error,
            classify_missing_alias,
            classify_model_response,
            model_alias_served,
        )

        profile = ModelProfile(
            name="openai-profile",
            model="alias-x",
            endpoint="http://127.0.0.1:8080",
            provider="openai",
        )
        offline = classify_diagnostic_error(OllamaError("connection refused", kind="transport"), profile=profile)
        self.assertEqual(offline["kind"], "backend_offline")
        self.assertEqual(offline["hint"], BACKEND_OFFLINE_HINT)
        self.assertEqual(offline["runtime"], "openai")
        self.assertEqual(offline["endpoint"], "http://127.0.0.1:8080")

        endpoint = classify_diagnostic_error(
            OllamaError("Ollama HTTP 404: 404 page not found", kind="http", status_code=404),
            profile=profile,
        )
        self.assertEqual(endpoint["kind"], "endpoint_mismatch")

        alias = classify_diagnostic_error(
            OllamaError("backend HTTP 404: model alias-x not found", kind="http", status_code=404),
            profile=profile,
        )
        self.assertEqual(alias["kind"], "model_alias_missing")
        self.assertEqual(alias["stage"], "alias")
        self.assertEqual(alias["alias"], "alias-x")

        protocol = classify_diagnostic_error(
            OllamaError("bad json", kind="invalid_json"),
            profile=profile,
        )
        self.assertEqual(protocol["kind"], "protocol_error")

        runtime = classify_diagnostic_error(ModuleNotFoundError("No module named 'mcp'"), stage="spawn")
        self.assertEqual(runtime["kind"], "runtime_missing")
        self.assertEqual(runtime["stage"], "spawn")

        missing = classify_missing_alias(profile, ["other-model"])
        self.assertEqual(missing["kind"], "model_alias_missing")
        self.assertIn("other-model", missing["message"])
        self.assertIsNotNone(missing["hint"])

        native = classify_model_response(
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "1",
                            "function": {"name": "ping", "arguments": '{"ok": true}'},
                        }
                    ],
                }
            }
        )
        self.assertEqual(native["kind"], "native_tool_call")
        malformed = classify_model_response(
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{"id": "1", "function": {"name": "ping", "arguments": "{broken"}}],
                }
            }
        )
        self.assertEqual(malformed["kind"], "protocol_error")
        self.assertEqual(malformed["stage"], "tool_call")
        self.assertIsNotNone(malformed["hint"])
        text = classify_model_response({"message": {"role": "assistant", "content": "I would edit the file"}})
        self.assertEqual(text["kind"], "text_response_instead_of_tool_call")
        self.assertIsNotNone(text["hint"])
        empty = classify_model_response({"message": {"role": "assistant", "content": ""}})
        self.assertEqual(empty["kind"], "empty_model_response")

        self.assertTrue(model_alias_served("qwen2.5-coder", ["qwen2.5-coder:latest"], "ollama"))
        self.assertTrue(model_alias_served("Demo-Q4.gguf", ["Demo-Q4"], "openai"))
        self.assertFalse(model_alias_served("missing-alias", ["other"], "openai"))


if __name__ == "__main__":
    unittest.main()
