"""Check the predeclared D3 campaign on common F9 telemetry."""

import argparse
from copy import deepcopy
import csv
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "nirs-window-link"))
sys.path.insert(0, str(ROOT.parent / "nirs-window-link" / "direction"))
from link import assign, confirmations, wait_seconds
from canonical import CHANNELS
from event_metrics import window_detections
from frozen_model import FrozenModels
from lab_io import checksum, read_csv, resolve_inside, write_json
from position_reference import reference_label, increments
from quality import analyze_session, read_commands, scope_summary

PHASES = (225, 725, 775, 1275, 1775)
ANCHORS = (101, 201, 301, 401, 501)
CYCLES = 600
FROZEN_SHA = "c2c02351f01169bcc2aab21e619ef4ec15adebed8a103cff3e310ac52a3b69fa"


def plan():
    rows = []
    for block in range(1, 4):
        steady = [("IDLE_OFF", 0), ("HOLD_ON", 0), ("CW_300", 300), ("CCW_300", -300)]
        for scenario, rpm in steady[block-1:] + steady[:block-1]:
            rows.append((block, scenario, rpm, ""))
        cells = {1: ((225, 300), (725, -300), (775, 300), (1775, -300)),
                 2: ((1275, -300), (775, -300), (225, -300)),
                 3: ((1775, 300), (1275, 300), (725, 300))}
        for phase, rpm in cells[block]:
            rows.append((block, "REV_300", rpm, phase))
    return [dict(trial_id=f"D3-{i:02}", block=str(block), drive="D3", scenario=scenario,
                 start_rpm=str(rpm), phase_ms=str(phase), profile="F9", period_ms="100",
                 planned_cycles=str(CYCLES))
            for i, (block, scenario, rpm, phase) in enumerate(rows, 1)]


def require(condition, message):
    if not condition:
        raise ValueError(message)


def validate_timeline(rows, events, trial):
    stamps = [float(r["ts"]) for r in rows]
    require(len(stamps) == CYCLES and
            all(abs(t-stamps[0]-i/10) <= .030000001 for i, t in enumerate(stamps)),
            f"{trial['trial_id']}: incomplete acquisition or slot-grid error above 30 ms")
    if trial["scenario"] != "REV_300":
        return
    commands = read_commands(events, trial["scenario"])
    require(commands[0][1] == int(trial["start_rpm"]), "Unexpected initial direction")
    logs = [r for r in events if r["event"] == "velocity_command"]
    for slot, (issue, _), command in zip(ANCHORS, commands[1:], logs[1:], strict=True):
        due = stamps[slot-1] + int(trial["phase_ms"])/1000
        done = float(command["done_ts"])
        require(issue <= done and max(abs(issue-due), abs(done-due)) <= .015000001,
                f"{trial['trial_id']}: reversal missed its phase")


def score_case(bundle, trial, rows, events):
    validate_timeline(rows, events, trial)
    require(all(r.get("session_id", trial["session_id"]) == trial["session_id"] for r in rows),
            "Samples have a different session identity")
    case = analyze_session(bundle, trial, rows, events, "transfer")
    require(case["complete"], f"{trial['trial_id']}: incomplete or invalid session")
    stamps = [float(r["ts"]) for r in rows]
    hits = tuple(confirmations(rows, bundle.detector))
    _, linked = assign(hits, stamps, bundle.detector)
    # Reserve the 30th window as observation tail for every configuration.
    for name, forecasts in case["forecast"].items():
        case["forecast"][name] = [dict(r) for r in forecasts if r["start_index"] < CYCLES-20]
    for forecast in case["forecast"]["V"]:
        start = forecast["start_index"]
        require(stamps[start+19]+wait_seconds(bundle.detector) <= stamps[-1],
                "Insufficient observation after the last scored window")
        forecast["prediction"] = "REV" if start in linked else forecast["legacy"]
    case["events"]["I"] = (case["events"]["I"][0], list(window_detections(
        (r["start_index"], r["last_ts"], r["prediction"]) for r in case["forecast"]["I"])))
    offset = 20 if trial["phase_ms"] and int(trial["phase_ms"]) >= 1000 else 0
    expected = [slot-1+offset for slot in ANCHORS] if trial["scenario"] == "REV_300" else []
    require([r["start_index"] for r in case["forecast"]["F"] if r["label"] == "REV"] == expected,
            "REV references differ from the plan")
    return case


def summarized(cases):
    return scope_summary(cases, "D3", (2, 3))


def position_labels(case, rows):
    changed, ambiguous = 0, 0
    for forecast in case["forecast"]["F"]:
        start = forecast["start_index"]
        original = forecast["label"]
        reference = original
        if original in ("CW", "CCW"):
            reference = reference_label(original, increments(r["position"] for r in rows[start+15:start+20]), 38)
        changed += reference is not None and reference != original
        ambiguous += reference is None
        for forecasts in case["forecast"].values():
            forecasts[start//20]["label"] = reference
    return changed, ambiguous


def run(directory):
    bundle = FrozenModels()
    require(bundle.manifest_sha256 == FROZEN_SHA, "The frozen model bundle differs")
    template = {r["trial_id"]: r for r in plan()}
    index = directory / "manifest.csv"
    entries = read_csv(index, (*next(iter(template.values())), "session_id", "setup_id", "shift", "samples", "events"))
    require(len(entries) == len(template) and {r["trial_id"] for r in entries} == set(template)
            and len({r["session_id"] for r in entries}) == len(entries)
            and all(r["session_id"].strip() and r["shift"].strip() for r in entries)
            and len({r["setup_id"] for r in entries}) == 1 and bool(entries[0]["setup_id"].strip()),
            "The report needs all planned sessions and one documented setup")
    setup_path = directory / "setup.json"
    setup = json.loads(setup_path.read_bytes())
    require(setup.get("setup_id") == entries[0]["setup_id"] and setup.get("drive") == "D3"
            and tuple(setup.get("sdo_channels", ())) == CHANNELS,
            "Passport must identify D3 and the nine diagnostic channels")
    hashes = {"manifest.csv": checksum(index), "setup.json": checksum(setup_path)}
    sample_hashes = set()
    cases, physical_cases = [], []
    changed, ambiguous = 0, 0
    for entry in sorted(entries, key=lambda r: r["trial_id"]):
        trial = template[entry["trial_id"]]
        require(all(entry[k] == v for k, v in trial.items()), f"Changed plan: {entry['trial_id']}")
        readings = []
        for name, required in (("samples", ("cycle_id", "ts", *CHANNELS)),
                               ("events", ("ts", "event", "target_rpm", "done_ts"))):
            path = resolve_inside(directory, entry[name])
            require(entry[name] not in hashes, "Recording path is reused")
            hashes[entry[name]] = checksum(path)
            readings.append(read_csv(path, required))
        require(hashes[entry["samples"]] not in sample_hashes, "Duplicate recording")
        sample_hashes.add(hashes[entry["samples"]])
        original = score_case(bundle, entry, *readings)
        physical = deepcopy(original)
        c, a = position_labels(physical, readings[0])
        changed += c
        ambiguous += a
        cases.append(original)
        physical_cases.append(physical)
    return dict(schema="nirs-transfer-d3-v1", model_sha256=FROZEN_SHA, input_sha256=hashes,
                observations="F9 acquisition timestamps; not live V publication latency",
                aggregate=summarized(cases),
                position_direction=dict(changed=changed, ambiguous=ambiguous,
                                        aggregate=None if ambiguous else summarized(physical_cases)),
                per_session=[dict(scenario=s["scenario"], **scope_summary([s], s["session_id"], (2, 3)))
                             for s in cases],
                forecasts={s["session_id"]: s["forecast"] for s in cases})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, nargs="?")
    parser.add_argument("output", type=Path, nargs="?")
    parser.add_argument("--write-plan", type=Path)
    args = parser.parse_args()
    if args.write_plan:
        rows = plan()
        with args.write_plan.open("x", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
            writer.writeheader()
            writer.writerows(rows)
    elif args.input and args.output:
        write_json(args.output, run(args.input))
    else:
        parser.error("Provide input and output, or --write-plan")


if __name__ == "__main__":
    main()
