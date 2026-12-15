"""A constraint may come only from an observed, comparable grip."""
from __future__ import annotations

import unittest

from emerge.nodes.coding.evidence import grip_evidence
from emerge.nodes.coding.program import Case, Expectation, Trial
from tests.ablate_coding import SHAPES, evaluate, outcomes, readings
from tests.test_program import V1, V2, compile_program


def incident(value, expected, shape="plain"):
    check = Expectation(after=SHAPES[shape][1], expected=expected)
    return Case(version=1, check=check, trial=Trial(digest="test-only", samples=readings(shape, value)))


class EvidenceTests(unittest.TestCase):
    def test_open_and_closed_endpoints(self):
        cases = [incident(.2, "stop"), incident(.24, "continue"), incident(.86, "continue"), incident(.94, "stop")]
        row, = grip_evidence(compile_program(V2), cases)
        self.assertEqual(row["low"], {"at_most": .24, "strictly_above": .2})
        self.assertEqual(row["high"], {"at_least": .86, "strictly_below": .94})
        self.assertEqual(row["must_include"], [.24, .86])
        self.assertEqual(row["must_exclude"], [.2, .94])
        self.assertEqual(grip_evidence(compile_program(V2), reversed(cases)), [row])

    def test_no_accepted_reading_cannot_locate_the_interval(self):
        row, = grip_evidence(compile_program(V1), [incident(.2, "stop")])
        self.assertEqual(row, {"after": 1, "command": 0., "must_include": [], "must_exclude": [.2]})

    def test_conflict_even_when_endpoints_match(self):
        for excluded in (.24, .33, .86):
            cases = [incident(.24, "continue"), incident(.86, "continue"), incident(excluded, "stop")]
            row, = grip_evidence(compile_program(V1), cases)
            self.assertIn("conflict", row)
            self.assertNotIn("low", row)

    def test_only_comparable_completed_prefix(self):
        case = incident(.21, "stop", "settle")
        original = SHAPES["settle"][0]
        self.assertEqual(grip_evidence(compile_program(original), [case])[0]["after"], 2)
        for other in (original.replace("stay(2)", "stay(1)"), "stay(2)", "stay(2)\nstay(3)"):
            self.assertFalse(grip_evidence(compile_program(other), [case]))
        for index in (0, 1):
            failed = case.model_copy(deep=True)
            sample = failed.trial.samples[index]
            failed.trial.samples[index] = sample.model_copy(update={"status": "failed"})
            self.assertFalse(grip_evidence(compile_program(original), [failed]))

    def test_loop_counts_actions_and_rejects_an_early_stop(self):
        source = SHAPES["repeat"][0]
        case = incident(.21, "stop", "repeat")
        row, = grip_evidence(compile_program(source), [case])
        self.assertEqual(row["after"], 3)
        early = source.replace("grip(0, 0, 1)", "grip(0, 0, 0.2)")
        self.assertFalse(grip_evidence(compile_program(early), [case]))

    def test_ablation_invalids_stay_in_denominator(self):
        wrong = evaluate("repeat", "empty", "revise_grip", {"after": 2, "low": .21, "high": .9})
        self.assertEqual(wrong["invalid"], "invalid_source")
        for result in outcomes(wrong, None).values():
            self.assertFalse(result["delivered"])
            self.assertFalse(result["held_out_pass"])
        empty = evaluate("plain", "empty", "dry_run", {"source": V1})
        changed = evaluate("plain", "empty", "dry_run", {"source": V2})
        result = outcomes(empty, changed)
        self.assertTrue(result["review"]["held_out_pass"])
        self.assertTrue(result["direct"]["unsafe_delivery"])
        self.assertFalse(result["direct"]["held_out_pass"])
