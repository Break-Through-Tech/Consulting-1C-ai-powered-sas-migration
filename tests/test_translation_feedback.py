"""Tests for the translator feedback loop (issue #32). No real API calls are made."""
import ast
import inspect
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import pandas as pd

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


def load_save_and_validate(actual_output_dir, reference_dir):
    """pipeline.py runs on import, so compile just this helper from its source."""
    tree = ast.parse(PIPELINE.read_text(encoding="utf-8"))
    func = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "save_and_validate")
    namespace = {
        "ACTUAL_OUTPUT_DIR": actual_output_dir,
        "REFERENCE_DIR": reference_dir,
        "pd": pd,
    }
    exec(compile(ast.Module(body=[func], type_ignores=[]), str(PIPELINE), "exec"), namespace)
    return namespace["save_and_validate"]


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

    def test_system_prompt_preserves_fastclus_semantics(self):
        self.assertIn(
            "SAS PROC FASTCLUS is not automatically",
            translation.SYSTEM_INSTRUCTION,
        )
        self.assertIn("MAXC, MAXITER, CONVERGE, and STRICT", translation.SYSTEM_INSTRUCTION)
        self.assertIn("it retains", translation.SYSTEM_INSTRUCTION)
        self.assertIn("derive the columns from the SAS", translation.SYSTEM_INSTRUCTION)
        self.assertIn("less100_measure may be empty", translation.SYSTEM_INSTRUCTION)
        self.assertIn("freq and measure_name columns", translation.SYSTEM_INSTRUCTION)
        self.assertIn("SETs the full Std_data_2025Jul table", translation.SYSTEM_INSTRUCTION)
        self.assertIn("Preserve every other source column", translation.SYSTEM_INSTRUCTION)
        self.assertIn("Do not rebuild this output from only PROVIDER_ID", translation.SYSTEM_INSTRUCTION)
        self.assertIn("N, MIN, MAX, MEAN, and STD", translation.SYSTEM_INSTRUCTION)
        self.assertIn("do not attach DataFrame methods", translation.SYSTEM_INSTRUCTION)
        self.assertIn("_FREQ_ is the number of input", translation.SYSTEM_INSTRUCTION)
        self.assertIn("exactly five rows", translation.SYSTEM_INSTRUCTION)
        self.assertIn("N is the nonmissing observation count", translation.SYSTEM_INSTRUCTION)
        self.assertIn("do not strip the std_ prefix", translation.SYSTEM_INSTRUCTION)
        self.assertIn("Pass those lists explicitly from Stage 2 into report", translation.SYSTEM_INSTRUCTION)
        self.assertIn("SAS PROC TRANSPOSE with an ID variable as a wide result", translation.SYSTEM_INSTRUCTION)
        self.assertIn("one row and one output column per distinct ID", translation.SYSTEM_INSTRUCTION)
        self.assertIn("Summary_Score_Nat_peer3", translation.SYSTEM_INSTRUCTION)
        self.assertIn("formatting integral numeric IDs as", translation.SYSTEM_INSTRUCTION)
        self.assertIn("Do not use assignment expressions (:=) inside", translation.SYSTEM_INSTRUCTION)
        self.assertIn("must equal the", translation.SYSTEM_INSTRUCTION)
        self.assertIn("Outcome_mortality = grp_score(...)", translation.SYSTEM_INSTRUCTION)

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

    def test_retry_tells_model_to_address_execution_crash(self):
        messages = self.run_translator(feedback={
            OUTPUTS[0]: [
                "crashed while running: Stage crashed: AttributeError: "
                "Module 'scipy' has no attribute '_lib' | "
                "at Star_Macros.py line 6: from sklearn.cluster import KMeans"
            ],
        })

        self.assertIn("An execution crash is blocking", messages[0])
        self.assertIn("Do not repeat the failing construct", messages[0])
        self.assertIn("Module 'scipy' has no attribute '_lib'", messages[0])
        self.assertIn("Star_Macros.py line 6", messages[0])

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

    def test_columnless_empty_output_does_not_crash_csv_validation(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            actual_dir = root / "actual"
            reference_dir = root / "reference"
            actual_dir.mkdir()
            reference_dir.mkdir()
            save_and_validate = load_save_and_validate(actual_dir, reference_dir)
            empty_frame = pd.DataFrame()

            validated_frame, _ = save_and_validate(
                empty_frame, "empty.csv", "stage.py", "empty_output")

            self.assertTrue(validated_frame.empty)
            self.assertEqual(list(validated_frame.columns), [])
            self.assertTrue((actual_dir / "empty.csv").exists())

    def test_issue_report_includes_bounded_actual_expected_examples(self):
        failing_result = result("0 - stage.py", "table", False)
        failing_result.column_comparisons = {
            "score": {
                "passed": False,
                "mismatch_count": 3,
                "mismatch_rate": 1.0,
                "max_absolute_difference": 3.0,
                "samples": [
                    {"key": "A", "actual": 1.5, "expected": 1.0},
                    {"key": "B", "actual": 3.0, "expected": 2.0},
                    {"key": "C", "actual": 4.0, "expected": 4.0},
                ],
            }
        }
        build_issue_report = load_build_issue_report()

        report = build_issue_report({"0 - stage.py": {"table": failing_result}})
        report_text = "\n".join(report["0 - stage.py"])

        self.assertIn(
            "mismatch example for score: key='A', actual=1.5, expected=1.0",
            report_text,
        )
        self.assertIn(
            "mismatch example for score: key='B', actual=3.0, expected=2.0",
            report_text,
        )
        self.assertNotIn(
            "mismatch example for score: key='C', actual=4.0, expected=4.0",
            report_text,
        )


class SyntaxRepairTests(unittest.TestCase):
    def test_invalid_syntax_is_repaired_before_translation_continues(self):
        class RepairChat:
            def __init__(self):
                self.messages = []
                self.responses = iter([
                    "source = items\nvalues = [item for item in source]\n",
                ])

            def send_message(self, message):
                self.messages.append(message)
                return SimpleNamespace(text=next(self.responses), usage_metadata=None)

        chat = RepairChat()
        repaired = translation._parse_or_repair_python(
            chat,
            "values = [item for item in source := items]\n",
            "example.py",
            usage=None,
        )

        self.assertEqual(repaired, "source = items\nvalues = [item for item in source]")
        self.assertEqual(len(chat.messages), 1)
        self.assertIn("line 1", chat.messages[0])
        self.assertIn("Do not use assignment expressions", chat.messages[0])


if __name__ == "__main__":
    unittest.main()
