import unittest

from consumer_deadline import LIMIT_NS, evaluate


def evidence():
    close = 1_000_000
    window = dict(start_slot=1, prediction="REV", window_close_ns=close,
                  window_due_ns=close+LIMIT_NS, window_published_ns=close+LIMIT_NS+1)
    trace = dict(mode="live", metadata={"session_id": "s"}, windows=[window])
    payload = {k: v for k, v in window.items() if k != "window_published_ns"}
    payload.update(session_id="s", consumer_ready_ns=close+LIMIT_NS)
    return trace, payload


class ConsumerDeadlineTests(unittest.TestCase):
    def test_inclusive_boundary_and_queue_concurrency(self):
        trace, payload = evidence()
        report = evaluate([trace], [payload])
        self.assertEqual(report["queue_late"], 1)
        self.assertTrue(report["consumer"]["passed"])
        self.assertFalse(evaluate([trace], [dict(payload, consumer_ready_ns=payload["consumer_ready_ns"]+1)])
                         ["consumer"]["passed"])

    def test_missing_and_duplicate_results(self):
        trace, payload = evidence()
        self.assertIsNone(evaluate([trace])["consumer"])
        self.assertEqual(evaluate([trace], [])["consumer"]["missing"], 1)
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            evaluate([trace], [payload, payload])

    def test_wrong_payload_or_replay_is_rejected(self):
        trace, payload = evidence()
        with self.assertRaisesRegex(ValueError, "payload"):
            evaluate([trace], [dict(payload, prediction="CW")])
        with self.assertRaisesRegex(ValueError, "live"):
            evaluate([dict(trace, mode="replay")], [payload])


if __name__ == "__main__":
    unittest.main()
