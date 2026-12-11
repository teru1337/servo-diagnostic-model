"""Read-only timing observer: one stream of telemetry, one monotonic clock."""

from collections import defaultdict
from time import perf_counter_ns

from detector import ReversalDetector
from frozen_model import predict_window, valid_channel

WINDOW = 20
KNOWN = "repeat-R03"
PROFILES = ("F9", "V", "I", "F12")
CONTEXT_FIELDS = ("drive", "scenario", "setup_id", "pdo_policy", "period_ns", "planned_cycles")


def select_signals(bundle, profile, signals):
    """Resolve the frozen list to existing SDO signal declarations in the exact order."""
    by_name = {s[3]: s for s in signals}
    if len(by_name) != len(signals):
        raise ValueError("Duplicate signal definitions")
    names = bundle.profile(profile)["sdo"]
    selected = [by_name[name] for name in names]
    if len({tuple(entry[:2]) for entry in selected}) != len(selected):
        raise ValueError("Distinct channels must use distinct SDO objects")
    return selected


def ns(value):
    return type(value) is int and value >= 0


def validate_metadata(meta):
    if not all(isinstance(meta.get(k), str) and meta[k].strip()
               for k in ("run_id", "matched_group", "setup_id", "pdo_policy", "scenario")):
        raise ValueError("Missing run or bench context")
    if (meta["comparison"] not in ("profiles", "events") or meta["profile"] not in PROFILES
            or meta["drive"] not in ("D1", "D2", "D3")
            or not ns(meta["order"]) or not 1 <= meta["order"] <= 4
            or not ns(meta["planned_cycles"]) or meta["planned_cycles"] < WINDOW
            or not ns(meta["period_ns"]) or meta["period_ns"] == 0):
        raise ValueError("Invalid timing metadata")
    if meta["comparison"] == "events" and (meta["profile"], meta["scenario"]) != ("V", "REV_300"):
        raise ValueError("Paired event timing needs V and REV_300")


def valid_attempts(record, names):
    attempted = record["attempts"]
    succeeded, errors, retries = (record[k] for k in ("succeeded", "errors", "retries"))
    if (not isinstance(attempted, list) or len(attempted) > len(names)
            or attempted != names[:len(attempted)]
            or not all(ns(v) for v in (succeeded, errors, retries))
            or succeeded + errors != len(attempted)):
        raise ValueError("SDO attempts do not match the selected physical profile")
    return attempted == names and not errors and not retries


def validate_cycle(record, names, origin, previous, planned):
    i, start, end = (record[k] for k in ("cycle_id", "first_read_start_ns", "last_value_ready_ns"))
    if (not all(ns(x) for x in (i, start, end)) or not 1 <= i <= planned
            or not origin <= start <= end or (previous is not None and
            (i <= previous["cycle_id"] or start <= previous["last_value_ready_ns"]))):
        raise ValueError("Cycle IDs or monotonic reading timestamps out of order")
    success = valid_attempts(record, names)
    readings = record["values"]
    if set(readings) != set(record["attempts"]):
        raise ValueError("Unexpected values in recorded SDOs")
    valid = success and all(valid_channel(k, v) for k, v in readings.items())
    if type(record["valid"]) is not bool or record["valid"] != valid:
        raise ValueError("Inconsistent cycle validity")


def is_contiguous(cycles):
    return len(cycles) == WINDOW and cycles[-1]["cycle_id"] - cycles[0]["cycle_id"] == WINDOW - 1


def assess_window(cycles, threshold_ns):
    if not is_contiguous(cycles):
        return "missing_cycle"
    if not all(c["valid"] for c in cycles):
        return "invalid_cycle"
    if any(b["last_value_ready_ns"] - a["last_value_ready_ns"] > threshold_ns
           for a, b in zip(cycles, cycles[1:])):
        return "long_gap"
    return None


def logged_commands(commands, comparison, cycles, origin):
    if comparison != "events":
        if commands:
            raise ValueError("Unexpected command trace in profile-only timing")
        return
    if (len(commands) != 6 or any(abs(c["target_rpm"]) != 300 or not ns(c["issue_ns"])
            or c["issue_ns"] < origin for c in commands)
            or any(a["issue_ns"] + 3_000_000_000 >= b["issue_ns"]
                   or a["target_rpm"] * b["target_rpm"] >= 0 for a, b in zip(commands, commands[1:]))):
        raise ValueError("Expected six alternating, disjoint commands on the observation clock")
    first, last = cycles[0]["first_read_start_ns"], cycles[-1]["last_value_ready_ns"]
    if (abs(first - commands[0]["issue_ns"]) > 5_000_000_000
            or commands[1]["issue_ns"] < first or commands[-1]["issue_ns"] + 3_000_000_000 > last):
        raise ValueError("Trace must cover every reversal through its +3 s deadline")


class TimingObserver:
    """Call in the telemetry worker immediately after each SDO cycle."""

    def __init__(self, bundle, meta, *, mode="live", clock=None):
        validate_metadata(meta)
        if mode not in ("live", "replay") or (mode == "live" and clock is not None):
            raise ValueError("Custom clocks are only accepted in replay")
        self.clock = perf_counter_ns if clock is None else clock
        self.meta = dict(meta)
        self.origin = self.clock()
        self.mode = mode
        spec = bundle.profile(meta["profile"])
        self.names = spec["sdo"]
        self.model, self.model_hash = bundle.model(KNOWN, spec["variant"])
        self.manifest_hash = bundle.manifest_sha256
        self.detector = ReversalDetector(bundle.detector) if meta["comparison"] == "events" else None
        self.reset_ns = round(bundle.detector.reset_gap_s * 1e9)
        self.cycles, self.windows, self.events = [], [], []
        self.pending = []
        self.closed = False
        self.last_observed_ns = self.origin

    def _mark(self, after):
        stamp = self.clock()
        if not ns(stamp) or stamp < max(after, self.last_observed_ns):
            raise ValueError("The collector and observer need a common monotonic clock")
        self.last_observed_ns = stamp
        return stamp

    def observe(self, cycle_id, readings, first_read_start_ns, last_value_ready_ns,
                attempts, succeeded, errors=0, retries=0):
        if self.closed:
            raise ValueError("Timing block already finished")
        attempts = list(attempts)
        values = {k: float(readings[k]) if valid_channel(k, readings.get(k)) else None for k in attempts}
        cycle = dict(cycle_id=cycle_id, first_read_start_ns=first_read_start_ns,
                     last_value_ready_ns=last_value_ready_ns, attempts=attempts,
                     succeeded=succeeded, errors=errors, retries=retries, values=values)
        cycle["valid"] = valid_attempts(cycle, self.names) and all(v is not None for v in values.values())
        validate_cycle(cycle, self.names, self.origin, self.cycles[-1] if self.cycles else None,
                       self.meta["planned_cycles"])
        # Detect and mark a ready streaming event before starting any window analysis.
        if self.detector and cycle["valid"]:
            elapsed = (last_value_ready_ns - self.origin) / 1e9
            result = self.detector.update(elapsed, values["statusword"], values["velocity"])
            if result:
                self.events.append(dict(cycle_id=cycle_id, direction=result.direction,
                                        event_ready_ns=self._mark(last_value_ready_ns)))
        self.cycles.append(cycle)

        window_id = (cycle_id - 1) // WINDOW
        if self.pending and (self.pending[0]["cycle_id"] - 1) // WINDOW != window_id:
            self.pending.clear()
        self.pending.append(cycle)
        if cycle_id % WINDOW:
            return
        invalid = assess_window(self.pending, self.reset_ns)
        if invalid:
            self.windows.append(dict(window_id=window_id, valid=False, reason=invalid))
        else:
            start = self._mark(last_value_ready_ns)
            label, warning = predict_window(self.model, [c["values"] for c in self.pending])
            ready = self._mark(start)
            self.windows.append(dict(window_id=window_id, valid=True,
                                     first_cycle=self.pending[0]["cycle_id"], last_cycle=cycle_id,
                                     first_read_start_ns=self.pending[0]["first_read_start_ns"],
                                     last_value_ready_ns=last_value_ready_ns,
                                     analysis_start_ns=start, decision_ready_ns=ready,
                                     prediction=label, warning=warning))
        self.pending.clear()

    def finish(self, commands=()):
        if self.closed or not self.cycles:
            raise ValueError("Empty block or already finished")
        commands = list(commands)
        logged_commands(commands, self.meta["comparison"], self.cycles, self.origin)
        end = self._mark(self.cycles[-1]["last_value_ready_ns"])
        self.closed = True
        return dict(schema="nirs-timing-v1", mode=self.mode, metadata=self.meta,
                    manifest_sha256=self.manifest_hash, model_sha256=self.model_hash,
                    clock_origin_ns=self.origin, clock_end_ns=end, commands=commands,
                    cycles=self.cycles, windows=self.windows, streaming_events=self.events)

