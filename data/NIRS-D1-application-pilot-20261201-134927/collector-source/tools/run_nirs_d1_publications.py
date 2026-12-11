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
from queue import Empty, SimpleQueue
from shutil import copyfile
from tempfile import NamedTemporaryFile
from time import perf_counter_ns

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



class ApplicationDelivery:
    """Drain the collector queue directly on the telemetry UI thread."""

    def __init__(self, application, tab, consumer_type):
        self.application, self.tab, self.consumer_type = application, tab, consumer_type
        self.queue = SimpleQueue()
        self.received = []
        self.consumer = None

    def begin(self, session_id):
        self.consumer = self.consumer_type(session_id, self.tab.apply_window)
        self.tab.reset_window()

    def drain(self):
        while True:
            try:
                kind, payload = self.queue.get_nowait()
            except Empty:
                break
            self.received.append(dict(kind=kind, **payload))
            if kind != "window":
                continue
            error_count = len(self.consumer.errors)
            try:
                self.consumer.consume(payload)
            except Exception as exc:
                if len(self.consumer.errors) == error_count:
                    self.consumer.errors.append(dict(
                        session_id=self.consumer.session_id, start_slot=payload.get("start_slot"),
                        time_ns=perf_counter_ns(), code="consumer_failed", detail=repr(exc),
                    ))
                self.consumer.errors[-1].update(
                    payload_session_id=payload.get("session_id"), payload_start_slot=payload.get("start_slot"),
                )

    def checkpoint(self):
        self.drain()
        self.application.processEvents()
        if self.tab.stop_requested:
            raise KeyboardInterrupt

    def finish(self, session_id, failure):
        if self.consumer is None:
            self.begin(session_id)
        self.drain()
        if failure is not None:
            self.consumer.record_acquisition_error(failure)
        self.consumer.finish(30)
        return self.consumer.ready, self.consumer.errors

class PilotCapture(PhaseCommands):
    def __init__(self, args, folder, phase_ms, rpm, bundle, adapter, sources, delivery):
        super().__init__(adapter.ANCHORS, phase_ms)
        self.args, self.folder, self.bundle = args, folder, bundle
        self.adapter, self.sources = adapter, sources
        self.phase_ms, self.rpm = phase_ms, rpm
        self.delivery = delivery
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
            consumer="ui/tabs/telemetry_tab.py::TelemetryTab.apply_window",
            consumer_ready_point="after QLabel.setText and the telemetry tab state update on the Qt main thread",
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
        self.delivery.begin(session_id)
        self.publication = self.adapter.PublicationCapture(self.bundle, metadata, self.publish)

    def publish(self, kind, data):
        self.delivery.queue.put((kind, data))

    def observe(self, slot, sample, start, ready, attempts, succeeded, errors, retries):
        self.publication.observe(slot, sample, start, ready, attempts, succeeded, errors, retries)
        self.observe_anchor(slot, ready)

    def reversal_due(self, index, controller, logger):
        return super().reversal_due(index, controller, logger, self.delivery.checkpoint)

    def save_trace(self):
        if self.publication is None:
            return None
        trace = self.publication.finish(self.commands)
        write_json(self.folder / "publication.json", trace)
        return trace


def snapshot(root):
    files = (*SOURCE_FILES, "tools/run_nirs_d1_phase.py", "tools/run_nirs_d1_publications.py",
             "ui/tabs/telemetry_tab.py", "launch_application_pilot.sh")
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


def record(args, adapter, report, bundle, signals, sources, phase, rpm, name, delivery):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    folder = args.output / "attempts" / f"{name}-{stamp}"
    folder.mkdir(parents=True)
    capture = PilotCapture(args, folder, phase, rpm, bundle, adapter, sources, delivery)
    write_json(folder / "attempt.json", dict(phase_ms=phase, start_rpm=rpm, port=D1_PORT, profile="V"))
    case = Trial(name, "pilot", "B1", "D1", D1_PORT, "REV_300", "pilot", "V",
                 adapter.CYCLES, rpm, "", 1).case(args.load)

    def logger(*positional, **kwargs):
        return PublicationLogger(*positional, planned_cycles=adapter.CYCLES, signals=signals,
                                 on_cycle=capture.observe, publication=capture.publication, **kwargs)

    failure = None
    session_id = folder.name
    try:
        try:
            access_check((D1_PORT,))
            status, session_id = run_case(case, output_dir=folder, operator=args.operator, max_rpm=300,
                                 max_acceleration=300, allow_motion=args.allow_motion,
                                 period_ms=100, profile="V", scheduled_logger=logger, phase_capture=capture,
                                 checkpoint=delivery.checkpoint)
        finally:
            trace = capture.save_trace()
        if status:
            raise RuntimeError(f"Collector stopped with code {status}; see {folder / 'experiments.csv'}")
        result = report.check_session(bundle, trace)
        write_json(folder / "validation.json", result)
    except (Exception, KeyboardInterrupt) as exc:
        failure = repr(exc)
        write_json(folder / "excluded.json", {"reason": failure, "commands": capture.commands})
        raise
    finally:
        ready, errors = delivery.finish(session_id, failure)
        write_json(folder / "consumer-ready.json", ready)
        write_json(folder / "consumer-errors.json", errors)
        write_json(folder / "queue-received.json", delivery.received)
        if failure is None:
            copyfile(folder / "publication.json", args.output / f"{name}.json")
        update_consumer_logs(args.output)


def update_consumer_logs(output):
    accepted = {json.loads(p.read_bytes())["metadata"]["session_id"] for p in output.glob("d1-*.json")}
    for name in ("consumer-ready.json", "consumer-errors.json"):
        records = [row for p in sorted(output.glob(f"attempts/*/{name}"))
                   for row in json.loads(p.read_bytes())
                   if name == "consumer-errors.json" or row["session_id"] in accepted]
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=output, delete=False) as stream:
            json.dump(records, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        temporary = Path(stream.name)
        temporary.chmod(0o644)
        temporary.replace(output / name)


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
    from application_consumer import ApplicationWindowConsumer
    from frozen_model import FrozenModels
    from PyQt6.QtWidgets import QApplication
    from ui.tabs.telemetry_tab import TelemetryTab
    from verify_integration import verify
    from timing import select_signals

    try:
        if numpy.__version__ != "2.3.5":
            raise ValueError("The frozen model requires NumPy 2.3.5")
        budget = args.max_close_to_final_ms
        if budget is not None and (not isfinite(budget) or budget <= 0):
            raise ValueError("The optional final publication budget must be positive and finite")
        if (adapter.SCHEMA, adapter.WAIT_NS, budget) != ("nirs-d1-publication-250-integration-v1", 250_000_000, 300):
            raise ValueError("This pilot requires the integration kit, 250 ms wait and 300 ms budget")
        application = QApplication([])
        tab = TelemetryTab(None, publication_pilot=True)
        tab.setWindowTitle("НИРС D1 · итоговая метка в приложении")
        tab.show()
        application.processEvents()
        bundle = FrozenModels()
        signals = select_signals(bundle, "V", SIGNALS)
        for sig in (signal.SIGHUP, signal.SIGTERM):
            signal.signal(sig, request_stop)
        with (STUDY / "acquisition.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            access_check(PORTS)
            args.output.mkdir(parents=True, exist_ok=True)
            sources = snapshot(args.output)
            paths = []
            for phase, rpm in adapter.CELLS:
                name = f"d1-{phase}-{'plus' if rpm > 0 else 'minus'}"
                path = args.output / f"{name}.json"
                if not path.exists():
                    record(args, adapter, report, bundle, signals, sources, phase, rpm, name,
                           ApplicationDelivery(application, tab, ApplicationWindowConsumer))
                paths.append(path)
            summary = report.summarize(bundle, [json.loads(p.read_bytes()) for p in paths],
                                       final_budget_ms=args.max_close_to_final_ms)
            summary["inputs_sha256"] = {p.name: digest(p) for p in paths}
            write_json(args.output / "pilot-summary.json", summary)
            update_consumer_logs(args.output)
            result = verify(args.output)
            write_json(args.output / "integration-verdict.json", result)
            print(f"Отчёт живого пилота: {args.output / 'integration-verdict.json'}")
            return 0 if result["passed"] else 2
    except KeyboardInterrupt:
        return 130
    except (ValueError, RuntimeError, OSError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    sys.exit(main())
