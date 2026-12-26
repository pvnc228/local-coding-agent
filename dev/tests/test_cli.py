import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from local_coding_agent.cli import build_parser, load_task_file


class CliTests(unittest.TestCase):
    def test_task_file_is_decoded_as_utf8_and_keeps_russian_text(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "task.json"
            path.write_bytes(
                json.dumps(
                    {
                        "id": "russian-task",
                        "goal": "изменить текст",
                        "files": ["src/file.py"],
                        "checks": [],
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
            )

            task = load_task_file(path)

        self.assertEqual(task.goal, "изменить текст")
        self.assertEqual(task.files, ("src/file.py",))

    def test_cli_exposes_context_window_and_memory_controls(self):
        args = build_parser().parse_args(
            [
                "--task",
                "task.json",
                "--num-ctx",
                "16384",
                "--unload-all",
                "--vram-limit-bytes",
                "1000000",
                "--keep-model",
                "qwen3-8b-q6k:latest",
            ]
        )

        self.assertEqual(args.num_ctx, 16_384)
        self.assertTrue(args.unload_all)
        self.assertEqual(args.vram_limit_bytes, 1_000_000)
        self.assertEqual(args.keep_model, ["qwen3-8b-q6k:latest"])

    def test_cli_exposes_benchmark_controls(self):
        args = build_parser().parse_args(
            [
                "--benchmark",
                "--benchmark-model",
                "ornith-9b",
                "--benchmark-repeats",
                "2",
                "--benchmark-timeout-seconds",
                "120",
                "--benchmark-output",
                ".local-run/bench.json",
            ]
        )

        self.assertTrue(args.benchmark)
        self.assertEqual(args.benchmark_models, ["ornith-9b"])
        self.assertEqual(args.benchmark_repeats, 2)
        self.assertEqual(args.benchmark_timeout_seconds, 120)
        self.assertEqual(str(args.benchmark_output), str(Path(".local-run/bench.json")))

    def test_cli_exposes_apply_flag(self):
        args = build_parser().parse_args(["--task", "task.json", "--apply"])
        self.assertIs(args.apply, True)

        args = build_parser().parse_args(["--task", "task.json"])
        self.assertIs(args.apply, False)

    def test_cli_subcommand_doctor(self):
        args = build_parser().parse_args(["doctor", "--endpoint", "http://127.0.0.1:11434", "--json"])
        self.assertEqual(args.subcommand, "doctor")
        self.assertEqual(args.endpoint, "http://127.0.0.1:11434")
        self.assertTrue(args.json)

    def test_cli_subcommand_init_mcp(self):
        args = build_parser().parse_args(["init-mcp", "--cursor", "--workspace", "c:/code", "--dry-run"])
        self.assertEqual(args.subcommand, "init-mcp")
        self.assertEqual(args.client, "cursor")
        self.assertEqual(args.workspace, "c:/code")
        self.assertTrue(args.dry_run)

    def test_cli_subcommand_codex_mcp(self):
        args = build_parser().parse_args(["init-mcp", "--codex", "--workspace", "c:/code", "--dry-run"])
        self.assertEqual(args.client, "codex")

    def test_cli_subcommand_test_run(self):
        args = build_parser().parse_args(["test-run", "--mock", "--profile", "qwen3-8b-q6k"])
        self.assertEqual(args.subcommand, "test-run")
        self.assertTrue(args.mock)
        self.assertEqual(args.profile, "qwen3-8b-q6k")

    def test_cli_subcommand_serve_mcp(self):
        args = build_parser().parse_args(["serve-mcp", "--workspace", "c:/code", "--enable-tasks"])
        self.assertEqual(args.subcommand, "serve-mcp")
        self.assertEqual(args.workspace, "c:/code")
        self.assertTrue(args.enable_tasks)

    def test_serve_mcp_passes_profile_and_endpoint_to_service(self):
        from local_coding_agent.cli._handlers2 import _handle_serve_mcp

        with tempfile.TemporaryDirectory() as temp_dir:
            args = build_parser().parse_args(
                ["serve-mcp", "--workspace", temp_dir, "--profile", "qwen3-8b-q6k", "--endpoint", "http://127.0.0.1:8080"]
            )
            with mock.patch("local_coding_agent.mcp_server.build_server") as build_server:
                self.assertEqual(_handle_serve_mcp(args), 0)

        service = build_server.call_args.args[0]
        self.assertEqual(service.default_profile, "qwen3-8b-q6k")
        self.assertEqual(service.endpoint, "http://127.0.0.1:8080")
        build_server.return_value.run.assert_called_once_with(transport="stdio")

    def test_cli_subcommand_monitor(self):
        args = build_parser().parse_args(["monitor", "--port", "9000"])
        self.assertEqual(args.subcommand, "monitor")
        self.assertEqual(args.port, 9000)

    def test_load_task_input_inline_json_string(self):
        from local_coding_agent.cli import load_task_input

        inline = '{"id": "inline-1", "goal": "test inline", "files": ["a.py"]}'
        task = load_task_input(task_value=inline)
        self.assertEqual(task.id, "inline-1")
        self.assertEqual(task.goal, "test inline")
        self.assertEqual(task.files, ("a.py",))

    def test_load_task_input_task_file(self):
        from local_coding_agent.cli import load_task_input

        with tempfile.TemporaryDirectory() as temp_dir:
            file_path = Path(temp_dir) / "envelope.json"
            file_path.write_text('{"id": "from-file", "goal": "file test", "files": ["b.py"]}', encoding="utf-8")
            task = load_task_input(task_file=file_path)
            self.assertEqual(task.id, "from-file")
            self.assertEqual(task.files, ("b.py",))

    def test_load_task_input_multiline_inline_json(self):
        from local_coding_agent.cli import load_task_input

        inline = '{\n  "id": "multiline-1",\n  "goal": "test multiline",\n  "files": ["a.py"]\n}'
        task = load_task_input(task_value=inline)
        self.assertEqual(task.id, "multiline-1")
        self.assertEqual(task.goal, "test multiline")

    def test_cli_parser_accepts_task_file(self):
        args = build_parser().parse_args(["--task-file", "my_task.json"])
        self.assertEqual(args.task_file, Path("my_task.json"))
        self.assertIsNone(args.task)

    def test_cli_subcommand_delegate_parsing(self):
        args = build_parser().parse_args(
            ["delegate", "--task", "task.json", "--profile", "qwen3-8b-q6k", "--apply", "--json"]
        )
        self.assertEqual(args.subcommand, "delegate")
        self.assertEqual(args.task, "task.json")
        self.assertEqual(args.profile, "qwen3-8b-q6k")
        self.assertTrue(args.apply)
        self.assertTrue(args.json)

    def test_cli_subcommand_decompose_parsing(self):
        args = build_parser().parse_args(
            [
                "decompose",
                "--task",
                '{"id": "wide", "goal": "split", "files": ["a.py", "b.py"]}',
                "--strategy",
                "per_file",
                "--budget-files",
                "1",
                "--json",
            ]
        )
        self.assertEqual(args.subcommand, "decompose")
        self.assertEqual(args.strategy, "per_file")
        self.assertEqual(args.budget_files, 1)
        self.assertTrue(args.json)

    def test_cli_subcommand_profiles_parsing(self):
        args = build_parser().parse_args(["profiles", "get", "qwen2.5-coder", "--json"])
        self.assertEqual(args.subcommand, "profiles")
        self.assertEqual(args.profile_action, "get")
        self.assertEqual(args.name, "qwen2.5-coder")
        self.assertTrue(args.json)

    def test_cli_subcommand_memory_parsing(self):
        args = build_parser().parse_args(
            ["memory", "enforce", "--limit", "8000000000", "--keep", "qwen3-8b-q6k:latest", "--json"]
        )
        self.assertEqual(args.subcommand, "memory")
        self.assertEqual(args.memory_action, "enforce")
        self.assertEqual(args.limit, 8_000_000_000)
        self.assertEqual(args.keep, ["qwen3-8b-q6k:latest"])
        self.assertTrue(args.json)

    def test_cli_subcommand_calibrate_parsing(self):
        args = build_parser().parse_args(
            ["calibrate", "--vram-bytes", "16000000000", "--profile", "qwen2.5-coder", "--json"]
        )
        self.assertEqual(args.subcommand, "calibrate")
        self.assertEqual(args.vram_bytes, 16_000_000_000)
        self.assertEqual(args.profile, "qwen2.5-coder")
        self.assertTrue(args.json)

    def test_cli_subcommand_benchmark_parsing(self):
        args = build_parser().parse_args(
            ["benchmark", "--model", "ornith-9b", "--repeats", "3", "--output", "out.json"]
        )
        self.assertEqual(args.subcommand, "benchmark")
        self.assertEqual(args.benchmark_models, ["ornith-9b"])
        self.assertEqual(args.benchmark_repeats, 3)

    def test_cli_subcommand_apply_parsing(self):
        args = build_parser().parse_args(
            ["apply", "--patch-file", "patch.diff", "--workspace", ".", "--check", "pytest tests/"]
        )
        self.assertEqual(args.subcommand, "apply")
        self.assertEqual(args.patch_file, Path("patch.diff"))
        self.assertEqual(args.workspace, Path("."))
        self.assertEqual(args.checks, ["pytest tests/"])

    def test_cli_subcommand_init_skill_parsing(self):
        args = build_parser().parse_args(
            ["init-skill", "--client", "codex", "--write", "--json"]
        )
        self.assertEqual(args.subcommand, "init-skill")
        self.assertEqual(args.client, "codex")
        self.assertTrue(args.write)
        self.assertTrue(args.json)

    def test_handle_subcommand_decompose_execution(self):
        from local_coding_agent.cli import handle_subcommand

        args = build_parser().parse_args(
            [
                "decompose",
                "--task",
                json.dumps(
                    {
                        "id": "split-task",
                        "goal": "decompose this task",
                        "files": ["f1.py", "f2.py", "f3.py", "f4.py", "f5.py", "f6.py"],
                        "checks": [],
                    }
                ),
                "--strategy",
                "by_files",
                "--budget-files",
                "3",
                "--json",
            ]
        )
        code = handle_subcommand(args)
        self.assertEqual(code, 0)

    def test_handle_subcommand_profiles_list_and_get(self):
        from local_coding_agent.cli import handle_subcommand

        # list
        args_list = build_parser().parse_args(["profiles", "list", "--json"])
        code_list = handle_subcommand(args_list)
        self.assertEqual(code_list, 0)

        # get
        args_get = build_parser().parse_args(["profiles", "get", "qwen2.5-coder", "--json"])
        code_get = handle_subcommand(args_get)
        self.assertEqual(code_get, 0)

    def test_handle_subcommand_init_skill_print_and_write(self):
        from local_coding_agent.cli import handle_subcommand

        # print
        args_print = build_parser().parse_args(["init-skill", "--print"])
        code_print = handle_subcommand(args_print)
        self.assertEqual(code_print, 0)

        # write to temp target
        with tempfile.TemporaryDirectory() as temp_dir:
            target_file = Path(temp_dir) / "skills" / "local-coding-agent" / "SKILL.md"
            args_write = build_parser().parse_args(
                ["init-skill", "--target-dir", str(target_file), "--write", "--json"]
            )
            code_write = handle_subcommand(args_write)
            self.assertEqual(code_write, 0)
            self.assertTrue(target_file.is_file())
            content = target_file.read_text(encoding="utf-8")
            self.assertIn("Local Coding Agent — AI Agent Delegation Skill", content)

    def test_handle_subcommand_apply_execution(self):
        from local_coding_agent.cli import handle_subcommand

        with tempfile.TemporaryDirectory() as temp_dir:
            ws = Path(temp_dir)
            # init git repo in temp_dir
            subprocess.run(["git", "init"], cwd=ws, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=ws, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=ws, check=True, capture_output=True)

            file_a = ws / "hello.py"
            file_a.write_text("def hello():\n    return 'old'\n", encoding="utf-8")
            subprocess.run(["git", "add", "hello.py"], cwd=ws, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "initial"], cwd=ws, check=True, capture_output=True)

            patch_content = (
                "--- a/hello.py\n"
                "+++ b/hello.py\n"
                "@@ -1,2 +1,2 @@\n"
                " def hello():\n"
                "-    return 'old'\n"
                "+    return 'new'\n"
            )
            patch_file = ws / "patch.diff"
            patch_file.write_text(patch_content, encoding="utf-8")

            # test successful apply with check
            args = build_parser().parse_args(
                [
                    "apply",
                    "--patch-file",
                    str(patch_file),
                    "--workspace",
                    str(ws),
                    "--file",
                    "hello.py",
                    "--check",
                    f'python -c "import hello; assert hello.hello() == \'new\'"',
                    "--json",
                ]
            )
            code = handle_subcommand(args)
            self.assertEqual(code, 0)
            self.assertIn("return 'new'", file_a.read_text(encoding="utf-8"))

    def test_handle_subcommand_apply_rolls_back_when_check_runner_raises(self):
        from local_coding_agent.cli import handle_subcommand

        with tempfile.TemporaryDirectory() as temp_dir:
            ws = Path(temp_dir)
            subprocess.run(["git", "init"], cwd=ws, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=ws, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=ws, check=True, capture_output=True)

            target = ws / "value.py"
            target.write_text("VALUE = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "value.py"], cwd=ws, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "initial"], cwd=ws, check=True, capture_output=True)

            patch_content = (
                "--- a/value.py\n"
                "+++ b/value.py\n"
                "@@ -1 +1 @@\n"
                "-VALUE = 1\n"
                "+VALUE = 2\n"
            )
            patch_file = ws / "patch.diff"
            patch_file.write_text(patch_content, encoding="utf-8")
            args = build_parser().parse_args(
                [
                    "apply",
                    "--patch-file",
                    str(patch_file),
                    "--workspace",
                    str(ws),
                    "--file",
                    "value.py",
                    "--check",
                    "python -c \"raise SystemExit(1)\"",
                    "--json",
                ]
            )

            # Fail only the check runner (Popen inside the bounded tools), not
            # git apply: the rollback path must still reach the workspace.
            with mock.patch("local_coding_agent.repository_tools.subprocess.Popen", side_effect=OSError("runner unavailable")):
                code = handle_subcommand(args)

            self.assertEqual(code, 1)
            self.assertEqual(target.read_text(encoding="utf-8"), "VALUE = 1\n")

    def test_speculative_drafts_reject_direct_apply(self):
        from local_coding_agent.cli import handle_subcommand
        from local_coding_agent.task import TaskEnvelope

        args = build_parser().parse_args(
            [
                "delegate",
                "--task",
                "{}",
                "--speculative-drafts",
                "2",
                "--apply",
                "--json",
            ]
        )
        with mock.patch(
            "local_coding_agent.cli._handlers.load_task_input",
            return_value=TaskEnvelope(id="speculative", goal="draft", files=("a.py",)),
        ), mock.patch("local_coding_agent.cli._handlers.Controller") as controller:
            code = handle_subcommand(args)

        self.assertEqual(code, 1)
        controller.assert_not_called()

    def test_cli_subcommand_benchmark_ladder(self):
        args = build_parser().parse_args(["benchmark", "--model", "ling-3.0-tiny-q6k", "--ladder", "--json"])
        self.assertEqual(args.subcommand, "benchmark")
        self.assertEqual(args.benchmark_models, ["ling-3.0-tiny-q6k"])
        self.assertTrue(args.ladder)
        self.assertTrue(args.json)

    def test_cli_subcommand_skeletonize(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            file_py = Path(temp_dir) / "sample.py"
            file_py.write_text(
                "def func_a():\n    return 1\n\ndef func_b():\n    return 2\n",
                encoding="utf-8",
            )
            args = build_parser().parse_args(
                ["skeletonize", str(file_py), "--symbol", "func_b", "--json"]
            )
            from local_coding_agent.cli import handle_subcommand

            code = handle_subcommand(args)
            self.assertEqual(code, 0)

    def test_cli_subcommand_lint_patch(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            file_py = Path(temp_dir) / "hello.py"
            file_py.write_text("def hello():\n    return 'old'\n", encoding="utf-8")
            patch = (
                "--- a/hello.py\n"
                "+++ b/hello.py\n"
                "@@ -1,2 +1,2 @@\n"
                " def hello():\n"
                "-    return 'old'\n"
                "+    return 'new'\n"
            )
            args = build_parser().parse_args(
                ["lint-patch", "--workspace", temp_dir, "--patch", patch, "--json"]
            )
            from local_coding_agent.cli import handle_subcommand

            code = handle_subcommand(args)
            self.assertEqual(code, 0)

    def test_cli_check_quotes_opt_in(self):
        from local_coding_agent.cli import handle_subcommand

        parser = build_parser()
        self.assertFalse(parser.parse_args(["delegate"]).recover_check_quotes)
        task = {"id": "test", "goal": "check", "files": ["a.py"], "checks": ["python -V"]}
        for extra in (["--repair-rounds", "0"], ["--strategy", "plan"], []):
            args = parser.parse_args(["delegate", "--task", json.dumps(task), "--json",
                                      "--recover-check-quotes", *extra])
            with mock.patch("local_coding_agent.cli._handlers.Controller") as controller, \
                    mock.patch("local_coding_agent.cli._handlers.build_client"), \
                    mock.patch("local_coding_agent.cli._handlers.append_stats"), \
                    contextlib.redirect_stdout(io.StringIO()) as buf:
                controller.return_value.run.return_value = {"status": "failed"}
                code = handle_subcommand(args)
            if extra:
                self.assertEqual(code, 1)
                self.assertIn("--recover-check-quotes", json.loads(buf.getvalue())["error"]["message"])
                controller.assert_not_called()
            else:
                self.assertTrue(controller.call_args.kwargs["recover_check_quotes"])

    def test_cli_speculative_drafts_flag(self):
        args = build_parser().parse_args(
            ["delegate", "--task", "{}", "--speculative-drafts", "2"]
        )
        self.assertEqual(args.subcommand, "delegate")
        self.assertEqual(args.speculative_drafts, 2)

    def test_cli_doctor_fix_flag(self):
        args = build_parser().parse_args(["doctor", "--fix", "--dry-run", "--json"])
        self.assertEqual(args.subcommand, "doctor")
        self.assertTrue(args.fix)
        self.assertTrue(args.dry_run)
        from local_coding_agent.cli import handle_subcommand
        from local_coding_agent.doctor import DoctorFixReport

        # The flag-parsing test must not depend on a user's installed client
        # config (which may legitimately be corrupt and therefore rejected).
        with mock.patch(
            "local_coding_agent.doctor.remediate_environment",
            return_value=DoctorFixReport(success=True, actions=[], recommendations=[], errors=[]),
        ):
            code = handle_subcommand(args)
        self.assertEqual(code, 0)

    def test_cli_ui_subcommand(self):
        args = build_parser().parse_args(["ui", "--port", "9999"])
        self.assertEqual(args.subcommand, "ui")
        self.assertEqual(args.port, 9999)

    def test_cli_spill_read_subcommand(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            from local_coding_agent.spill import SpillStore
            store = SpillStore(root_dir=temp_dir)
            ref = store.save_text("sess-cli", "hello\nworld\n", source_tool="test", suggested_name="data.txt")
            args = build_parser().parse_args(["spill-read", ref.locator, "--json"])
            self.assertEqual(args.subcommand, "spill-read")
            from local_coding_agent.cli import handle_subcommand
            code = handle_subcommand(args)
            self.assertEqual(code, 0)

    def test_cli_grep_subcommand(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            p = Path(temp_dir) / "sample.py"
            p.write_text("def find_me_symbol():\n    return 42\n", encoding="utf-8")
            args = build_parser().parse_args(["grep", "find_me_symbol", "--workspace", temp_dir, "--json"])
            self.assertEqual(args.subcommand, "grep")
            from local_coding_agent.cli import handle_subcommand
            code = handle_subcommand(args)
            self.assertEqual(code, 0)

    def test_cli_lsp_subcommand(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            p = Path(temp_dir) / "mod.py"
            p.write_text("class MyService:\n    def execute(self):\n        return True\n", encoding="utf-8")
            args = build_parser().parse_args(["lsp", "--operation", "symbols", "--file", str(p), "--workspace", temp_dir, "--json"])
            self.assertEqual(args.subcommand, "lsp")
            from local_coding_agent.cli import handle_subcommand
            code = handle_subcommand(args)
            self.assertEqual(code, 0)

    def test_cli_chat_subcommand_parsing(self):
        args = build_parser().parse_args(["chat", "hello there", "--json"])
        self.assertEqual(args.subcommand, "chat")
        self.assertEqual(args.prompt, "hello there")
        self.assertEqual(args.mode, "hybrid")
        self.assertTrue(args.json)

        args = build_parser().parse_args(["chat", "--mode", "plan", "--profile", "qwen2.5-coder", "plan this"])
        self.assertEqual(args.mode, "plan")
        self.assertEqual(args.profile, "qwen2.5-coder")

    def test_cli_chat_num_ctx_flag_parity(self):
        # chat accepted --num-ctx only before the subcommand; the subcommand
        # must declare its own flag like delegate does.
        args = build_parser().parse_args(["chat", "hello", "--num-ctx", "2048"])
        self.assertEqual(args.num_ctx, 2048)
        args = build_parser().parse_args(["delegate", "--num-ctx", "4096"])
        self.assertEqual(args.num_ctx, 4096)

    def test_handle_chat_json_output(self):
        from local_coding_agent.cli import handle_subcommand

        fake_client = mock.Mock()
        fake_client.chat.return_value = {"message": {"content": "hello back"}}
        with mock.patch("local_coding_agent.cli._handlers2.build_client", return_value=fake_client), \
             mock.patch("local_coding_agent.cli._handlers2.get_profile", return_value=mock.Mock()):
            args = build_parser().parse_args(["chat", "hello", "--json"])
            code = handle_subcommand(args)
        self.assertEqual(code, 0)
        self.assertEqual(fake_client.chat.call_count, 1)
        sent = fake_client.chat.call_args[0][0]
        self.assertEqual(sent[-1]["role"], "user")
        self.assertEqual(sent[-1]["content"], "hello")

    def test_handle_chat_build_routes_to_controller(self):
        from local_coding_agent.cli import handle_subcommand

        fake_client = mock.Mock()
        fake_controller = mock.Mock()
        fake_controller.run.return_value = {"status": "accepted", "summary": "done", "patch": "---", "checks": []}
        controller_class = mock.Mock(return_value=fake_controller)
        with tempfile.TemporaryDirectory() as temp_dir:
            ws = Path(temp_dir)
            (ws / "mod.py").write_text("x = 1\n", encoding="utf-8")
            (ws / "tests").mkdir()
            (ws / "tests" / "test_mod.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
            with mock.patch("local_coding_agent.cli._handlers2.build_client", return_value=fake_client), \
                 mock.patch("local_coding_agent.cli._handlers2.get_profile", return_value=mock.Mock()), \
                 mock.patch("local_coding_agent.controller.Controller", controller_class):
                args = build_parser().parse_args(
                    ["chat", "fix mod.py", "--mode", "build", "--workspace", str(ws), "--json"]
                )
                code = handle_subcommand(args)
        self.assertEqual(code, 0)
        self.assertEqual(fake_controller.run.call_count, 1)
        task = fake_controller.run.call_args[0][0]
        self.assertEqual(task.goal, "fix mod.py")
        # Real allowlisted files, not the "workspace" placeholder.
        self.assertIn("mod.py", task.files)
        self.assertNotIn("workspace", task.files)
        # Test check auto-detected from tests/ dir.
        self.assertIn("pytest tests/", task.checks)

    def test_handle_chat_empty_prompt_returns_error(self):
        from local_coding_agent.cli import handle_subcommand

        args = build_parser().parse_args(["chat", ""])
        code = handle_subcommand(args)
        self.assertEqual(code, 1)

    def test_handle_chat_hybrid_uses_router_for_plan(self):
        from local_coding_agent.cli import handle_subcommand

        fake_router = mock.Mock(return_value="plan")
        fake_build_router = mock.Mock(return_value=fake_router)
        fake_client = mock.Mock()
        fake_controller = mock.Mock()
        fake_controller.run.return_value = {
            "status": "accepted",
            "summary": "plan done",
            "risks": [],
            "files": ["a.py"],
            "checks": [],
        }
        controller_class = mock.Mock(return_value=fake_controller)
        with mock.patch("local_coding_agent.cli._handlers2.build_mode_router", fake_build_router), \
             mock.patch("local_coding_agent.cli._handlers2.build_client", return_value=fake_client), \
             mock.patch("local_coding_agent.cli._handlers2.get_profile", return_value=mock.Mock()), \
             mock.patch("local_coding_agent.controller.Controller", controller_class):
            args = build_parser().parse_args(["chat", "some plan", "--json"])
            code = handle_subcommand(args)
        self.assertEqual(code, 0)
        # Router factory must use the small default profile (no positional arg).
        fake_build_router.assert_called_once_with()
        # Plan routes through the read-only Controller, not plain client.chat.
        self.assertEqual(fake_client.chat.call_count, 0)
        self.assertEqual(fake_controller.run.call_count, 1)
        controller_kwargs = controller_class.call_args.kwargs
        self.assertIn("propose_patch", controller_kwargs.get("blocked_tools", set()))

    def test_handle_chat_hybrid_uses_router_for_chat(self):
        from local_coding_agent.cli import handle_subcommand

        fake_router = mock.Mock(return_value="chat")
        fake_build_router = mock.Mock(return_value=fake_router)
        fake_client = mock.Mock()
        fake_client.chat.return_value = {"message": {"content": "hi back"}}
        with mock.patch("local_coding_agent.cli._handlers2.build_mode_router", fake_build_router), \
             mock.patch("local_coding_agent.cli._handlers2.build_client", return_value=fake_client), \
             mock.patch("local_coding_agent.cli._handlers2.get_profile", return_value=mock.Mock()):
            args = build_parser().parse_args(["chat", "hello", "--json"])
            code = handle_subcommand(args)
        self.assertEqual(code, 0)
        # Router factory uses the small default profile (no positional arg).
        fake_build_router.assert_called_once_with()
        fake_router.assert_called_once_with(["hello"])
        self.assertEqual(fake_client.chat.call_count, 1)

    def test_handle_chat_hybrid_falls_back_when_router_raises(self):
        from local_coding_agent.cli import handle_subcommand

        def _boom(*args, **kwargs):
            raise RuntimeError("router unavailable")

        fake_client = mock.Mock()
        fake_client.chat.return_value = {"message": {"content": "reply"}}
        with mock.patch("local_coding_agent.cli._handlers2.build_mode_router", side_effect=_boom), \
             mock.patch("local_coding_agent.cli._handlers2.build_client", return_value=fake_client), \
             mock.patch("local_coding_agent.cli._handlers2.get_profile", return_value=mock.Mock()):
            args = build_parser().parse_args(["chat", "hi", "--json"])
            code = handle_subcommand(args)
        self.assertEqual(code, 0)
        # deterministic fallback resolved to a valid mode and completed
        self.assertEqual(fake_client.chat.call_count, 1)

    def test_handle_chat_plan_output_uses_arrays(self):
        from local_coding_agent.cli import handle_subcommand

        fake_client = mock.Mock()
        fake_controller = mock.Mock()
        fake_controller.run.return_value = {
            "status": "accepted",
            "summary": "plan done",
            "risks": [{"kind": "k", "message": "low risk"}],
            "files": ["a.py"],
            "checks": [],
        }
        controller_class = mock.Mock(return_value=fake_controller)
        with tempfile.TemporaryDirectory() as temp_dir:
            ws = Path(temp_dir)
            (ws / "a.py").write_text("x = 1\n", encoding="utf-8")
            with mock.patch("local_coding_agent.cli._handlers2.build_client", return_value=fake_client), \
                 mock.patch("local_coding_agent.cli._handlers2.get_profile", return_value=mock.Mock()), \
                 mock.patch("local_coding_agent.controller.Controller", controller_class):
                args = build_parser().parse_args(
                    ["chat", "plan this", "--mode", "plan", "--workspace", str(ws), "--json"]
                )
                code = handle_subcommand(args)
        self.assertEqual(code, 0)
        self.assertEqual(fake_client.chat.call_count, 0)
        # Plan routes through the read-only Controller.
        controller_kwargs = controller_class.call_args.kwargs
        self.assertIn("propose_patch", controller_kwargs.get("blocked_tools", set()))
        task = fake_controller.run.call_args[0][0]
        self.assertIn("a.py", task.files)
        self.assertIsInstance(task.checks, tuple)

    def test_handle_chat_hybrid_plan_schema_parity(self):
        from local_coding_agent.cli import handle_subcommand

        fake_router = mock.Mock(return_value="plan")
        fake_client = mock.Mock()
        fake_controller = mock.Mock()
        fake_controller.run.return_value = {
            "status": "accepted",
            "summary": "step one",
            "risks": [],
            "files": ["mod.py"],
            "checks": [],
        }
        captured = {}
        with mock.patch("local_coding_agent.cli._handlers2.build_mode_router", return_value=fake_router), \
             mock.patch("local_coding_agent.cli._handlers2.build_client", return_value=fake_client), \
             mock.patch("local_coding_agent.cli._handlers2.get_profile", return_value=mock.Mock()), \
             mock.patch("local_coding_agent.controller.Controller", return_value=fake_controller), \
             mock.patch("local_coding_agent.cli._handlers2.json.dumps", side_effect=lambda obj, **kw: captured.setdefault("out", obj) or "{}"):
            args = build_parser().parse_args(["chat", "plan this", "--json"])
            code = handle_subcommand(args)
        self.assertEqual(code, 0)
        plan = captured["out"]["plan"]
        # Desktop PlanArtifact schema parity: arrays, not strings.
        self.assertIsInstance(plan["steps"], list)
        self.assertIsInstance(plan["risks"], list)
        self.assertIsInstance(plan["files_to_modify"], list)

    def test_cli_init_agent_parser_defaults(self):
        args = build_parser().parse_args(["init-agent"])
        self.assertEqual(args.agent, "codex")
        self.assertEqual(args.desktop_url, "http://127.0.0.1:8767")
        self.assertFalse(args.write)
        self.assertIsNone(args.model)

    def test_cli_init_agent_codex_dry_run_prints_provider(self):
        import contextlib
        import io

        from local_coding_agent.cli import handle_subcommand

        args = build_parser().parse_args([
            "init-agent", "--agent", "codex", "--model", "qwen2.5-coder:latest",
        ])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = handle_subcommand(args)
        out = buf.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("[model_providers.local_agent]", out)
        self.assertIn('wire_api = "chat"', out)
        self.assertIn("http://127.0.0.1:8767/v1", out)
        self.assertIn("qwen2.5-coder:latest", out)
        self.assertNotIn("[OK] Successfully integrated", out)  # nothing written

    def test_cli_init_agent_codex_write_then_refuses_duplicate(self):
        import contextlib
        import io
        import pytest

        from local_coding_agent.cli import handle_subcommand

        # Restoring all of os.environ drops empty Git config values on Windows.
        with tempfile.TemporaryDirectory() as temp_dir, pytest.MonkeyPatch.context() as env:
            env.setenv("CODEX_HOME", temp_dir)
            args = build_parser().parse_args(["init-agent", "--agent", "codex", "--write"])
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = handle_subcommand(args)
            self.assertEqual(code, 0)
            config_path = Path(temp_dir) / "config.toml"
            config = config_path.read_text(encoding="utf-8")
            self.assertIn("[model_providers.local_agent]", config)
            self.assertIn('base_url = "http://127.0.0.1:8767/v1"', config)

            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                code2 = handle_subcommand(args)
            self.assertEqual(code2, 1)
            self.assertIn("already defines", buf2.getvalue())

    def test_cli_init_agent_generic_prints_env_vars(self):
        import contextlib
        import io

        from local_coding_agent.cli import handle_subcommand

        args = build_parser().parse_args(["init-agent", "--agent", "generic", "--model", "m:latest"])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = handle_subcommand(args)
        out = buf.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("OPENAI_BASE_URL=http://127.0.0.1:8767/v1", out)
        self.assertIn("OPENAI_API_KEY=", out)

    def _apply_workspace(self):
        import contextlib

        temp_dir = tempfile.mkdtemp()
        ws = Path(temp_dir)
        subprocess.run(["git", "init"], cwd=ws, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=ws, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=ws, check=True, capture_output=True)
        (ws / "hello.py").write_text("VALUE = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "hello.py"], cwd=ws, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "initial"], cwd=ws, check=True, capture_output=True)
        patch_file = ws / "patch.diff"
        patch_file.write_text(
            "diff --git a/hello.py b/hello.py\n"
            "--- a/hello.py\n"
            "+++ b/hello.py\n"
            "@@ -1 +1 @@\n"
            "-VALUE = 1\n"
            "+VALUE = 2\n",
            encoding="utf-8",
        )
        return ws, patch_file

    def test_handle_subcommand_apply_rejects_missing_check(self):
        from local_coding_agent.cli import handle_subcommand

        ws, patch_file = self._apply_workspace()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = handle_subcommand(
                build_parser().parse_args(
                    [
                        "apply",
                        "--patch-file",
                        str(patch_file),
                        "--workspace",
                        str(ws),
                        "--file",
                        "hello.py",
                        "--json",
                    ]
                )
            )
        self.assertEqual(code, 1)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["error"]["kind"], "apply_requires_checks")
        self.assertEqual((ws / "hello.py").read_text(encoding="utf-8"), "VALUE = 1\n")

    def test_handle_subcommand_apply_rejects_out_of_scope(self):
        from local_coding_agent.cli import handle_subcommand

        ws, patch_file = self._apply_workspace()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = handle_subcommand(
                build_parser().parse_args(
                    [
                        "apply",
                        "--patch-file",
                        str(patch_file),
                        "--workspace",
                        str(ws),
                        "--file",
                        "other.py",
                        "--check",
                        'python -c "raise SystemExit(0)"',
                        "--json",
                    ]
                )
            )
        self.assertEqual(code, 1)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["error"]["kind"], "patch_outside_scope")
        self.assertEqual((ws / "hello.py").read_text(encoding="utf-8"), "VALUE = 1\n")


    def test_cli_doctor_profile_and_probe_tools_flags(self):
        args = build_parser().parse_args(
            ["doctor", "--profile", "gemma4-e4b-128k", "--probe-tools", "--json"]
        )
        self.assertIsNone(args.endpoint)
        self.assertEqual(args.profile, "gemma4-e4b-128k")
        self.assertTrue(args.probe_tools)

    def test_cli_init_mcp_gguf_endpoint_provider_verify_flags(self):
        args = build_parser().parse_args(
            [
                "init-mcp", "--client", "claude", "--endpoint", "http://127.0.0.1:8080",
                "--provider", "openai", "--model-alias", "alias", "--gguf", "demo.gguf",
                "--verify", "--json",
            ]
        )
        self.assertEqual(args.endpoint, "http://127.0.0.1:8080")
        self.assertEqual(args.provider, "openai")
        self.assertEqual(args.model_alias, "alias")
        self.assertEqual(str(args.gguf), "demo.gguf")
        self.assertTrue(args.verify)
        self.assertTrue(args.json)

    def test_serve_mcp_applies_provider_and_model_alias_overrides(self):
        from local_coding_agent.cli._handlers2 import _handle_serve_mcp
        from local_coding_agent.profiles import get_profile

        with tempfile.TemporaryDirectory() as temp_dir:
            args = build_parser().parse_args(
                [
                    "serve-mcp", "--workspace", temp_dir,
                    "--profile", "qwen3-8b-q6k",
                    "--provider", "openai",
                    "--model-alias", "Served-Alias",
                    "--endpoint", "http://127.0.0.1:8080",
                ]
            )
            with mock.patch("local_coding_agent.mcp_server.build_server") as build_server:
                self.assertEqual(_handle_serve_mcp(args), 0)
        service = build_server.call_args.args[0]
        client = service._model_factory(get_profile("qwen3-8b-q6k", endpoint="http://127.0.0.1:8080"))
        self.assertEqual(client.profile.provider, "openai")
        self.assertEqual(client.profile.model, "Served-Alias")
        self.assertEqual(client.profile.endpoint, "http://127.0.0.1:8080")

    def test_chat_backend_error_uses_shared_classification(self):
        from local_coding_agent.cli import handle_subcommand
        from local_coding_agent.ollama_adapter import OllamaError, classify_diagnostic_error

        cases = [
            (OllamaError("connection refused", kind="transport"), "backend_offline", "offline"),
            (OllamaError("request timed out", kind="timeout"), "backend_timeout", "respond"),
            (OllamaError("bad json", kind="invalid_json"), "protocol_error", "invalid or incomplete"),
            (OllamaError("wrong route", kind="http", status_code=404), "endpoint_mismatch", "endpoint does not match"),
        ]
        for error, expected_kind, hint_fragment in cases:
            with self.subTest(kind=expected_kind):
                fake_client = mock.Mock()
                fake_client.chat.side_effect = error
                buf = io.StringIO()
                with mock.patch("local_coding_agent.cli._handlers2.build_client", return_value=fake_client), \
                     mock.patch("local_coding_agent.cli._handlers2.get_profile", return_value=mock.Mock()), \
                     contextlib.redirect_stdout(buf):
                    code = handle_subcommand(
                        build_parser().parse_args(["chat", "hello", "--mode", "chat", "--json"])
                    )
                self.assertEqual(code, 2)
                payload = json.loads(buf.getvalue())
                diagnosis = classify_diagnostic_error(error)
                self.assertEqual(payload["error"]["kind"], expected_kind)
                self.assertEqual(payload["error"]["kind"], diagnosis["kind"])
                self.assertEqual(payload["error"]["stage"], diagnosis["stage"])
                self.assertEqual(payload["error"]["hint"], diagnosis["hint"])
                self.assertIn(hint_fragment, payload["error"]["hint"].lower())


    def test_cli_delegate_and_apply_test_edit_flags(self):
        args = build_parser().parse_args(
            [
                "delegate", "--task", "{}", "--allow-test-edits",
                "--test-file", "tests/test_a.py", "--test-file", "src/helper.py",
            ]
        )
        self.assertTrue(args.allow_test_edits)
        self.assertEqual(args.test_files, ["tests/test_a.py", "src/helper.py"])

        default = build_parser().parse_args(["delegate", "--task", "{}"])
        self.assertIsNone(default.allow_test_edits)
        self.assertIsNone(default.test_files)

        apply_args = build_parser().parse_args(
            [
                "apply", "--patch", "x", "--file", "tests/test_a.py",
                "--allow-test-edits", "--test-file", "tests/test_a.py",
            ]
        )
        self.assertTrue(apply_args.allow_test_edits)
        self.assertEqual(apply_args.test_files, ["tests/test_a.py"])

    def test_handle_delegate_merges_cli_test_policy_and_prints_fields(self):
        from local_coding_agent.cli import handle_subcommand
        from local_coding_agent.task import TaskEnvelope

        task = TaskEnvelope(
            id="t", goal="g", files=("src/a.py",), checks=("pytest -q",),
            test_files=("src/base.py",),
        )
        captured = {}

        def fake_run_quality(task, controller_factory, **kwargs):
            captured["task"] = task
            return {
                "status": "accepted",
                "summary": "ok",
                "patch": "",
                "checks": [],
                "risks": [],
                "applied": False,
                "test_edits": True,
                "test_files": ["src/base.py", "tests/test_a.py"],
                "redacted_secrets": 2,
                "patch_note": "masked preview note",
            }

        buf = io.StringIO()
        with mock.patch("local_coding_agent.cli._handlers.load_task_input", return_value=task), \
             mock.patch("local_coding_agent.cli._handlers.run_quality", side_effect=fake_run_quality), \
             mock.patch("local_coding_agent.cli._handlers.append_stats"), \
             contextlib.redirect_stdout(buf):
            code = handle_subcommand(
                build_parser().parse_args(
                    [
                        "delegate", "--task", "{}", "--allow-test-edits",
                        "--test-file", "tests/test_a.py", "--json",
                    ]
                )
            )

        self.assertEqual(code, 0)
        self.assertTrue(captured["task"].allow_test_edits)
        self.assertEqual(captured["task"].test_files, ("src/base.py", "tests/test_a.py"))
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["test_edits"])
        self.assertEqual(payload["test_files"], ["src/base.py", "tests/test_a.py"])
        self.assertEqual(payload["redacted_secrets"], 2)
        self.assertEqual(payload["patch_note"], "masked preview note")

    def test_handle_apply_test_edit_policy_flags(self):
        import sys

        from local_coding_agent.cli import handle_subcommand

        with tempfile.TemporaryDirectory() as temp_dir:
            ws = Path(temp_dir)
            subprocess.run(["git", "init"], cwd=ws, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=ws, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=ws, check=True, capture_output=True)
            tests_dir = ws / "tests"
            tests_dir.mkdir()
            test_file = tests_dir / "test_a.py"
            original = "def test_a():\n    assert 1 == 2\n"
            test_file.write_text(original, encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=ws, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "initial"], cwd=ws, check=True, capture_output=True)
            patch_file = ws / "test.patch"
            patch_file.write_text(
                "diff --git a/tests/test_a.py b/tests/test_a.py\n"
                "--- a/tests/test_a.py\n"
                "+++ b/tests/test_a.py\n"
                "@@ -1,2 +1,2 @@\n"
                " def test_a():\n"
                "-    assert 1 == 2\n"
                "+    assert 1 == 1\n",
                encoding="utf-8",
            )
            check = f'"{sys.executable}" -c "pass"'

            denied_buf = io.StringIO()
            with contextlib.redirect_stdout(denied_buf):
                denied_code = handle_subcommand(
                    build_parser().parse_args(
                        [
                            "apply", "--patch-file", str(patch_file), "--workspace", str(ws),
                            "--file", "tests/test_a.py", "--check", check, "--json",
                        ]
                    )
                )
            denied = json.loads(denied_buf.getvalue())
            self.assertEqual(denied_code, 1)
            self.assertEqual(denied["error"]["kind"], "test_edits_not_allowed")
            self.assertTrue(denied["test_edits"])
            self.assertEqual(denied["test_files"], ["tests/test_a.py"])
            self.assertEqual(test_file.read_text(encoding="utf-8"), original)

            invalid_buf = io.StringIO()
            with contextlib.redirect_stdout(invalid_buf):
                invalid_code = handle_subcommand(
                    build_parser().parse_args(
                        [
                            "apply", "--patch-file", str(patch_file), "--workspace", str(ws),
                            "--file", "tests/test_a.py", "--check", check,
                            "--allow-test-edits", "--test-file", "../secret.py", "--json",
                        ]
                    )
                )
            invalid = json.loads(invalid_buf.getvalue())
            self.assertEqual(invalid_code, 1)
            self.assertEqual(invalid["error"]["kind"], "apply_policy")
            self.assertIn("relative and inside workspace", invalid["error"]["message"])
            self.assertEqual(test_file.read_text(encoding="utf-8"), original)

            allowed_buf = io.StringIO()
            with contextlib.redirect_stdout(allowed_buf):
                allowed_code = handle_subcommand(
                    build_parser().parse_args(
                        [
                            "apply", "--patch-file", str(patch_file), "--workspace", str(ws),
                            "--file", "tests/test_a.py", "--check", check,
                            "--allow-test-edits", "--test-file", "tests/test_a.py", "--json",
                        ]
                    )
                )
            allowed = json.loads(allowed_buf.getvalue())
            self.assertEqual(allowed_code, 0)
            self.assertTrue(allowed["applied"])
            self.assertTrue(allowed["test_edits"])
            self.assertEqual(allowed["test_files"], ["tests/test_a.py"])
            self.assertIn("assert 1 == 1", test_file.read_text(encoding="utf-8"))

    def test_cli_delegate_forwards_forced_final_schema_through_quality_wrapper(self):
        import sys

        from local_coding_agent.cli import handle_subcommand
        from local_coding_agent.controller import Controller as RealController

        class StructuredModel:
            def __init__(self):
                self.responses = [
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
                                    "summary": "done",
                                    "patch": "",
                                    "checks": [],
                                    "risks": [],
                                }
                            ),
                        }
                    },
                ]
                self.response_formats = []

            def chat(self, messages, *, tools=None, response_format=None):
                self.response_formats.append(response_format)
                return self.responses.pop(0)

        with tempfile.TemporaryDirectory() as temp_dir:
            ws = Path(temp_dir)
            (ws / "allowed.py").write_text("x" * 500, encoding="utf-8")
            model = StructuredModel()
            task_payload = {
                "id": "cli-schema",
                "goal": "read the file",
                "files": ["allowed.py"],
            }

            def controller_factory(client, workspace, **kwargs):
                return RealController(client, workspace, max_context_bytes=2000, **kwargs)

            buf = io.StringIO()
            with mock.patch("local_coding_agent.cli._handlers.build_client", return_value=model), \
                 mock.patch("local_coding_agent.cli._handlers.Controller", side_effect=controller_factory), \
                 mock.patch("local_coding_agent.cli._handlers.append_stats"), \
                 mock.patch("local_coding_agent.cli._handlers._persist_proposal"), \
                 contextlib.redirect_stdout(buf):
                code = handle_subcommand(
                    build_parser().parse_args(
                        [
                            "delegate", "--task", json.dumps(task_payload), "--workspace", str(ws),
                            "--json",
                        ]
                    )
                )
            payload = json.loads(buf.getvalue())
        assert code == 0
        assert payload["status"] == "accepted", payload
        assert payload["model_calls"] == 2
        assert len(model.response_formats) == 2
        assert model.response_formats[0] is None
        schema = model.response_formats[1]
        assert schema["type"] == "json_schema"
        assert schema["json_schema"]["name"] == "final_result"

    def test_cli_apply_rejects_explicit_check_target_without_running_it(self):
        import sys

        from local_coding_agent.cli import handle_subcommand

        with tempfile.TemporaryDirectory() as temp_dir:
            ws = Path(temp_dir)
            runner = ws / "value.py"
            runner.write_text(
                "from pathlib import Path\n"
                "Path('run.marker').write_text('ran', encoding='utf-8')\n"
                "VALUE = 1\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "init", "-q"], cwd=ws, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=ws, check=True, capture_output=True)
            subprocess.run(
                ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base"],
                cwd=ws,
                check=True,
                capture_output=True,
            )
            patch_file = ws / "change.patch"
            patch_file.write_text(
                "diff --git a/value.py b/value.py\n--- a/value.py\n+++ b/value.py\n"
                "@@ -1,3 +1,3 @@\n"
                " from pathlib import Path\n"
                " Path('run.marker').write_text('ran', encoding='utf-8')\n"
                "-VALUE = 1\n"
                "+VALUE = 2\n",
                encoding="utf-8",
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = handle_subcommand(
                    build_parser().parse_args(
                        [
                            "apply", "--patch-file", str(patch_file), "--workspace", str(ws),
                            "--file", "value.py", "--check", f'"{sys.executable}" value.py', "--json",
                        ]
                    )
                )
            result = json.loads(buf.getvalue())
            assert code == 1
            assert result["status"] == "failed"
            assert result["error"]["kind"] == "check_target_not_allowed"
            assert "VALUE = 1" in runner.read_text(encoding="utf-8")
            assert not (ws / "run.marker").exists()
            assert result.get("applied") is not True

    def test_handle_apply_redacts_output_and_reports_fields(self):
        from local_coding_agent.cli import handle_subcommand

        ok_result = {
            "status": "accepted",
            "applied": True,
            "patch": "--- a/a.py\n+++ b/a.py\n",
            "checks": [{"command": "check", "passed": True, "stdout": "API_KEY=supersecret-value-123"}],
            "test_edits": True,
            "test_files": ["tests/test_a.py"],
        }
        buf = io.StringIO()
        with mock.patch("local_coding_agent.cli._handlers.mediated_apply", return_value=ok_result), \
             contextlib.redirect_stdout(buf):
            code = handle_subcommand(
                build_parser().parse_args(
                    [
                        "apply", "--patch", "diff --git a/a.py b/a.py\n", "--file", "a.py",
                        "--check", "true", "--allow-test-edits", "--test-file", "tests/test_a.py",
                    ]
                )
            )
        output = buf.getvalue()
        self.assertEqual(code, 0)
        self.assertNotIn("supersecret-value-123", output)
        payload = json.loads(output)
        self.assertGreaterEqual(payload["redacted_secrets"], 1)
        self.assertTrue(payload["test_edits"])
        self.assertEqual(payload["test_files"], ["tests/test_a.py"])

    def test_cli_test_file_directory_requires_trailing_slash(self):
        from local_coding_agent.cli._handlers import _apply_cli_test_policy
        from local_coding_agent.task import TaskEnvelope
        from local_coding_agent.test_policy import changed_test_files

        def command_help(command):
            buf = io.StringIO()
            with self.assertRaises(SystemExit), contextlib.redirect_stdout(buf):
                build_parser().parse_args([command, "--help"])
            return buf.getvalue()

        self.assertIn("must end with '/'", " ".join(command_help("delegate").split()))
        self.assertIn("must end with '/'", " ".join(command_help("apply").split()))

        base = TaskEnvelope(
            id="t", goal="edit custom path", files=("custom/foo.py",),
            checks=("pytest -q",),
        )
        with_dir = build_parser().parse_args(
            ["delegate", "--task", "{}", "--test-file", "custom/", "--json"]
        )
        task_dir = _apply_cli_test_policy(base, with_dir)
        self.assertEqual(changed_test_files(task_dir, ["custom/foo.py"]), ["custom/foo.py"])

        without_slash = build_parser().parse_args(
            ["delegate", "--task", "{}", "--test-file", "custom", "--json"]
        )
        task_plain = _apply_cli_test_policy(base, without_slash)
        self.assertEqual(changed_test_files(task_plain, ["custom/foo.py"]), [])


if __name__ == "__main__":
    unittest.main()










