"""Exercise the collector boundary without operating a drive."""

from copy import deepcopy
from threading import Event
from time import perf_counter_ns
import unittest

from capture_publications import ANCHORS, CELLS, CYCLES, PERIOD_NS, V_CHANNELS, PublicationCapture
from detector import Detection, DetectorConfig
from event_metrics import Command
from frozen_model import FrozenModels
from link import WindowFinalizer
from report_publications import MS, check_session, score_publications, summarize


class SimulatedClock:
    def __init__(self):
        self.now = 22_000 * MS
        self.stopped = False

    def tick(self):
        return self.now

    def is_set(self):
        return self.stopped

    def wait(self, seconds):
        if not self.stopped:
            self.now += round(seconds * 1e9)
        return self.stopped


def fixture(bundle, phase, start_rpm):
    clock = SimulatedClock()
    grid = clock.now + PERIOD_NS
    initial = grid - 10*MS
    commands = [dict(seq=0, due_ns=initial, issue_ns=initial, done_ns=initial+MS,
                     target_rpm=start_rpm)]
    meta = dict(session_id=f"replay-{phase}-{start_rpm}", setup_id="replay",
                collector_revision="replay", drive="D1", profile="V",
                phase_ms=phase, start_rpm=start_rpm, period_ns=PERIOD_NS, planned_cycles=CYCLES)
    output = []

    def publish(kind, data):
        output.append((kind, data))
        clock.now += MS if kind == "early" else 2*MS

    capture = PublicationCapture(bundle, meta, publish, mode="replay", clock=clock.tick)
    ready_at = [grid + (slot-1)*PERIOD_NS + 2*MS for slot in ANCHORS]
    for i, anchor in enumerate(ready_at, 1):
        due = anchor + phase*MS
        commands.append(dict(seq=i, due_ns=due, issue_ns=due, done_ns=due+MS,
                             target_rpm=start_rpm*(-1)**i))
    crossings = [row["issue_ns"] + 1050*MS for row in commands[1:]]
    for slot in range(1, CYCLES+1):
        start = grid + (slot-1)*PERIOD_NS
        capture.wait_until(start, clock)
        ready = start + 2*MS
        if clock.now > ready:
            raise AssertionError("Fixture timing overlaps a scheduled sample")
        clock.now = ready
        direction = start_rpm*(-1)**sum(c <= ready for c in crossings)
        capture.observe(slot, dict(statusword=567, velocity=direction), start, ready, V_CHANNELS, 2)
    capture.drain_tail(clock)
    trace = capture.finish(commands)
    return trace, output


class PilotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bundle = FrozenModels()
        cls.sessions = [fixture(cls.bundle, phase, rpm) for phase, rpm in CELLS]
        cls.traces = [trace for trace, _ in cls.sessions]

    def test_full_four_cell_replay(self):
        report = summarize(self.bundle, self.traces, replay=True, final_budget_ms=320)
        self.assertTrue(report["event_and_window_checks_pass"])
        self.assertTrue(report["final_budget_pass"])
        self.assertEqual(report["early_counts"], dict(targets=20, hits=20, missed=0, extra=0))
        self.assertEqual(report["rev_windows"], dict(correct=20, missed=0, extra=0))
        self.assertEqual(report["final_close_to_publish_ms"]["n"], 120)
        self.assertGreaterEqual(report["final_timer_overrun_ms"]["p50"], 2)
        for trace, published in self.sessions:
            self.assertEqual(len(published), 35)
            self.assertEqual(len(trace["windows"]), 30)
            self.assertEqual(trace["windows"][-1]["start_slot"], 581)
            self.assertEqual(len(trace["early"]), 5)
            self.assertTrue(all(record["session_id"] == trace["metadata"]["session_id"]
                                for _, record in published))
            self.assertTrue(all(row["early_published_ns"] - row["sample_ready_ns"] == MS
                                for row in trace["early"]))

    def test_replay_cannot_be_reported_as_physical_pilot(self):
        with self.assertRaisesRegex(ValueError, "mode"):
            summarize(self.bundle, self.traces)
        with self.assertRaisesRegex(ValueError, "monotonic"):
            PublicationCapture(self.bundle, self.traces[0]["metadata"], print, clock=lambda: 0)

    def test_publications_are_validated_against_observations(self):
        trace = deepcopy(self.traces[0])
        trace["early"][0]["early_published_ns"] -= 2*MS
        with self.assertRaisesRegex(ValueError, "Early publication"):
            check_session(self.bundle, trace, replay=True)
        trace = deepcopy(self.traces[0])
        trace["windows"][0]["window_published_ns"] = trace["windows"][0]["window_due_ns"] - 1
        with self.assertRaisesRegex(ValueError, "Final publication"):
            check_session(self.bundle, trace, replay=True)
        trace = deepcopy(self.traces[0])
        trace["windows"].pop()
        with self.assertRaisesRegex(ValueError, "incomplete tail"):
            check_session(self.bundle, trace, replay=True)
        trace = deepcopy(self.traces[0])
        trace["commands"][2]["done_ns"] += 20*MS
        with self.assertRaisesRegex(ValueError, "missed the pilot phase"):
            check_session(self.bundle, trace, replay=True)
        trace = deepcopy(self.traces[0])
        trace["metadata"]["adapter_sha256"] = "different"
        with self.assertRaisesRegex(ValueError, "setup"):
            check_session(self.bundle, trace, replay=True)

    def test_phase_coverage_and_optional_budget(self):
        with self.assertRaisesRegex(ValueError, "Four distinct"):
            summarize(self.bundle, [*self.traces[:3], self.traces[0]], replay=True)
        report = summarize(self.bundle, self.traces, replay=True, final_budget_ms=250)
        self.assertFalse(report["final_budget_pass"])

    def test_inclusive_detection_deadline_and_extras(self):
        onset = 54_857_918_725
        targets = [Command(onset, 1), Command(onset + 10_000*MS, -1)]
        hits = [Detection(onset + 1200*MS, -1), Detection(onset + 2000*MS, 1),
                Detection(onset + 12_000*MS + 1, -1)]
        score, delays = score_publications(targets, hits)
        self.assertEqual(delays, [2000])
        self.assertEqual((score["hits"], score["missed"], score["extra"]), (1, 1, 2))

    def test_early_callback_precedes_closing_window_model(self):
        finalizer = WindowFinalizer(DetectorConfig())
        order = []
        for i in range(20):
            row = dict(ts=i/10, statusword=567, velocity=300 if i < 17 else -300)
            publish = lambda hit: order.append(("early", hit.slot))

            def classify():
                order.append(("classify",))
                return "CW"

            finalizer.update_with_callbacks(row, publish, classify if i==19 else None)
        self.assertEqual(order, [("early", 19), ("classify",)])

    def test_cancelled_wait_does_not_publish_unobserved_window(self):
        clock = SimulatedClock()
        output = []
        capture = PublicationCapture(self.bundle, self.traces[0]["metadata"],
                                     lambda *event: output.append(event), mode="replay", clock=clock.tick)
        for slot in range(1, 21):
            start = clock.now + 90*MS
            clock.now = start + 10*MS
            capture.observe(slot, dict(statusword=567, velocity=300), start, clock.now, V_CHANNELS, 2)
        self.assertIsNotNone(capture.next_due_ns)
        stop = Event()
        stop.set()
        self.assertTrue(capture.wait_until(clock.now + 1000*MS, stop))
        self.assertEqual(output, [])

    def test_native_timer_publishes_after_deadline_on_same_thread(self):
        output = []
        capture = PublicationCapture(self.bundle, self.traces[0]["metadata"],
                                     lambda kind, row: output.append((kind, row, perf_counter_ns())),
                                     mode="replay")
        for slot in range(1, 21):
            start = perf_counter_ns()
            capture.observe(slot, dict(statusword=567, velocity=300), start,
                            perf_counter_ns(), V_CHANNELS, 2)
        due = capture.next_due_ns
        capture.wait_until(due+1, Event())
        self.assertEqual(len(output), 1)
        kind, row, published_at = output[0]
        self.assertEqual(kind, "window")
        self.assertEqual(row["window_due_ns"], due)
        self.assertGreaterEqual(published_at, due)


if __name__ == "__main__":
    unittest.main()
