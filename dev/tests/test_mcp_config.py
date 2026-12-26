"""Tests for MCP config generator and integrator."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from local_coding_agent.mcp_config import (
    generate_mcp_config_dict,
    get_client_config_path,
    integrate_mcp_config,
)


class TestMcpConfig(unittest.TestCase):
    def test_generate_mcp_config_dict_defaults(self):
        conf = generate_mcp_config_dict(
            workspace="c:/workspace",
            profile="qwen3-8b-q6k",
        )
        self.assertIn("mcpServers", conf)
        self.assertIn("local-coding-agent", conf["mcpServers"])
        server = conf["mcpServers"]["local-coding-agent"]
        self.assertIn("command", server)
        self.assertIn("args", server)
        self.assertIn("serve-mcp", server["args"])
        self.assertIn("--profile", server["args"])
        self.assertIn("qwen3-8b-q6k", server["args"])

    def test_get_client_config_path_claude(self):
        path = get_client_config_path("claude")
        self.assertIsInstance(path, Path)
        self.assertTrue(path.name.endswith("claude_desktop_config.json"))

    def test_get_client_config_path_cursor(self):
        path = get_client_config_path("cursor")
        self.assertIsInstance(path, Path)
        self.assertTrue(str(path).endswith("mcp.json"))

    def test_get_client_config_path_antigravity(self):
        path = get_client_config_path("antigravity")
        self.assertIsInstance(path, Path)
        self.assertTrue(str(path).endswith("mcp_config.json"))

    def test_get_client_config_path_opencode(self):
        path = get_client_config_path("opencode")
        self.assertIsInstance(path, Path)
        self.assertTrue(str(path).endswith("opencode.jsonc") or str(path).endswith("mcp.json"))

    def test_get_client_config_path_cline(self):
        path = get_client_config_path("cline")
        self.assertIsInstance(path, Path)
        self.assertTrue(str(path).endswith("mcp.json"))

    def test_get_client_config_path_chatgpt(self):
        path = get_client_config_path("chatgpt")
        self.assertIsInstance(path, Path)
        self.assertTrue(str(path).endswith("config.toml"))

    def test_get_client_config_path_codex_is_toml(self):
        path = get_client_config_path("codex")
        self.assertEqual(path, Path.home() / ".codex" / "config.toml")


    def test_integrate_mcp_config_dry_run(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_file = Path(tmpdir) / "config.json"
            res = integrate_mcp_config(
                client="claude",
                workspace=tmpdir,
                profile="qwen2.5-coder",
                target_path=cfg_file,
                dry_run=True,
            )
            self.assertFalse(cfg_file.exists())
            self.assertTrue(res["dry_run"])
            self.assertIn("mcpServers", res["config"])

    def test_integrate_mcp_config_write_and_merge(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_file = Path(tmpdir) / "config.json"
            # Create existing config with other server
            initial_data = {
                "mcpServers": {
                    "existing-server": {
                        "command": "node",
                        "args": ["server.js"]
                    }
                }
            }
            cfg_file.write_text(json.dumps(initial_data), encoding="utf-8")

            res = integrate_mcp_config(
                client="claude",
                workspace=tmpdir,
                profile="qwen3-8b-q6k",
                target_path=cfg_file,
                dry_run=False,
            )
            self.assertTrue(cfg_file.exists())
            self.assertFalse(res["dry_run"])
            self.assertTrue(res["written"])

            saved = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.assertIn("existing-server", saved["mcpServers"])
            self.assertIn("local-coding-agent", saved["mcpServers"])

    def test_corrupt_json_config_is_preserved_and_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_file = Path(tmpdir) / "config.json"
            original = b'{"mcpServers": {broken\n'
            cfg_file.write_bytes(original)

            result = integrate_mcp_config(
                client="claude",
                workspace=tmpdir,
                target_path=cfg_file,
                dry_run=False,
            )

            self.assertFalse(result["written"])
            self.assertEqual(result["status"], "failed")
            self.assertIn("without risking data loss", result["error"])
            self.assertEqual(cfg_file.read_bytes(), original)

    def test_json_list_root_is_not_treated_as_an_empty_config(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_file = Path(tmpdir) / "config.json"
            original = b"[]"
            cfg_file.write_bytes(original)

            result = integrate_mcp_config(
                client="claude",
                workspace=tmpdir,
                target_path=cfg_file,
                dry_run=False,
            )

            self.assertFalse(result["written"])
            self.assertEqual(cfg_file.read_bytes(), original)

    def test_bom_json_config_is_read_without_dropping_existing_settings(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_file = Path(tmpdir) / "config.json"
            cfg_file.write_bytes(b"\xef\xbb\xbf" + json.dumps({"theme": "dark"}).encode("utf-8"))

            result = integrate_mcp_config(
                client="claude",
                workspace=tmpdir,
                target_path=cfg_file,
                dry_run=False,
            )

            self.assertTrue(result["written"])
            saved = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["theme"], "dark")

    def test_integrate_codex_config_writes_idempotent_toml_and_preserves_existing(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_file = Path(tmpdir) / "config.toml"
            cfg_file.write_text(
                "[mcp_servers.other]\ncommand = 'node'\n\n"
                "[mcp_servers.local-coding-agent]\ncommand = 'old-python'\nargs = []\n",
                encoding="utf-8",
            )

            first = integrate_mcp_config(
                client="codex",
                workspace=tmpdir,
                profile="qwen3-8b-q6k",
                target_path=cfg_file,
                dry_run=False,
            )
            second = integrate_mcp_config(
                client="codex",
                workspace=tmpdir,
                profile="qwen3-8b-q6k",
                target_path=cfg_file,
                dry_run=False,
            )
            saved = cfg_file.read_text(encoding="utf-8")

            self.assertTrue(first["written"])
            self.assertTrue(second["written"])
            self.assertIn("[mcp_servers.other]", saved)
            self.assertIn("[mcp_servers.local-coding-agent]", saved)
            self.assertNotIn("old-python", saved)
            self.assertEqual(saved.count("[mcp_servers.local-coding-agent]"), 1)
            self.assertIn("serve-mcp", saved)
            self.assertNotIn('"mcpServers"', saved)

    def test_codex_update_keeps_user_fields_and_nested_tables(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "config.toml"
            original = (
                '[mcp_servers."demo"] # local\n'
                "command = 'old-python'\nargs = [\n  'old-arg',\n]\n"
                "enabled = false\ncwd = 'test'\nstartup_timeout_sec = 45\n"
                "enabled_tools = ['delegate_code']\n# keep this note\n"
                "[mcp_servers.demo.env]\nSAMPLE = 'demo'\n"
                "[other]\ncommand = 'unrelated'\n"
            )
            path.write_text(original, encoding="utf-8")
            options = dict(client="codex", workspace=tmpdir, target_path=path, server_name="demo")
            preview = integrate_mcp_config(**options, dry_run=True)
            self.assertEqual(path.read_text(encoding="utf-8"), original)
            first = integrate_mcp_config(**options)
            self.assertTrue(first["written"])
            saved = path.read_text(encoding="utf-8")
            self.assertEqual(preview["config"], saved)
            self.assertNotIn("old-python", saved)
            self.assertNotIn("old-arg", saved)
            self.assertIn("serve-mcp", saved)
            self.assertIn(original[original.index("enabled ="):], saved)
            self.assertEqual(integrate_mcp_config(**options)["config"], saved)

    def test_codex_invalid_toml_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "config.toml"
            original = b"[mcp_servers.demo]\nargs = [\n"
            path.write_bytes(original)
            result = integrate_mcp_config("codex", tmpdir, target_path=path, server_name="demo")
            self.assertFalse(result["written"])
            self.assertEqual(path.read_bytes(), original)

    def test_codex_cli_reports_failed_preview_and_write(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "config.toml"
            original = b"[mcp_servers.demo]\nargs = [\n"
            path.write_bytes(original)
            for flag in ("--dry-run", "--write"):
                with self.subTest(flag=flag):
                    result = subprocess.run(
                        [sys.executable, "-m", "local_coding_agent", "init-mcp",
                         "--codex", "--path", str(path), flag],
                        capture_output=True, timeout=30,
                    )
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(b"Cannot read existing MCP config", result.stderr)
                    self.assertNotIn(b"[OK]", result.stdout)
                    self.assertEqual(path.read_bytes(), original)

    def test_auto_detects_codex_client_for_toml_config(self):
        from local_coding_agent.mcp_config import detect_installed_clients

        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            (home / ".codex").mkdir()
            with mock.patch("local_coding_agent.mcp_config.Path.home", return_value=home):
                self.assertIn("codex", detect_installed_clients(workspace=home))

    def test_auto_detect_clients_with_workspace_cursor_and_vscode(self):
        from local_coding_agent.mcp_config import detect_installed_clients

        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            (ws / ".cursor").mkdir()
            (ws / ".vscode").mkdir()

            detected = detect_installed_clients(workspace=ws)
            self.assertIn("cursor", detected)
            self.assertIn("cline", detected)

    def test_auto_detection_does_not_invent_clients_when_none_are_present(self):
        from local_coding_agent.mcp_config import detect_installed_clients

        with tempfile.TemporaryDirectory() as tmpdir:
            isolated_home = Path(tmpdir) / "home"
            isolated_home.mkdir()
            workspace = Path(tmpdir) / "workspace"
            workspace.mkdir()
            with (
                mock.patch("local_coding_agent.mcp_config.Path.home", return_value=isolated_home),
                mock.patch("local_coding_agent.mcp_config.os.environ", {
                    "APPDATA": str(isolated_home / "AppData" / "Roaming"),
                    "XDG_CONFIG_HOME": str(isolated_home / ".config"),
                }),
            ):
                self.assertEqual(detect_installed_clients(workspace=workspace), [])


    @mock.patch("local_coding_agent.mcp_config.detect_installed_clients", return_value=["cursor"])
    def test_integrate_auto_clients_writes_to_detected(self, mock_detect):
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            cursor_dir = ws / ".cursor"
            cursor_dir.mkdir()

            res = integrate_mcp_config(
                client="auto",
                workspace=ws,
                profile="qwen3-8b-q6k",
                dry_run=False,
            )
            self.assertTrue(res["written"])
            self.assertTrue((cursor_dir / "mcp.json").exists())
            saved = json.loads((cursor_dir / "mcp.json").read_text(encoding="utf-8"))
            self.assertIn("local-coding-agent", saved["mcpServers"])

    @mock.patch(
        "local_coding_agent.mcp_config.detect_installed_clients",
        return_value=["cursor", "antigravity"],
    )
    def test_integrate_auto_clients_isolates_unwritable_target(self, mock_detect):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cursor_path = root / "cursor" / "mcp.json"
            denied_path = root / ".gemini" / "config" / "mcp_config.json"
            original_write_text = Path.write_text

            def guarded_write_text(path, *args, **kwargs):
                if path == denied_path or path.parent == denied_path.parent:
                    raise PermissionError("permission denied")
                return original_write_text(path, *args, **kwargs)

            def config_path(client, workspace="."):
                return cursor_path if client == "cursor" else denied_path

            with mock.patch(
                "local_coding_agent.mcp_config.get_client_config_path",
                side_effect=config_path,
            ), mock.patch.object(Path, "write_text", guarded_write_text):
                result = integrate_mcp_config(
                    client="auto",
                    workspace=root,
                    dry_run=False,
                )

            by_client = {item["client"]: item for item in result["results"]}
            self.assertTrue(by_client["cursor"]["written"])
            self.assertFalse(by_client["antigravity"]["written"])
            self.assertEqual(by_client["antigravity"]["status"], "failed")
            self.assertIn("permission denied", by_client["antigravity"]["error"])
            self.assertTrue(cursor_path.exists())


    def test_generate_mcp_config_dict_opencode(self):
        conf = generate_mcp_config_dict(
            workspace="c:/workspace",
            profile="qwen3-8b-q6k",
            client="opencode",
        )
        self.assertIn("mcp", conf)
        self.assertNotIn("mcpServers", conf)
        self.assertIn("local-coding-agent", conf["mcp"])
        server = conf["mcp"]["local-coding-agent"]
        self.assertEqual(server["type"], "local")
        self.assertIsInstance(server["command"], list)
        self.assertIn("serve-mcp", server["command"])
        self.assertIn("qwen3-8b-q6k", server["command"])
        self.assertTrue(server.get("enabled", True))

    def test_integrate_mcp_config_opencode_merges_mcp_and_cleans_mcpservers(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_file = Path(tmpdir) / "opencode.jsonc"
            initial_data = {
                "$schema": "https://opencode.ai/config.json",
                "plugin": ["@dietrichgebert/ponytail"],
                "mcpServers": {
                    "local-coding-agent": {
                        "command": "python",
                        "args": ["-m", "local_coding_agent"]
                    }
                }
            }
            cfg_file.write_text(json.dumps(initial_data), encoding="utf-8")

            res = integrate_mcp_config(
                client="opencode",
                workspace=tmpdir,
                profile="qwen3-8b-q6k",
                target_path=cfg_file,
                dry_run=False,
            )
            self.assertTrue(cfg_file.exists())
            self.assertTrue(res["written"])

            saved = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.assertIn("mcp", saved)
            self.assertNotIn("mcpServers", saved)
            self.assertIn("local-coding-agent", saved["mcp"])
            self.assertEqual(saved["mcp"]["local-coding-agent"]["type"], "local")
            self.assertIsInstance(saved["mcp"]["local-coding-agent"]["command"], list)
            self.assertIn("serve-mcp", saved["mcp"]["local-coding-agent"]["command"])


    def test_integrate_mcp_config_reads_jsonc_comments_and_trailing_commas(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_file = Path(tmpdir) / "opencode.jsonc"
            cfg_file.write_text(
                '{\n'
                '  // inline configuration comment\n'
                '  "theme": "dark", /* block comment\n'
                '     spanning lines */\n'
                '  "mcp": {\n'
                '    "existing-server": {\n'
                '      "type": "local",\n'
                '      "command": ["node", "server.js"],\n'
                '      "note": "keep // and ,} inside strings",\n'
                '    },\n'
                '  },\n'
                '} // trailing comment\n',
                encoding="utf-8",
            )

            res = integrate_mcp_config(
                client="opencode",
                workspace=tmpdir,
                profile="qwen3-8b-q6k",
                target_path=cfg_file,
                dry_run=False,
            )

            self.assertTrue(res["written"])
            saved = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["theme"], "dark")
            self.assertIn("existing-server", saved["mcp"])
            self.assertEqual(saved["mcp"]["existing-server"]["note"], "keep // and ,} inside strings")
            self.assertIn("local-coding-agent", saved["mcp"])

    def test_integrate_mcp_config_rejects_unterminated_jsonc_block_comment(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_file = Path(tmpdir) / "opencode.jsonc"
            original = b'{"mcp": {"existing": {"command": ["node"]}}} /* never closed'
            cfg_file.write_bytes(original)

            res = integrate_mcp_config(
                client="opencode",
                workspace=tmpdir,
                target_path=cfg_file,
                dry_run=False,
            )

            self.assertFalse(res["written"])
            self.assertEqual(res["status"], "failed")
            self.assertIn("unterminated", res["error"].lower())
            self.assertEqual(cfg_file.read_bytes(), original)

    def test_generate_mcp_config_dict_includes_provider_and_model_alias(self):
        conf = generate_mcp_config_dict(
            workspace="c:/workspace",
            profile="gemma4-e4b-128k",
            endpoint="http://127.0.0.1:8080",
            provider="openai",
            model_alias="Demo-Q4_K_M",
            client="claude",
        )
        args = conf["mcpServers"]["local-coding-agent"]["args"]
        self.assertIn("--provider", args)
        self.assertIn("openai", args)
        self.assertIn("--model-alias", args)
        self.assertIn("Demo-Q4_K_M", args)

    def test_resolve_mcp_backend_validates_selection(self):
        from local_coding_agent.mcp_config import resolve_mcp_backend

        selection = resolve_mcp_backend(
            "qwen3-8b-q6k",
            provider="openai",
            model_alias="served-alias",
            endpoint="http://127.0.0.1:8080/",
        )
        self.assertEqual(selection["provider"], "openai")
        self.assertEqual(selection["model_alias"], "served-alias")
        self.assertEqual(selection["endpoint"], "http://127.0.0.1:8080")
        self.assertTrue(selection["provider_explicit"])
        self.assertTrue(selection["alias_explicit"])
        self.assertTrue(selection["endpoint_explicit"])

        switched = resolve_mcp_backend("qwen3-8b-q6k", provider="openai")
        self.assertEqual(switched["endpoint"], "http://127.0.0.1:8080")
        self.assertIsNone(switched["model_alias"])

        with self.assertRaises(ValueError):
            resolve_mcp_backend("not-a-profile")
        with self.assertRaises(ValueError):
            resolve_mcp_backend("qwen3-8b-q6k", endpoint="not-a-url")
        with self.assertRaises(ValueError):
            resolve_mcp_backend("qwen3-8b-q6k", model_alias="   ")


if __name__ == "__main__":
    unittest.main()
