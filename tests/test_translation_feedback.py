"""Tests for the translator feedback loop (issue #32). No real API calls are made."""
import ast
import inspect
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from src.translation import translation
from src.validation.validation import ValidationResult

PIPELINE = Path(__file__).resolve().parents[1] / "src" / "orchestrator" / "pipeline.py"
FILES = ["Star_Macros.sas", "0 - Standardize.sas", "1 - Group scores.sas"]
OUTPUTS = [f"{Path(f).stem}.py" for f in FILES]


def load_build_issue_report():
    """pipeline.py runs on import, so compile just this function from its source."""
    tree = ast.parse(PIPELINE.read_text(encoding="utf-8"))
    func = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "build_issue_report")
    namespace = {}
    exec(compile(ast.Module(body=[func], type_ignores=[]), str(PIPELINE), "exec"), namespace)
    return namespace["build_issue_report"]


def result(stage, variable, passed, notes=()):
    return ValidationResult(stage_name=stage, variable_name=variable, reference_path=None, passed=passed,
                            row_count_actual=1, row_count_expected=1, notes=list(notes))


class FakeChat:
    def __init__(self):
        self.messages = []

    def send_message(self, message):
        self.messages.append(message)
        return SimpleNamespace(text="x = all_data.copy()\n", usage_metadata=None)


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.sas_dir, self.out_dir = root / "sas", root / "out"
        self.sas_dir.mkdir()
        for name in FILES:
            (self.sas_dir / name).write_text("data a; set b; run;")

    def run_translator(self, feedback=None):
        chat = FakeChat()
        client = SimpleNamespace(chats=SimpleNamespace(create=lambda **kwargs: chat))
        with mock.patch.object(translation.genai, "Client", return_value=client), \
             mock.patch.dict(os.environ, {"GEMINI_API_KEY": "test"}):
            translation.translate_sas_files(self.sas_dir, self.out_dir, feedback=feedback)
        return chat.messages

    def test_pipeline_detects_the_feedback_parameter(self):
        self.assertIn("feedback", inspect.signature(translation.translate_sas_files).parameters)

    def test_no_feedback_means_no_retry_text(self):
        messages = self.run_translator()
        self.assertEqual(len(messages), len(FILES) + 1)  # + the README request
        self.assertFalse(any("RETRY" in m for m in messages))

    def test_retry_sends_issues_and_previous_code(self):
        self.run_translator()  # attempt 1 writes files the way the translator does
        feedback = {
            OUTPUTS[2]: ["[FAIL] 1 - Group scores.py :: Outcome_mortality",
                         "    missing columns: ['StdDev']"],
            "__coverage__": ["No Python output matched PTEXP.csv"],
        }
        messages = self.run_translator(feedback)
        macros, stage0, stage1 = messages[0], messages[1], messages[2]

        # the first file sees the whole report, since shared macros can cause later failures
        self.assertIn("Full validation report", macros)
        self.assertIn("[1 - Group scores.py] [FAIL] 1 - Group scores.py :: Outcome_mortality", macros)
        self.assertIn("[general] No Python output matched PTEXP.csv", macros)

        # each file gets its own problems, or is told it had none
        self.assertIn("missing columns: ['StdDev']", stage1)
        self.assertIn(f"No validation problems were attributed to {OUTPUTS[1]}", stage0)
        self.assertNotIn("Full validation report", stage1)

        # previous code is shown without the lines the translator adds itself
        for message in (stage0, stage1):
            retry = message.split("RETRY:", 1)[1]  # the normal request already quotes the Stage 0 setup
            self.assertIn("Your previous translation", retry)
            self.assertIn("x = all_data.copy()", retry)
            self.assertNotIn("_previous_module", retry)         # stage loader
            self.assertNotIn("Input setup supplied by the translation tool", retry)  # Stage 0 setup

    def test_long_issue_lists_are_capped(self):
        lines = [f"issue {i}" for i in range(translation.MAX_ISSUE_LINES_PER_FILE + 5)]
        text = translation._format_issues(lines, translation.MAX_ISSUE_LINES_PER_FILE)
        self.assertIn("and 5 more issue line(s)", text)
        self.assertNotIn(f"issue {translation.MAX_ISSUE_LINES_PER_FILE + 1}", text)

    def test_strip_generated_code(self):
        loader = translation.previous_stage_loader(OUTPUTS[1], 1)
        code = f"{loader}\nimport numpy as np\nimport pandas as pd\n\nresult = 1\n"
        self.assertEqual(translation.strip_generated_code(code, 3, OUTPUTS), "result = 1")


class IssueReportTests(unittest.TestCase):
    def test_failing_table_is_blamed_on_the_first_stage_only(self):
        build_issue_report = load_build_issue_report()
        report = build_issue_report({
            "1 - stage.py": {"Outcome_mortality": result("1 - stage.py", "Outcome_mortality", False)},
            "2 - stage.py": {"Outcome_mortality": result("2 - stage.py", "Outcome_mortality", False),
                             "Star_2025jul": result("2 - stage.py", "Star_2025jul", False),
                             "__execution__": result("2 - stage.py", "__execution__", False, ["Stage crashed: X"])},
            "__coverage__": {"PTEXP.csv": result("__coverage__", "PTEXP.csv", False, ["No Python output matched"])},
        })
        self.assertTrue(any("Outcome_mortality" in line for line in report["1 - stage.py"]))
        self.assertFalse(any("Outcome_mortality" in line for line in report["2 - stage.py"]))
        self.assertTrue(any("Star_2025jul" in line for line in report["2 - stage.py"]))
        self.assertTrue(any("crashed while running" in line for line in report["2 - stage.py"]))
        self.assertIn("__coverage__", report)


if __name__ == "__main__":
    unittest.main()
