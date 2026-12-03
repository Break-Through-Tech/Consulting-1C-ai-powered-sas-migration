import sys
import json
import shutil
import inspect
import traceback
from datetime import datetime
from pathlib import Path
import importlib.util
import time
import pandas as pd

SRC_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SRC_DIR))
from translation.translation import translate_sas_files, MODEL, SAS_FILES_DIR
from translation.diagnose import diagnose
from validation.validation import compare_dataframe, ValidationResult
from orchestrator.repair import decide_next_action, attempt_progress, improved
from reporting.logger import log_results
from reporting.verification_output import write_verification_output
from reporting.token_usage import TokenUsageTracker, save_token_usage, append_token_history
from reporting.run_summary import build_run_summary, print_run_summary, write_run_summary
from reporting.accuracy_report import (
    build_accuracy_report, format_accuracy_report, save_accuracy_report, unvalidated_references,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
TRANSLATED_DIR = REPO_ROOT / "src" / "translation" / "translated_files"
ACTUAL_OUTPUT_DIR = REPO_ROOT / "src" / "orchestrator" / "actual_output"
REFERENCE_DIR = REPO_ROOT / "data" / "Project_1" / "SAS Output CSV"
LOG_DIR = REPO_ROOT / "logs"
# latest verification result and the accuracy history across runs
VERIFICATION_OUTPUT_DIR = REPO_ROOT / "verification_output"
# SAS run times are read from this log; cost savings use these assumptions
SAS_LOG = REPO_ROOT / "data" / "Project_1" / "SAS Programs" / "SAS_Log.log"
COST_ASSUMPTIONS = REPO_ROOT / "config" / "cost_assumptions.json"
# per-script tokens from the most recent translation run, reused when translation is skipped
LAST_TRANSLATION_TOKENS = VERIFICATION_OUTPUT_DIR / "last_translation_tokens.json"
# one folder per pipeline run, holding a snapshot of every attempt
RUN_DIR = LOG_DIR / f"run_{datetime.now():%Y%m%d_%H%M%S}"

# Each attempt is a full retranslation (about 80k tokens for the first, about
# 170k for each retry). The run also stops early after MAX_STALLED attempts in a
# row that don't beat the best one.
MAX_ATTEMPTS = 4

# False (default): translate the SAS files from scratch with Gemini, then
# validate and retry. This is the real pipeline and uses the API.
# True: skip translation and only validate whatever is already in
# translated_files/ (no API calls, no retries), e.g. to test validation or
# hand-edited files.
SKIP_TRANSLATION_FOR_TESTING = False

# On a retry, have a model diagnose the validation issues (translation/diagnose.py)
# and pass its guidance to the translator alongside the raw issues. Set to False
# to retry with the raw issues only, e.g. to compare the two.
USE_DIAGNOSIS = True


def auto_match_stage_outputs(module: object) -> list[tuple[str, str]]:
    """
    Automatically find which of a stage's output variables correspond to
    which reference CSVs, by matching names case-insensitively.
    """
    matches = []
    module_vars = {
        name: value for name, value in vars(module).items()
        if not name.startswith("_") and isinstance(value, pd.DataFrame)
    }
    for reference_path in REFERENCE_DIR.glob("*.csv"):
        reference_stem = reference_path.stem.lower()
        for var_name, var_value in module_vars.items():
            if var_name.lower() == reference_stem:
                matches.append((var_name, reference_path.name))
                break
    return matches


def save_and_validate(actual_df, reference_filename, stage_name, variable_name):
    ACTUAL_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    actual_path = ACTUAL_OUTPUT_DIR / reference_filename
    actual_df.to_csv(actual_path, index=False)
    actual_df_from_csv = pd.read_csv(actual_path)
    reference_path = REFERENCE_DIR / reference_filename
    return actual_df_from_csv, reference_path


def run_stage(stage_path: Path) -> object:
    """Execute one translated stage file as a Python module and return it."""
    module_name = f"_pipeline_stage_{stage_path.stem}"
    spec = importlib.util.spec_from_file_location(module_name, stage_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load stage: {stage_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def clear_stage_modules() -> None:
    """
    Forget every stage module loaded by a previous attempt. Each translated
    file loads the stage before it through sys.modules, so without this a
    retry could silently reuse the previous attempt's version of a stage.
    """
    stale = [name for name in sys.modules
             if name.startswith(("_translated_sas_stage_", "_pipeline_stage_"))]
    for name in stale:
        del sys.modules[name]


# ALL AT ONCE: translate all 4 files together (needed so variables from
# stage 0 correctly feed into stage 1, stage 2, etc. via the shared chat
# session in translate_sas_files()). If anything fails validation, we
# retranslate everything and try again, up to MAX_ATTEMPTS, rather than
# retrying one stage at a time.

# build a readable, sectioned summary of every issue found
def build_issue_report(all_results: dict[str, dict]) -> dict[str, list[str]]:
    """
    Turn raw ValidationResults into a readable, per-stage list of issue
    descriptions, suitable for showing a person and for passing back into the
    translator as feedback on a retry (issue #32).

    Later stages load earlier ones, so a table made in stage 1 is validated
    again in stage 2. Each failing table is reported only under the first stage
    (in run order) where it failed, so the fix is asked of the file that made it.
    """
    issues_by_stage = {}
    reported_tables = set()
    for stage_name, stage_result in all_results.items():
        stage_issues = []
        for variable_name, result in stage_result.items():
            # a blocked stage never ran, so there's nothing in it to fix; the
            # crash is already reported against the stage that caused it
            if result.passed or variable_name == "__blocked__":
                continue
            if variable_name not in ("__execution__",) and stage_name != "__coverage__":
                table = variable_name.lower()
                if table in reported_tables:
                    continue
                reported_tables.add(table)
            if variable_name == "__execution__":
                # row/column counts are meaningless for a stage that crashed; the error is what matters
                stage_issues.append("crashed while running: " + " | ".join(n.strip() for n in result.notes))
            else:
                stage_issues.extend(result.summary().splitlines())
        if stage_issues:
            issues_by_stage[stage_name] = stage_issues
    return issues_by_stage


def translator_accepts_feedback() -> bool:
    """True when translate_sas_files() has a `feedback` parameter (added for issue #32)."""
    return "feedback" in inspect.signature(translate_sas_files).parameters


def diagnose_issues(issue_report: dict[str, list[str]], usage: TokenUsageTracker,
                    attempt: int, previous_results: dict[str, dict]) -> dict[str, str] | None:
    """
    Ask a model for the likely causes of the previous attempt's issues, and save
    its guidance as guidance.json in this attempt's folder. Runs before the
    retranslation overwrites translated_files/, since it reads the previous code.
    A failure here only costs the guidance; the retry still gets the raw issues.
    """
    if not USE_DIAGNOSIS:
        return None
    print(f"Diagnosing issues in {len(issue_report)} stage(s) before retranslating.")
    try:
        guidance = diagnose(issue_report, usage=usage, results=previous_results)
    except Exception as exc:
        print(f"Diagnosis failed ({type(exc).__name__}: {exc}); retrying with the raw issues only.")
        return None
    attempt_dir = RUN_DIR / f"attempt_{attempt}"
    attempt_dir.mkdir(parents=True, exist_ok=True)
    (attempt_dir / "guidance.json").write_text(json.dumps(guidance, indent=2))
    return guidance or None


def call_translator(issue_report: dict[str, list[str]], usage: TokenUsageTracker,
                    attempt: int, previous_results: dict[str, dict]) -> None:
    """
    Translate all stages. The first attempt has no issue report; on a retry,
    pass the previous attempt's issues so the translator can make targeted
    fixes (issue #32), plus a model's diagnosis of them if USE_DIAGNOSIS is on.
    If the translator has no `feedback` parameter, fall back to a blind retry.
    Token counts for every API call are recorded into `usage`.
    """
    if not issue_report:
        translate_sas_files(usage=usage)
    elif translator_accepts_feedback():
        guidance = diagnose_issues(issue_report, usage, attempt, previous_results)
        print(f"Retranslating with feedback on {len(issue_report)} stage(s)"
              + (f" and guidance for {len(guidance)}." if guidance else "."))
        translate_sas_files(feedback=issue_report, guidance=guidance, usage=usage)
    else:
        print("translate_sas_files() doesn't accept feedback yet (#32), so this retry is blind.")
        translate_sas_files(usage=usage)


def record_token_usage(usage: TokenUsageTracker, attempt: int, attempt_dir: Path) -> None:
    """Print this attempt's token usage and save it to the run folder and verification output."""
    print(usage.format_summary(f"TOKEN USAGE: attempt {attempt}"))
    save_token_usage(usage, attempt_dir)
    save_token_usage(usage, VERIFICATION_OUTPUT_DIR / "latest")
    append_token_history(
        usage, VERIFICATION_OUTPUT_DIR / "token_usage_history.csv",
        run=RUN_DIR.name, attempt=attempt, translation=TRANSLATION_MODE,
    )


def find_failing_stage(exc: Exception, stage_path: Path) -> str:
    """
    Name the translated file whose top-level code was running when exc was
    raised. Each stage loads the stage before it first, so a crash in stage 0
    also shows up when running stages 1 and 2; this points the feedback at
    the stage that actually broke instead of every stage downstream of it.
    """
    failing_stage = stage_path.name
    for frame in traceback.extract_tb(exc.__traceback__):
        frame_path = Path(frame.filename)
        # "<module>" frames are a file's top-level code, as opposed to a function
        # it calls (e.g. a Star_Macros helper), which is the caller's problem
        if frame_path.parent == TRANSLATED_DIR and frame.name == "<module>":
            failing_stage = frame_path.name
    return failing_stage


def translated_code_frames(exc: Exception) -> list[str]:
    """
    The traceback lines that are inside translated files, innermost last, e.g.
    "at 0 - Data and Measure Standardization_2025Jul.py line 107: x = df.describe()".
    The preamble's loader lines are skipped since every stage has them.
    """
    lines = []
    for frame in traceback.extract_tb(exc.__traceback__):
        frame_path = Path(frame.filename)
        if frame_path.parent == TRANSLATED_DIR and "exec_module" not in (frame.line or ""):
            lines.append(f"at {frame_path.name} line {frame.lineno}: {frame.line}")
    return lines


def failed_result(stage_name: str, variable_name: str, notes: list[str]) -> ValidationResult:
    """A failed ValidationResult for a stage that never produced outputs to compare."""
    return ValidationResult(
        stage_name=stage_name,
        variable_name=variable_name,
        reference_path=None,
        passed=False,
        row_count_actual=0,
        row_count_expected=0,
        notes=notes,
    )


def save_attempt(attempt: int, issue_report: dict, failure_count: int, decision) -> Path:
    """
    Snapshot this attempt's translated files and results under RUN_DIR, since
    the next attempt's translation overwrites translated_files/.
    """
    attempt_dir = RUN_DIR / f"attempt_{attempt}"
    files_dir = attempt_dir / "translated_files"
    files_dir.mkdir(parents=True, exist_ok=True)
    for path in TRANSLATED_DIR.iterdir():
        if path.is_file():
            shutil.copy2(path, files_dir / path.name)

    summary = {
        "attempt": attempt,
        "failure_count": failure_count,
        "decision": decision.action,
        "reason": decision.reason,
        "issue_report": issue_report,
    }
    (attempt_dir / "summary.json").write_text(json.dumps(summary, indent=2))
    return attempt_dir


def restore_attempt(attempt_dir: Path) -> None:
    """Copy a saved attempt's translated files back into translated_files/."""
    for path in (attempt_dir / "translated_files").iterdir():
        shutil.copy2(path, TRANSLATED_DIR / path.name)


attempt = 1
issue_report = {}             # empty on the first attempt; filled from each attempt's failures
all_results = {}              # the last attempt's ValidationResults, by stage; used to diagnose a retry
# Each retry starts from the BEST attempt so far, not the last one: a retry that
# breaks files that were passing (e.g. through the shared macros) is thrown away
# and retried, instead of becoming the starting point for the next attempt.
MAX_STALLED = 2               # stop after this many attempts in a row that don't beat the best
best = None                   # dict for the best attempt so far, by repair.progress_key
stalled = 0                   # attempts in a row (before this one) that didn't beat the best
TRANSLATION_MODE = ("skipped (existing translated files)" if SKIP_TRANSLATION_FOR_TESTING
                    else "fresh SAS-to-Python translation")
run_usage = TokenUsageTracker(model=MODEL)  # every API call across all attempts of this run
run_start = time.perf_counter()
while attempt <= MAX_ATTEMPTS:
    last_attempt = attempt
    print(f"\nTranslation + validation attempt {attempt}/{MAX_ATTEMPTS}")
    usage = TokenUsageTracker(model=MODEL)
    attempt_start = time.perf_counter()
    translation_seconds = None

    if SKIP_TRANSLATION_FOR_TESTING:
        print("SKIP_TRANSLATION_FOR_TESTING is on — using existing files in translated_files/, no API call made.")
    else:
        try:
            call_translator(issue_report, usage, attempt, all_results)
            translation_seconds = round(time.perf_counter() - attempt_start, 2)
        except Exception:
            # tokens spent before the failure still count; save them before stopping
            failed_dir = RUN_DIR / f"attempt_{attempt}"
            record_token_usage(usage, attempt, failed_dir)
            raise
        finally:
            run_usage.calls.extend(usage.calls)

    # start each attempt from a clean slate so the freshly translated files are the ones that run
    clear_stage_modules()
    validation_start = time.perf_counter()

    translated_paths = sorted(TRANSLATED_DIR.glob("*.py"))
    stage_paths = [p for p in translated_paths if p.suffix == ".py" and p.name != "translated_pipeline.py"]
    stage_validations = {}
    all_results = {}

    for stage_path in stage_paths:
        try:
            module = run_stage(stage_path)
        except Exception as exc:
            print(f"ERROR running {stage_path.name}: {exc}")
            # point the feedback at the generated line that failed, not at library internals (e.g. pandas)
            crash_notes = [f"Stage crashed: {type(exc).__name__}: {exc}", *translated_code_frames(exc)]
            failing_stage = find_failing_stage(exc, stage_path)

            if failing_stage == stage_path.name:
                all_results[stage_path.name] = {
                    "__execution__": failed_result(stage_path.name, "__execution__", crash_notes)
                }
            else:
                # the crash happened while loading an earlier stage: report it once, against that stage
                print(f"    caused by {failing_stage}, which this stage loads first")
                all_results.setdefault(failing_stage, {})["__execution__"] = failed_result(
                    failing_stage, "__execution__", crash_notes
                )
                all_results[stage_path.name] = {
                    "__blocked__": failed_result(
                        stage_path.name, "__blocked__",
                        [f"Did not run: depends on {failing_stage}, which crashed."],
                    )
                }
            log_results(all_results[stage_path.name], stage_path.name, LOG_DIR)
            continue

        stage_validations[stage_path.name] = auto_match_stage_outputs(module)
        result = {}
        for variable_name, reference_filename in stage_validations.get(stage_path.name, []):
            actual_df = getattr(module, variable_name, None)
            if actual_df is None:
                print(f"MISSING: {stage_path.name} has no variable '{variable_name}'")
                continue
            actual_df, reference_path = save_and_validate(actual_df, reference_filename, stage_path.name, variable_name)
            result[variable_name] = compare_dataframe(actual_df, reference_path, stage_path.name, variable_name)
            print(result[variable_name].summary())

        log_results(result, stage_path.name, LOG_DIR)
        all_results[stage_path.name] = result

    # a SAS reference that no stage produced a matching output for must fail
    # the run, not be silently skipped
    uncovered = unvalidated_references(all_results, REFERENCE_DIR)
    if uncovered:
        all_results["__coverage__"] = {
            name: failed_result(
                "__coverage__", name,
                [f"No Python output matched {name}, so it was never compared to SAS."],
            )
            for name in uncovered
        }
        log_results(all_results["__coverage__"], "__coverage__", LOG_DIR)

    # build the sectioned issue report ACROSS all stages
    issue_report = build_issue_report(all_results)

    # one decision for the whole run, based on everything found
    flat_results = {
        f"{stage}::{var}": r
        for stage, stage_result in all_results.items()
        for var, r in stage_result.items()
    }
    decision = decide_next_action(
        flat_results, "full pipeline", attempt, MAX_ATTEMPTS,
        translation_skipped=SKIP_TRANSLATION_FOR_TESTING,
        previous_progress=None if best is None else best["progress"],
        stalled_attempts=stalled, max_stalled=MAX_STALLED,
    )

    failure_count = sum(not r.passed for r in flat_results.values())
    attempt_dir = save_attempt(attempt, issue_report, failure_count, decision)

    # accuracy summary: coverage, % of values matching, and star agreement
    accuracy = build_accuracy_report(all_results, REFERENCE_DIR, ACTUAL_OUTPUT_DIR)
    print(format_accuracy_report(accuracy))
    save_accuracy_report(accuracy, attempt_dir)
    report_path = write_verification_output(
        accuracy, all_results, VERIFICATION_OUTPUT_DIR,
        run=RUN_DIR.name, attempt=attempt,
        translation=TRANSLATION_MODE,
        checks_passed=len(flat_results) - failure_count, checks_failed=failure_count,
        token_usage=usage.to_dict(),
    )
    record_token_usage(usage, attempt, attempt_dir)

    # run time (conversion, SAS vs Python) and estimated annual cost savings per script
    validation_seconds = round(time.perf_counter() - validation_start, 2)
    run_summary = build_run_summary(
        sas_files_dir=SAS_FILES_DIR, sas_log=SAS_LOG, translated_dir=TRANSLATED_DIR,
        assumptions_path=COST_ASSUMPTIONS, usage=usage, last_translation_path=LAST_TRANSLATION_TOKENS,
        phase_seconds={"translation_seconds": translation_seconds,
                       "validation_seconds": validation_seconds,
                       "attempt_seconds": round(time.perf_counter() - attempt_start, 2)},
    )
    print_run_summary(run_summary)
    write_run_summary(run_summary, VERIFICATION_OUTPUT_DIR / "latest",
                      VERIFICATION_OUTPUT_DIR / "runtime_history.csv",
                      run=RUN_DIR.name, attempt=attempt, translation=TRANSLATION_MODE,
                      last_translation_path=LAST_TRANSLATION_TOKENS)
    print(f"Verification output written to {report_path.relative_to(REPO_ROOT)}")
    progress = attempt_progress(flat_results)
    if best is None or improved(progress, best["progress"]):
        best = {"attempt": attempt, "failure_count": failure_count, "dir": attempt_dir,
                "progress": progress, "issue_report": issue_report, "all_results": all_results}
        stalled = 0
    else:
        stalled += 1

    if decision.action != "retry":
        break

    if best["attempt"] != attempt and not SKIP_TRANSLATION_FOR_TESTING:
        # this attempt was worse: go back to the best one's files, issues and
        # results, so the next diagnosis and translation build on those
        restore_attempt(best["dir"])
        issue_report, all_results = best["issue_report"], best["all_results"]
        print(f"Attempt {attempt} didn't beat attempt {best['attempt']}; retrying from attempt {best['attempt']}.")
    print(f"Retrying with feedback on {len(issue_report)} stage(s): {list(issue_report)}")
    attempt += 1

best_attempt, best_failure_count, best_dir = best["attempt"], best["failure_count"], best["dir"]
if last_attempt > 1:
    print(run_usage.format_summary(f"TOKEN USAGE: whole run ({last_attempt} attempts)"))
print(f"\nBest attempt: {best_attempt} of {last_attempt}, with {best_failure_count} failed check(s). "
      f"Snapshots of every attempt are in {RUN_DIR.relative_to(REPO_ROOT)}")
print(f"Total pipeline run time: {time.perf_counter() - run_start:.1f}s")
# a later attempt can be worse than an earlier one; leave translated_files/ at the best
if best_attempt != last_attempt and not SKIP_TRANSLATION_FOR_TESTING:
    restore_attempt(best_dir)
    print(f"Restored attempt {best_attempt}'s translated files into {TRANSLATED_DIR.relative_to(REPO_ROOT)}")