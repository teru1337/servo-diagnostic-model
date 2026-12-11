"""Measure the hard deadline from window close to an application result."""

import argparse
import json
from pathlib import Path
from time import perf_counter_ns

LIMIT_NS = 300_000_000


def record_ready(payload):
    """Call in the consumer immediately after the result is available to the application."""
    ready_ns = perf_counter_ns()
    return {**payload, "consumer_ready_ns": ready_ns}


def key(row):
    return row["session_id"], row["start_slot"]


def evaluate(traces, received=None):
    windows = {}
    for trace in traces:
        if trace["mode"] != "live":
            raise ValueError("The deadline requires live evidence")
        for row in trace["windows"]:
            window = dict(row, session_id=trace["metadata"]["session_id"])
            if key(window) in windows:
                raise ValueError("Duplicate window publication")
            if (type(row["window_close_ns"]) is not int or type(row["window_published_ns"]) is not int
                    or not 0 <= row["window_close_ns"] <= row["window_published_ns"]):
                raise ValueError("Invalid publication timestamps")
            windows[key(window)] = window
    if not windows:
        raise ValueError("No live windows")

    published = [w["window_published_ns"]-w["window_close_ns"] for w in windows.values()]
    queue_late = sum(delta > LIMIT_NS for delta in published)
    output = dict(limit_ms=LIMIT_NS/1e6, windows=len(windows), queue_late=queue_late,
                  queue_max_ms=max(published)/1e6, consumer=None)
    if received is None:
        return output

    delays = []
    seen = set()
    for record in received:
        identity = key(record)
        if identity in seen or identity not in windows:
            raise ValueError("Duplicate or unexpected consumer result")
        seen.add(identity)
        window = windows[identity]
        if any(record[k] != window[k] for k in ("prediction", "window_close_ns", "window_due_ns")):
            raise ValueError("Consumer payload differs from the published window")
        ready = record["consumer_ready_ns"]
        if type(ready) is not int or ready < window["window_due_ns"]:
            raise ValueError("Inconsistent consumer timestamp or clock")
        # In a different thread, SimpleQueue.get can return before the producer
        # records its timestamp after put(); do not impose that artificial order.
        delays.append(ready-window["window_close_ns"])
    missing = len(windows)-len(seen)
    late = sum(delta > LIMIT_NS for delta in delays)
    output["consumer"] = dict(received=len(seen), missing=missing, late=late,
                              max_ms=max(delays)/1e6 if delays else None, passed=not (late or missing))
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("traces", nargs="+", type=Path)
    parser.add_argument("--consumer", type=Path, help="JSON array of consumer-ready records")
    args = parser.parse_args()
    traces = [json.loads(p.read_bytes()) for p in args.traces]
    received = json.loads(args.consumer.read_bytes()) if args.consumer else None
    print(json.dumps(evaluate(traces, received), indent=2))


if __name__ == "__main__":
    main()
