import copy
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from canonical import CHANNELS, failed, labeled_windows
from detector import Detection
from event_metrics import Command, match_events
from frozen_model import ROOT, FrozenModels, predict_window, read_bundle
from lab_io import read_csv, resolve_inside, write_json
from quality import analyze_session, scope_summary, gap_totals
from timing import TimingObserver, select_signals
from timing_report import analyze_trace, compare_profiles, event_pair
from window_rule import classify


class Clock:
    def __init__(self):
        self.next = 0

    def __call__(self):
        self.next += 20
        return self.next


def sample(t, v=0, word=567, i=0):
    row = dict.fromkeys(CHANNELS, 0)
    row.update(ts=t, statusword=word, velocity=v, cycle_id=i)
    return row


def setup(profile="V", *, mode="profiles", order=1, planned=40):
    return dict(run_id=profile, matched_group="pair", setup_id="computer-and-drive", pdo_policy="fixed",
                profile=profile, scenario="HOLD_ON" if mode == "profiles" else "REV_300",
                comparison=mode, drive="D1", order=order, period_ns=100_000_000, planned_cycles=planned)


def known_reversals():
    log = [dict(ts=10*i+0.01, event="velocity_command", target_rpm=300*(-1)**i)
           for i in range(6)]
    rows = [sample(i/10, 300*(-1)**max(0, int((i-11)//100)), i=i+1) for i in range(600)]
    return rows, log


class FrozenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bundle = FrozenModels()

    def test_three_models_per_frozen_block(self):
        bundle = self.bundle
        self.assertEqual(set(bundle.models), {(b, v) for b in (
            "repeat-R03", "drive-1", "drive-2", "drive-3") for v in ("F", "V", "I")})
        self.assertEqual(bundle.config["event"], {"primary_deadline_s": 2, "additional_deadline_s": 3})
        self.assertEqual(set(bundle.config["tolerances_pp"].values()), {2})

    def test_wrong_model_bytes_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            dest = Path(folder) / "lab"
            shutil.copytree(ROOT, dest)
            path = dest / "models/drive-1-full_bits.json"
            path.write_bytes(path.read_bytes()+b" ")
            with self.assertRaisesRegex(ValueError, "checksum"):
                read_bundle(dest)

    def test_manifest_path_outside_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            config = self.bundle.config.copy()
            config["files"] = {"../outside": "0"*64}
            (Path(folder) / "frozen.json").write_text(json.dumps(config), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "outside"):
                read_bundle(folder)

    def test_exact_input_and_bad_status(self):
        model = self.bundle.model("drive-1", "V")[0]
        slim = [dict(velocity=300, statusword=567)] * 20
        noisy = [dict(r, current=float("nan"), error_code="invalid") for r in slim]
        self.assertEqual(predict_window(model, slim), predict_window(model, noisy))
        with self.assertRaisesRegex(ValueError, "statusword"):
            predict_window(model, [dict(slim[0], statusword=567.5)] * 20)

    def test_exact_four_gate_boundary(self):
        ref = dict(matrix=[[50*int(i==j) for j in range(5)] for i in range(5)], warnings=0)
        case = copy.deepcopy(ref)
        case["matrix"][4][4] -= 1
        case["matrix"][4][3] += 1
        case["warnings"] += 5
        self.assertEqual(failed(case, ref), [])
        case["warnings"] += 1
        self.assertEqual(failed(case, ref), ["warnings"])
        case["matrix"][4][4] -= 1
        case["matrix"][4][3] += 1
        self.assertIn("REV", failed(case, ref))


class RuleTests(unittest.TestCase):
    def test_off_hold_direction_and_boundaries(self):
        rows = [sample(i, 300, 567 if i < 10 else 64) for i in range(20)]
        self.assertEqual(classify(rows), "OFF")
        self.assertEqual(classify([sample(i, (-1)**i * 10) for i in range(20)]), "HOLD")
        self.assertEqual(classify([sample(i, 10.01) for i in range(20)]), "CW")
        self.assertEqual(classify([sample(i, -10.01) for i in range(20)]), "CCW")
        self.assertEqual(classify([sample(i, 300 if i < 10 else -300) for i in range(20)]), "CCW")

    def test_nan_or_wrong_length_rejected(self):
        with self.assertRaises(ValueError):
            classify([sample(i, float("nan")) for i in range(20)])
        with self.assertRaises(ValueError):
            classify([sample(0)])


class QualityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bundle = FrozenModels()

    def test_legacy_label_is_preserved(self):
        rows, log = known_reversals()
        identity = dict(session_id="rev", drive="D1", scenario="REV_300", planned_cycles=600)
        data = analyze_session(self.bundle, identity, rows, log, "transfer", shadow=True)
        expected = [(i, label) for i, label, _ in labeled_windows(
            rows, [(r["ts"], r["target_rpm"]) for r in log], identity["scenario"])]
        for forecasts in data["forecast"].values():
            self.assertEqual([(r["start_index"], r["label"]) for r in forecasts], expected)
        self.assertEqual(data["block"], "drive-1")
        metrics = scope_summary([data], "D1", (2, 3))["variants"]["V"]
        self.assertEqual(metrics["gate"], "undefined")
        self.assertEqual(set(metrics["absent_classes"]), {"OFF", "HOLD"})
        self.assertEqual(metrics["events"]["2"]["targets"], 5)
        self.assertEqual(metrics["events"]["2"]["hits"], 5)

    def test_packet_burst_and_no_false_quality_pass(self):
        rows, log = known_reversals()
        identity = dict(session_id="gap", drive="D2", scenario="REV_300", planned_cycles=600)
        lost = rows[:107] + rows[113:]
        data = analyze_session(self.bundle, identity, lost, log, "known")
        m = scope_summary([data], "D2", (2, 3))
        self.assertEqual(m["coverage"]["missing_bursts"], 1)
        self.assertEqual(m["coverage"]["max_consecutive_missing"], 6)
        self.assertEqual(m["variants"]["V"]["gate"], "undefined")
        self.assertLess(m["variants"]["V"]["events"]["2"]["hits"], 5)
        self.assertEqual(m["variants"]["V"]["events"]["2"]["by_coverage"]["impaired"]["targets"], 5)
        self.assertEqual(m["variants"]["I"]["events"]["2"]["unscored_targets"], 5)

    def test_distinguish_missing_at_edges_and_consecutive_losses(self):
        self.assertEqual(gap_totals([2, 3, 5, 6, 10], 10), dict(
            single_slot_losses=2, missing_bursts=1, max_consecutive_missing=3))

    def test_bad_command_clock_and_fault_data(self):
        rows, log = known_reversals()
        identity = dict(session_id="fault", drive="D2", scenario="REV_300", planned_cycles=600)
        with self.assertRaisesRegex(ValueError, "outside"):
            analyze_session(self.bundle, identity, rows, [dict(r, ts=r["ts"]+60) for r in log], "known")
        rows[4]["statusword"] = 8
        data = analyze_session(self.bundle, identity, rows, log, "known")
        self.assertFalse(data["complete"])
        self.assertEqual(data["coverage"]["fault_rows"], 1)

    def test_complete_slot_ids_do_not_hide_a_short_reversal_tail(self):
        rows, log = known_reversals()
        rows = rows[:520]
        identity = dict(session_id="short", drive="D1", scenario="REV_300", planned_cycles=len(rows))
        case = analyze_session(self.bundle, identity, rows, log, "transfer")
        self.assertEqual(case["coverage"]["missing_cycles"], 0)
        self.assertEqual(case["coverage"]["short_event_tail"], 1)
        self.assertFalse(case["complete"])


class TimingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bundle = FrozenModels()

    def profile_trace(self, profile="V", *, order=1, drop=(), bad=()):
        clock = Clock()
        obs = TimingObserver(self.bundle, setup(profile, order=order), mode="replay", clock=clock)
        channels = self.bundle.profile(profile)["sdo"]
        for i in range(1, 41):
            if i in drop:
                continue
            start = i * 100_000_000
            end = start + 3_000_000
            clock.next = end
            if i in bad:
                obs.observe(i, {}, start, end, channels[:1], 0, errors=1)
            else:
                obs.observe(i, sample(i), start, end, channels, len(channels))
        return obs.finish()

    def test_profile_selection_preserves_order_and_uses_distinct_objects(self):
        names = self.bundle.profile("F12")["sdo"]
        signals = [(0x2000+i, 0, "<i", name, name) for i, name in enumerate(reversed(names))]
        for profile, count in (("F9", 9), ("V", 2), ("I", 2), ("F12", 12)):
            selection = select_signals(self.bundle, profile, signals)
            self.assertEqual(len(selection), count)
            self.assertEqual([s[3] for s in selection], self.bundle.profile(profile)["sdo"])
        duplicate = [(0x6041, 0, "<H", k, k) for k in ("statusword", "velocity")]
        with self.assertRaisesRegex(ValueError, "distinct SDO"):
            select_signals(self.bundle, "V", duplicate)

    def test_wrong_physical_profile_and_clock_are_rejected(self):
        clock = Clock()
        with self.assertRaisesRegex(ValueError, "only accepted in replay"):
            TimingObserver(self.bundle, setup(), clock=clock)
        obs = TimingObserver(self.bundle, setup(), mode="replay", clock=clock)
        with self.assertRaisesRegex(ValueError, "physical profile"):
            obs.observe(1, sample(0), 100, 200, ("statusword", "current"), 2)
        with self.assertRaisesRegex(ValueError, "out of order"):
            obs.observe(1, sample(0), 200, 100, ("statusword", "velocity"), 2)
        obs.observe(1, sample(0), 100, 200, ("statusword", "velocity"), 2)
        with self.assertRaisesRegex(ValueError, "common monotonic"):
            obs.finish()

    def test_no_double_count_and_mark_after_model(self):
        item = self.profile_trace()
        stats = analyze_trace(self.bundle, item)
        phases = stats["decision_ms"]
        self.assertAlmostEqual(phases["total"]["p50"], sum(
            phases[k]["p50"] for k in ("accumulation", "before_analysis", "calculation")), places=10)
        self.assertEqual(stats["read_ms"]["p50"], 3)
        self.assertEqual(phases["accumulation"]["p50"], 1903)
        self.assertTrue(stats["complete"])
        item["windows"][0]["decision_ready_ns"] = item["windows"][0]["analysis_start_ns"]-1
        with self.assertRaisesRegex(ValueError, "Invalid window decision"):
            analyze_trace(self.bundle, item)

    def test_missing_cycle_does_not_slide_window_and_blocks_pair(self):
        lost = self.profile_trace(drop=(20,), bad=(23,))
        stats = analyze_trace(self.bundle, lost)
        self.assertFalse(stats["complete"])
        self.assertEqual(stats["coverage"]["windows_complete"], 0)
        self.assertEqual(stats["coverage"]["missing_cycles"], 1)
        self.assertEqual(stats["coverage"]["bad_cycles"], 1)
        self.assertEqual(lost["windows"], [
            {"window_id": 1, "valid": False, "reason": "invalid_cycle"},
        ])
        other = analyze_trace(self.bundle, self.profile_trace("F9", order=2))
        self.assertEqual(compare_profiles([stats, other])[0]["gain_ms"], {})
        other["pdo_policy"] = "different"
        with self.assertRaisesRegex(ValueError, "conditions"):
            compare_profiles([stats, other])

    def test_readiness_log_model_not_trusted_blindly(self):
        trace = self.profile_trace()
        trace["windows"][0]["warning"] = not trace["windows"][0]["warning"]
        with self.assertRaisesRegex(ValueError, "inconsistent"):
            analyze_trace(self.bundle, trace)

    def test_deadline_edges_directions_and_duplicates(self):
        ns = 10**9
        commands = [{"issue_ns": ns + i*10*ns, "target_rpm": 300*(-1)**i} for i in range(6)]
        trace = dict(clock_origin_ns=ns//2, commands=commands,
                     streaming_events=[
                         {"event_ready_ns": 13*ns, "direction": -1},
                         {"event_ready_ns": 13*ns, "direction": -1},
                         {"event_ready_ns": 23*ns+1, "direction": 1},
                         {"event_ready_ns": 32*ns, "direction": 1},
                     ],
                     windows=[])
        scores = event_pair(trace, (2, 3))
        self.assertEqual(scores["2"]["streaming"]["hits"], 1)
        self.assertEqual(scores["2"]["streaming"]["duplicates"], 1)
        self.assertEqual(scores["2"]["streaming"]["wrong_direction"], 1)
        self.assertEqual(scores["3"]["streaming"]["hits"], 2)
        self.assertEqual(scores["2"]["streaming"]["median_ms"], 2000)
        self.assertIsNone(scores["2"]["gain_ms"]["p50"])


class DataIOTests(unittest.TestCase):
    def test_duplicate_columns_reused_destination_and_path_escape(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            table = folder / "table.csv"
            table.write_text("ts,ts\n1,2\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "duplicate"):
                read_csv(table, ("ts",))
            with self.assertRaisesRegex(ValueError, "Invalid recording path"):
                resolve_inside(folder, "../out")
            output = folder / "out.json"
            write_json(output, {"number": 1})
            with self.assertRaises(FileExistsError):
                write_json(output, {"number": 2})
            self.assertEqual(json.loads(output.read_bytes()), {"number": 1})


if __name__ == "__main__":
    unittest.main()

