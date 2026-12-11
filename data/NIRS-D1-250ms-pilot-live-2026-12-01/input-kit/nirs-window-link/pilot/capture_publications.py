"""Passive observer for the timed D1 pilot. The lab collector owns all drive operations."""

from hashlib import sha256
from pathlib import Path
import sys
from time import perf_counter_ns

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from link import WINDOW, WindowFinalizer
from frozen_model import predict_window, valid_channel
from timing import ns, validate_cycle

SCHEMA = "nirs-d1-publication-250-v1"
MODEL_SHA = "c2c02351f01169bcc2aab21e619ef4ec15adebed8a103cff3e310ac52a3b69fa"
V_CHANNELS = ["statusword", "velocity"]
CELLS = ((725, 300), (775, -300), (775, 300), (725, -300))
ANCHORS = (101, 201, 301, 401, 501)
PERIOD_NS = 100_000_000
WAIT_NS = 250_000_000
CYCLES = 600
ADAPTER_SHA = sha256(Path(__file__).read_bytes() + (ROOT / "link.py").read_bytes()).hexdigest()


def check_meta(meta):
    if (not all(isinstance(meta.get(key), str) and meta[key].strip()
                for key in ("session_id", "setup_id", "collector_revision"))
            or meta.get("adapter_sha256") != ADAPTER_SHA
            or not all(type(meta.get(key)) is int for key in ("phase_ms", "start_rpm", "period_ns", "planned_cycles"))
            or (meta.get("phase_ms"), meta.get("start_rpm")) not in CELLS
            or meta.get("drive") != "D1" or meta.get("profile") != "V"
            or meta.get("period_ns") != PERIOD_NS or meta.get("planned_cycles") != CYCLES):
        raise ValueError("Unexpected pilot setup or trial")


class PublicationCapture:
    """Use on the sampling thread; publish accepts the record into the result sink."""

    def __init__(self, bundle, metadata, publish, *, mode="live", clock=None):
        self._meta = dict(metadata, adapter_sha256=ADAPTER_SHA)
        check_meta(self._meta)
        if not callable(publish) or mode not in ("live", "replay") or (clock is not None and mode == "live"):
            raise ValueError("Live capture needs a publisher and the native monotonic clock")
        if (bundle.manifest_sha256 != MODEL_SHA or bundle.profile("V")["sdo"] != V_CHANNELS
                or tuple(bundle.model("drive-1", "V")[0]["channels"]) != tuple(V_CHANNELS)):
            raise ValueError("Unexpected frozen D1 model or profile")
        self._clock = perf_counter_ns if clock is None else clock
        self.origin = self._clock()
        self._last_mark = self.origin
        self._mode = mode
        self._publish = publish
        self._model, self._model_sha = bundle.model("drive-1", "V")
        self._finalizer = WindowFinalizer(bundle.detector)
        if round(self._finalizer.wait * 1e9) != WAIT_NS:
            raise ValueError("Unexpected finalization timeout")
        self._samples = []
        self._events = []
        self._windows = []
        self._closed = False

    def _mark(self, earliest):
        stamp = self._clock()
        if not ns(stamp) or stamp < max(earliest, self._last_mark):
            raise ValueError("Collector and publisher must use the same monotonic clock")
        self._last_mark = stamp
        return stamp

    def observe(self, slot, sample, start_ns, ready_ns, attempts, succeeded, errors=0, retries=0):
        """Use in the collector's synchronous on_cycle callback, after the two reads."""
        if self._closed or slot != len(self._samples) + 1:
            raise ValueError("Closed capture or missing acquisition slot")
        attempts = list(attempts)
        record = dict(cycle_id=slot, first_read_start_ns=start_ns, last_value_ready_ns=ready_ns,
                      attempts=attempts, succeeded=succeeded, errors=errors, retries=retries,
                      values={name: sample.get(name) for name in attempts}, valid=True)
        validate_cycle(record, V_CHANNELS, self.origin, self._samples[-1] if self._samples else None, CYCLES)
        if (not all(valid_channel(name, record["values"][name]) for name in V_CHANNELS)
                or int(float(record["values"]["statusword"])) & 0x6F != 0x27):
            raise ValueError("Unexpected drive state in a motion sample")
        self._mark(ready_ns)
        self._samples.append(record)
        tick = (ready_ns-self.origin) / 1e9

        def early(event):
            data = dict(confirm_slot=event.slot+1, first_slot=event.first_slot+1, direction=event.direction,
                        sample_ready_ns=ready_ns)
            self._publish("early", dict(data, session_id=self._meta["session_id"]))
            self._events.append(dict(data, early_published_ns=self._mark(ready_ns)))

        def classify():
            return predict_window(self._model, [row["values"] for row in self._samples[-WINDOW:]])[0]

        _, ready = self._finalizer.update_with_callbacks(
            dict(cycle_id=slot, ts=tick, **record["values"]), early,
            classify if slot % WINDOW == 0 else None,
        )
        self._publish_windows(ready)

    @property
    def next_due_ns(self):
        deadline = self._finalizer.next_deadline
        return None if deadline is None else self.origin + round(deadline * 1e9)

    def _publish_windows(self, windows):
        for window in windows:
            close_ns = self._samples[window.start_slot + WINDOW - 1]["last_value_ready_ns"]
            due_ns = close_ns + WAIT_NS
            data = dict(start_slot=window.start_slot+1, prediction=window.prediction,
                        window_close_ns=close_ns, window_due_ns=due_ns)
            self._publish("window", dict(data, session_id=self._meta["session_id"]))
            self._windows.append(dict(data, window_published_ns=self._mark(due_ns)))

    def wait_until(self, next_sample_start_ns, stop):
        """Replace the sampler's inter-slot wait. Drain due labels on that same thread."""
        if self._closed or not ns(next_sample_start_ns):
            raise ValueError("Closed capture or invalid sampling target")
        while not stop.is_set():
            due = self.next_due_ns
            # Prefer the sample when it can start by the deadline. An imminent SDO
            # must never queue behind a timer advanced on a different thread.
            if due is None or due >= next_sample_start_ns:
                return stop.wait(max(0, (next_sample_start_ns - self._clock()) / 1e9))
            if stop.wait(max(0, (due + 1 - self._clock()) / 1e9)):
                return True
            stamp = self._clock()
            if stamp <= due:
                continue
            self._publish_windows(self._finalizer.advance((stamp-self.origin) / 1e9))
        return True

    def drain_tail(self, stop):
        """On the sampling thread, after the last requested cycle and before normal stop."""
        if len(self._samples) != CYCLES:
            raise ValueError("Incomplete pilot acquisition")
        due = self.next_due_ns
        if due is not None:
            self.wait_until(due + 1, stop)

    def finish(self, commands):
        """Call after the sampler joined. Even stopped attempts can be exported for audit."""
        if self._closed:
            raise ValueError("Pilot capture already closed")
        self._closed = True
        return dict(schema=SCHEMA, mode=self._mode, metadata=self._meta,
                    manifest_sha256=MODEL_SHA, model_sha256=self._model_sha,
                    clock_origin_ns=self.origin, clock_end_ns=self._mark(self.origin),
                    samples=self._samples, commands=list(commands), early=self._events, windows=self._windows)
