"""Validate four D1 publication traces and calculate latency from actual publication marks."""

import argparse
from collections import Counter
import json
from math import isfinite
from pathlib import Path

from capture_publications import (
    ANCHORS, CELLS, CYCLES, MODEL_SHA, PERIOD_NS, SCHEMA, V_CHANNELS, WAIT_NS, WINDOW, check_meta,
)
from canonical import labeled_windows
from detector import Detection
from event_metrics import Command, event_metrics, match_events
from frozen_model import FrozenModels, predict_window
from lab_io import checksum, write_json
from link import assign, confirmations
from timing import ns, validate_cycle
from timing_report import describe

MS = 1_000_000
SECOND = 1_000_000_000


def require(ok, message):
    if not ok:
        raise ValueError(message)


def distribution(values):
    values = list(values)
    return dict(describe(values), max=max(values, default=None))


def score_publications(targets, hits):
    # Native integer nanoseconds keep the inclusive two-second boundary exact.
    matches = match_events(targets, hits, 2*SECOND)
    delays = [(m.detection.timestamp-m.command.timestamp)/MS for m in matches if m.outcome == "hit"]
    summary = distribution(delays)
    scores = dict(event_metrics(matches), median_ms=summary["p50"], p95_ms=summary["p95"],
                  max_ms=summary["max"])
    return scores, delays


def validate_commands(commands, samples, metadata, origin, end):
    require(len(commands) == len(ANCHORS) + 1, "Missing reversal commands")
    for i, command in enumerate(commands):
        due, issue, done = (command[k] for k in ("due_ns", "issue_ns", "done_ns"))
        require(all(ns(stamp) for stamp in (due, issue, done)) and origin <= issue <= done <= end
                and command["seq"] == i and command["target_rpm"] == metadata["start_rpm"] * (-1)**i,
                "Invalid command time, sequence, or direction")
        if i == 0:
            require(due == issue and done <= samples[0]["first_read_start_ns"],
                    "Invalid initial command")
        else:
            anchor = samples[ANCHORS[i-1]-1]["last_value_ready_ns"]
            require(due == anchor + metadata["phase_ms"] * MS
                    and max(abs(issue-due), abs(done-due)) <= 15 * MS, "Command missed the pilot phase")
    require(samples[-1]["last_value_ready_ns"] >= commands[-1]["issue_ns"] + 3*SECOND,
            "Missing observation tail after the final command")


def check_session(bundle, trace, *, replay=False):
    require(trace["schema"] == SCHEMA and trace["mode"] == ("replay" if replay else "live"),
            "Trace mode or schema is incompatible with this report")
    model, model_sha = bundle.model("drive-1", "V")
    require(trace["manifest_sha256"] == bundle.manifest_sha256 == MODEL_SHA
            and trace["model_sha256"] == model_sha, "Unexpected model hashes")
    meta = trace["metadata"]
    check_meta(meta)
    origin, end = (trace[key] for key in ("clock_origin_ns", "clock_end_ns"))
    require(ns(origin) and ns(end) and origin < end, "Invalid trace clock")
    samples = trace["samples"]
    require(len(samples) == CYCLES, "Incomplete sample trace")
    previous = None
    for slot, row in enumerate(samples, 1):
        validate_cycle(row, V_CHANNELS, origin, previous, CYCLES)
        require(row["cycle_id"] == slot and row["valid"] and row["last_value_ready_ns"] <= end
                and int(float(row["values"]["statusword"])) & 0x6F == 0x27,
                "Missing, invalid or faulted cycle")
        require(abs(row["first_read_start_ns"] - samples[0]["first_read_start_ns"] -
                    (slot-1)*PERIOD_NS) <= 30*MS, "Acquisition left the planned slot grid")
        previous = row

    commands = trace["commands"]
    validate_commands(commands, samples, meta, origin, end)
    rows = [dict(ts=(r["last_value_ready_ns"]-origin)/SECOND, cycle_id=r["cycle_id"],
                 **r["values"]) for r in samples]
    cmd_ts = [((c["issue_ns"]-origin)/SECOND, c["target_rpm"]) for c in commands]
    targets = [Command(c["issue_ns"], 1 if c["target_rpm"] > 0 else -1) for c in commands[1:]]
    detected = tuple(confirmations(rows, bundle.detector))
    _, linked = assign(detected, [r["ts"] for r in rows], bundle.detector)

    hits = []
    last = origin
    require(len(trace["early"]) == len(detected), "Early publication count differs from detector replay")
    for published, hit in zip(trace["early"], detected, strict=True):
        ready = samples[hit.slot]["last_value_ready_ns"]
        stamp = published["early_published_ns"]
        require((published["confirm_slot"], published["first_slot"], published["direction"],
                 published["sample_ready_ns"]) == (hit.slot+1, hit.first_slot+1, hit.direction, ready)
                and ns(stamp) and max(ready, last) <= stamp <= end,
                "Early publication cannot be matched to its confirmation")
        if hit.slot+1 < len(samples):
            require(stamp <= samples[hit.slot+1]["first_read_start_ns"],
                    "Early publication overlaps next synchronous acquisition")
        hits.append(Detection(stamp, hit.direction))
        last = stamp
    scores, delays = score_publications(targets, hits)

    windows = list(labeled_windows(rows, cmd_ts, "REV_300"))
    require([start+1 for start, label, _ in windows if label == "REV"] == list(ANCHORS),
            "Original REV references do not agree with the phase plan")
    require(len(trace["windows"]) == len(windows), "Missing final windows or incomplete tail")
    late_link_candidates = [
        start+1 for start, hit in linked.items()
        if samples[hit.slot]["last_value_ready_ns"] >
        samples[start+WINDOW-1]["last_value_ready_ns"] + WAIT_NS
    ]
    window_records = []
    rev_window_delays = []
    last = origin
    for published, (start, label, window_rows) in zip(trace["windows"], windows, strict=True):
        close_ns = samples[start+WINDOW-1]["last_value_ready_ns"]
        due_ns = close_ns + WAIT_NS
        timely = start in linked and samples[linked[start].slot]["last_value_ready_ns"] <= due_ns
        expected = "REV" if timely else predict_window(model, window_rows)[0]
        stamp = published["window_published_ns"]
        require((published["start_slot"], published["window_close_ns"], published["window_due_ns"],
                 published["prediction"]) == (start+1, close_ns, due_ns, expected)
                and ns(stamp) and max(due_ns, last) <= stamp <= end,
                "Final publication differs from the frozen algorithm or the acquisition clock")
        last = stamp
        record = dict(published, original_label=label, close_to_publish_ms=(stamp-close_ns)/MS,
                      timer_overrun_ms=(stamp-due_ns)/MS)
        if label == expected == "REV":
            command = commands[ANCHORS.index(start+1)+1]
            record["command_to_rev_publish_ms"] = (stamp-command["issue_ns"])/MS
            rev_window_delays.append(record["command_to_rev_publish_ms"])
        window_records.append(record)

    window_count = Counter((w["original_label"] == "REV", w["prediction"] == "REV") for w in window_records)
    return dict(metadata=meta, early=scores, early_delays_ms=delays,
                late_link_candidates=late_link_candidates,
                rev_windows=dict(correct=window_count[True, True], missed=window_count[True, False],
                                 extra=window_count[False, True]),
                final_close_to_publish_ms=distribution(w["close_to_publish_ms"] for w in window_records),
                final_timer_overrun_ms=distribution(w["timer_overrun_ms"] for w in window_records),
                final_command_to_rev_publish_ms=distribution(rev_window_delays),
                rev_window_delays_ms=rev_window_delays, windows=window_records)


def summarize(bundle, traces, *, replay=False, final_budget_ms=None):
    if final_budget_ms is not None:
        require(isfinite(final_budget_ms) and final_budget_ms > 0, "Invalid final publication budget")
    sessions = [check_session(bundle, trace, replay=replay) for trace in traces]
    meta = [s["metadata"] for s in sessions]
    require(len(meta) == len(CELLS)
            and {(m["phase_ms"], m["start_rpm"]) for m in meta} == set(CELLS)
            and len({m["session_id"] for m in meta}) == len(meta)
            and all(len({m[k] for m in meta}) == 1
                    for k in ("setup_id", "collector_revision", "adapter_sha256")),
            "Four distinct phase/direction sessions with a common setup are required")
    early = {k: sum(s["early"][k] for s in sessions) for k in ("targets", "hits", "missed", "extra")}
    rev = {k: sum(s["rev_windows"][k] for s in sessions) for k in ("correct", "missed", "extra")}
    windows = [w for s in sessions for w in s["windows"]]
    final = distribution(w["close_to_publish_ms"] for w in windows)
    return dict(mode="replay" if replay else "live", early_counts=early, rev_windows=rev,
                event_and_window_checks_pass=early["hits"] == 20 and early["extra"] == 0
                and rev == dict(correct=20, missed=0, extra=0),
                early_command_to_publish_ms=distribution(d for s in sessions for d in s["early_delays_ms"]),
                final_close_to_publish_ms=final,
                final_timer_overrun_ms=distribution(w["timer_overrun_ms"] for w in windows),
                final_command_to_rev_publish_ms=distribution(d for s in sessions for d in s["rev_window_delays_ms"]),
                final_budget_ms=final_budget_ms,
                final_budget_pass=None if final_budget_ms is None else final["max"] <= final_budget_ms,
                sessions=sessions)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("traces", type=Path, nargs=4)
    parser.add_argument("--max-close-to-final-ms", type=float)
    args = parser.parse_args()
    data = summarize(FrozenModels(), [json.loads(p.read_bytes()) for p in args.traces],
                     final_budget_ms=args.max_close_to_final_ms)
    data["inputs_sha256"] = {str(path): checksum(path) for path in args.traces}
    write_json(args.output, data)


if __name__ == "__main__":
    main()
