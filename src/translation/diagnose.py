"""
LLM-assisted diagnosis of validation failures, run between validation and a
retranslation.

The issue report from orchestrator.pipeline.build_issue_report is mechanical
("column X mismatched in N rows", tracebacks). For each translated file with
issues, this asks a model to read the SAS source, the previous Python
translation, and those issues, and to explain the likely root causes and the
concrete fixes. The result is passed to translate_sas_files(guidance=...),
which shows it to the translator *after* the raw issues, so the raw issues stay
the ground truth and a wrong diagnosis can't hide them.

    guidance = diagnose(issue_report, usage=usage)
    translate_sas_files(feedback=issue_report, guidance=guidance, usage=usage)

Set DIAGNOSIS_MODEL in .env to use a different (e.g. stronger) model than the
translator; it defaults to the translator's model.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import types

from .translation import (
    MODEL,
    OUTPUT_DIR,
    SAS_FILES_DIR,
    TRANSLATION_DIR,
    _format_issues,
    read_sas_source,
    sas_file_sort_key,
    strip_generated_code,
)

COVERAGE_KEY = "__coverage__"
MAX_ISSUE_LINES = 60
# example mismatches shown to the diagnosis model, per failing table
MAX_DETAIL_COLUMNS = 8
MAX_DETAIL_SAMPLES = 5

DIAGNOSIS_INSTRUCTION = """
You are an expert in both SAS and Python/pandas, debugging a SAS-to-Python
translation. You are given one SAS program, its Python translation, and the
problems found when the Python output was compared with the real SAS output
(mismatched values, missing columns, row-count differences, or crashes).

How the Python files are run and checked (do not suggest changing this):
- Each file is a module that runs top to bottom when loaded. A later stage
  first loads the stage before it and reuses its module-level names; the shared
  macro functions (Star_Macros.py) are loaded the same way.
- Outputs are found by VARIABLE NAME, not by files: after a stage runs, every
  module-level pandas DataFrame whose name matches a SAS dataset name
  (case-insensitively, without the library prefix) is compared with that SAS
  output. "No Python output matched X.csv" means no module-level DataFrame
  variable named X exists. Writing CSV files never helps; the fix is to assign
  the DataFrame to a module-level variable with that name.
- globals()[...] inside a macro function sets a name in Star_Macros.py's
  module, not in the calling stage. Macro functions must return their result
  and the calling stage must assign it, e.g. Outcome_mortality = grp_score(...).

Find the most likely root cause of each problem and say how to fix it.
- Point at specific Python lines, variables or function calls, and at the SAS
  statement whose behavior differs (e.g. PROC MEANS uses the n-1 variance,
  SAS sorts missing values first, MERGE semantics, rounding, formats).
- A problem seen in this file is often caused by a shared macro function.
  Put each fix under the file where the code must change.
- Give concrete fixes, not general advice. Do not rewrite the whole file.
- Group problems that share one cause.
- If you are unsure about a cause, say so rather than guessing confidently.
- Be concise: at most about 10 bullets in total.

Return Markdown only, in this format (omit a section that has no fixes):
## Fixes in this file
- ...
## Fixes in Star_Macros.py
- ...
""".strip()

MACROS_HEADING = re.compile(r"^#{1,6}\s*Fixes in (.+?)\s*:?\s*$", re.MULTILINE)


def diagnosis_model() -> str:
    return os.getenv("DIAGNOSIS_MODEL") or MODEL


def _make_client():
    load_dotenv(TRANSLATION_DIR.parents[1] / ".env")
    if not os.getenv("GEMINI_API_KEY"):
        raise RuntimeError("GEMINI_API_KEY is missing; add it to the project .env file.")
    return genai.Client()


def split_by_file(text: str, output_filename: str, macros_filename: str | None) -> dict[str, str]:
    """
    Split a diagnosis into {file: fixes} using its "## Fixes in <file>" headings.
    A section for the macros file goes to macros_filename; everything else
    (including text with no headings) goes to output_filename.
    """
    sections: dict[str, list[str]] = {}
    matches = list(MACROS_HEADING.finditer(text))
    if matches and text[:matches[0].start()].strip():
        sections.setdefault(output_filename, []).append(text[:matches[0].start()].strip())
    if not matches:
        return {output_filename: text.strip()} if text.strip() else {}
    for i, match in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[match.end():end].strip()
        if not body:
            continue
        target = output_filename
        if macros_filename and "macro" in match.group(1).casefold():
            target = macros_filename
        sections.setdefault(target, []).append(body)
    return {name: "\n".join(parts) for name, parts in sections.items()}


def _short(value) -> str:
    text = "missing" if value is None else repr(value)
    return text if len(text) <= 60 else text[:57] + "..."


def mismatch_details(stage_results: dict | None, issues: list[str]) -> list[str]:
    """
    Example mismatched values (Python vs SAS) for the failing tables of one
    stage, taken from the ValidationResults' per-column samples. The issue
    report only gives counts ("Star: 110 mismatches"); actual values let the
    model see patterns, e.g. every star off by one, or labels in a different
    case. Only tables reported under this stage in `issues` are included, so a
    table blamed on an earlier stage isn't repeated here.
    """
    if not stage_results:
        return []
    lines = []
    for variable_name, result in stage_results.items():
        if getattr(result, "passed", True) or f"[FAIL] {result.stage_name} :: {variable_name}" not in issues:
            continue
        failing = [(name, c) for name, c in (result.column_comparisons or {}).items()
                   if not c.get("passed", True) and c.get("samples")]
        if not failing:
            continue
        lines.append(f"{variable_name}:")
        for name, comparison in failing[:MAX_DETAIL_COLUMNS]:
            examples = "; ".join(
                f"{result.key_column or 'row'} {sample.get('key')}: "
                f"Python {_short(sample.get('actual'))} vs SAS {_short(sample.get('expected'))}"
                for sample in comparison["samples"][:MAX_DETAIL_SAMPLES]
            )
            lines.append(f"  {name} ({comparison.get('mismatch_count')} mismatches): {examples}")
        if len(failing) > MAX_DETAIL_COLUMNS:
            lines.append(f"  ... and {len(failing) - MAX_DETAIL_COLUMNS} more column(s) with differences")
    return lines


def diagnosis_prompt(
    output_filename: str,
    sas_source: str,
    python_code: str,
    issues: list[str],
    coverage_issues: list[str],
    shared_code: str | None = None,
    shared_sas: str | None = None,
    details: list[str] | None = None,
) -> str:
    """The request for one file: its issues, its SAS source and its Python translation."""
    parts = [f"Diagnose the validation problems in {output_filename}.",
             "Problems found when its outputs were compared with the SAS output:\n"
             + _format_issues(issues, MAX_ISSUE_LINES)]
    if details:
        parts.append("Example mismatched values (Python output vs SAS output); look for a "
                     "pattern in them:\n" + "\n".join(details))
    if coverage_issues:
        parts.append("SAS outputs that no Python file produced at all (mention them only if "
                     "this file should have created them):\n"
                     + _format_issues(coverage_issues, MAX_ISSUE_LINES))
    parts.append(f"SAS source:\n```sas\n{sas_source}\n```")
    parts.append(f"Python translation:\n```python\n{python_code}\n```")
    if shared_sas:
        parts.append(f"SAS source of the shared macros (Star_Macros.sas):\n```sas\n{shared_sas}\n```")
    if shared_code:
        parts.append("Python translation of the shared macros (Star_Macros.py), which this file "
                     f"calls (problems may come from here):\n```python\n{shared_code}\n```")
    return "\n\n".join(parts)


def diagnose(
    issue_report: dict[str, list[str]],
    sas_files_dir: Path = SAS_FILES_DIR,
    translated_dir: Path = OUTPUT_DIR,
    usage=None,
    client=None,
    results: dict[str, dict] | None = None,
) -> dict[str, str]:
    """
    Return {translated filename: diagnosis text} for every translated file in
    issue_report. Must run before the next translation overwrites
    translated_dir, since it reads the previous attempt's code from there.

    Coverage gaps ("__coverage__") belong to no single file, so they are given
    to every file's diagnosis as context but get no entry of their own. Fixes
    the model places in the shared macros are routed to Star_Macros.py's entry,
    even though the problem showed up in a stage file. A file whose diagnosis
    call fails or returns nothing is left out, so the translator falls back to
    the raw issues for it.

    usage: optional reporting.token_usage.TokenUsageTracker for the API calls.
    results: optional {stage: {variable: ValidationResult}} from the attempt
    that produced issue_report; used to show example mismatched values.
    """
    sas_files = sorted(sas_files_dir.glob("*.sas"), key=sas_file_sort_key)
    output_filenames = [f"{p.stem}.py" for p in sas_files]
    coverage_issues = issue_report.get(COVERAGE_KEY, [])

    def python_code(index: int) -> str | None:
        path = translated_dir / output_filenames[index - 1]
        if not path.exists():
            return None
        return strip_generated_code(path.read_text(encoding="utf-8"), index, output_filenames)

    # the first file is the shared macros (sas_file_sort_key puts them first)
    has_macros = bool(sas_files) and sas_files[0].name.casefold() == "star_macros.sas"
    shared_code = python_code(1) if has_macros else None
    shared_sas = read_sas_source(sas_files[0]) if has_macros else None
    macros_filename = output_filenames[0] if has_macros else None

    targets = [(i, name) for i, name in enumerate(output_filenames, start=1) if issue_report.get(name)]
    if not targets:
        return {}

    client = client or _make_client()
    model = diagnosis_model()
    config = types.GenerateContentConfig(system_instruction=DIAGNOSIS_INSTRUCTION, temperature=0.2)

    guidance = {}
    for index, name in targets:
        code = python_code(index)
        if code is None:
            print(f"    diagnose {name}: skipped, no previous translation to read")
            continue
        prompt = diagnosis_prompt(
            name, read_sas_source(sas_files[index - 1]), code, issue_report[name], coverage_issues,
            shared_code=shared_code if index != 1 else None,
            shared_sas=shared_sas if index != 1 else None,
            details=mismatch_details((results or {}).get(name), issue_report[name]),
        )
        label = f"diagnose {name}"
        start = time.perf_counter()
        try:
            response = client.models.generate_content(model=model, contents=prompt, config=config)
        except Exception as exc:  # a failed diagnosis shouldn't stop the retry
            print(f"    {label}: failed ({type(exc).__name__}: {exc}); using raw issues only")
            continue
        seconds = time.perf_counter() - start
        print(f"    {label}: {seconds:.1f}s")
        if usage is not None:
            usage.record(label, response, seconds=seconds)
        text = (getattr(response, "text", None) or "").strip()
        for target, fixes in split_by_file(text, name, macros_filename).items():
            if target != name:
                fixes = f"(from diagnosing problems seen in {name})\n{fixes}"
            guidance[target] = f"{guidance[target]}\n\n{fixes}" if target in guidance else fixes
    return guidance
