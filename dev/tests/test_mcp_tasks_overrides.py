"""Tasks-extension calls share the delegate_code argument builder with top-level overrides."""

from __future__ import annotations

import asyncio
import json
import unittest
from threading import Event
from typing import Literal

from pydantic import BaseModel, Field

from local_coding_agent.mcp_server import build_server


class ClaimModel(BaseModel):
    result_type: Literal["task"] = Field(alias="resultType", default="task")
    task_id: str = Field(alias="taskId")
    status: str


class CapturingService:
    default_profile = "qwen2.5-1.5b"

    def __init__(self) -> None:
        self.requests = []
        self.finished = Event()

    def delegate(self, caller_id, request, **kwargs):
        self.requests.append(request)
        completion = kwargs.get("completion_event")
        if completion is not None:
            completion.set()
        self.finished.set()
        return {
            "status": "accepted",
            "summary": "ok",
            "patch": "",
            "checks": [],
            "risks": [],
            "applied": False,
            "test_edits": request.task.allow_test_edits,
            "test_files": list(request.task.test_files),
            "redacted_secrets": 0,
        }


class TasksOverrideTests(unittest.TestCase):
    def _tasks_client(self):
        from mcp.client import Client
        from mcp.client.extension import ClientExtension, ResultClaim
        from mcp.types import Result

        class Claim(Result):
            result_type: Literal["task"] = "task"
            task_id: str = Field(alias="taskId")
            status: str

        class TasksClaimExtension(ClientExtension):
            identifier = "io.modelcontextprotocol/tasks"

            def claims(self):
                return [
                    ResultClaim(
                        result_type="task",
                        model=Claim,
                        resolve=self._resolve,
                    )
                ]

            async def _resolve(self, task, ctx):
                from mcp.types import CallToolResult, TextContent

                payload = task.model_dump(by_alias=True)
                return CallToolResult(
                    content=[TextContent(type="text", text=json.dumps(payload))],
                    structured_content=payload,
                )

        return Client, TasksClaimExtension

    def _call(self, arguments):
        service = CapturingService()
        server = build_server(service, enable_tasks=True)
        Client, TasksClaimExtension = self._tasks_client()

        async def run():
            async with Client(server, extensions=[TasksClaimExtension()]) as client:
                await client.call_tool("delegate_code", arguments)
                await asyncio.to_thread(service.finished.wait, 2)

        asyncio.run(run())
        self.assertEqual(len(service.requests), 1)
        return service.requests[0]

    def test_top_level_overrides_and_execution_fields_reach_tasks_request(self):
        arguments = {
            "request_id": "r1",
            "workspace_ref": "fixture",
            "model_profile": "qwen2.5-1.5b",
            "repair_rounds": 3,
            "samples": 2,
            "strategy": "plan",
            "max_model_calls": 7,
            "think": True,
            "allow_test_edits": True,
            "test_files": ["tests/test_a.py"],
            "task": {
                "id": "t1",
                "goal": "edit test",
                "files": ["tests/test_a.py"],
                "checks": ["pytest tests/test_a.py"],
                "allow_test_edits": False,
                "test_files": [],
            },
        }
        request = self._call(arguments)

        self.assertTrue(request.task.allow_test_edits)
        self.assertEqual(request.task.test_files, ("tests/test_a.py",))
        self.assertEqual(request.repair_rounds, 3)
        self.assertEqual(request.samples, 2)
        self.assertEqual(request.strategy, "plan")
        self.assertEqual(request.max_model_calls, 7)
        self.assertIs(request.think, True)

        reversed_arguments = {
            "request_id": "r2",
            "workspace_ref": "fixture",
            "model_profile": "qwen2.5-1.5b",
            "repair_rounds": 4,
            "samples": 3,
            "strategy": "by_files",
            "max_model_calls": 9,
            "think": False,
            "allow_test_edits": False,
            "test_files": ["tests/test_b.py"],
            "task": {
                "id": "t2",
                "goal": "edit test",
                "files": ["tests/test_a.py"],
                "checks": ["pytest tests/test_a.py"],
                "allow_test_edits": True,
                "test_files": ["tests/test_a.py"],
            },
        }
        request = self._call(reversed_arguments)

        self.assertFalse(request.task.allow_test_edits)
        self.assertEqual(request.task.test_files, ("tests/test_b.py",))
        self.assertEqual(request.repair_rounds, 4)
        self.assertEqual(request.samples, 3)
        self.assertEqual(request.strategy, "by_files")
        self.assertEqual(request.max_model_calls, 9)
        self.assertIs(request.think, False)


if __name__ == "__main__":
    unittest.main()
