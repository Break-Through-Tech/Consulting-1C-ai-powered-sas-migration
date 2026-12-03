from dataclasses import dataclass


@dataclass
class RepairDecision:
    action: str  # "continue", "retry", or "halt"
    reason: str


# checks that stand for "no output to compare", not a comparison against SAS
NOT_COMPARED = ("__execution__", "__blocked__")


def attempt_progress(result: dict) -> dict[str, int]:
    """
    Count an attempt's checks, keyed "stage::variable" as in the pipeline:
    failed checks, passed checks, and outputs actually compared against SAS
    (not crash, blocked-stage or missing-output placeholders).
    """
    compared = sum(
        1 for name in result
        if not name.startswith("__coverage__::") and name.split("::")[-1] not in NOT_COMPARED
    )
    return {
        "failed": sum(not r.passed for r in result.values()),
        "passed": sum(r.passed for r in result.values()),
        "compared": compared,
    }


def improved(progress: dict[str, int], previous: dict[str, int]) -> bool:
    """
    True if an attempt made any progress over the previous one: fewer failed
    checks, more passed checks, or more outputs compared. Counting failures
    alone hides progress: when a fix gets a crashed stage running, its outputs
    get compared for the first time and can add failures, even though the
    pipeline got further.
    """
    return (progress["failed"] < previous["failed"]
            or progress["passed"] > previous["passed"]
            or progress["compared"] > previous["compared"])


def decide_next_action(
    result: dict,
    stage_name: str,
    attempt: int = 1,
    max_attempts: int = 2,
    translation_skipped: bool = False,
    previous_failure_count: int | None = None,
    previous_progress: dict[str, int] | None = None,
) -> RepairDecision:
    """
    Decide whether to continue, retry, or halt after an attempt.

    Retry only when another translation could plausibly do better:
    - continue if every check passed
    - halt if translation was skipped, since a retry would rerun identical files
    - halt if this attempt made no progress over the last one (see improved();
      with only previous_failure_count, progress means fewer failed checks)
    - halt once max_attempts is reached
    - otherwise retry (the orchestrator passes the issue report as feedback)

    Crashed stages arrive here as failed "__execution__" results, so they
    count as failures like any other check.
    """
    if not result:
        decision = RepairDecision("halt", f"{stage_name}: no validations were run (no matched outputs).")
        print(decision.reason)
        return decision

    failed = {name: r for name, r in result.items() if not r.passed}

    if not failed:
        decision = RepairDecision("continue", f"{stage_name}: all {len(result)} check(s) passed.")
        print(decision.reason)
        return decision

    if translation_skipped:
        decision = RepairDecision(
            "halt",
            f"{stage_name}: {len(failed)} check(s) failed ({list(failed)}). "
            f"Not retrying: translation is skipped, so a retry would rerun the same files.",
        )
    elif previous_progress is not None and not improved(attempt_progress(result), previous_progress):
        progress = attempt_progress(result)
        decision = RepairDecision(
            "halt",
            f"{stage_name}: no progress over the previous attempt ({progress['failed']} failed, "
            f"{progress['passed']} passed, {progress['compared']} outputs compared vs "
            f"{previous_progress['failed']}/{previous_progress['passed']}/{previous_progress['compared']}) "
            f"({list(failed)}). Stopping since retranslating isn't helping.",
        )
    elif previous_progress is None and previous_failure_count is not None and len(failed) >= previous_failure_count:
        decision = RepairDecision(
            "halt",
            f"{stage_name}: {len(failed)} check(s) failed, no better than the previous attempt's "
            f"{previous_failure_count} ({list(failed)}). Stopping since retranslating isn't helping.",
        )
    elif attempt < max_attempts:
        decision = RepairDecision(
            "retry",
            f"{stage_name}: {len(failed)} check(s) failed ({list(failed)}). "
            f"Retrying (attempt {attempt}/{max_attempts}).",
        )
    else:
        decision = RepairDecision(
            "halt",
            f"{stage_name}: {len(failed)} check(s) still failing after {attempt} attempt(s) "
            f"({list(failed)}). Stopping rather than retrying indefinitely.",
        )

    print(decision.reason)
    return decision