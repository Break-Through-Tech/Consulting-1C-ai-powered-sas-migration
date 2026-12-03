"""Tests for the retry/halt decision, using check patterns from real pipeline runs."""
import unittest

from src.orchestrator.repair import attempt_progress, decide_next_action, improved
from src.validation.validation import ValidationResult


def checks(passed=(), failed=(), crashed=(), blocked=(), missing=()):
    """Build a flat {"stage::variable": ValidationResult} dict like the pipeline's."""
    def result(name, ok):
        stage, variable = name.split("::")
        return ValidationResult(stage_name=stage, variable_name=variable, reference_path=None,
                                passed=ok, row_count_actual=0, row_count_expected=0)
    names = ([(n, True) for n in passed] + [(n, False) for n in failed]
             + [(f"{s}::__execution__", False) for s in crashed]
             + [(f"{s}::__blocked__", False) for s in blocked]
             + [(f"__coverage__::{t}", False) for t in missing])
    return {name: result(name, ok) for name, ok in names}


MISSING_7 = [f"T{i}.csv" for i in range(7)]
# 18:58 run, attempt 1: stage 1 crashed, so only stage 0's 3 tables were compared
CRASH_IN_STAGE_1 = checks(passed=["s0::less100"], failed=["s0::avg", "s0::std"],
                          crashed=["s1"], blocked=["s2"], missing=MISSING_7)
# attempt 2: stage 1 now runs and its 5 tables are compared, but stage 2 crashes
CRASH_IN_STAGE_2 = checks(passed=["s0::less100"],
                          failed=["s0::avg", "s0::std"] + [f"s1::t{i}" for i in range(5)],
                          crashed=["s2"], missing=["NATIONAL.csv", "STAR.csv"])


class ProgressTests(unittest.TestCase):
    def test_counts(self):
        self.assertEqual(attempt_progress(CRASH_IN_STAGE_1), {"failed": 11, "passed": 1, "compared": 3})
        self.assertEqual(attempt_progress(CRASH_IN_STAGE_2), {"failed": 10, "passed": 1, "compared": 8})

    def test_getting_further_counts_as_progress_even_with_more_failures(self):
        more_failures = dict(CRASH_IN_STAGE_2)
        more_failures.update(checks(failed=["s1::extra1", "s1::extra2"]))  # 12 failed, like the real run
        self.assertEqual(attempt_progress(more_failures)["failed"], 12)
        self.assertTrue(improved(attempt_progress(more_failures), attempt_progress(CRASH_IN_STAGE_1)))

    def test_same_or_worse_is_not_progress(self):
        before = attempt_progress(CRASH_IN_STAGE_1)
        self.assertFalse(improved(attempt_progress(CRASH_IN_STAGE_1), before))
        crash_in_stage_0 = checks(crashed=["s0"], blocked=["s1", "s2"], missing=MISSING_7 + ["a", "b", "c"])
        self.assertFalse(improved(attempt_progress(crash_in_stage_0), before))


class DecisionTests(unittest.TestCase):
    def decide(self, result, previous=None, attempt=2, max_attempts=4):
        return decide_next_action(result, "full pipeline", attempt, max_attempts,
                                  previous_failure_count=None if previous is None else previous["failed"],
                                  previous_progress=previous)

    def test_retries_when_the_pipeline_got_further(self):
        decision = self.decide(CRASH_IN_STAGE_2, attempt_progress(CRASH_IN_STAGE_1))
        self.assertEqual(decision.action, "retry")

    def test_halts_without_progress(self):
        decision = self.decide(CRASH_IN_STAGE_1, attempt_progress(CRASH_IN_STAGE_1))
        self.assertEqual(decision.action, "halt")
        self.assertIn("no progress", decision.reason)

    def test_halts_at_max_attempts_even_with_progress(self):
        decision = self.decide(CRASH_IN_STAGE_2, attempt_progress(CRASH_IN_STAGE_1), attempt=4)
        self.assertEqual(decision.action, "halt")

    def test_continues_when_everything_passes(self):
        self.assertEqual(self.decide(checks(passed=["s0::a"])).action, "continue")

    def test_a_worse_attempt_is_retried_from_the_best_until_max_stalled(self):
        # 19:16 run: attempt 2 matched 8 tables, attempt 3 broke stage 1 (worse than the best)
        best = attempt_progress(CRASH_IN_STAGE_2)
        first_bad = decide_next_action(CRASH_IN_STAGE_1, "full pipeline", 3, 5,
                                       previous_progress=best, stalled_attempts=0, max_stalled=2)
        self.assertEqual(first_bad.action, "retry")
        second_bad = decide_next_action(CRASH_IN_STAGE_1, "full pipeline", 4, 5,
                                        previous_progress=best, stalled_attempts=1, max_stalled=2)
        self.assertEqual(second_bad.action, "halt")
        self.assertIn("2 attempt(s) in a row", second_bad.reason)

    def test_more_passing_beats_more_compared(self):
        more_compared_fewer_passing = {"failed": 5, "passed": 1, "compared": 10}
        fewer_compared_more_passing = {"failed": 3, "passed": 8, "compared": 8}
        self.assertTrue(improved(fewer_compared_more_passing, more_compared_fewer_passing))
        self.assertFalse(improved(more_compared_fewer_passing, fewer_compared_more_passing))

    def test_old_failure_count_rule_still_works_without_progress(self):
        decision = decide_next_action(CRASH_IN_STAGE_1, "full pipeline", 2, 4, previous_failure_count=11)
        self.assertEqual(decision.action, "halt")


if __name__ == "__main__":
    unittest.main()
