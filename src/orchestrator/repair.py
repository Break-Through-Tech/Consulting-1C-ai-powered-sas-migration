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


def progress_key(progress: dict[str, int]) -> tuple[int, int, int]:
    """
    Sort key for how good an attempt is: more passed checks first, then more
    outputs compared, then fewer failed checks. Counting failures alone hides
    progress: when a fix gets a crashed stage running, its outputs get compared
    for the first time and can add failures, even though the pipeline got further.
    """
    return (progress["passed"], progress["compared"], -progress["failed"])


def improved(progress: dict[str, int], previous: dict[str, int]) -> bool:
    """True if an attempt is better than `previous` by progress_key."""
    return progress_key(progress) > progress_key(previous)


def decide_next_action(
    result: dict,
    stage_name: str,
    attempt: int = 1,
    max_attempts: int = 2,
    translation_skipped: bool = False,
    previous_failure_count: int | None = None,
    previous_progress: dict[str, int] | None = None,
    stalled_attempts: int = 0,
    max_stalled: int = 1,
) -> RepairDecision:
    """
    Decide whether to continue, retry, or halt after an attempt.

    Retry only when another translation could plausibly do better:
    - continue if every check passed
    - halt if translation was skipped, since a retry would rerun identical files
    - halt if this attempt made no progress over previous_progress (see
      improved(); with only previous_failure_count, progress means fewer failed
      checks) and that makes max_stalled attempts in a row without progress.
      stalled_attempts is how many attempts in a row before this one made no
      progress. The pipeline passes the BEST attempt's progress and retries
      from that attempt, so a bad attempt can be retried instead of ending the run.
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
    elif (previous_progress is not None and not improved(attempt_progress(result), previous_progress)
          and stalled_attempts + 1 >= max_stalled):
        progress = attempt_progress(result)
        decision = RepairDecision(
            "halt",
            f"{stage_name}: no progress over the best attempt ({progress['failed']} failed, "
            f"{progress['passed']} passed, {progress['compared']} outputs compared vs "
            f"{previous_progress['failed']}/{previous_progress['passed']}/{previous_progress['compared']}), "
            f"{stalled_attempts + 1} attempt(s) in a row ({list(failed)}). "
            f"Stopping since retranslating isn't helping.",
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