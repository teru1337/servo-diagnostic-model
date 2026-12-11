"""Nominal slots for the confirmation protocol, using the штатный SDO reader."""

from threading import Event
from time import perf_counter_ns

from core.nirs_telemetry import TelemetryLogger


class SlottedTelemetryLogger(TelemetryLogger):
    """Use one monotonic grid; a late cycle leaves skipped slots unfilled."""

    def __init__(self, *args, planned_cycles, **kwargs):
        super().__init__(*args, **kwargs)
        self.planned_cycles = planned_cycles
        self.period_ns = round(self.period * 1_000_000_000)
        if planned_cycles < 1 or self.period_ns < 1:
            raise ValueError("The run needs a positive slot count and period")
        self.ready = Event()
        self.finished = Event()
        self.schedule_start_ns = None
        self.schedule_end_ns = None

    def wait_for_slot(self, due_ns):
        remaining = (due_ns - perf_counter_ns()) / 1e9
        return self._stop.wait(max(0, remaining))

    def finish_slots(self):
        pass

    def _sample_slots(self):
        grid = self.schedule_start_ns
        slot = 1
        last_commit = grid
        while slot <= self.planned_cycles and not self._stop.is_set():
            due_ns = grid + (slot - 1) * self.period_ns
            if self.wait_for_slot(due_ns):
                break
            now = perf_counter_ns()
            slot = max(slot, (now - grid) // self.period_ns + 1)
            if slot > self.planned_cycles:
                break
            self._insert(self._read_sample(slot_id=slot))
            slot += 1
            if now - last_commit >= 1_000_000_000:
                self._conn.commit()
                last_commit = now

    def _run(self):
        try:
            self._conn = self._open_db()
            try:
                self._probe()
                self.schedule_start_ns = perf_counter_ns()
                self.schedule_end_ns = self.schedule_start_ns + self.planned_cycles * self.period_ns
                self.ready.set()
                self._sample_slots()
                if not self._stop.is_set():
                    self.finish_slots()
            finally:
                try:
                    self._conn.commit()
                finally:
                    self._conn.close()
        except Exception as exc:
            self.error = exc
            print(f"[telemetry] error: {exc}")
        finally:
            try:
                if self.cycle_stream:
                    self.cycle_stream.close()
            except OSError as exc:
                if self.error is None:
                    self.error = exc
            finally:
                self.ready.set()
                self.finished.set()
