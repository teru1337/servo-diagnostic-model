"""Operator-started D1 pilot with synchronous two-channel publication timing."""

import argparse
import fcntl
import json
import platform
import signal
import sys
from datetime import datetime, timezone
from hashlib import sha256
from importlib.metadata import version
from math import isfinite
from pathlib import Path
from queue import SimpleQueue
from shutil import copyfile

from core.nirs_stand_sampling import SlottedTelemetryLogger
from core.telemetry import SIGNALS
from tools.collect_nirs_sessions import PhaseCommands, run_case
from tools.run_nirs_d1_phase import D1_PORT, access_check, digest, recording_metadata, request_stop
from tools.run_nirs_stand import DRIVE_AT_PORT, PORTS, PROJECT, SOURCE_FILES, STUDY, Trial, write_json


class PublicationLogger(SlottedTelemetryLogger):
    def __init__(self, *args, publication, **kwargs):
        self.publication = publication
        super().__init__(*args, **kwargs)

    def wait_for_slot(self, due_ns):
        return self.publication.wait_until(due_ns, self._stop)

    def finish_slots(self):
        self.publication.drain_tail(self._stop)


class PilotCapture(PhaseCommands):
    def __init__(self, args, folder, phase_ms, rpm, bundle, adapter, sources):
        super().__init__(adapter.ANCHORS, phase_ms)
        self.args, self.folder, self.bundle = args, folder, bundle
        self.adapter, self.sources = adapter, sources
        self.phase_ms, self.rpm = phase_ms, rpm
        self.sink = SimpleQueue()
        self.publication = None

    def check_pdo(self, controller):
        if controller.statusword() & 0x000C:
            raise RuntimeError("D1 must be Servo OFF with no Fault before the pilot")
        if controller.master.expected_wkc <= 0:
            raise RuntimeError("The stock PDO master did not establish an expected WKC")

    def save_setup(self, controller, *, session_id):
        slave = controller.slave
        ramps = {f"{index:04x}:00": int.from_bytes(slave.sdo_read(index, 0), "little")
                 for index in (0x6083, 0x6084)}
        if set(ramps.values()) != {10000}:
            raise RuntimeError(f"Unexpected D1 ramp readback: {ramps}")
        _, model_hash = self.bundle.model("drive-1", "V")
        setup = dict(
            drive="D1", interface=D1_PORT, port_order=PORTS, port_map=DRIVE_AT_PORT,
            operator=self.args.operator, physical_label=self.args.physical_label, load=self.args.load,
            metadata_evidence=self.args.metadata_evidence, profile="V", mode="PV", period_ns=self.adapter.PERIOD_NS,
            planned_cycles=self.adapter.CYCLES, native_clock="perf_counter_ns", velocity_divisor=10,
            sdo_channels=self.adapter.V_CHANNELS, sdo_objects=["6041:00", "606c:00"],
            publication_sink="queue.SimpleQueue.put in the SDO sampling thread",
            tail_wait_ns=self.adapter.WAIT_NS, final_budget_ms=self.args.max_close_to_final_ms,
            ramp_rpm_per_s=300, ramp_readback_ms=ramps, pdo_sleep_ms=controller._pump.period * 1000,
            expected_wkc=controller.master.expected_wkc, collector_revision=self.sources["revision"],
            collector_sha256=self.sources["files"], adapter_sha256=self.adapter.ADAPTER_SHA,
            manifest_sha256=self.bundle.manifest_sha256, model_sha256=model_hash,
            hostname=platform.node(), python=platform.python_version(), pysoem=version("pysoem"),
            numpy=sys.modules["numpy"].__version__,
            device=dict(name=slave.name, vendor=slave.man, product=slave.id, revision=slave.rev),
        )
        setup["setup_id"] = sha256(json.dumps(setup, sort_keys=True).encode()).hexdigest()[:16]
        setup_path = self.args.output / "setup.json"
        if setup_path.exists():
            if json.loads(setup_path.read_bytes())["setup_id"] != setup["setup_id"]:
                raise RuntimeError("The current setup differs from earlier pilot sessions")
        else:
            write_json(setup_path, setup)

        metadata = dict(session_id=session_id, setup_id=setup["setup_id"],
                        collector_revision=setup["collector_revision"], drive="D1", profile="V",
                        phase_ms=self.phase_ms, start_rpm=self.rpm, period_ns=self.adapter.PERIOD_NS,
                        planned_cycles=self.adapter.CYCLES)
        self.publication = self.adapter.PublicationCapture(self.bundle, metadata, self.publish)

    def publish(self, kind, data):
        self.sink.put((kind, data))

    def observe(self, slot, sample, start, ready, attempts, succeeded, errors, retries):
        self.publication.observe(slot, sample, start, ready, attempts, succeeded, errors, retries)
        self.observe_anchor(slot, ready)

    def save_trace(self):
        if self.publication is None:
            return None
        trace = self.publication.finish(self.commands)
        write_json(self.folder / "publication.json", trace)
        received = []
        while not self.sink.empty():
            kind, data = self.sink.get_nowait()
            received.append(dict(kind=kind, **data))
        write_json(self.folder / "queue-received.json", received)
        return trace


def snapshot(root, *extra_files):
    files = (*SOURCE_FILES, "tools/run_nirs_d1_phase.py", *extra_files)
    hashes = {name: digest(PROJECT / name) for name in files}
    revision = sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
    for name in files:
        dest = root / "collector-source" / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            copyfile(PROJECT / name, dest)
        if digest(dest) != hashes[name]:
            raise RuntimeError(f"Collector source changed since the first pilot session: {name}")
    return dict(revision=revision, files=hashes)


def record(args, adapter, report, bundle, signals, sources, phase, rpm, name):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    folder = args.output / "attempts" / f"{name}-{stamp}"
    folder.mkdir(parents=True)
    capture = PilotCapture(args, folder, phase, rpm, bundle, adapter, sources)
    write_json(folder / "attempt.json", dict(phase_ms=phase, start_rpm=rpm, port=D1_PORT, profile="V"))
    case = Trial(name, "pilot", "B1", "D1", D1_PORT, "REV_300", "pilot", "V",
                 adapter.CYCLES, rpm, "", 1).case(args.load)

    def logger(*positional, **kwargs):
        return PublicationLogger(*positional, planned_cycles=adapter.CYCLES, signals=signals,
                                 on_cycle=capture.observe, publication=capture.publication, **kwargs)

    try:
        try:
            access_check((D1_PORT,))
            status, _ = run_case(case, output_dir=folder, operator=args.operator, max_rpm=300,
                                 max_acceleration=300, allow_motion=args.allow_motion,
                                 period_ms=100, profile="V", scheduled_logger=logger, phase_capture=capture)
        finally:
            trace = capture.save_trace()
        if status:
            raise RuntimeError(f"Collector stopped with code {status}; see {folder / 'experiments.csv'}")
        result = report.check_session(bundle, trace)
        write_json(folder / "validation.json", result)
        copyfile(folder / "publication.json", args.output / f"{name}.json")
    except (Exception, KeyboardInterrupt) as exc:
        write_json(folder / "excluded.json", {"reason": repr(exc), "commands": capture.commands})
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kit", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--operator")
    parser.add_argument("--physical-label")
    parser.add_argument("--load")
    parser.add_argument("--max-close-to-final-ms", type=float)
    parser.add_argument("--allow-motion", action="store_true", required=True)
    args = parser.parse_args()
    args.kit, args.output = args.kit.resolve(), args.output.resolve()
    args.metadata_evidence = recording_metadata(args)
    sys.path[:0] = [str(args.kit / "nirs-window-link" / "pilot"), str(STUDY / "numpy-2.3.5")]
    import capture_publications as adapter
    import report_publications as report
    import numpy
    from frozen_model import FrozenModels
    from timing import select_signals

    try:
        if numpy.__version__ != "2.3.5":
            raise ValueError("The frozen model requires NumPy 2.3.5")
        budget = args.max_close_to_final_ms
        if budget is not None and (not isfinite(budget) or budget <= 0):
            raise ValueError("The optional final publication budget must be positive and finite")
        bundle = FrozenModels()
        signals = select_signals(bundle, "V", SIGNALS)
        for sig in (signal.SIGHUP, signal.SIGTERM):
            signal.signal(sig, request_stop)
        with (STUDY / "acquisition.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            access_check(PORTS)
            args.output.mkdir(parents=True, exist_ok=True)
            sources = snapshot(args.output, "tools/run_nirs_d1_publications.py")
            paths = []
            for phase, rpm in adapter.CELLS:
                name = f"d1-{phase}-{'plus' if rpm > 0 else 'minus'}"
                path = args.output / f"{name}.json"
                if not path.exists():
                    record(args, adapter, report, bundle, signals, sources, phase, rpm, name)
                paths.append(path)
            summary = report.summarize(bundle, [json.loads(p.read_bytes()) for p in paths],
                                       final_budget_ms=args.max_close_to_final_ms)
            summary["inputs_sha256"] = {p.name: digest(p) for p in paths}
            write_json(args.output / "pilot-summary.json", summary)
            print(f"Отчёт живого пилота: {args.output / 'pilot-summary.json'}")
            return 0 if summary["event_and_window_checks_pass"] else 2
    except KeyboardInterrupt:
        return 130
    except (ValueError, RuntimeError, OSError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    sys.exit(main())
