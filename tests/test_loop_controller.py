"""The internal loop advances only on results of the step it dispatched."""

import unittest
from dataclasses import replace

import support

support.stub_boto3()
from devjobs import loop_controller as loop  # noqa: E402


class LoopTest(unittest.TestCase):
    job = {"id": "first1", "repo": "r", "max_rounds": 2}

    def test_development_transitions(self):
        for verdict, limit, stop, action, phase in (
            ("approve", 1, False, "final_check", "approved"),
            ("approve", 2, True, "final_check", "approved"),
            ("changes", 1, False, "finish", "exhausted"),
            ("changes", 2, True, "finish", "stopped"),
            ("changes", 2, False, "fix", "approved"),
        ):
            with self.subTest(verdict=verdict, limit=limit, stop=stop):
                state = loop.start(self.job)
                self.assertEqual((state.loop_id, state.active_job, state.action), ("first1", "first1", "dev"))
                state = state.complete(state.step, head="a")
                self.assertEqual((state.action, state.step.round), ("review", 1))
                state = state.complete(state.step, head="a", verdict=verdict)
                state = state.refresh(dict(self.job, review_rounds=limit, stop_after_round=stop))
                self.assertEqual((state.action, state.completed), (action, 1))
                if action == "fix":
                    state = state.complete(state.step, head="b")
                    self.assertEqual((state.head, state.reviewed_head, state.step.round), ("b", "a", 2))
                    state = state.complete(state.step, head="b", verdict="approve")
                if state.action == "final_check":
                    state = state.complete(state.step)
                self.assertEqual((state.action, state.end("done").phase), ("finish", phase))

    def test_final_sync_replaces_the_verdict_without_spending_another_round(self):
        state = loop.start(self.job)
        state = state.complete(state.step, head="a")
        state = state.complete(state.step, head="a", verdict="approve")
        merged = state.synced("b")
        self.assertEqual((merged.action, merged.step.round, merged.reviewed_head), ("merge_review", 1, "a"))
        with self.assertRaises(ValueError):
            merged.complete(state.step)
        for verdict in ("approve", "changes"):
            with self.subTest(verdict=verdict):
                result = merged.complete(merged.step, head="b", verdict=verdict)
                self.assertEqual((result.action, result.completed, result.head, result.reviewed_head, result.verdict),
                                 ("finish", 1, "b", "b", verdict))
                with self.assertRaises(ValueError):
                    result.complete(merged.step, head="b", verdict=verdict)

    def test_continuation_entry_and_isolated_modes(self):
        for extra, first, verified, action in (
            ({}, "continue", "a", "fix"),
            ({}, "continue", None, "review"),
            ({}, "continue", "older", "review"),
            ({"continuation_of": "first1"}, "resume", "a", "review"),
            ({"review_only": True}, "review_only", None, None),
            ({"sync": True}, "sync", None, None),
        ):
            with self.subTest(extra=extra, verified=verified):
                state = loop.start(dict(self.job, continues={"pr": 7}, **extra))
                self.assertEqual(state.action, first)
                if action:
                    state = state.complete(state.step, head="a", verified_head=verified)
                    self.assertEqual((state.action, state.completed), (action, 0))

    def test_wrong_step_head_or_repeat_cannot_advance(self):
        state = loop.start(self.job)
        state = state.complete(state.step, head="a")
        first = state.step
        for change in ({"job_id": "other1"}, {"action": "fix"}, {"round": 2}, {"head": "old"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                state.complete(replace(first, **change), head="a", verdict="changes")
        with self.assertRaises(ValueError):
            state.complete(first, head="b", verdict="changes")
        self.assertEqual((state.completed, state.action), (0, "review"))
        state = state.complete(first, head="a", verdict="changes")
        with self.assertRaises(ValueError):
            state.complete(first, head="a", verdict="changes")
        fix = state.step
        state = state.complete(fix, head="a")  # description-only fix
        for stale in (first, fix):
            with self.assertRaises(ValueError):
                state.complete(stale, head="a", verdict="changes")
        self.assertEqual((state.completed, state.action), (1, "review"))

    def test_controls_and_terminal_outcomes(self):
        for request, expected in ((1, ("review_rounds", 3)), (5, ("review_rounds", 5)),
                                  ("after-round", ("stop_after_round", True)),
                                  ("stop", ("cancel", None)), ("now", ("cancel", None))):
            with self.subTest(request=request):
                self.assertEqual(loop.control(dict(self.job, completed_rounds=2), request), expected)
        state = loop.start(self.job)
        for outcome, status in (("failed", "failed"), ("cancelled", "cancelled"), ("needs_attention", "done")):
            ended = state.end(outcome)
            self.assertEqual((ended.phase, ended.status, ended.action), (outcome, status, "finish"))
        waiting = state.end("waiting", child="child1")
        self.assertEqual((waiting.loop_id, waiting.active_job, waiting.action), ("first1", "child1", "finish"))

    def test_lineage_requires_a_unique_development_pr_or_a_matching_handoff(self):
        prior = dict(self.job, finished="then", pr_number=7, branch="agent/work")
        job = dict(self.job, id="second", continues={"branch": "agent/work"}, branch="agent/work", pr_number=7)
        for other in ({"repo": "s"}, {"pr_number": 8}, {"review_only": True}, {"sync": True},
                      {"finished": None}, {"pr_number": None}):
            with self.subTest(other=other):
                self.assertEqual(loop.lineage(job, [dict(prior, **other)]), "second")
        self.assertEqual(loop.lineage(job, [prior, dict(prior, id="third3")]), "second")
        self.assertEqual(loop.lineage(job, [prior, dict(prior, id="third3", sync=True)]), "first1")
        self.assertEqual(loop.lineage(dict(job, review_only=True), [prior]), "second")
        child = dict(job, continuation_of="first1", origin_trace_id="trace", pr_number=None)
        parent = dict(prior, pr_number=None, continuation_id="second", trace_id="trace")
        self.assertEqual(loop.lineage(child, [parent]), "first1")
        self.assertEqual(loop.lineage(child, [dict(parent, continuation_id="other1")]), "second")
        self.assertEqual(loop.lineage(child, [dict(parent, trace_id="other")]), "second")
