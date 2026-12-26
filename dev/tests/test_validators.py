import tempfile
import unittest
from pathlib import Path

from local_coding_agent.task import TaskEnvelope
from local_coding_agent.validators import (
    apply_patch,
    parse_unified_diff,
    validate_candidate,
)


class CandidateValidatorTests(unittest.TestCase):
    def setUp(self):
        self.task = TaskEnvelope(
            id="validate-one",
            goal="изменить разрешённый файл",
            files=("src/allowed.py",),
            checks=("check allowed",),
        )
        self.patch = (
            "diff --git a/src/allowed.py b/src/allowed.py\n"
            "--- a/src/allowed.py\n"
            "+++ b/src/allowed.py\n"
            "@@ -1 +1 @@\n"
            "-VALUE = 42\n"
            "+VALUE = 43\n"
        )

    def test_valid_candidate_reports_changed_allowlisted_files(self):
        report = validate_candidate(
            {
                "status": "candidate",
                "summary": "изменено значение",
                "patch": self.patch,
                "checks": [
                    {"command": "check allowed", "passed": True, "evidence": "runner exit 0"}
                ],
                "risks": [],
            },
            self.task,
            observed_checks={"check allowed": {"passed": True, "evidence": "runner exit 0"}},
        )

        self.assertTrue(report.valid)
        self.assertEqual(report.changed_files, ("src/allowed.py",))
        self.assertEqual(report.issues, ())

    def test_validator_rejects_out_of_scope_patch_and_untrusted_check(self):
        report = validate_candidate(
            {
                "status": "candidate",
                "summary": "опасное изменение",
                "patch": self.patch.replace("src/allowed.py", "secret.txt"),
                "checks": [
                    {"command": "Remove-Item *", "passed": True, "evidence": "claimed"}
                ],
                "risks": [],
            },
            self.task,
        )

        self.assertFalse(report.valid)
        self.assertTrue(any("allowlist" in issue for issue in report.issues))
        self.assertTrue(any("allowlisted" in issue for issue in report.issues))

    def test_validator_accepts_rephrased_evidence_with_matching_exit_code(self):
        report = validate_candidate(
            {
                "status": "candidate",
                "summary": "перефразировано",
                "patch": "",
                "checks": [
                    {
                        "command": "check allowed",
                        "passed": True,
                        "evidence": "exit_code=0; passed=True; stdout_bytes=123",
                    }
                ],
                "risks": [],
            },
            self.task,
            observed_checks={
                "check allowed": {
                    "passed": True,
                    "evidence": "exit_code=0; passed=True; stdout_bytes=999; stderr_bytes=0; truncated=False",
                }
            },
        )

        self.assertTrue(report.valid)
        self.assertEqual(report.issues, ())

    def test_validator_rejects_evidence_with_wrong_exit_code(self):
        report = validate_candidate(
            {
                "status": "candidate",
                "summary": "неверный код выхода",
                "patch": "",
                "checks": [
                    {
                        "command": "check allowed",
                        "passed": True,
                        "evidence": "exit_code=1; passed=True; stdout_bytes=0",
                    }
                ],
                "risks": [],
            },
            self.task,
            observed_checks={
                "check allowed": {
                    "passed": True,
                    "evidence": "exit_code=0; passed=True; stdout_bytes=0",
                }
            },
        )

        self.assertFalse(report.valid)
        self.assertTrue(
            any("evidence disagrees" in issue for issue in report.issues)
        )

    def test_validator_requires_external_evidence_for_every_allowlisted_check(self):
        report = validate_candidate(
            {
                "status": "candidate",
                "summary": "без runner",
                "patch": "",
                "checks": [{"command": "check allowed", "passed": True, "evidence": "claimed"}],
                "risks": [],
            },
            self.task,
            observed_checks={},
        )

        self.assertFalse(report.valid)
        self.assertTrue(any("external runner" in issue for issue in report.issues))

    def test_validator_rejects_candidate_when_external_check_failed(self):
        report = validate_candidate(
            {
                "status": "candidate",
                "summary": "проверка не прошла",
                "patch": "",
                "checks": [
                    {"command": "check allowed", "passed": False, "evidence": "exit_code=1"}
                ],
                "risks": [],
            },
            self.task,
            observed_checks={"check allowed": {"passed": False, "evidence": "exit_code=1"}},
        )

        self.assertFalse(report.valid)
        self.assertIn("check failed: check allowed", report.issues)

    def test_validator_rejects_malformed_patch_with_git(self):
        # A hunk that declares more lines than it carries is a corrupt patch;
        # the parser no longer flags the count mismatch itself, but git apply
        # still rejects it, preserving the security intent.
        malformed = self.patch.replace("@@ -1 +1 @@", "@@ -1,2 +1,2 @@")

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            target = workspace / "src" / "allowed.py"
            target.parent.mkdir()
            target.write_text("VALUE = 42\n", encoding="utf-8")
            report = validate_candidate(
                {
                    "status": "candidate",
                    "summary": "неверный hunk",
                    "patch": malformed,
                    "checks": [],
                    "risks": [],
                },
                self.task,
                workspace_root=workspace,
            )

        self.assertFalse(report.valid)
        self.assertTrue(
            any(
                "does not apply" in issue or "corrupt" in issue
                for issue in report.issues
            )
        )

    def test_validator_rejects_lines_past_hunk_counts_that_git_would_drop(self):
        # The header declares a one-line hunk (@@ -1 +1 @@) but the body adds a
        # second new line. git apply --check accepts it and silently drops
        # "NEW = 5", so the parser reports the extra line as an issue.
        patch = (
            "diff --git a/src/allowed.py b/src/allowed.py\n"
            "--- a/src/allowed.py\n"
            "+++ b/src/allowed.py\n"
            "@@ -1 +1 @@\n"
            "-VALUE = 42\n"
            "+VALUE = 43\n"
            "+NEW = 5\n"
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            target = workspace / "src" / "allowed.py"
            target.parent.mkdir()
            target.write_text("VALUE = 42\n", encoding="utf-8")
            report = validate_candidate(
                {
                    "status": "candidate",
                    "summary": "допустимый hunk с неверным count",
                    "patch": patch,
                    "checks": [],
                    "risks": [],
                },
                TaskEnvelope(
                    id="validate-no-checks",
                    goal="проверить diff",
                    files=("src/allowed.py",),
                ),
                workspace_root=workspace,
            )

        self.assertFalse(report.valid)
        self.assertIn("patch has lines outside hunk counts", report.issues)

    def test_validator_rejects_second_file_without_diff_git_header_outside_allowlist(self):
        patch = (
            "--- a/src/allowed.py\n"
            "+++ b/src/allowed.py\n"
            "@@ -1 +1 @@\n"
            "-VALUE = 42\n"
            "+VALUE = 43\n"
            "--- a/secret.txt\n"
            "+++ b/secret.txt\n"
            "@@ -1 +1 @@\n"
            "-x\n"
            "+y\n"
        )
        report = validate_candidate(
            {
                "status": "candidate",
                "summary": "вторая вкладка без diff --git",
                "patch": patch,
                "checks": [],
                "risks": [],
            },
            self.task,
        )

        self.assertFalse(report.valid)
        self.assertIn("patch file is outside task allowlist: secret.txt", report.issues)

    def test_validator_rejects_patch_that_does_not_apply_to_workspace(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            target = workspace / "src" / "allowed.py"
            target.parent.mkdir()
            target.write_text("VALUE = 42\n", encoding="utf-8")
            report = validate_candidate(
                {
                    "status": "candidate",
                    "summary": "неверный контекст",
                    "patch": self.patch.replace("VALUE = 42", "VALUE = 41"),
                    "checks": [],
                    "risks": [],
                },
                TaskEnvelope(
                    id="validate-applicability",
                    goal="проверить применимость",
                    files=("src/allowed.py",),
                ),
                workspace_root=workspace,
            )

        self.assertFalse(report.valid)
        self.assertTrue(any("does not apply" in issue for issue in report.issues))

    def test_edits_match_escaped_tabs_in_tab_indented_source(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            target = workspace / "src" / "allowed.py"
            target.parent.mkdir()
            target.write_text("def f():\n\treturn 1\n", encoding="utf-8")
            report = validate_candidate(
                {
                    "status": "candidate",
                    "summary": "экранированные табы",
                    "edits": [
                        {
                            "file": "src/allowed.py",
                            "search": "def f():\n\\treturn 1",
                            "replace": "def f():\n\\treturn 2",
                        }
                    ],
                    "checks": [],
                    "risks": [],
                },
                TaskEnvelope(
                    id="escaped-tabs",
                    goal="применить edit с literal \\t",
                    files=("src/allowed.py",),
                ),
                workspace_root=workspace,
            )

        self.assertTrue(report.valid, report.issues)
        self.assertIn("+\treturn 2\n", report.resolved_patch)

    def test_edits_match_escaped_newlines_and_crlf(self):
        for line_ending, search_break in (("\n", "\\n"), ("\r\n", "\\r\\n")):
            with self.subTest(line_ending=line_ending), tempfile.TemporaryDirectory() as temp_dir:
                workspace = Path(temp_dir)
                target = workspace / "src" / "allowed.py"
                target.parent.mkdir()
                source = f"# don't change this{line_ending}a = 1{line_ending}b = 2{line_ending}"
                target.write_bytes(source.encode("utf-8"))
                report = validate_candidate(
                    {
                        "status": "candidate",
                        "summary": "экранированные переводы строк с апострофом в комментарии",
                        "edits": [
                            {
                                "file": "src/allowed.py",
                                "search": (
                                    f"# don't change this{search_break}"
                                    f"a = 1{search_break}b = 2"
                                ),
                                "replace": (
                                    f"# don't change this{search_break}"
                                    f"a = 1{search_break}b = 3"
                                ),
                            }
                        ],
                        "checks": [],
                        "risks": [],
                    },
                    TaskEnvelope(
                        id="escaped-newlines",
                        goal="проверить escaped newlines",
                        files=("src/allowed.py",),
                    ),
                    workspace_root=workspace,
                )
                self.assertTrue(report.valid, report.issues)
                self.assertIn("-b = 2\n", report.resolved_patch)
                self.assertIn("+b = 3\n", report.resolved_patch)
                # The apostrophe inside the comment must stay literal, and escaped line breaks decode.
                self.assertIn("-# don't change this\n", report.resolved_patch)
                applied, detail = apply_patch(workspace, report.resolved_patch)
                self.assertTrue(applied, detail)
                expected = f"# don't change this{line_ending}a = 1{line_ending}b = 3{line_ending}"
                # Compare text with newline normalization (Git for Windows may convert LF -> CRLF),
                # and verify the apostrophe/literal bytes survived unchanged.
                self.assertEqual(
                    target.read_text(encoding="utf-8"), expected.replace("\r\n", "\n")
                )
                raw = target.read_bytes()
                self.assertIn(b"# don't change this", raw)
                self.assertIn(b"a = 1", raw)

    def test_edits_refuse_ambiguous_search_match(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            target = workspace / "src" / "allowed.py"
            target.parent.mkdir()
            original = "VALUE = 1\nVALUE = 1\n"
            target.write_text(original, encoding="utf-8")
            report = validate_candidate(
                {
                    "status": "candidate",
                    "summary": "ambiguous edit",
                    "edits": [
                        {"file": "src/allowed.py", "search": "VALUE = 1\n", "replace": "VALUE = 2\n"}
                    ],
                    "checks": [],
                    "risks": [],
                },
                TaskEnvelope(id="ambiguous", goal="edit", files=("src/allowed.py",)),
                workspace_root=workspace,
            )
            self.assertFalse(report.valid)
            self.assertEqual(report.resolved_patch, "")
            self.assertTrue(any("ambiguous" in issue for issue in report.issues), report.issues)
            self.assertEqual(target.read_text(encoding="utf-8"), original)

    def test_edits_preserve_real_backslash_sequences_in_csharp_literals(self):
        source = (
            "class C\n"
            "{\n"
            "\tstring tab = \"\\t\";\n"
            "\tstring nl = \"\\\\n\";\n"
            "}\n"
        )
        expected = (
            "class C\n"
            "{\n"
            "\tstring changed = \"\\t\";\n"
            "\tstring nl = \"\\\\n\";\n"
            "}\n"
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            target = workspace / "src" / "allowed.cs"
            target.parent.mkdir()
            target.write_text(source, encoding="utf-8")
            report = validate_candidate(
                {
                    "status": "candidate",
                    "summary": "сохранить C# escape-последовательности",
                    "edits": [
                        {
                            "file": "src/allowed.cs",
                            "search": (
                                "class C\n"
                                "{\n"
                                "\\tstring tab = \"\\t\";\n"
                                "\\tstring nl = \"\\\\n\";\n"
                                "}"
                            ),
                            "replace": (
                                "class C\n"
                                "{\n"
                                "\\tstring changed = \"\\t\";\n"
                                "\\tstring nl = \"\\\\n\";\n"
                                "}"
                            ),
                        }
                    ],
                    "checks": [],
                    "risks": [],
                },
                TaskEnvelope(
                    id="csharp-escapes",
                    goal="сохранить literal backslash sequences",
                    files=("src/allowed.cs",),
                ),
                workspace_root=workspace,
            )
            self.assertTrue(report.valid, report.issues)
            applied, detail = apply_patch(workspace, report.resolved_patch)
            self.assertTrue(applied, detail)
            self.assertEqual(target.read_text(encoding="utf-8"), expected)

    def test_edits_normalize_escaped_whitespace_in_replace(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            target = workspace / "src" / "allowed.py"
            target.parent.mkdir()
            target.write_text("def f():\n\treturn 1\n", encoding="utf-8")
            report = validate_candidate(
                {
                    "status": "candidate",
                    "summary": "экранированный replace",
                    "edits": [
                        {
                            "file": "src/allowed.py",
                            "search": "\\treturn 1",
                            "replace": "\\treturn 2\\n\\t# done",
                        }
                    ],
                    "checks": [],
                    "risks": [],
                },
                TaskEnvelope(
                    id="escaped-replace",
                    goal="нормализовать escaped whitespace в replace",
                    files=("src/allowed.py",),
                ),
                workspace_root=workspace,
            )
            self.assertTrue(report.valid, report.issues)
            applied, detail = apply_patch(workspace, report.resolved_patch)
            self.assertTrue(applied, detail)
            self.assertEqual(
                target.read_text(encoding="utf-8"),
                "def f():\n\treturn 2\n\t# done\n",
            )


class UnifiedDiffParseTests(unittest.TestCase):
    def test_lists_every_file_when_second_file_has_no_diff_git_header(self):
        patch = (
            "--- a/a.py\n"
            "+++ b/a.py\n"
            "@@ -1 +1 @@\n"
            "-x\n"
            "+y\n"
            "--- a/b.py\n"
            "+++ b/b.py\n"
            "@@ -1 +1 @@\n"
            "-x\n"
            "+y\n"
        )

        self.assertEqual(parse_unified_diff(patch), (("a.py", "b.py"), []))

    def test_flags_lines_past_hunk_counts(self):
        patch = "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+y\n+z\n"

        paths, issues = parse_unified_diff(patch)

        self.assertEqual(paths, ("a.py",))
        self.assertIn("patch has lines outside hunk counts", issues)

    def test_reads_header_lookalikes_inside_hunk_as_content(self):
        patch = (
            "--- a/a.py\n"
            "+++ b/a.py\n"
            "@@ -1,2 +1,2 @@\n"
            "--- a/hidden.py\n"
            "-x\n"
            "+++ b/hidden.py\n"
            "+y\n"
        )

        self.assertEqual(parse_unified_diff(patch), (("a.py",), []))


if __name__ == "__main__":
    unittest.main()
