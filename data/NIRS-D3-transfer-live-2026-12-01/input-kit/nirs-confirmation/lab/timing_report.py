"""Validate timing traces and summarize the two independent bench comparisons."""

import argparse
from collections import defaultdict
from fractions import Fraction
import json
from pathlib import Path
from statistics import median, quantiles

from canonical import LABELS
from detector import Detection, ReversalDetector
from event_metrics import Command, event_metrics, match_events, window_detections
from frozen_model import FrozenModels, predict_window
from lab_io import checksum, write_json
from timing import CONTEXT_FIELDS, KNOWN, WINDOW, assess_window, logged_commands
from timing import ns, validate_cycle, validate_metadata

NS_PER_MS = 1_000_000
NS_PER_S = 1_000_000_000


def describe(values):
    values = list(values)
    return dict(n=len(values), p50=float(median(values)) if values else None,
                p95=float(quantiles(values, n=20, method="inclusive")[-1]) if len(values) > 1
                else float(values[0]) if values else None)


def validate(bundle, trace):
    if trace["schema"] != "nirs-timing-v1" or trace["mode"] not in ("live", "replay"):
        raise ValueError("Unsupported timing log")
    meta = trace["metadata"]
    validate_metadata(meta)
    profile = bundle.profile(meta["profile"])
    if (trace["manifest_sha256"] != bundle.manifest_sha256
            or trace["model_sha256"] != bundle.model(KNOWN, profile["variant"])[1]):
        raise ValueError("Trace was recorded with different model files")
    origin, end = trace["clock_origin_ns"], trace["clock_end_ns"]
    if not ns(origin) or not ns(end) or not origin <= end:
        raise ValueError("Invalid observation clock range")
    cycles = trace["cycles"]
    if not cycles:
        raise ValueError("Empty timing block")
    by_id, by_window = {}, defaultdict(list)
    prev = None
    for cycle in cycles:
        validate_cycle(cycle, profile["sdo"], origin, prev, meta["planned_cycles"])
        if cycle["last_value_ready_ns"] > end:
            raise ValueError("Reading after the block end")
        prev = cycle
        by_id[cycle["cycle_id"]] = cycle
        by_window[(cycle["cycle_id"]-1) // WINDOW].append(cycle)

    next_cycle = {before["cycle_id"]: after for before, after in zip(cycles, cycles[1:])}
    expected_windows = {i for i, rows in by_window.items() if rows[-1]["cycle_id"] % WINDOW == 0}
    windows = trace["windows"]
    if [w["window_id"] for w in windows] != sorted(expected_windows):
        raise ValueError("Missing, unexpected, or duplicate window assessment")
    reset_ns = round(bundle.detector.reset_gap_s * NS_PER_S)
    for w in windows:
        selected = by_window[w["window_id"]]
        bad = assess_window(selected, reset_ns)
        if type(w["valid"]) is not bool or w["valid"] != (bad is None) or (bad and bad != w.get("reason")):
            raise ValueError("Window eligibility differs from its cycles")
        if bad:
            continue
        stamps = [w[k] for k in ("first_read_start_ns", "last_value_ready_ns",
                                 "analysis_start_ns", "decision_ready_ns")]
        if (w["first_cycle"] != selected[0]["cycle_id"] or w["last_cycle"] != selected[-1]["cycle_id"]
                or tuple(stamps[:2]) != (selected[0]["first_read_start_ns"], selected[-1]["last_value_ready_ns"])
                or not all(ns(s) for s in stamps) or stamps != sorted(stamps) or stamps[-1] > end
                or w["prediction"] not in LABELS or type(w["warning"]) is not bool):
            raise ValueError("Invalid window decision trace")
        if predict_window(bundle.model(KNOWN, profile["variant"])[0],
                          [c["values"] for c in selected]) != (w["prediction"], w["warning"]):
            raise ValueError("Window decision is inconsistent with the frozen model and readings")
        next_slot = next_cycle.get(w["last_cycle"])
        if next_slot and stamps[-1] > next_slot["first_read_start_ns"]:
            raise ValueError("Window decision overlaps the next SDO cycle")

    seen = 0
    windows_by_last = {w["last_cycle"]: w for w in windows if w["valid"]}
    for e in trace["streaming_events"]:
        cycle_id, direction, stamp = (e[k] for k in ("cycle_id", "direction", "event_ready_ns"))
        cycle = by_id.get(cycle_id)
        if (meta["comparison"] != "events" or not ns(cycle_id) or type(direction) is not int
                or direction not in (-1, 1) or cycle_id <= seen or cycle is None or not cycle["valid"]
                or not ns(stamp) or not cycle["last_value_ready_ns"] <= stamp <= end):
            raise ValueError("Invalid streaming event trace")
        window = windows_by_last.get(cycle_id)
        next_slot = next_cycle.get(cycle_id)
        if ((window and stamp > window["analysis_start_ns"])
                or (next_slot and stamp > next_slot["first_read_start_ns"])):
            raise ValueError("Stream event recorded after later analysis or polling")
        seen = cycle_id
    if meta["comparison"] == "events":
        detector = ReversalDetector(bundle.detector)
        expected_events = []
        for c in cycles:
            if c["valid"]:
                event = detector.update((c["last_value_ready_ns"]-origin) / NS_PER_S,
                                        c["values"]["statusword"], c["values"]["velocity"])
                if event:
                    expected_events.append((c["cycle_id"], event.direction))
        if [(e["cycle_id"], e["direction"]) for e in trace["streaming_events"]] != expected_events:
            raise ValueError("Streaming events differ from the frozen detector and readings")
    logged_commands(trace["commands"], meta["comparison"], cycles, origin)


def event_pair(trace, horizons):
    origin = trace["clock_origin_ns"]

    def seconds(t):
        return Fraction(t - origin, NS_PER_S)

    targets = [Command(seconds(row["issue_ns"]), 1 if row["target_rpm"] > 0 else -1)
               for row in trace["commands"][1:]]
    stream = [Detection(seconds(e["event_ready_ns"]), e["direction"])
              for e in trace["streaming_events"]]
    window = list(window_detections((w["window_id"] * WINDOW, seconds(w["decision_ready_ns"]),
                                     w["prediction"]) for w in trace["windows"] if w["valid"]))
    results = {}
    for deadline in horizons:
        s, w = (match_events(targets, candidate, deadline) for candidate in (stream, window))
        s_hits, w_hits = ({m.command: m.delay_ms for m in hits if m.outcome == "hit"} for hits in (s, w))
        shared = sorted(s_hits.keys() & w_hits.keys(), key=lambda c: c.timestamp)
        rows = [dict(command_ns=int(t.timestamp*NS_PER_S)+origin, direction=t.direction,
                     streaming_ms=float(s_hits[t]) if t in s_hits else None,
                     window_ms=float(w_hits[t]) if t in w_hits else None)
                for t in targets]
        results[str(deadline)] = dict(
            streaming=event_metrics(s), window=event_metrics(w),
            gain_ms=describe(w_hits[t]-s_hits[t] for t in shared), commands=rows,
        )
        for kind in ("streaming", "window"):
            for metric in ("median_ms", "p95_ms"):
                value = results[str(deadline)][kind][metric]
                if value is not None:
                    results[str(deadline)][kind][metric] = float(value)
    return results


def analyze_trace(bundle, trace):
    validate(bundle, trace)
    meta = trace["metadata"]
    valid = [c for c in trace["cycles"] if c["valid"]]
    windows = [w for w in trace["windows"] if w["valid"]]
    duration_fields = (
        ("accumulation", "first_read_start_ns", "last_value_ready_ns"),
        ("before_analysis", "last_value_ready_ns", "analysis_start_ns"),
        ("calculation", "analysis_start_ns", "decision_ready_ns"),
        ("total", "first_read_start_ns", "decision_ready_ns"),
    )
    observed = trace["cycles"]
    read_time = describe((v["last_value_ready_ns"]-v["first_read_start_ns"])/NS_PER_MS for v in valid)
    duration = {name: describe((w[after]-w[before])/NS_PER_MS for w in windows)
                for name, before, after in duration_fields}
    coverage = dict(planned_cycles=meta["planned_cycles"], received_cycles=len(observed),
                    missing_cycles=meta["planned_cycles"]-len(observed), bad_cycles=len(observed)-len(valid),
                    windows_expected=meta["planned_cycles"]//WINDOW, windows_complete=len(windows))
    complete = (coverage["missing_cycles"] == coverage["bad_cycles"] == 0
                and coverage["windows_expected"] == coverage["windows_complete"]
                and all(b["last_value_ready_ns"]-a["last_value_ready_ns"] <=
                        round(bundle.detector.reset_gap_s*NS_PER_S) for a, b in zip(valid, valid[1:])))
    out = dict(meta, mode=trace["mode"], complete=complete, coverage=coverage,
               sdo=bundle.profile(meta["profile"])["sdo"], read_ms=read_time, decision_ms=duration)
    if meta["comparison"] == "events":
        event = bundle.config["event"]
        out["events"] = event_pair(trace, (event["primary_deadline_s"], event["additional_deadline_s"]))
    return out


def compare_profiles(runs):
    grouped = defaultdict(dict)
    for run in runs:
        if run["comparison"] == "profiles":
            group = grouped[run["mode"], run["matched_group"]]
            if run["profile"] in group:
                raise ValueError("Duplicate profile in timing group")
            group[run["profile"]] = run
    comparisons = []
    for (mode, identity), profiles in sorted(grouped.items()):
        conditions = {tuple(p[k] for k in CONTEXT_FIELDS) for p in profiles.values()}
        order = {p["order"] for p in profiles.values()}
        if len(conditions) != 1 or len(order) != len(profiles):
            raise ValueError(f"Mismatched timing group conditions or order: {identity}")
        for full in ("F9", "F12"):
            for reduced in ("V", "I"):
                if full not in profiles or reduced not in profiles:
                    continue
                base, compact = profiles[full], profiles[reduced]
                complete = base["complete"] and compact["complete"]
                sections = ("read_ms", "decision_ms")
                gains = {}
                if complete:
                    for sec in sections:
                        a, b = (r[sec]["total"] if sec == "decision_ms" else r[sec] for r in (base, compact))
                        gains[sec] = {k: a[k]-b[k] for k in ("p50", "p95")}
                comparisons.append(dict(mode=mode, matched_group=identity, drive=base["drive"],
                                        scenario=base["scenario"], full=full, reduced=reduced,
                                        complete=complete, gain_ms=gains))
    return comparisons


def compare_events(runs, deadlines):
    grouped = defaultdict(list)
    fields = ("mode", "drive", "setup_id", "pdo_policy", "period_ns", "complete")
    for run in runs:
        if run["comparison"] == "events":
            grouped[tuple(run[field] for field in fields)].append(run)
    result = []
    for key, blocks in sorted(grouped.items()):
        summaries = {}
        for horizon in deadlines:
            reports = [run["events"][str(horizon)] for run in blocks]
            commands = [c for report in reports for c in report["commands"]]
            outputs = {}
            for name in ("streaming", "window"):
                hits = [c[name+"_ms"] for c in commands if c[name+"_ms"] is not None]
                targets = len(commands)
                outputs[name] = dict(
                    targets=targets, hits=len(hits), rate=len(hits)/targets if targets else None,
                    extra=sum(r[name]["extra"] for r in reports), delay_ms=describe(hits),
                )
            deltas = [c["window_ms"]-c["streaming_ms"] for c in commands
                      if c["window_ms"] is not None and c["streaming_ms"] is not None]
            summaries[str(horizon)] = dict(**outputs, paired_gain_ms=describe(deltas))
        result.append(dict(zip(fields, key), runs=len(blocks), deadlines=summaries))
    return result


def summarise(bundle, traces):
    runs = [analyze_trace(bundle, trace) for trace in traces]
    if not runs or len({r["run_id"] for r in runs}) != len(runs):
        raise ValueError("Empty timing study or duplicate run IDs")
    pairs = compare_profiles(runs)
    groups = defaultdict(list)
    for pair in pairs:
        groups[tuple(pair[k] for k in ("mode", "drive", "scenario", "full", "reduced"))].append(pair)
    profile_deltas = []
    for (mode, drive, scenario, full, reduced), rows in sorted(groups.items()):
        eligible = [r for r in rows if r["complete"]]
        profile_deltas.append(dict(mode=mode, drive=drive, scenario=scenario, full=full, reduced=reduced,
                                   pairs=len(rows), eligible_pairs=len(eligible),
                                   pair_gain_ms={t: {q: describe(r["gain_ms"][t][q] for r in eligible)
                                                     for q in ("p50", "p95")}
                                                 for t in ("read_ms", "decision_ms")}))
    horizons = (bundle.config["event"]["primary_deadline_s"], bundle.config["event"]["additional_deadline_s"])
    return dict(schema="nirs-timing-report-v1", manifest_sha256=bundle.manifest_sha256,
                runs=runs, matched_profiles=pairs, profile_deltas_by_drive=profile_deltas,
                paired_events_by_drive=compare_events(runs, horizons))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New JSON output file")
    parser.add_argument("traces", nargs="+", type=Path)
    args = parser.parse_args()
    output = summarise(FrozenModels(), [json.loads(p.read_bytes()) for p in args.traces])
    output["input_sha256"] = {str(p): checksum(p) for p in args.traces}
    write_json(args.output, output)


if __name__ == "__main__":
    main()

