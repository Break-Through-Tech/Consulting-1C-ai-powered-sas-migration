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

DIAGNOSIS_INSTRUCTION = """
You are an expert in both SAS and Python/pandas, debugging a SAS-to-Python
translation. You are given one SAS program, its Python translation, and the
problems found when the Python output was compared with the real SAS output
(mismatched values, missing columns, row-count differences, or crashes).

Find the most likely root cause of each problem and say how to fix it.
- Point at specific Python lines, variables or function calls, and at the SAS
  statement whose behavior differs (e.g. PROC MEANS uses the n-1 variance,
  SAS sorts missing values first, MERGE semantics, rounding, formats).
- Give concrete fixes, not general advice. Do not rewrite the whole file.
- Group problems that share one cause.
- If you are unsure about a cause, say so rather than guessing confidently.
- Be concise: a short bullet list, at most about 10 bullets.
Return Markdown bullets only.
""".strip()


def diagnosis_model() -> str:
    return os.getenv("DIAGNOSIS_MODEL") or MODEL


def _make_client():
    load_dotenv(TRANSLATION_DIR.parents[1] / ".env")
    if not os.getenv("GEMINI_API_KEY"):
        raise RuntimeError("GEMINI_API_KEY is missing; add it to the project .env file.")
    return genai.Client()


def diagnosis_prompt(
    output_filename: str,
    sas_source: str,
    python_code: str,
    issues: list[str],
    coverage_issues: list[str],
    shared_code: str | None = None,
) -> str:
    """The request for one file: its issues, its SAS source and its Python translation."""
    parts = [f"Diagnose the validation problems in {output_filename}.",
             "Problems found when its outputs were compared with the SAS output:\n"
             + _format_issues(issues, MAX_ISSUE_LINES)]
    if coverage_issues:
        parts.append("SAS outputs that no Python file produced at all (mention them only if "
                     "this file should have created them):\n"
                     + _format_issues(coverage_issues, MAX_ISSUE_LINES))
    parts.append(f"SAS source:\n```sas\n{sas_source}\n```")
    parts.append(f"Python translation:\n```python\n{python_code}\n```")
    if shared_code:
        parts.append("Shared macro functions this file calls (problems may come from here):\n"
                     f"```python\n{shared_code}\n```")
    return "\n\n".join(parts)


def diagnose(
    issue_report: dict[str, list[str]],
    sas_files_dir: Path = SAS_FILES_DIR,
    translated_dir: Path = OUTPUT_DIR,
    usage=None,
    client=None,
) -> dict[str, str]:
    """
    Return {translated filename: diagnosis text} for every translated file in
    issue_report. Must run before the next translation overwrites
    translated_dir, since it reads the previous attempt's code from there.

    Coverage gaps ("__coverage__") belong to no single file, so they are given
    to every file's diagnosis as context but get no entry of their own. A file
    whose diagnosis call fails or returns nothing is left out, so the translator
    falls back to the raw issues for it.

    usage: optional reporting.token_usage.TokenUsageTracker for the API calls.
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
        if text:
            guidance[name] = text
    return guidance
