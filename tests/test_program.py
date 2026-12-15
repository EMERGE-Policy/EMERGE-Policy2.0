"""Contract checks for the bounded program compiler and the evidence a revision can use."""

from __future__ import annotations

import unittest

from pydantic import ValidationError

from emerge.exceptions import ToolError
from emerge.nodes.coding.program import (
    Expectation, Program, Reading, Request, Sample, Step, Trial, change_grip_check, compile_steps, replay,
)

POSE = (0.2, 0.0, 0.3, 1.0, 0.0, 0.0, 0.0)
REQUEST = Request(name="pickup", body="left", arm="left_arm", goal="test only", poses={"lift": POSE})
ACTIONS = {"set_gripper", "move_ee", "stay"}
V1 = 'grip(0, 0, 1)\nmove("lift", 1, 5)'
V2 = 'grip(0, 0.21, 0.9)\nmove("lift", 1, 5)'


def compile_program(source: str) -> tuple[Step, ...]:
    return compile_steps(source, REQUEST, ACTIONS)


def trial(opening: float) -> list[Sample]:
    """Synthetic readings, not a robot demonstration."""
    return [Sample(action=step.action, action_id=str(i), status="completed", result="done",
                   after=Reading(tick=i, ee_pose=POSE, gripper=opening))
            for i, step in enumerate(compile_program(V1), 1)]


class ProgramTests(unittest.TestCase):
    def test_only_bounded_actions(self) -> None:
        for source in ("", "import os", "pass", "while True: stay(1)", "stay(True)", "stay(1+1)",
                       "stay(1.5)", "stay(0)", "stay(11)", "grip(0.2,0.9,0.7)", "grip(1e999,0,1)",
                       "move('absent',1,2)", "move('lift',1,90)", "grip(2,0,1)", "grip(-1,0,1)",
                       "x.stay(1)", "stay(steps=1)", "exec('stay(1)')", "stay(1)\n" * 9, "#" * 4097,
                       "for _ in range(4): stay(1)", "for _ in range(1):\n for _ in range(2): stay(1)"):
            with self.subTest(source=source[:50]), self.assertRaises(ToolError):
                compile_program(source)
        self.assertEqual(len(compile_program("for _ in range(3): stay(1)")), 3)
        with self.assertRaises(ToolError):
            compile_steps(V1, REQUEST, {"set_gripper"})

    def test_invalid_request(self) -> None:
        for change in ({"name": "../outside"}, {"poses": {"lift": [0] * 7}}, {"unknown": 1},
                       {"poses": {"lift": [float("nan"), *POSE[1:]]}}):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                Request.model_validate(REQUEST.model_dump() | change)

    def test_preview_has_no_future(self) -> None:
        result = replay(compile_program(V2), [])
        self.assertEqual((result.matched, result.decision), (0, "unobserved"))

    def test_local_correction_cannot_change_the_action_or_other_checks(self) -> None:
        source = 'for _ in range(2):\n grip(0.1,0,1)\n stay(1)\nmove("lift",1,5)'
        fixed = change_grip_check(source, REQUEST, 3, 0.21, 0.9)
        old, new = compile_program(source), compile_program(fixed)
        self.assertEqual([step.action for step in old], [step.action for step in new])
        self.assertEqual([i for i, pair in enumerate(zip(old, new), 1) if pair[0] != pair[1]], [3])
        self.assertEqual(new[2].limits, (0.21, 0.9))
        for args in [(0, 0., 1.), (2, 0., 1.), (5, 0., 1.), (1, .5, .4), (1, float("nan"), 1.)]:
            with self.assertRaises(ToolError):
                change_grip_check(source, REQUEST, *args)

    def test_empty_and_nominal_must_both_pass(self) -> None:
        self.assertEqual(replay(compile_program(V1), trial(0.185)).decision, "finished")
        for opening in (0.0, 0.185, 0.2, 0.209, 0.91, 1.0):
            result = replay(compile_program(V2), trial(opening))
            self.assertEqual((result.matched, result.decision), (1, "stop"))
        for opening in (0.21, 0.3, 0.5, 0.9):
            self.assertEqual(replay(compile_program(V2), trial(opening)).decision, "finished")

    def test_no_future_after_a_changed_command(self) -> None:
        result = replay(compile_program("grip(0.1,0,1)\nstay(1)"), trial(0.185))
        self.assertEqual((result.matched, result.decision), (0, "changed_action"))
        result = replay(compile_program("grip(0,0,1)\nstay(1)"), trial(0.185))
        self.assertEqual((result.matched, result.decision), (1, "changed_action"))

    def test_no_extrapolation_after_short_trace(self) -> None:
        result = replay(compile_program(V2), trial(0.3)[:1])
        self.assertEqual((result.matched, result.decision), (1, "unobserved"))

    def test_failed_action_overrides_passed_measurement(self) -> None:
        samples = trial(0.4)
        samples[0] = samples[0].model_copy(update={"status": "failed", "result": "Failed: blocked"})
        result = replay(compile_program(V2), samples)
        self.assertEqual((result.matched, result.decision), (1, "action_failed"))

    def test_an_earlier_change_is_not_evidence_of_a_fix(self) -> None:
        check = Expectation(after=1, expected="stop")
        self.assertEqual(replay(compile_program(V1), trial(0.185)).evaluate(check), "missed")
        self.assertEqual(replay(compile_program(V2), trial(0.185)).evaluate(check), "met")
        self.assertEqual(replay(compile_program("stay(1)"), trial(0.185)).evaluate(check), "inconclusive")
        self.assertEqual(replay(compile_program(V2), trial(0.185)).evaluate(
            Expectation(after=2, expected="stop")), "missed")

    def test_continue_means_another_command_is_planned(self) -> None:
        check = Expectation(after=1, expected="continue")
        self.assertEqual(replay(compile_program("grip(0,0,1)"), trial(0.4)).evaluate(check), "missed")
        self.assertEqual(replay(compile_program(V2), trial(0.4)[:1]).evaluate(check), "met")
        self.assertEqual(replay(compile_program(V2), trial(0.185)).evaluate(check), "missed")
        changed = compile_program("grip(0,0,1)\nstay(1)")
        self.assertEqual(replay(changed, trial(0.4)).evaluate(check), "inconclusive")

    def test_reject_corrupted_or_impossible_trial(self) -> None:
        before = Reading(tick=0, gripper=1, ee_pose=POSE)
        program = Program(request=REQUEST, version=1, recipient="operator", run="r", request_seq=1,
                          before=before, source=V1)
        first, second = trial(0.185)
        check = Expectation(after=1, expected="stop")
        evidence = Trial(digest=program.digest, samples=[first, second])
        evidence.validate_for(program, check)
        for samples in ([second], [first, second, first],
                        [first, second.model_copy(update={"action_id": first.action_id})],
                        [first, second.model_copy(update={"after": first.after})],
                        [first.model_copy(update={"status": "failed"}), second]):
            with self.subTest(samples=samples), self.assertRaises(ToolError):
                Trial(digest=program.digest, samples=samples).validate_for(program, check)
        with self.assertRaises(ToolError):
            evidence.validate_for(program, Expectation(after=3, expected="stop"))
        with self.assertRaises(ToolError):
            evidence.validate_for(program.model_copy(update={"source": V2}), check)
        guarded = program.model_copy(update={"source": V2})
        with self.assertRaises(ToolError):
            Trial(digest=guarded.digest, samples=[first, second]).validate_for(guarded, check)
        Trial(digest=guarded.digest, samples=[first]).validate_for(guarded, check)

    def test_quaternion_sign_and_pose_error(self) -> None:
        move = compile_program(V2)[1]
        for pose, rejected in [((0.2, 0, 0.3, -1, 0, 0, 0), False), ((0.22, 0, 0.3, 1, 0, 0, 0), True),
                               ((0.2, 0, 0.3, 0, 0, 0, 1), True), ((0.2, 0, 0.3, 0, 0, 0, 0), True)]:
            reading = Reading(tick=3, gripper=0.3, ee_pose=pose)
            self.assertEqual(move.rejection(reading) is not None, rejected)


if __name__ == "__main__":
    unittest.main()
