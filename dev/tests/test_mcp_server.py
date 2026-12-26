import asyncio
import json
import os
import sys
import tempfile
import threading
import time
from threading import Event
import unittest
from pathlib import Path
from unittest import mock

from local_coding_agent.mcp_server import _proposal_digest, build_server
from local_coding_agent.service import DelegationService


class FakeModel:
    def chat(self, messages, *, tools=None):
        return {
            "message": {
                "role": "assistant",
                "content": json.dumps(
                    {
                        "status": "candidate",
                        "summary": "готово",
                        "patch": "",
                        "checks": [],
                        "risks": [],
                    },
                    ensure_ascii=False,
                ),
            }
        }


class RecordingService:
    default_profile = "qwen2.5-1.5b"

    def __init__(self):
        self.requests = []

    def delegate(self, caller_id, request):
        self.requests.append(request)
        return {
            "status": "accepted",
            "summary": "ok",
            "patch": "",
            "edits": [],
            "checks": [],
            "risks": [],
            "applied": False,
            "test_edits": request.task.allow_test_edits,
            "test_files": list(request.task.test_files),
            "redacted_secrets": 0,
        }


class BlockingService:
    def __init__(self):
        self.started = Event()

    def delegate(self, caller_id, request):
        self.started.set()
        time.sleep(0.25)
        return {
            "status": "accepted",
            "summary": "ok",
            "patch": "",
            "checks": [],
            "risks": [],
        }


class McpSdkServerTests(unittest.TestCase):
    def _service(self, workspace: Path) -> DelegationService:
        return DelegationService({"fixture": workspace}, model_factory=lambda profile: FakeModel())

    def _arguments(self):
        return {
            "request_id": "mcp-request-1",
            "workspace_ref": "fixture",
            "model_profile": "qwen2.5-1.5b",
            "task": {"id": "mcp-task-1", "goal": "прочитать файл", "files": ["allowed.py"]},
        }

    def test_delegate_code_via_in_process_client(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
            server = build_server(self._service(workspace))

            async def run():
                from mcp.client import Client

                async with Client(server) as client:
                    tools = await client.list_tools()
                    names = [tool.name for tool in tools.tools]
                    result = await client.call_tool("delegate_code", self._arguments())
                    return names, result

            names, result = asyncio.run(run())

        self.assertEqual(names, ["delegate_code"])
        self.assertEqual(result.result_type, "complete")
        self.assertFalse(result.is_error)
        self.assertEqual(result.structured_content["status"], "accepted")
        self.assertFalse(result.structured_content.get("applied", False))

    def test_delegate_code_uses_server_default_profile_when_omitted(self):
        profiles = []
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
            service = DelegationService(
                {"fixture": workspace},
                model_factory=lambda profile: profiles.append(profile.name) or FakeModel(),
                default_profile="qwen2.5-1.5b",
            )
            server = build_server(service)
            args = self._arguments()
            del args["model_profile"]

            async def run():
                from mcp.client import Client

                async with Client(server) as client:
                    return await client.call_tool("delegate_code", args)

            result = asyncio.run(run())

        self.assertFalse(result.is_error)
        self.assertEqual(result.structured_content["status"], "accepted")
        self.assertEqual(profiles, ["qwen2.5-1.5b"])

    def test_delegate_code_thinking_override_reaches_profile(self):
        profiles = []
        with tempfile.TemporaryDirectory() as temp_dir:
            service = DelegationService(
                {"fixture": Path(temp_dir)},
                model_factory=lambda profile: profiles.append(profile.think) or FakeModel(),
            )
            server = build_server(service)

            async def run():
                from mcp.client import Client

                async with Client(server) as client:
                    return await client.call_tool("delegate_code", {**self._arguments(), "think": True})

            result = asyncio.run(run())
        self.assertFalse(result.is_error)
        self.assertEqual(profiles, [True])

    def test_delegate_code_unknown_workspace_is_error(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            server = build_server(self._service(Path(temp_dir)))
            args = self._arguments()
            args["workspace_ref"] = "missing"

            async def run():
                from mcp.client import Client

                async with Client(server) as client:
                    return await client.call_tool("delegate_code", args)

            result = asyncio.run(run())

        self.assertTrue(result.is_error)
        self.assertEqual(result.structured_content["error"]["kind"], "unknown_workspace")

    def test_discover_advertises_supported_versions(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            server = build_server(self._service(Path(temp_dir)))

            async def run():
                from mcp.client import Client

                async with Client(server) as client:
                    return client.protocol_version, client.server_info

            protocol_version, server_info = asyncio.run(run())

        self.assertEqual(protocol_version, "2026-07-28")
        self.assertEqual(server_info.name, "local-coding-agent")

    def test_process_bound_stdio_matches_in_process_result(self):
        helper = r'''
import json
import sys
from local_coding_agent.mcp_server import build_server
from local_coding_agent.service import DelegationService

class FakeModel:
    def chat(self, messages, *, tools=None):
        return {"message": {"role": "assistant", "content": json.dumps({
            "status": "candidate", "summary": "ok", "patch": "",
            "checks": [], "risks": [],
        }, ensure_ascii=False)}}

service = DelegationService({"fixture": sys.argv[1]}, model_factory=lambda p: FakeModel())
build_server(service).run(transport="stdio")
'''
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")

            async def run_child():
                from mcp.client.stdio import StdioServerParameters, stdio_client
                from mcp.client.session import ClientSession

                params = StdioServerParameters(
                    command=sys.executable,
                    args=["-c", helper, str(workspace)],
                    cwd=str(Path(__file__).parents[2]),
                )
                async with stdio_client(params) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.discover()
                        tools = await session.list_tools()
                        result = await session.call_tool("delegate_code", self._arguments())
                        return tools.tools, result

            tools, result = asyncio.run(run_child())

        self.assertEqual([tool.name for tool in tools], ["delegate_code"])
        self.assertFalse(result.is_error)
        self.assertEqual(result.structured_content["status"], "accepted")

    def test_generated_config_discovers_and_reconnects_without_duplicate_model_call(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        from mcp.client.session import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        from local_coding_agent.mcp_config import generate_mcp_config_dict

        model_calls = []
        calls_lock = threading.Lock()

        class FakeOllamaHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                with calls_lock:
                    model_calls.append(time.perf_counter())
                content = json.dumps(
                    {
                        "status": "candidate",
                        "summary": "ok",
                        "patch": "",
                        "checks": [],
                        "risks": [],
                    }
                )
                body = (
                    json.dumps(
                        {"message": {"role": "assistant", "content": content}, "done": True}
                    ).encode("utf-8")
                    + b"\n"
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeOllamaHandler)
        http_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        http_thread.start()
        arguments = {
            "request_id": "reconnect-1",
            "workspace_ref": "workspace",
            "task": {"id": "reconnect-task", "goal": "read allowed.py", "files": ["allowed.py"]},
        }
        try:
            with tempfile.TemporaryDirectory() as workspace_dir, tempfile.TemporaryDirectory() as home_dir:
                workspace = Path(workspace_dir)
                (workspace / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
                config = generate_mcp_config_dict(
                    workspace=workspace,
                    profile="qwen2.5-1.5b",
                    endpoint=f"http://127.0.0.1:{httpd.server_address[1]}",
                )
                server_config = config["mcpServers"]["local-coding-agent"]
                env = dict(os.environ)
                env["HOME"] = home_dir
                env["USERPROFILE"] = home_dir

                async def connect_and_call():
                    params = StdioServerParameters(
                        command=server_config["command"],
                        args=server_config["args"],
                        cwd=str(Path(__file__).parents[2]),
                        env=env,
                    )
                    async with stdio_client(params) as (read, write):
                        async with ClientSession(read, write) as session:
                            await session.discover()
                            tools = await session.list_tools()
                            started = time.perf_counter()
                            result = await session.call_tool("delegate_code", arguments)
                            return [tool.name for tool in tools.tools], result, time.perf_counter() - started

                first_names, first_result, first_elapsed = asyncio.run(connect_and_call())
                second_names, second_result, second_elapsed = asyncio.run(connect_and_call())
        finally:
            httpd.shutdown()
            httpd.server_close()

        self.assertEqual(first_names, ["delegate_code"])
        self.assertEqual(second_names, ["delegate_code"])
        self.assertFalse(first_result.is_error)
        self.assertFalse(second_result.is_error)
        self.assertEqual(first_result.structured_content["status"], "accepted")
        self.assertEqual(second_result.structured_content, first_result.structured_content)
        self.assertEqual(len(model_calls), 1)
        self.assertGreater(second_elapsed, 0)
        self.assertGreater(first_elapsed, 0)

    def test_sync_compatibility_path_does_not_block_async_event_loop(self):
        service = BlockingService()
        server = build_server(service)

        async def run():
            call = asyncio.create_task(
                server.call_tool(
                    "delegate_code",
                    {
                        "request_id": "blocking",
                        "workspace_ref": "fixture",
                        "model_profile": "qwen2.5-1.5b",
                        "task": {"id": "blocking", "goal": "read", "files": ["allowed.py"]},
                    },
                )
            )
            await asyncio.to_thread(service.started.wait, 1)
            started = time.monotonic()
            await asyncio.sleep(0.02)
            elapsed = time.monotonic() - started
            result = await call
            return elapsed, result

        elapsed, result = asyncio.run(run())

        self.assertLess(elapsed, 0.15)
        self.assertFalse(result.is_error)

    def test_sync_compatibility_path_rejects_when_bounded_gate_is_full(self):
        service = BlockingService()
        server = build_server(service, max_workers=1, max_queue=0)
        arguments = {
            "request_id": "blocking",
            "workspace_ref": "fixture",
            "model_profile": "qwen2.5-1.5b",
            "task": {"id": "blocking", "goal": "read", "files": ["allowed.py"]},
        }

        async def run():
            first = asyncio.create_task(server.call_tool("delegate_code", arguments))
            await asyncio.to_thread(service.started.wait, 1)
            second = await server.call_tool("delegate_code", {**arguments, "request_id": "second"})
            first_result = await first
            return first_result, second

        first, second = asyncio.run(run())

        self.assertFalse(first.is_error)
        self.assertTrue(second.is_error)
        self.assertEqual(second.structured_content["error"]["kind"], "queue_overload")

    def test_delegate_schema_documents_test_edit_fields(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            server = build_server(self._service(Path(temp_dir)))

            async def run():
                from mcp.client import Client

                async with Client(server) as client:
                    tools = await client.list_tools()
                    return next(tool for tool in tools.tools if tool.name == "delegate_code")

            tool = asyncio.run(run())

        schema = tool.input_schema
        properties = schema["properties"]
        self.assertIn("allow_test_edits", properties)
        self.assertIn("test_files", properties)
        self.assertIn("allow_test_edits", properties["allow_test_edits"].get("description", ""))
        self.assertIn("test_files", properties["test_files"].get("description", ""))
        self.assertIn("allow_test_edits", properties["task"].get("description", ""))
        self.assertIn("test_files", properties["task"].get("description", ""))
        allow_any = properties["allow_test_edits"].get("anyOf", [])
        self.assertIn({"type": "boolean"}, allow_any)
        self.assertIn({"type": "null"}, allow_any)
        test_files_any = properties["test_files"].get("anyOf", [])
        self.assertTrue(any(item.get("type") == "array" and item.get("items", {}).get("type") == "string" for item in test_files_any))
        self.assertIn({"type": "null"}, test_files_any)
        self.assertIn("allow_test_edits", tool.description)
        self.assertIn("test_files", tool.description)

    def test_delegate_code_rejects_non_boolean_top_level_allow_test_edits(self):
        service = RecordingService()
        server = build_server(service)

        async def call(arguments):
            from mcp.client import Client

            async with Client(server) as client:
                return await client.call_tool("delegate_code", arguments)

        for value in (1, 0, "true", "false", "yes"):
            arguments = {
                "request_id": f"bad-{value}",
                "workspace_ref": "fixture",
                "model_profile": "qwen2.5-1.5b",
                "task": {
                    "id": "t1",
                    "goal": "edit test",
                    "files": ["tests/test_a.py"],
                    "checks": ["pytest tests/test_a.py"],
                },
                "allow_test_edits": value,
            }
            result = asyncio.run(call(arguments))
            self.assertTrue(result.is_error, value)
        self.assertEqual(service.requests, [])

        nested_bad = {
            "request_id": "bad-nested",
            "workspace_ref": "fixture",
            "model_profile": "qwen2.5-1.5b",
            "task": {
                "id": "t1",
                "goal": "edit test",
                "files": ["tests/test_a.py"],
                "checks": ["pytest tests/test_a.py"],
                "allow_test_edits": "true",
            },
        }
        result = asyncio.run(call(nested_bad))
        self.assertTrue(result.is_error)
        self.assertEqual(service.requests, [])

    def test_delegate_code_forwards_nested_and_top_level_test_edit_fields(self):
        service = RecordingService()
        server = build_server(service)

        async def call(arguments):
            from mcp.client import Client

            async with Client(server) as client:
                return await client.call_tool("delegate_code", arguments)

        nested = {
            "request_id": "r1",
            "workspace_ref": "fixture",
            "model_profile": "qwen2.5-1.5b",
            "task": {
                "id": "t1",
                "goal": "edit test",
                "files": ["tests/test_a.py"],
                "checks": ["pytest tests/test_a.py"],
                "allow_test_edits": True,
                "test_files": ["src/helper.py"],
            },
        }
        result = asyncio.run(call(nested))
        request = service.requests[-1]
        self.assertTrue(request.task.allow_test_edits)
        self.assertEqual(request.task.test_files, ("src/helper.py",))
        self.assertTrue(result.structured_content["test_edits"])
        self.assertEqual(result.structured_content["test_files"], ["src/helper.py"])

        overridden = {
            "request_id": "r2",
            "workspace_ref": "fixture",
            "model_profile": "qwen2.5-1.5b",
            "task": {
                "id": "t2",
                "goal": "edit test",
                "files": ["tests/test_a.py"],
                "checks": ["pytest tests/test_a.py"],
                "allow_test_edits": False,
                "test_files": [],
            },
            "allow_test_edits": True,
            "test_files": ["tests/extra.py"],
        }
        result = asyncio.run(call(overridden))
        request = service.requests[-1]
        self.assertTrue(request.task.allow_test_edits)
        self.assertEqual(request.task.test_files, ("tests/extra.py",))
        self.assertTrue(result.structured_content["test_edits"])
        self.assertEqual(result.structured_content["test_files"], ["tests/extra.py"])

    def test_apply_proposal_digest_binds_new_preview_fields(self):
        preview = {
            "request_id": "r1",
            "workspace_ref": "fixture",
            "status": "accepted",
            "summary": "change",
            "files": ["value.py"],
            "checks": ["pytest"],
            "checks_redacted": False,
            "patch": "diff --git a/value.py b/value.py\n+VALUE = 2\n",
            "patch_masked": False,
            "patch_note": "",
            "test_edits": False,
            "test_files": [],
            "freshness": "current",
            "snapshot": {},
        }
        baseline = _proposal_digest(preview)
        for key, value in (
            ("test_edits", True),
            ("test_files", ["tests/test_a.py"]),
            ("patch_masked", True),
            ("patch_note", "display is masked; the original raw patch will be applied"),
            ("checks_redacted", True),
        ):
            changed = {**preview, key: value}
            self.assertNotEqual(_proposal_digest(changed), baseline, key)
        self.assertEqual(_proposal_digest({**preview}), baseline)

    def test_apply_proposal_confirmation_shows_new_fields_and_checks_unavailable(self):
        from mcp.client import Client
        from mcp.types import ElicitResult

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
            service = DelegationService(
                {"fixture": workspace},
                model_factory=lambda profile: FakeModel(),
                default_profile="qwen2.5-1.5b",
            )
            preview = {
                "status": "accepted",
                "request_id": "r1",
                "workspace_ref": "fixture",
                "version": "preview-v1",
                "summary": "change tests",
                "files": ["tests/test_a.py"],
                "checks": ["pytest tests/test_a.py -q"],
                "checks_redacted": True,
                "patch": (
                    "diff --git a/tests/test_a.py b/tests/test_a.py\n"
                    "--- a/tests/test_a.py\n+++ b/tests/test_a.py\n"
                    "@@ -1 +1 @@\n-assert 1 == 2\n+assert 1 == 1\n+PASSWORD=[REDACTED]\n"
                ),
                "test_edits": True,
                "test_files": ["tests/test_a.py"],
                "snapshot": {"tests/test_a.py": None},
                "freshness": "current",
                "patch_masked": True,
                "patch_note": "display is masked; the original raw patch including masked values will be applied",
                "redacted_secrets": 1,
            }
            messages = []

            async def accept(context, params):
                message = str(getattr(params, "message", ""))
                messages.append(message)
                digest = next(
                    line.split(":", 1)[1].strip()
                    for line in message.splitlines()
                    if line.startswith("proposal_digest:")
                )
                return ElicitResult(
                    action="accept",
                    content={
                        "confirm": True,
                        "proposal_id": "r1",
                        "workspace_ref": "fixture",
                        "proposal_digest": digest,
                    },
                )

            server = build_server(service, enable_tasks=True)
            apply_result = {
                "status": "failed",
                "error": {
                    "kind": "checks_unavailable",
                    "message": "persisted request was redacted; re-submit the request to apply",
                },
                "applied": False,
            }

            async def run():
                async with Client(server, elicitation_callback=accept) as client:
                    return await client.call_tool(
                        "apply_proposal", {"request_id": "r1", "workspace_ref": "fixture"}
                    )

            with mock.patch.object(service, "proposal_preview", return_value=preview), \
                 mock.patch.object(service, "apply", return_value=apply_result) as service_apply:
                applied = asyncio.run(run())

        self.assertEqual(applied.structured_content["error"]["kind"], "checks_unavailable")
        self.assertTrue(applied.is_error)
        self.assertTrue(service_apply.called)
        self.assertTrue(messages)
        message = messages[0]
        for expected in (
            "test_edits: true",
            "test_files: tests/test_a.py",
            "patch_masked: true",
            "patch_note: display is masked",
            "checks_redacted: true",
            "checks_unavailable",
        ):
            self.assertIn(expected, message)

    def test_apply_proposal_after_restart_returns_checks_unavailable_end_to_end(self):
        from mcp.client import Client
        from mcp.types import ElicitResult

        from local_coding_agent.service import DelegationRequest, DelegationService
        from local_coding_agent.task import TaskEnvelope

        class PatchModel:
            def chat(self, messages, *, tools=None):
                return {
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(
                            {
                                "status": "candidate",
                                "summary": "update value",
                                "patch": (
                                    "diff --git a/value.py b/value.py\n"
                                    "--- a/value.py\n"
                                    "+++ b/value.py\n"
                                    "@@ -1 +1 @@\n"
                                    "-VALUE = 1\n"
                                    "+VALUE = 2\n"
                                ),
                                "checks": [],
                                "risks": [],
                            }
                        ),
                    }
                }

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            workspace = root / "ws"
            workspace.mkdir()
            target = workspace / "value.py"
            target.write_text("VALUE = 1\n", encoding="utf-8")
            store = root / "store"
            check = f'"{sys.executable}" -B -c "pass" API_KEY=check-secret-333'
            first = DelegationService(
                {"fixture": workspace},
                model_factory=lambda profile: PatchModel(),
                idempotency_dir=store,
            )
            request = DelegationRequest(
                request_id="restart-check",
                workspace_ref="fixture",
                model_profile="qwen2.5-1.5b",
                task=TaskEnvelope(
                    id="t", goal="update value", files=("value.py",), checks=(check,)
                ),
            )
            first_result = first.delegate("mcp-stdio", request)
            self.assertEqual(first_result["status"], "accepted", first_result)
            raw_store = next(store.glob("*.json")).read_text(encoding="utf-8")
            self.assertIn('"request_redacted": true', raw_store)
            self.assertNotIn("check-secret-333", raw_store)

            def fail_model(profile):
                raise AssertionError("model must not be called after restart apply")

            second = DelegationService(
                {"fixture": workspace},
                model_factory=fail_model,
                idempotency_dir=store,
            )
            preview = second.proposal_preview("mcp-stdio", "fixture", "restart-check")
            self.assertTrue(preview["checks_redacted"])
            server = build_server(second, enable_tasks=True)
            messages = []

            async def accept(context, params):
                message = str(getattr(params, "message", ""))
                messages.append(message)
                digest = next(
                    line.split(":", 1)[1].strip()
                    for line in message.splitlines()
                    if line.startswith("proposal_digest:")
                )
                return ElicitResult(
                    action="accept",
                    content={
                        "confirm": True,
                        "proposal_id": "restart-check",
                        "workspace_ref": "fixture",
                        "proposal_digest": digest,
                    },
                )

            async def run():
                async with Client(server, elicitation_callback=accept) as client:
                    return await client.call_tool(
                        "apply_proposal",
                        {"request_id": "restart-check", "workspace_ref": "fixture"},
                    )

            applied = asyncio.run(run())
            self.assertEqual(target.read_text(encoding="utf-8"), "VALUE = 1\n")

        self.assertTrue(applied.is_error)
        self.assertEqual(applied.structured_content["error"]["kind"], "checks_unavailable")
        self.assertIn("re-submit", applied.structured_content["error"]["message"])
        self.assertEqual(applied.structured_content["redacted_secrets"], 0)
        self.assertFalse(applied.structured_content["test_edits"])
        self.assertEqual(applied.structured_content["test_files"], [])
        self.assertTrue(any("checks_redacted: true" in message for message in messages))

    def test_apply_proposal_success_includes_default_new_fields(self):
        from mcp.client import Client
        from mcp.types import ElicitResult

        from local_coding_agent.service import DelegationRequest, DelegationService
        from local_coding_agent.task import TaskEnvelope

        class PatchModel:
            def chat(self, messages, *, tools=None):
                return {
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(
                            {
                                "status": "candidate",
                                "summary": "update value",
                                "patch": (
                                    "diff --git a/value.py b/value.py\n"
                                    "--- a/value.py\n"
                                    "+++ b/value.py\n"
                                    "@@ -1 +1 @@\n"
                                    "-VALUE = 1\n"
                                    "+VALUE = 2\n"
                                ),
                                "checks": [],
                                "risks": [],
                            }
                        ),
                    }
                }

        check = f'"{sys.executable}" -B -c "pass"'
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            target = workspace / "value.py"
            target.write_text("VALUE = 1\n", encoding="utf-8")
            service = DelegationService(
                {"fixture": workspace},
                model_factory=lambda profile: PatchModel(),
            )
            request = DelegationRequest(
                request_id="apply-ok",
                workspace_ref="fixture",
                model_profile="qwen2.5-1.5b",
                task=TaskEnvelope(
                    id="t", goal="update value", files=("value.py",), checks=(check,)
                ),
            )
            delegated = service.delegate("mcp-stdio", request)
            self.assertEqual(delegated["status"], "accepted", delegated)
            server = build_server(service, enable_tasks=True)

            async def accept(context, params):
                message = str(getattr(params, "message", ""))
                digest = next(
                    line.split(":", 1)[1].strip()
                    for line in message.splitlines()
                    if line.startswith("proposal_digest:")
                )
                return ElicitResult(
                    action="accept",
                    content={
                        "confirm": True,
                        "proposal_id": "apply-ok",
                        "workspace_ref": "fixture",
                        "proposal_digest": digest,
                    },
                )

            async def run():
                async with Client(server, elicitation_callback=accept) as client:
                    return await client.call_tool(
                        "apply_proposal",
                        {"request_id": "apply-ok", "workspace_ref": "fixture"},
                    )

            applied = asyncio.run(run())
            self.assertEqual(target.read_text(encoding="utf-8"), "VALUE = 2\n")

        self.assertFalse(applied.is_error)
        self.assertTrue(applied.structured_content["applied"])
        self.assertEqual(applied.structured_content["redacted_secrets"], 0)
        self.assertFalse(applied.structured_content["test_edits"])
        self.assertEqual(applied.structured_content["test_files"], [])

    def test_apply_confirmation_binds_proposal_version_after_eviction_and_recreation(self):
        from mcp.client import Client
        from mcp.types import ElicitResult

        from local_coding_agent.service import DelegationRequest, DelegationService
        from local_coding_agent.task import TaskEnvelope

        class Model:
            def __init__(self):
                self.patch = ""

            def chat(self, messages, *, tools=None):
                return {
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(
                            {
                                "status": "candidate",
                                "summary": "update value",
                                "patch": self.patch,
                                "checks": [],
                                "risks": [],
                            }
                        ),
                    }
                }

        model = Model()
        check = (
            f'"{sys.executable}" -B -c "from pathlib import Path; '
            "Path('stale.marker').write_text('ran', encoding='utf-8')\""
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            target = workspace / "value.py"
            target.write_text("VALUE = 1\n", encoding="utf-8")
            service = DelegationService(
                {"fixture": workspace},
                model_factory=lambda profile: model,
                max_cached_results=1,
            )

            def delegate(key, summary, secret):
                model.patch = (
                    "diff --git a/value.py b/value.py\n--- a/value.py\n+++ b/value.py\n"
                    "@@ -1 +1 @@\n-VALUE = 1\n"
                    f'+PASSWORD = "{secret}"\n'
                )
                return service.delegate(
                    "mcp-stdio",
                    DelegationRequest(
                        request_id=key,
                        workspace_ref="fixture",
                        model_profile="qwen2.5-1.5b",
                        task=TaskEnvelope(
                            id=f"task-{key}",
                            goal=summary,
                            files=("value.py",),
                            checks=(check,),
                        ),
                    ),
                )

            self.assertEqual(delegate("A", "alpha", "alpha-example")["status"], "accepted")
            first_preview = service.proposal_preview("mcp-stdio", "fixture", "A")
            self.assertTrue(first_preview["patch_masked"])
            self.assertNotIn("alpha-example", json.dumps(first_preview))
            server = build_server(service, enable_tasks=True)
            seen_messages = []
            declined_digest = []

            async def decline_once(context, params):
                message = str(getattr(params, "message", ""))
                seen_messages.append(message)
                declined_digest.append(
                    next(
                        line.split(":", 1)[1].strip()
                        for line in message.splitlines()
                        if line.startswith("proposal_digest:")
                    )
                )
                return ElicitResult(action="decline")

            async def run_decline():
                async with Client(server, elicitation_callback=decline_once) as client:
                    return await client.call_tool(
                        "apply_proposal", {"request_id": "A", "workspace_ref": "fixture"}
                    )

            declined = asyncio.run(run_decline())
            self.assertEqual(declined.structured_content["error"]["kind"], "apply_declined")

            # Evict A (alpha), fill the slot with B, then recreate A with a different secret.
            self.assertEqual(delegate("B", "other", "third-example")["status"], "accepted")
            self.assertEqual(delegate("A", "alpha", "bravo-example")["status"], "accepted")
            second_preview = service.proposal_preview("mcp-stdio", "fixture", "A")
            self.assertNotEqual(first_preview["version"], second_preview["version"])
            self.assertNotEqual(_proposal_digest(first_preview), _proposal_digest(second_preview))
            self.assertEqual(first_preview["patch"], second_preview["patch"])  # identical masked display
            for result_preview in (first_preview, second_preview):
                self.assertNotIn("alpha-example", json.dumps(result_preview))
                self.assertNotIn("bravo-example", json.dumps(result_preview))

            async def accept_old(context, params):
                message = str(getattr(params, "message", ""))
                seen_messages.append(message)
                return ElicitResult(
                    action="accept",
                    content={
                        "confirm": True,
                        "proposal_id": "A",
                        "workspace_ref": "fixture",
                        "proposal_digest": declined_digest[0],
                    },
                )

            async def run_stale():
                async with Client(server, elicitation_callback=accept_old) as client:
                    return await client.call_tool(
                        "apply_proposal", {"request_id": "A", "workspace_ref": "fixture"}
                    )

            stale = asyncio.run(run_stale())
            self.assertEqual(stale.structured_content["error"]["kind"], "apply_confirmation_mismatch")
            self.assertFalse(stale.structured_content["applied"])
            self.assertEqual(target.read_text(encoding="utf-8"), "VALUE = 1\n")
            self.assertFalse((workspace / "stale.marker").exists())
            combined = json.dumps(stale.structured_content) + "\n".join(seen_messages)
            for secret in ("alpha-example", "bravo-example", "third-example"):
                self.assertNotIn(secret, combined)

            async def accept_current(context, params):
                message = str(getattr(params, "message", ""))
                seen_messages.append(message)
                return ElicitResult(
                    action="accept",
                    content={
                        "confirm": True,
                        "proposal_id": "A",
                        "workspace_ref": "fixture",
                        "proposal_digest": next(
                            line.split(":", 1)[1].strip()
                            for line in message.splitlines()
                            if line.startswith("proposal_digest:")
                        ),
                    },
                )

            async def run_current():
                async with Client(server, elicitation_callback=accept_current) as client:
                    return await client.call_tool(
                        "apply_proposal", {"request_id": "A", "workspace_ref": "fixture"}
                    )

            applied = asyncio.run(run_current())
            self.assertTrue(applied.structured_content["applied"], applied.structured_content)
            self.assertEqual(target.read_text(encoding="utf-8"), 'PASSWORD = "bravo-example"\n')
            self.assertTrue((workspace / "stale.marker").exists())
            self.assertNotIn("bravo-example", seen_messages[-1])
            self.assertNotIn("alpha-example", seen_messages[-1])

    def test_apply_confirmation_version_checked_after_waiting_for_worker_slot(self):
        from mcp.client import Client
        from mcp.types import ElicitResult

        from local_coding_agent.service import DelegationRequest, DelegationService
        from local_coding_agent.task import TaskEnvelope

        entered = threading.Event()
        release = threading.Event()
        confirmed = threading.Event()

        class Model:
            def chat(self, messages, *, tools=None):
                goal = ""
                try:
                    payload = json.loads(messages[1]["content"])
                    goal = str(payload.get("goal", ""))
                except Exception:
                    pass
                if goal == "block":
                    entered.set()
                    release.wait(timeout=10)
                    patch = ""
                elif goal == "alpha":
                    patch = (
                        "diff --git a/value.py b/value.py\n--- a/value.py\n+++ b/value.py\n"
                        "@@ -1 +1 @@\n-VALUE = 1\n"
                        '+PASSWORD = "alpha-example"\n'
                    )
                elif goal == "bravo":
                    patch = (
                        "diff --git a/value.py b/value.py\n--- a/value.py\n+++ b/value.py\n"
                        "@@ -1 +1 @@\n-VALUE = 1\n"
                        '+PASSWORD = "bravo-example"\n'
                    )
                else:
                    patch = ""
                return {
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

        model = Model()
        check = f'"{sys.executable}" -B -c "pass"'
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            target = workspace / "value.py"
            target.write_text("VALUE = 1\n", encoding="utf-8")
            service = DelegationService(
                {"fixture": workspace},
                model_factory=lambda profile: model,
                max_cached_results=2,
            )

            def delegate_direct(key, goal, checks=()):
                return service.delegate(
                    "mcp-stdio",
                    DelegationRequest(
                        request_id=key,
                        workspace_ref="fixture",
                        model_profile="qwen2.5-1.5b",
                        task=TaskEnvelope(
                            id=f"task-{key}",
                            goal=goal,
                            files=("value.py",),
                            checks=checks,
                        ),
                    ),
                )

            self.assertEqual(delegate_direct("A", "alpha", (check,))["status"], "accepted")
            server = build_server(service, enable_tasks=True, max_workers=1, max_queue=4)
            preview_calls = []
            original_preview = service.proposal_preview

            def counting_preview(*args, **kwargs):
                preview_calls.append(args)
                return original_preview(*args, **kwargs)

            service.proposal_preview = counting_preview

            async def accept(context, params):
                message = str(getattr(params, "message", ""))
                confirmed.set()
                return ElicitResult(
                    action="accept",
                    content={
                        "confirm": True,
                        "proposal_id": "A",
                        "workspace_ref": "fixture",
                        "proposal_digest": next(
                            line.split(":", 1)[1].strip()
                            for line in message.splitlines()
                            if line.startswith("proposal_digest:")
                        ),
                    },
                )

            async def run():
                async with Client(server, elicitation_callback=accept) as client:
                    occupying = asyncio.create_task(
                        client.call_tool(
                            "delegate_code",
                            {
                                "request_id": "R",
                                "workspace_ref": "fixture",
                                "model_profile": "qwen2.5-1.5b",
                                "task": {"id": "r", "goal": "block", "files": ["value.py"]},
                            },
                        )
                    )
                    await asyncio.to_thread(entered.wait, 3)
                    applying = asyncio.create_task(
                        client.call_tool("apply_proposal", {"request_id": "A", "workspace_ref": "fixture"})
                    )
                    while not confirmed.is_set():
                        await asyncio.sleep(0.01)
                    while len(preview_calls) < 2:
                        await asyncio.sleep(0.01)
                    # The apply handler has passed the synchronous preview check and is waiting on the gate.
                    self.assertEqual(delegate_direct("B", "third")["status"], "accepted")
                    self.assertEqual(delegate_direct("A", "bravo")["status"], "accepted")
                    release.set()
                    occupied = await occupying
                    applied = await applying
                    return occupied, applied

            occupied, applied = asyncio.run(run())
            self.assertFalse(occupied.is_error, occupied.structured_content)
            self.assertEqual(applied.structured_content["error"]["kind"], "apply_confirmation_mismatch")
            self.assertFalse(applied.structured_content.get("applied", False))
            self.assertEqual(target.read_text(encoding="utf-8"), "VALUE = 1\n")
            self.assertNotIn("alpha-example", json.dumps(applied.structured_content))
            self.assertNotIn("bravo-example", json.dumps(applied.structured_content))

    def test_apply_proposal_rejects_preview_without_nonempty_version_before_apply(self):
        from mcp.client import Client
        from mcp.types import ElicitResult

        base_preview = {
            "status": "accepted",
            "request_id": "r1",
            "workspace_ref": "fixture",
            "summary": "change",
            "files": ["value.py"],
            "checks": ["pytest"],
            "checks_redacted": False,
            "patch": "diff --git a/value.py b/value.py\n+VALUE = 2\n",
            "test_edits": False,
            "test_files": [],
            "snapshot": {"value.py": "digest"},
            "freshness": "current",
            "patch_masked": False,
            "patch_note": "",
            "redacted_secrets": 0,
        }
        for label, preview in (
            ("missing", {k: v for k, v in base_preview.items() if k != "version"}),
            ("empty", {**base_preview, "version": ""}),
        ):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temp_dir:
                workspace = Path(temp_dir)
                (workspace / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
                service = DelegationService(
                    {"fixture": workspace}, model_factory=lambda profile: FakeModel()
                )
                server = build_server(service, enable_tasks=True)
                called = []
                apply_result = {"status": "accepted", "applied": True}

                async def accept(context, params):
                    message = str(getattr(params, "message", ""))
                    digest = next(
                        (
                            line.split(":", 1)[1].strip()
                            for line in message.splitlines()
                            if line.startswith("proposal_digest:")
                        ),
                        "whatever",
                    )
                    return ElicitResult(
                        action="accept",
                        content={
                            "confirm": True,
                            "proposal_id": "r1",
                            "workspace_ref": "fixture",
                            "proposal_digest": digest,
                        },
                    )

                async def run():
                    async with Client(server, elicitation_callback=accept) as client:
                        return await client.call_tool(
                            "apply_proposal", {"request_id": "r1", "workspace_ref": "fixture"}
                        )

                with mock.patch.object(service, "proposal_preview", return_value=preview), \
                     mock.patch.object(service, "apply", side_effect=lambda *a, **k: called.append(1) or apply_result):
                    result = asyncio.run(run())
                self.assertTrue(result.is_error)
                self.assertEqual(called, [])
                self.assertEqual((workspace / "value.py").read_text(encoding="utf-8"), "VALUE = 1\n")
                structured = result.structured_content
                if isinstance(structured, dict):
                    self.assertEqual(structured["status"], "failed")
                    self.assertEqual(structured["error"]["kind"], "apply_confirmation_mismatch")

    def test_model_profile_mcp_resource(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            server = build_server(self._service(Path(temp_dir)))

            async def run():
                from mcp.client import Client

                async with Client(server) as client:
                    resources = await client.list_resources()
                    uris = [str(res.uri) for res in resources.resources]
                    content = await client.read_resource("model://profile")
                    return uris, content

            uris, content = asyncio.run(run())

        self.assertIn("model://profile", uris)
        self.assertTrue(len(content.contents) > 0)
        parsed = json.loads(content.contents[0].text)
        self.assertIn("profiles", parsed)


if __name__ == "__main__":
    unittest.main()

