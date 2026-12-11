import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from score_transfer import ANCHORS, CHANNELS, FrozenModels, plan, run, score_case


def records(trial):
    start = int(trial["start_rpm"])
    events = []
    crossing = []
    if trial["phase_ms"]:
        times = [9.9, *(10 + (slot-1)/10 + int(trial["phase_ms"])/1000 for slot in ANCHORS)]
        events = [dict(ts=t, event="velocity_command", target_rpm=start*(-1)**i, done_ts=t+.001)
                  for i, t in enumerate(times)]
        crossing = [t+1.05 for t in times[1:]]
    rows = []
    position = 0
    for i in range(600):
        ts = 10+i/10
        rpm = start*(-1)**sum(t <= ts for t in crossing)
        position += rpm * 100
        row = dict.fromkeys(CHANNELS, 0)
        row.update(cycle_id=i+1, ts=ts, statusword=64 if trial["scenario"] == "IDLE_OFF" else 567,
                   velocity=rpm, position=position, mode_display=3)
        rows.append(row)
    return rows, events


def write_table(path, rows, fields):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fields)
        writer.writeheader()
        writer.writerows(rows)


class TransferTests(unittest.TestCase):
    def test_plan_matches_archive_and_balances_direction(self):
        with Path(__file__).with_name("plan.csv").open(newline="", encoding="utf-8") as stream:
            self.assertEqual(list(csv.DictReader(stream)), plan())
        phases = [(r["phase_ms"], r["start_rpm"]) for r in plan() if r["phase_ms"]]
        self.assertEqual(len(phases), 10)
        for phase in ("225", "725", "775", "1275", "1775"):
            self.assertEqual({rpm for p, rpm in phases if p == phase}, {"300", "-300"})

    def test_phase_and_tail_are_checked(self):
        trial = next(dict(r, session_id="s") for r in plan() if r["phase_ms"] == "1775")
        bundle = FrozenModels()
        rows, events = records(trial)
        out = score_case(bundle, trial, rows, events)
        self.assertEqual(len(out["forecast"]["V"]), 29)
        self.assertEqual([r["start_index"] for r in out["forecast"]["V"] if r["label"] == "REV"],
                         [120, 220, 320, 420, 520])
        events[2]["done_ts"] += .020
        with self.assertRaisesRegex(ValueError, "phase"):
            score_case(bundle, trial, rows, events)
        with self.assertRaisesRegex(ValueError, "incomplete"):
            score_case(bundle, trial, rows[:-1], events)

    def test_complete_campaign(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            index = []
            for r in plan():
                name = r["trial_id"]
                rows, events = records(r)
                for row in rows:
                    row["session_id"] = name
                samples_file, events_file = name+"-samples.csv", name+"-events.csv"
                write_table(root / samples_file, rows, tuple(rows[0]))
                write_table(root / events_file, events, ("ts", "event", "target_rpm", "done_ts"))
                index.append(dict(r, session_id=name, setup_id="synthetic", shift=r["block"],
                                  samples=samples_file, events=events_file))
            write_table(root / "manifest.csv", index, tuple(index[0]))
            (root / "setup.json").write_text(json.dumps(dict(
                drive="D3", setup_id="synthetic", sdo_channels=CHANNELS)), encoding="utf-8")
            out = run(root)
            self.assertEqual(len(out["per_session"]), 22)
            for v in out["aggregate"]["variants"].values():
                self.assertEqual(v["windows"], 638)
                self.assertEqual(v["class_recall"]["REV"]["total"], 50)
                self.assertIn(v["gate"], ("pass", "fail"))
            self.assertEqual(out["aggregate"]["variants"]["V"]["events"]["2"]["hits"], 50)


if __name__ == "__main__":
    unittest.main()
