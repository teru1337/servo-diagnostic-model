"""Strict telemetry with real SDO profiles and per-cycle monotonic timestamps."""
import csv
import json
import struct
import time
from .telemetry import TelemetryLogger as BaseLogger, SIGNALS

PROFILES = {
    'full': tuple(s[3] for s in SIGNALS),
    'statusword_velocity': ('statusword', 'velocity'),
}
CYCLE_COLUMNS = ('cycle_id', 'ts', 'first_read_start_ns', 'last_value_ready_ns',
                 'requested', 'succeeded', 'errors', 'application_retries',
                 'profile', 'error_details', 'attempted_names')

class TelemetryLogger(BaseLogger):
    def __init__(self, *args, profile='full', signals=None, on_cycle=None,
                 on_timed_sample=None, **kwargs):
        if signals is None:
            names = PROFILES[profile]
            signals = [s for s in SIGNALS if s[3] in names]
        self.velocity_scale = kwargs.pop('velocity_scale', 1)
        self._payload_bytes = 0
        self._read_failures = 0
        self._sample_read_ms = []
        super().__init__(*args, signals=signals, **kwargs)
        self.profile = profile
        self.on_cycle = on_cycle
        self.on_timed_sample = on_timed_sample
        self.first_ts = None
        self.cycle_id = 0
        self.cycle_stream = None
        self.cycle_writer = None
        self.ready_times = []

    def _setup_delta_monitors(self):
        if self._reads_delta_monitors():
            super()._setup_delta_monitors()

    def _reads_delta_monitors(self):
        return any(s[3] in {'dc_bus_voltage', 'drive_temp'} for s in self.signals)

    def stop(self):
        if self._thread is None:
            return
        self._stop.set()
        self._thread.join(timeout=5.0)
        if self._thread.is_alive():
            raise RuntimeError("Telemetry thread did not stop in 5 seconds")
        self._thread = None
        print("[telemetry] stopped")

    def _probe(self):
        super()._probe()
        missing = {s[3] for s in self.signals} - {s[3] for s in self._available}
        if missing:
            raise RuntimeError(f'Required telemetry unavailable: {sorted(missing)}')
        if self._reads_delta_monitors():
            for index, expected in ((0x2011,14), (0x2012,16)):
                actual = int.from_bytes(self.slave.sdo_read(index,0), 'little')
                if actual != expected:
                    raise RuntimeError(f'Monitor {index:x}: {actual} != {expected}')
        self.cycle_stream = self.db_path.with_suffix('.cycles.csv').open('x',newline='',encoding='utf-8')
        self.cycle_writer = csv.DictWriter(self.cycle_stream,fieldnames=CYCLE_COLUMNS)
        self.cycle_writer.writeheader()
        self.cycle_stream.flush()

    def _read_sample(self, *, slot_id=None):
        sample = {'ts': time.time()}
        if self.first_ts is None:
            self.first_ts = sample['ts']
        failures = []
        attempted = []
        word_start_ns = word_ready_ns = None
        first_read_start_ns = time.perf_counter_ns()
        for index, sub, fmt, name, _ in self._available:
            try:
                attempted.append(name)
                if self.on_timed_sample is not None and name == 'statusword':
                    with self.controller._lock:
                        word_start_ns = time.perf_counter_ns()
                        try:
                            raw = self.slave.sdo_read(index, sub)
                        finally:
                            word_ready_ns = time.perf_counter_ns()
                else:
                    raw = self.slave.sdo_read(index, sub)
                value = struct.unpack(fmt, raw[:struct.calcsize(fmt)])[0]
                sample[name] = value / self.velocity_scale if name == 'velocity' else value
                self._payload_bytes += len(raw)
            except Exception as exc:
                sample[name] = None
                failures.append({'object':hex(index),'channel':name,'error':repr(exc)})
                self._read_failures += 1
                break
        last_value_ready_ns = time.perf_counter_ns()
        self.cycle_id = self.cycle_id + 1 if slot_id is None else slot_id
        succeeded = len(attempted) - len(failures)
        row = dict(cycle_id=self.cycle_id, ts=sample['ts'],
                   first_read_start_ns=first_read_start_ns,
                   last_value_ready_ns=last_value_ready_ns,
                   requested=len(attempted), succeeded=succeeded,
                   errors=len(failures),application_retries=0,profile=self.profile,
                   error_details=json.dumps(failures,ensure_ascii=False),
                   attempted_names=json.dumps(attempted))
        try:
            if self.on_timed_sample is not None:
                self.on_timed_sample(
                    self.cycle_id, sample, first_read_start_ns, word_start_ns, word_ready_ns,
                    last_value_ready_ns, attempted, succeeded, len(failures),
                )
            if failures:
                raise RuntimeError(f'SDO read failed: {failures}')
            if sample.get('error_code', 0) or sample.get('statusword', 0) & 8:
                raise RuntimeError('Drive fault or error_code in telemetry')
            if self.on_cycle is not None:
                self.on_cycle(self.cycle_id, sample, first_read_start_ns, last_value_ready_ns,
                              attempted, succeeded, errors=0, retries=0)
        finally:
            self.cycle_writer.writerow(row)
            self.cycle_stream.flush()
        self._sample_read_ms.append((last_value_ready_ns-first_read_start_ns)/1e6)
        for channel, nominal, derived in [('current','rated_current','current_A'),('torque','rated_torque','torque_Nm')]:
            value, rated = sample.get(channel), sample.get(nominal)
            sample[derived] = value*rated/1e6 if value is not None and rated else None
        return sample

    def _run(self):
        try:
            super()._run()
        finally:
            if self.cycle_stream:
                self.cycle_stream.close()
