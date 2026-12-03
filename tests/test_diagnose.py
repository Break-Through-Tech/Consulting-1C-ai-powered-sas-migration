"""Tests for the LLM diagnosis step and how its guidance reaches the translator. No real API calls."""
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from src.translation import diagnose as diagnose_module
from src.translation import translation
from src.reporting.token_usage import TokenUsageTracker
from src.validation.validation import ValidationResult

FILES = ["Star_Macros.sas", "0 - Standardize.sas", "1 - Group scores.sas"]
OUTPUTS = [f"{Path(f).stem}.py" for f in FILES]


class FakeModels:
    """Stands in for client.models; records prompts and returns canned replies."""

    def __init__(self, replies=None, fail_on=None):
        self.prompts = []
        self.replies = replies or {}
        self.fail_on = fail_on

    def generate_content(self, model, contents, config):
        self.prompts.append(contents)
        name = next(n for n in OUTPUTS if f"Diagnose the validation problems in {n}." in contents)
        if name == self.fail_on:
            raise RuntimeError("API down")
        return SimpleNamespace(text=self.replies.get(name, f"- fix {name}"), usage_metadata=None)


class FakeChat:
    def __init__(self):
        self.messages = []

    def send_message(self, message):
        self.messages.append(message)
        return SimpleNamespace(text="x = all_data.copy()\n", usage_metadata=None)


class DiagnoseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.sas_dir, self.out_dir = root / "sas", root / "out"
        self.sas_dir.mkdir()
        self.out_dir.mkdir()
        for name in FILES:
            (self.sas_dir / name).write_text(f"/* sas for {name} */ data a; set b; run;")
        (self.out_dir / OUTPUTS[0]).write_text("def grp_score(df):\n    return df\n")
        loader = translation.previous_stage_loader(OUTPUTS[1], 1)
        (self.out_dir / OUTPUTS[2]).write_text(f"{loader}\nscores = grp_score(all_data)\n")

    def run_diagnose(self, report, **kwargs):
        models = FakeModels(**kwargs)
        guidance = diagnose_module.diagnose(report, self.sas_dir, self.out_dir,
                                            usage=TokenUsageTracker(), client=SimpleNamespace(models=models))
        return guidance, models.prompts

    def test_only_files_with_issues_are_diagnosed(self):
        report = {OUTPUTS[2]: ["[FAIL] scores: 12 rows mismatched"],
                  "__coverage__": ["No Python output matched PTEXP.csv"]}
        guidance, prompts = self.run_diagnose(report)
        self.assertEqual(guidance, {OUTPUTS[2]: f"- fix {OUTPUTS[2]}"})
        self.assertEqual(len(prompts), 1)

    def test_prompt_has_issues_sas_code_and_shared_macros(self):
        report = {OUTPUTS[2]: ["[FAIL] scores: 12 rows mismatched"],
                  "__coverage__": ["No Python output matched PTEXP.csv"]}
        _, (prompt,) = self.run_diagnose(report)
        self.assertIn("12 rows mismatched", prompt)
        self.assertIn(f"sas for {FILES[2]}", prompt)
        self.assertIn("scores = grp_score(all_data)", prompt)
        self.assertNotIn("_previous_module", prompt)  # loader stripped
        self.assertIn("def grp_score", prompt)       # shared macros included

    def test_failed_or_empty_diagnosis_is_left_out(self):
        report = {OUTPUTS[0]: ["[FAIL] a"], OUTPUTS[2]: ["[FAIL] b"]}
        guidance, _ = self.run_diagnose(report, fail_on=OUTPUTS[0], replies={OUTPUTS[2]: "  "})
        self.assertEqual(guidance, {})

    def test_file_without_previous_translation_is_skipped(self):
        guidance, prompts = self.run_diagnose({OUTPUTS[1]: ["[FAIL] c"]})
        self.assertEqual(guidance, {})
        self.assertEqual(prompts, [])

    def test_macro_fixes_are_routed_to_the_macros_file(self):
        reply = ("## Fixes in this file\n- assign Outcome_mortality = grp_score(...)\n"
                 "## Fixes in Star_Macros.py\n- return merged instead of globals()[out_avg]\n")
        guidance, (prompt,) = self.run_diagnose({OUTPUTS[2]: ["[FAIL] crash"]},
                                                replies={OUTPUTS[2]: reply})
        self.assertEqual(guidance[OUTPUTS[2]], "- assign Outcome_mortality = grp_score(...)")
        self.assertIn("return merged instead of globals()", guidance[OUTPUTS[0]])
        self.assertIn(f"from diagnosing problems seen in {OUTPUTS[2]}", guidance[OUTPUTS[0]])
        self.assertIn(f"sas for {FILES[0]}", prompt)  # shared macros' SAS source included

    def test_macro_fixes_from_several_files_are_combined(self):
        reply = "## Fixes in Star_Macros.py\n- fix {}\n"
        report = {OUTPUTS[1]: ["[FAIL] a"], OUTPUTS[2]: ["[FAIL] b"]}
        (self.out_dir / OUTPUTS[1]).write_text("y = 1\n")
        guidance, _ = self.run_diagnose(report, replies={n: reply.format(n) for n in OUTPUTS})
        self.assertEqual(set(guidance), {OUTPUTS[0]})
        self.assertIn(f"fix {OUTPUTS[1]}", guidance[OUTPUTS[0]])
        self.assertIn(f"fix {OUTPUTS[2]}", guidance[OUTPUTS[0]])

    def test_instruction_explains_how_outputs_are_found(self):
        self.assertIn("Writing CSV files never helps", diagnose_module.DIAGNOSIS_INSTRUCTION)
        self.assertIn("globals()", diagnose_module.DIAGNOSIS_INSTRUCTION)

    def test_prompt_shows_example_mismatched_values(self):
        failing = ValidationResult(
            stage_name=OUTPUTS[2], variable_name="Star_2025jul", reference_path=None, passed=False,
            row_count_actual=3, row_count_expected=3, key_column="provider_id",
            column_comparisons={
                "Star": {"passed": False, "mismatch_count": 110,
                         "samples": [{"key": "010001", "actual": 2, "expected": 3}]},
                "avg": {"passed": True, "mismatch_count": 0, "samples": []},
            })
        blamed_elsewhere = ValidationResult(
            stage_name=OUTPUTS[2], variable_name="Process", reference_path=None, passed=False,
            row_count_actual=1, row_count_expected=1,
            column_comparisons={"Mean": {"passed": False, "mismatch_count": 1,
                                         "samples": [{"key": 0, "actual": 9, "expected": 8}]}})
        report = {OUTPUTS[2]: [f"[FAIL] {OUTPUTS[2]} :: Star_2025jul", "    columns with value differences: 1"]}
        results = {OUTPUTS[2]: {"Star_2025jul": failing, "Process": blamed_elsewhere}}
        models = FakeModels()
        diagnose_module.diagnose(report, self.sas_dir, self.out_dir, client=SimpleNamespace(models=models),
                                 results=results)
        (prompt,) = models.prompts
        self.assertIn("Star (110 mismatches): provider_id 010001: Python 2 vs SAS 3", prompt)
        self.assertNotIn("avg (", prompt)       # passing column left out
        self.assertNotIn("Process:", prompt)    # table not reported under this stage

    def write_creating_sas(self):
        """Stage 0 makes a temporary PtExp and sets a %LET; stage 1 creates the permanent outputs."""
        (self.sas_dir / FILES[1]).write_text(
            "%LET year = 2025;\n%LET RESULTS=R.Star_&year.Jul;\nDATA PtExp; set x; run;\n")
        (self.sas_dir / FILES[2]).write_text(
            "/* outputs R.Star_2025Jul */\n%grp_score(a, PtExp, m, n, R.PtExp);\n"
            "data &RESULTS; set y; run;\nproc means data=R.PtExp; run;\n")
        (self.out_dir / OUTPUTS[1]).write_text("y = 1\n")

    def test_coverage_gaps_go_to_the_file_that_creates_them(self):
        self.write_creating_sas()
        report = {OUTPUTS[1]: ["[FAIL] crash in stage 0"], OUTPUTS[2]: ["[FAIL] crash in stage 1"],
                  "__coverage__": ["[FAIL] __coverage__ :: PTEXP.csv", "    note: No Python output matched",
                                   "[FAIL] __coverage__ :: STAR_2025JUL.csv"]}
        _, prompts = self.run_diagnose(report)
        stage0 = next(p for p in prompts if f"problems in {OUTPUTS[1]}." in p)
        stage1 = next(p for p in prompts if f"problems in {OUTPUTS[2]}." in p)
        self.assertNotIn("PTEXP", stage0)  # only a temporary WORK PtExp there
        self.assertNotIn("STAR_2025JUL", stage0)  # stage 0 only defines the %LET
        self.assertIn("PTEXP: no module-level DataFrame named PTEXP", stage1)
        self.assertIn("STAR_2025JUL: no module-level DataFrame", stage1)  # via data &RESULTS

    def test_file_with_only_coverage_gaps_is_diagnosed_only_if_it_ran(self):
        self.write_creating_sas()
        report = {"__coverage__": ["[FAIL] __coverage__ :: PTEXP.csv"]}
        ran = {OUTPUTS[2]: {}}
        blocked = {OUTPUTS[2]: {"__blocked__": object()}}
        for results, expected_calls in ((ran, 1), (blocked, 0), (None, 0)):
            models = FakeModels()
            diagnose_module.diagnose(report, self.sas_dir, self.out_dir,
                                     client=SimpleNamespace(models=models), results=results)
            self.assertEqual(len(models.prompts), expected_calls, results)

    def test_crashed_file_is_not_asked_about_its_missing_outputs(self):
        self.write_creating_sas()
        report = {OUTPUTS[2]: ["crashed while running: Stage crashed: KeyError: 'x'"],
                  "__coverage__": ["[FAIL] __coverage__ :: PTEXP.csv"]}
        _, (prompt,) = self.run_diagnose(report)
        self.assertIn("KeyError", prompt)
        self.assertNotIn("PTEXP", prompt)

    def test_diagnosis_follows_the_translator_rules(self):
        instruction = diagnose_module.DIAGNOSIS_INSTRUCTION
        self.assertIn(translation.GENERAL_SAS_RULES, instruction)
        self.assertIn("never suggest\nglobals()", instruction)
        self.assertIn("never a string name", translation.GENERAL_SAS_RULES)

    def test_real_sas_outputs_are_assigned_to_their_stages(self):
        files = sorted(translation.SAS_FILES_DIR.glob("*.sas"), key=translation.sas_file_sort_key)
        names = [f"{p.stem}.py" for p in files]
        tables = ["LESS100_MEASURE", "MEASURE_AVERAGE_STDDEV_2025JUL", "STD_DATA_2025JUL_ANALYSIS",
                  "OUTCOME_MORTALITY", "OUTCOME_READMISSION", "OUTCOME_SAFETY", "PROCESS", "PTEXP",
                  "NATIONAL_AVERAGE_2025JUL", "STAR_2025JUL"]
        assigned = diagnose_module.assign_coverage_gaps(
            [f"[FAIL] __coverage__ :: {t}.csv" for t in tables], files, names)
        stage_of = {line.split(":")[0]: name[0] for name, lines in assigned.items() for line in lines}
        self.assertEqual(stage_of, {t: ("0" if i < 3 else "1" if i < 8 else "2") for i, t in enumerate(tables)})

    def test_no_issues_makes_no_calls(self):
        guidance, prompts = self.run_diagnose({"__coverage__": ["No Python output matched X.csv"]})
        self.assertEqual((guidance, prompts), ({}, []))


class TranslatorGuidanceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.sas_dir, self.out_dir = root / "sas", root / "out"
        self.sas_dir.mkdir()
        for name in FILES:
            (self.sas_dir / name).write_text("data a; set b; run;")

    def run_translator(self, **kwargs):
        chat = FakeChat()
        client = SimpleNamespace(chats=SimpleNamespace(create=lambda **_: chat))
        with mock.patch.object(translation.genai, "Client", return_value=client), \
             mock.patch.dict(os.environ, {"GEMINI_API_KEY": "test"}):
            translation.translate_sas_files(self.sas_dir, self.out_dir, **kwargs)
        return chat.messages

    def test_guidance_follows_the_raw_issues(self):
        self.run_translator()
        feedback = {OUTPUTS[2]: ["[FAIL] scores: missing columns: ['StdDev']"]}
        guidance = {OUTPUTS[2]: "- use ddof=1 to match PROC MEANS"}
        messages = self.run_translator(feedback=feedback, guidance=guidance)
        stage1 = messages[2]
        problems = stage1.index("missing columns: ['StdDev']", stage1.index("Problems found in the outputs"))
        diagnosis = stage1.index("Diagnosis of the likely causes")
        previous = stage1.index("Your previous translation")
        self.assertLess(problems, diagnosis)
        self.assertLess(diagnosis, previous)
        self.assertIn("use ddof=1", stage1)
        self.assertNotIn("Diagnosis of the likely causes", messages[1])

    def test_no_guidance_means_no_diagnosis_text(self):
        self.run_translator()
        messages = self.run_translator(feedback={OUTPUTS[2]: ["[FAIL] x"]})
        self.assertFalse(any("Diagnosis of the likely causes" in m for m in messages))


if __name__ == "__main__":
    unittest.main()
