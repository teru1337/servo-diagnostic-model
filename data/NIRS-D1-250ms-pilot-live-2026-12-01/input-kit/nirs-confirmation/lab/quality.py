"""Experiment A: compare the three frozen models on the same held-out sessions."""

import argparse
from bisect import bisect_left
from collections import Counter
from fractions import Fraction
from pathlib import Path

from canonical import CHANNELS, LABELS, failed, labeled_windows, losses, metrics
from detector import ReversalDetector, number
from event_metrics import Command, event_metrics, match_events, window_detections
from frozen_model import FrozenModels, predict_window, valid_channel
from lab_io import checksum, read_csv, resolve_inside, write_json
from window_rule import classify

DRIVES = ("D1", "D2", "D3")
SCENARIOS = ("IDLE_OFF", "HOLD_ON", "CW_300", "CCW_300", "REV_300")
VARIANTS = ("F", "V", "I")
ROLES = ("known", "transfer")


def read_commands(rows, scenario):
    commands = []
    for row in rows:
        if row["event"] != "velocity_command":
            continue
        t, speed = number(row["ts"]), number(row["target_rpm"])
        if t is None or speed is None:
            raise ValueError("Malformed velocity command")
        commands.append((t, speed))
    if any(b[0] <= a[0] for a, b in zip(commands, commands[1:])):
        raise ValueError("Velocity command time is not strictly increasing")
    if scenario == "REV_300":
        if (len(commands) != 6 or any(abs(v) != 300 for _, v in commands)
                or any(a[1] * b[1] >= 0 for a, b in zip(commands, commands[1:]))):
            raise ValueError("REV_300 needs six alternating +/-300 commands")
    elif any(a[1] * b[1] < 0 for a, b in zip(commands, commands[1:])):
        raise ValueError("A non-reversal session includes a direction change")
    return tuple(commands) if scenario == "REV_300" else ()


def gap_totals(ids, declared):
    gaps = [b - a - 1 for a, b in zip([0, *ids], [*ids, declared + 1])]
    return dict(single_slot_losses=gaps.count(1), missing_bursts=sum(n >= 2 for n in gaps),
                max_consecutive_missing=max(gaps, default=0))


def analyze_session(bundle, metadata, rows, log, role, *, archival=False, shadow=False):
    session, drive, scenario = (metadata[k] for k in ("session_id", "drive", "scenario"))
    if not session or drive not in DRIVES or scenario not in SCENARIOS or role not in ROLES:
        raise ValueError("Invalid session identity")
    stamps = [number(r["ts"]) for r in rows]
    if len(stamps) < 20 or None in stamps or any(a >= b for a, b in zip(stamps, stamps[1:])):
        raise ValueError(f"Missing or unordered sample timestamps: {session}")
    declared = len(rows) if archival else int(metadata["planned_cycles"])
    ids = list(range(1, len(rows) + 1)) if archival else [int(r["cycle_id"]) for r in rows]
    if (not ids or not 1 <= ids[0] <= ids[-1] <= declared
            or any(a >= b for a, b in zip(ids, ids[1:]))):
        raise ValueError(f"Invalid cycle numbers: {session}")
    bad_rows = sum(not all(valid_channel(ch, r.get(ch)) for ch in CHANNELS) for r in rows)
    fault_rows = sum(
        (valid_channel("statusword", r.get("statusword")) and bool(int(float(r["statusword"])) & 8))
        or (valid_channel("error_code", r.get("error_code")) and float(r["error_code"]) != 0)
        for r in rows
    )
    time_gaps = sum(b-a > bundle.detector.reset_gap_s for a, b in zip(stamps, stamps[1:]))
    coverage = dict(planned_cycles=declared, received_cycles=len(rows),
                    missing_cycles=declared-len(rows), bad_rows=bad_rows, fault_rows=fault_rows,
                    long_time_gaps=time_gaps, **gap_totals(ids, declared))
    commands = read_commands(log, scenario)
    if commands and (abs(stamps[0] - commands[0][0]) > 5 or
                     not all(stamps[0] <= t <= stamps[-1] for t, _ in commands[1:])):
        raise ValueError(f"Commands outside recorded samples: {session}")
    coverage["short_event_tail"] = int(bool(commands) and
                                       stamps[-1] < commands[-1][0] + bundle.config["event"]["additional_deadline_s"])
    window_grade = not any((coverage["missing_cycles"], bad_rows, fault_rows, time_gaps,
                            coverage["short_event_tail"]))
    targets = [Command(t, 1 if speed > 0 else -1) for t, speed in commands[1:]]

    detector = ReversalDetector(bundle.detector)
    hits = []
    for row in rows:
        # Actual elapsed time covers losses. A bad SDO packet is not a zero-valued reading.
        speed, status = row.get("velocity"), row.get("statusword")
        if not all((valid_channel("velocity", speed), valid_channel("statusword", status))):
            continue
        event = detector.update(row["ts"], status, speed)
        if event:
            hits.append(event)
    hit_ts = [e.timestamp for e in hits]

    block = "repeat-R03" if role == "known" else "drive-" + drive[1:]
    models = {v: bundle.model(block, v)[0] for v in VARIANTS}
    variants = (*VARIANTS, "V_rule_shadow") if shadow else VARIANTS
    forecasts = {v: [] for v in variants}
    if window_grade:
        for start, label, window in labeled_windows(rows, commands, scenario):
            first, last = float(window[0]["ts"]), float(window[-1]["ts"])
            index = bisect_left(hit_ts, first)
            reverse = index < len(hit_ts) and hit_ts[index] <= last
            base = dict(session_id=session, start_index=start, label=label, last_ts=last)
            for v, model in models.items():
                legacy, warning = predict_window(model, window)
                final = "REV" if reverse and v in ("F", "V") else legacy
                forecasts[v].append({**base, "prediction": final, "legacy": legacy, "warning": warning})
                if shadow and v == "V":
                    rule = classify(window)
                    forecasts["V_rule_shadow"].append({**base, "prediction": "REV" if reverse else rule,
                                                       "legacy": rule, "warning": warning})

    timings = {}
    for v, windows in forecasts.items():
        events = hits if v != "I" else list(window_detections(
            (r["start_index"], r["last_ts"], r["legacy"]) for r in windows))
        timings[v] = (targets, events if window_grade or v != "I" else None)
    return dict(session_id=session, drive=drive, scenario=scenario, role=role, block=block,
                complete=window_grade, coverage=coverage, forecast=forecasts, events=timings)


def score_events(sessions, variant, deadline):
    matches, missing = [], []
    unscored = 0
    for session in sessions:
        targets, detections = session["events"][variant]
        if detections is None:
            missing.append(session["session_id"])
            unscored += len(targets)
        else:
            matches.extend(match_events(targets, detections, deadline))
    return {**event_metrics(matches), "unscored_targets": unscored, "incomplete_sessions": missing}


def scope_summary(sessions, scope, deadlines):
    output = dict(scope=scope, sessions=len(sessions), variants={})
    if not sessions:
        return output
    output["incomplete_sessions"] = [s["session_id"] for s in sessions if not s["complete"]]
    output["coverage"] = {field: sum(s["coverage"][field] for s in sessions)
                          for field in sessions[0]["coverage"] if field != "max_consecutive_missing"}
    output["coverage"]["max_consecutive_missing"] = max(
        s["coverage"]["max_consecutive_missing"] for s in sessions)
    impaired = [s for s in sessions if not s["complete"]]
    approved = {}
    rows_by_v = {}
    for v in sessions[0]["forecast"]:
        predictions = [r for s in sessions for r in s["forecast"][v]]
        rows_by_v[v] = predictions
        approved[v] = metrics(predictions, [LABELS.index(r["prediction"]) for r in predictions],
                              [r["warning"] for r in predictions])
    full = approved["F"]
    for v, stats in approved.items():
        candidate = rows_by_v[v]
        if [(r["session_id"], r["start_index"], r["label"]) for r in candidate] != [
                (r["session_id"], r["start_index"], r["label"]) for r in rows_by_v["F"]]:
            raise ValueError("Quality comparisons must use the same windows")
        missing_classes = [label for label, row in zip(LABELS, stats["matrix"]) if not sum(row)]
        warnings = stats["warnings"]
        n = sum(map(sum, stats["matrix"]))
        rates = {label: dict(correct=row[i], total=sum(row), recall=row[i]/sum(row) if sum(row) else None)
                 for i, (label, row) in enumerate(zip(LABELS, stats["matrix"]))}
        ba = (sum((Fraction(x["correct"], x["total"]) for x in rates.values()), Fraction())/5
              if not missing_classes else None)
        valid = not (missing_classes or output["incomplete_sessions"])
        deltas = losses(stats, full) if valid else None
        violations = failed(stats, full) if valid else None
        event_output = {str(deadline): score_events(sessions, v, deadline) for deadline in deadlines}
        if impaired:
            clean = [s for s in sessions if s["complete"]]
            for deadline in deadlines:
                event_output[str(deadline)]["by_coverage"] = {
                    "complete": score_events(clean, v, deadline),
                    "impaired": score_events(impaired, v, deadline),
                }
        output["variants"][v] = {
            "windows": n, "balanced_accuracy": float(ba) if ba is not None else None,
            "warnings": warnings, "warning_rate": warnings/n if n else None, "class_recall": rates,
            "confusion_matrix": stats["matrix"], "absent_classes": missing_classes,
            "loss_pp": (dict(zip(("BA", "warnings", "HOLD", "REV"), (str(100*x) for x in deltas)))
                        if deltas is not None else None),
            "gate": "undefined" if violations is None else "fail" if violations else "pass",
            "violations": violations, "events": event_output,
        }
    return output


def run(directory, *, archival=False, shadow=False, bundle=None):
    directory = Path(directory)
    bundle = FrozenModels() if bundle is None else bundle
    index = directory / "manifest.csv"
    input_hashes = {index.name: checksum(index)}
    required = ("session_id", "drive", "scenario", "samples", "events")
    if not archival:
        required += ("planned_cycles", "shift")
    records = read_csv(index, required)
    if not records or len({e["session_id"] for e in records}) != len(records):
        raise ValueError("Session index is empty or contains duplicate session IDs")
    if not archival and any(not r["shift"].strip() for r in records):
        raise ValueError("Every new session needs a shift identifier")
    sessions = {role: [] for role in ROLES}
    observed_paths, observed_samples = set(), set()
    for entry in sorted(records, key=lambda r: r["session_id"]):
        readings = []
        for k in ("samples", "events"):
            path = resolve_inside(directory, entry[k])
            if path in observed_paths:
                raise ValueError(f"A recording path is reused: {path.name}")
            observed_paths.add(path)
            input_hashes[entry[k]] = checksum(path)
            if k == "samples":
                if input_hashes[entry[k]] in observed_samples:
                    raise ValueError(f"A sample file is duplicated: {path.name}")
                observed_samples.add(input_hashes[entry[k]])
            fields = ("ts", *CHANNELS, *(("cycle_id",) if not archival else ())) if k == "samples" else (
                "ts", "event", "target_rpm")
            readings.append(read_csv(path, fields))
        if any(row.get("session_id", entry["session_id"]) != entry["session_id"] for row in readings[0]):
            raise ValueError(f"Sample session ID does not match the manifest: {entry['session_id']}")
        for role in ROLES:
            sessions[role].append(analyze_session(bundle, entry, *readings, role, archival=archival, shadow=shadow))

    deadlines = (bundle.config["event"]["primary_deadline_s"], bundle.config["event"]["additional_deadline_s"])
    results = {}
    for role, cases in sessions.items():
        results[role] = {
            "scopes": [scope_summary(cases, "all", deadlines), *(
                scope_summary([s for s in cases if s["drive"] == d], d, deadlines) for d in DRIVES
            )],
            "sessions": [
                dict(drive=s["drive"], scenario=s["scenario"], block=s["block"],
                     **scope_summary([s], s["session_id"], deadlines)) for s in cases
            ],
        }
    return dict(
        schema="nirs-quality-v1", evidence_type="archive" if archival else "new_sessions",
        manifest_sha256=bundle.manifest_sha256, input_sha256=input_hashes,
        sessions_per_drive_and_scenario=[
            dict(drive=d, scenario=t, shift=shift, sessions=count)
            for (d, t, shift), count in sorted(Counter(
                (r["drive"], r["scenario"], r.get("shift", "archive")) for r in records
            ).items())
        ],
        event_deadlines_s=deadlines, results=results,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("recording", type=Path, help="Directory containing A/manifest.csv files")
    parser.add_argument("output", type=Path, help="New JSON output file")
    parser.add_argument("--archive", action="store_true", help="Old captures without nominal cycle IDs")
    parser.add_argument("--shadow-rule", action="store_true")
    args = parser.parse_args()
    write_json(args.output, run(args.recording, archival=args.archive, shadow=args.shadow_rule))


if __name__ == "__main__":
    main()

