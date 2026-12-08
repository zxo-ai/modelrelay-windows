"""Relay of one task across ranked agents, without real processes."""

import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import dispatcher
from models import Endpoint


class AgentError(RuntimeError):
    def __init__(self, message, conversation_id=""):
        super().__init__(message)
        self.conversation_id = conversation_id


def agents(*ids):
    return [Endpoint(i, "Agent " + i, "Vendor", "CLI", available=True, can_execute=True, model="m-" + i) for i in ids]


class RelayTests(unittest.TestCase):
    def setUp(self):
        self.cancel = threading.Event()
        self.calls = []
        self.ticks = iter(range(0, 1000, 5))

    def clock(self):
        return next(self.ticks)

    def run_with(self, outcomes):
        def run(endpoint, text, cancel):
            self.calls.append((endpoint.id, text))
            outcome = outcomes[endpoint.id]
            if isinstance(outcome, Exception):
                raise outcome
            if outcome == "cancel":
                cancel.set()
                raise InterruptedError("cancelled")
            return outcome
        return run

    def test_first_agent_answers_and_nobody_else_is_called(self):
        answer, attempts, error = dispatcher.relay(agents("a", "b"), self.run_with({"a": "4", "b": "5"}),
                                                   "2+2", self.cancel, clock=self.clock)
        self.assertEqual((answer, error), ("4", None))
        self.assertEqual([(a.endpoint_id, a.state, a.seconds) for a in attempts], [("a", "已完成", 5)])
        self.assertEqual(self.calls, [("a", "2+2")])

    def test_failure_moves_to_the_next_agent_and_reports_each_outcome(self):
        seen, outcomes = [], []
        answer, attempts, error = dispatcher.relay(
            agents("a", "b", "c"), self.run_with({"a": AgentError("quota", "conv-1"), "b": "done", "c": "x"}),
            "task", self.cancel, on_attempt=lambda e, i: seen.append((e.id, i)),
            on_outcome=lambda a: outcomes.append((a.endpoint_id, a.state)), clock=self.clock)
        self.assertEqual(answer, "done")
        self.assertIsNone(error)
        self.assertEqual(seen, [("a", 0), ("b", 1)])
        self.assertEqual(outcomes, [("a", "失败"), ("b", "已完成")])
        self.assertEqual(attempts[0].detail, "quota")
        self.assertEqual(attempts[0].conversation_id, "conv-1")
        self.assertEqual([c[1] for c in self.calls], ["task", "task"])

    def test_execute_mode_tells_the_next_agent_about_partial_changes(self):
        dispatcher.relay(agents("a", "b"), self.run_with({"a": AgentError("CLI 退出码 1\nboom"), "b": "ok"}),
                         "fix the bug", self.cancel, execute=True, clock=self.clock)
        handed = self.calls[1][1]
        self.assertTrue(handed.endswith("fix the bug"))
        self.assertIn("Agent a", handed)
        self.assertIn("CLI 退出码 1", handed)
        self.assertNotIn("boom", handed)

    def test_all_failures_return_the_last_error_and_respect_the_attempt_limit(self):
        failures = {i: AgentError("no " + i) for i in "abcd"}
        answer, attempts, error = dispatcher.relay(agents(*"abcd"), self.run_with(failures), "t", self.cancel,
                                                   clock=self.clock)
        self.assertIsNone(answer)
        self.assertEqual(len(attempts), dispatcher.MAX_ATTEMPTS)
        self.assertEqual(str(error), "no c")
        self.assertEqual([c[0] for c in self.calls], ["a", "b", "c"])

    def test_cancellation_stops_the_relay_without_counting_a_failure(self):
        outcomes = []
        answer, attempts, _ = dispatcher.relay(agents("a", "b"), self.run_with({"a": "cancel", "b": "late"}),
                                               "t", self.cancel, on_outcome=outcomes.append, clock=self.clock)
        self.assertIsNone(answer)
        self.assertEqual([(a.endpoint_id, a.state) for a in attempts], [("a", "已取消")])
        self.assertEqual(outcomes, [])
        self.assertEqual(len(self.calls), 1)
        self.cancel.clear()
        self.cancel.set()
        _, attempts, _ = dispatcher.relay(agents("a"), self.run_with({"a": "x"}), "t", self.cancel)
        self.assertEqual(attempts, [])

    def test_attempts_round_trip_as_plain_data(self):
        attempt = dispatcher.Attempt("a", "Agent", "m", "失败", "detail", 3.5, "c")
        self.assertEqual(dispatcher.Attempt.from_dict(attempt.to_dict()), attempt)


if __name__ == "__main__":
    unittest.main()
