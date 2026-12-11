"""Record the D1 phase experiment one operator-started session at a time."""

import argparse
import csv
import fcntl
import getpass
import hashlib
import json
import os
import platform
import signal
import socket
import sys
from datetime import datetime, timezone
from functools import partial
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from zipfile import ZIP_DEFLATED, ZipFile

from core.nirs_stand_sampling import SlottedTelemetryLogger
from core.telemetry import SIGNALS
from tools.collect_nirs_sessions import PhaseCommands, _wait_for_logger_signal, run_case
from tools.run_nirs_stand import (
    DRIVE_AT_PORT, PORTS, PROJECT, SOURCE_FILES, STUDY, Trial as StandTrial,
    check_links, csv_write, write_json,
)

D1_PORT = next(port for port, drive in DRIVE_AT_PORT.items() if drive == "D1")


def recording_metadata(args, *, drive="D1", interface=D1_PORT):
    supplied = {
        field: (getattr(args, field) or "").strip()
        for field in ("operator", "physical_label", "load")
    }
    operator = os.environ.get("SUDO_USER") or getpass.getuser()
    defaults = {
        "operator": (operator, "login"),
        "physical_label": (f"{drive} по схеме подключения, {interface}; физическая маркировка не подтверждена",
                           "interface_map"),
        "load": ("Фактическая нагрузка и оснастка не установлены", "unknown"),
    }
    evidence = {}
    for field, (default, source) in defaults.items():
        setattr(args, field, supplied[field] or default)
        evidence[field] = "operator" if supplied[field] else source
    return evidence


def access_check(ports):
    check_links(ports)
    failures = []
    for port in ports:
        try:
            with socket.socket(socket.AF_PACKET, socket.SOCK_RAW, 0) as probe:
                probe.bind((port, 0))
        except OSError as exc:
            failures.append(f"{port}: {exc}")
    if failures:
        raise RuntimeError("EtherCAT packet socket: " + ", ".join(failures))


def request_stop(_signum, _frame):
    # Reuse the collector's Ctrl+C path, including deferred interrupts in cleanup.
    signal.raise_signal(signal.SIGINT)


def load_plan(kit, protocol):
    with (kit / "plan.csv").open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    expected = [{name: str(value) for name, value in row.items()} for row in protocol.csv_rows()]
    if rows != expected:
        raise ValueError("plan.csv differs from the frozen experiment")
    return [protocol.Trial(**{
        key: value if key in ("trial_id", "block") else int(value)
        for key, value in row.items() if key != "target_phase_ms"
    }) for row in rows]


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class Capture(PhaseCommands):
    def __init__(self, root, folder, args, trial, modules):
        self.root, self.folder, self.args, self.trial = root, folder, args, trial
        self.protocol, self.pdo_row, self.analysis = modules
        super().__init__(self.protocol.ANCHOR_SLOTS, trial.target_phase_ms)
        self.samples, self.frames = [], []
        self.good_frame = Event()
        self.setup_id = None

    def sample(self, slot, values, start, word_start, word_ready, ready, attempts, succeeded, errors):
        self.samples.append(dict(
            cycle_id=slot, cycle_start_ns=start, word_start_ns=word_start, word_ready_ns=word_ready,
            sample_ready_ns=ready, attempts=json.dumps(attempts), succeeded=succeeded, errors=errors,
            retries=0, **{name: values.get(name) for name in self.protocol.CHANNELS},
        ))
        if not errors:
            self.observe_anchor(slot, ready)

    @staticmethod
    def read_uint(slave, index, subindex, width):
        raw = slave.sdo_read(index, subindex)
        if len(raw) != width:
            raise RuntimeError(f"Unexpected SDO size at {index:04x}:{subindex:02x}")
        return int.from_bytes(raw, "little")

    def check_pdo(self, controller):
        slave = controller.slave
        count = self.read_uint(slave, 0x1C13, 0, 1)
        assigned = [self.read_uint(slave, 0x1C13, sub, 2) for sub in range(1, count + 1)]
        entries = {
            f"{index:04x}": [self.read_uint(slave, index, sub, 4)
                             for sub in range(1, self.read_uint(slave, index, 0, 1) + 1)]
            for index in assigned
        }
        words = [word for group in entries.values() for word in group]
        expected = controller.master.expected_wkc
        self.pdo = dict(assignment_1c13=[f"{index:04x}" for index in assigned],
                        entries={index: [f"{word:08x}" for word in group]
                                 for index, group in entries.items()}, expected_wkc=expected)
        write_json(self.folder / "pdo-mapping.json", self.pdo)
        if (not words or words[0] != 0x60410010 or expected <= 0 or len(assigned) != len(entries)
                or sum(word & 255 for word in words) != len(slave.input) * 8):
            raise RuntimeError(f"Cannot confirm 6041:00 at TxPDO bit 0: {self.pdo}")
        word = self.read_uint(slave, 0x6041, 0, 2)
        if word & 0x000C:
            raise RuntimeError(f"Expected Servo OFF with no Fault, got statusword 0x{word:04x}")

        def observe(send, ready, wkc, image):
            self.frames.append(self.pdo_row(len(self.frames) + 1, send, ready, wkc, expected, image))
            if wkc == expected:
                self.good_frame.set()

        controller.capture_statusword_pdo(expected, observe)
        _wait_for_logger_signal(self.good_frame, 1, controller, None)
        self.pdo.update(object="6041:00", offset_bits=0, size_bits=16, byte_order="little",
                        mapping_verified=True, nominal_sleep_ms=controller._pump.period * 1000)

    def save_setup(self, controller, *, session_id):
        slave = controller.slave
        accel = self.read_uint(slave, 0x6083, 0, 4)
        decel = self.read_uint(slave, 0x6084, 0, 4)
        if (accel, decel) != (10000, 10000):
            raise RuntimeError(f"Unexpected ramp readback 6083/6084: {accel}/{decel}")
        sources = {name: digest(PROJECT / name) for name in (*SOURCE_FILES, "tools/run_nirs_d1_phase.py")}
        kit_digests = {name: digest(self.args.kit / name)
                       for name in ("capture.py", "protocol.py", "plan.csv", "analyze_d1.py")}
        mapping = [dict(channel=name, object=f"{index:04x}:{sub:02x}")
                   for index, sub, _, name, _ in self.signals()]
        setup = dict(
            drive="D1", physical_label=self.args.physical_label, interface=D1_PORT, mode="PV",
            velocity_divisor=10, period_ms=self.trial.period_ms, clock="perf_counter_ns",
            measurement="live", load=self.args.load,
            software=f"Python {platform.python_version()}, PySOEM {version('pysoem')}, "
                     f"NumPy {self.analysis.np.__version__}, PDO sleep {self.pdo['nominal_sleep_ms']:g} ms",
            computer=platform.node(), source_sha256=sources, kit_source_sha256=kit_digests,
            ramp_parameters=f"300 rpm/s each, 6083:00={accel} ms, 6084:00={decel} ms",
            model_sha256=self.protocol.MODEL_SHA, sdo_channels=list(self.protocol.CHANNELS),
            sdo_mapping=mapping, pdo=self.pdo, port_order=list(PORTS), drive_map=DRIVE_AT_PORT,
            metadata_evidence={field: self.args.metadata_evidence[field]
                               for field in ("physical_label", "load")},
            device=dict(name=slave.name, vendor=slave.man, product=slave.id, revision=slave.rev),
        )
        self.setup_id = hashlib.sha256(json.dumps(setup, sort_keys=True).encode()).hexdigest()[:16]
        setup["setup_id"] = self.setup_id
        write_json(self.folder / "setup.json", setup)
        path = self.root / "setup.json"
        if path.exists():
            if json.loads(path.read_text(encoding="utf-8")) != setup:
                raise RuntimeError("Setup differs from earlier attempts. Use a separate recording folder.")
        else:
            write_json(path, setup)

    def signals(self):
        by_name = {spec[3]: spec for spec in SIGNALS}
        return [by_name[name] for name in self.protocol.CHANNELS]

    def tables(self):
        paths = {}
        for filename, fields, records in (
            ("samples", self.protocol.SAMPLE_COLUMNS, self.samples),
            ("pdo", self.protocol.PDO_COLUMNS, self.frames),
            ("commands", self.protocol.COMMAND_COLUMNS, self.commands),
        ):
            path = self.folder / f"{filename}.csv"
            csv_write(path, fields, records)
            paths[filename] = path.relative_to(self.root).as_posix()
        return paths


def package(root, report):
    coverage = []
    for trial, session in report["sessions"].items():
        for index, event in enumerate(session.get("events", ()), 1):
            coverage.append(dict(
                trial_id=trial, reversal=index, state=event["state"], frames=event["frames"],
                coverage_ok=event["coverage_ok"], max_blind_gap_ms=event["max_blind_gap_ms"],
                phase_ok=event["phase_ok"], motion_ok=event["motion_ok"],
            ))
    csv_write(root / "coverage.csv",
              ("trial_id", "reversal", "state", "frames", "coverage_ok", "max_blind_gap_ms",
               "phase_ok", "motion_ok"), coverage, mode="w")
    files = sorted(p for p in root.rglob("*") if p.is_file() and not p.name.startswith("."))
    sums = root / "SHA256SUMS"
    sums.write_text("".join(f"{digest(p)}  {p.relative_to(root).as_posix()}\n"
                            for p in files if p != sums), encoding="utf-8")
    archive = root.with_name(root.name + "-verified.zip")
    with TemporaryDirectory(dir=archive.parent) as temporary:
        staged = Path(temporary) / archive.name
        with ZipFile(staged, "x", compression=ZIP_DEFLATED) as out:
            for path in sorted(set(files) | {sums}):
                out.write(path, path.relative_to(root))
        staged.replace(archive)
    print(archive)


def record(args, modules, bundle, trials):
    protocol, _, analysis = modules
    root = args.output
    manifest = root / "manifest.csv"
    rows = analysis.read_csv(manifest, protocol.MANIFEST_COLUMNS) if manifest.exists() else []
    completed = {row["trial_id"] for row in rows}
    trial = next((item for item in trials if item.trial_id == args.trial), None)
    if trial is None:
        raise ValueError(f"Unknown trial: {args.trial}")
    pending = next((item for item in trials if item.trial_id not in completed), None)
    if trial.trial_id in completed:
        previous = analysis.run(root, bundle)
        if not (args.retry and pending is None and trial.block != "pilot"
                and not previous["progress"]["main"]["complete"]):
            raise ValueError("Trial already accepted; --retry is for an incomplete final phase check")
    elif trial != pending:
        raise ValueError(f"Next trial in plan: {pending.trial_id}")
    setup_path = root / "setup.json"
    if setup_path.exists():
        setup = json.loads(setup_path.read_text(encoding="utf-8"))
        if (setup["measurement"], setup["physical_label"], setup["load"]) != (
                "live", args.physical_label, args.load):
            raise RuntimeError("Previous setup differs. Use a separate recording folder.")
    if trial.block != "pilot":
        pilot = analysis.run(root, bundle)
        if pilot["measurement"] != "live" or not pilot["progress"]["pilot"]["complete"]:
            raise RuntimeError("A live pilot report must qualify before main recordings")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    folder = root / "attempts" / f"{trial.trial_id}-{stamp}"
    folder.mkdir(parents=True)
    write_json(folder / "attempt.json", dict(trial_id=trial.trial_id, block=trial.block,
                                             operator=args.operator, target_phase_ms=trial.target_phase_ms,
                                             physical_label=args.physical_label, load=args.load,
                                             metadata_evidence=args.metadata_evidence))
    capture = Capture(root, folder, args, trial, modules)
    try:
        access_check((D1_PORT,))
        case = StandTrial(trial.trial_id, trial.block, "A", "D1", D1_PORT, "REV_300",
                          trial.block, "F9", trial.cycles, trial.start_rpm, "", 1).case(args.load)
        logger = partial(SlottedTelemetryLogger, planned_cycles=trial.cycles,
                         signals=capture.signals(), on_timed_sample=capture.sample)
        try:
            code, session_id = run_case(
                case, output_dir=folder, operator=args.operator, max_rpm=args.max_rpm,
                max_acceleration=args.max_acceleration, allow_motion=args.allow_motion,
                period_ms=trial.period_ms, profile="F9", scheduled_logger=logger, phase_capture=capture,
            )
        finally:
            paths = capture.tables()
        if code:
            raise RuntimeError(f"Collector returned {code}; see experiments.csv and the raw logs")
        setup = json.loads(setup_path.read_text(encoding="utf-8"))
        tables = [analysis.read_csv(root / paths[key], columns) for key, columns in (
            ("samples", protocol.SAMPLE_COLUMNS), ("pdo", protocol.PDO_COLUMNS),
            ("commands", protocol.COMMAND_COLUMNS),
        )]
        result = analysis.analyze_trial(bundle, setup, trial, session_id, *tables)
        write_json(folder / "validation.json", result)
        if not result["qualified"]:
            raise RuntimeError("Session failed the coverage, motion or phase check; see validation.json")
        entry = dict(trial_id=trial.trial_id, session_id=session_id, setup_id=capture.setup_id, **paths)
        updated = {row["trial_id"]: row for row in rows}
        updated[trial.trial_id] = entry
        temporary = root / ".manifest.tmp"
        csv_write(temporary, protocol.MANIFEST_COLUMNS,
                  (updated[item.trial_id] for item in trials if item.trial_id in updated), mode="w")
        temporary.replace(manifest)
    except (Exception, KeyboardInterrupt) as exc:
        write_json(folder / "excluded.json", {"reason": repr(exc)})
        raise

    report = analysis.run(root, bundle)
    stage = "pilot" if trial.block == "pilot" else "main"
    target = root / f"{stage}-report-{stamp}.json"
    write_json(target, report)
    print(target)
    if len(updated) == len(trials):
        if report["measurement"] == "live" and report["progress"]["main"]["complete"]:
            package(root, report)
        else:
            return 2
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="Check the three ports without sending Ethernet frames")
    run = commands.add_parser("record", help="Run one trial after operator approval")
    export = commands.add_parser("package", help="Package existing live data after revalidation")
    for command in (run, export):
        command.add_argument("--kit", type=Path, required=True)
        command.add_argument("--output", type=Path, required=True)
    run.add_argument("trial")
    run.add_argument("--operator", help="Defaults to the operator's login")
    run.add_argument("--physical-label", help="Actual label, if verified at the stand")
    run.add_argument("--load", help="Actual load and fixture, if known")
    run.add_argument("--allow-motion", action="store_true", required=True)
    run.add_argument("--max-rpm", type=int, choices=(300,), required=True)
    run.add_argument("--max-acceleration", type=int, choices=(300,), required=True)
    run.add_argument("--retry", action="store_true")
    args = parser.parse_args()
    try:
        if args.command == "check":
            access_check(PORTS)
            print("Packet socket available on eth1, eth0, eth3")
            return 0
        if args.command == "record":
            args.metadata_evidence = recording_metadata(args)
        args.kit, args.output = args.kit.resolve(), args.output.resolve()
        sys.path[:0] = [str(args.kit), str(STUDY / "numpy-2.3.5")]
        import analyze_d1 as analysis
        import protocol
        from capture import pdo_row

        if analysis.np.__version__ != "2.3.5":
            raise RuntimeError("The kit requires NumPy 2.3.5")
        trials = load_plan(args.kit, protocol)
        bundle = analysis.FrozenModels()
        if bundle.manifest_sha256 != protocol.MODEL_SHA or tuple(bundle.profile("F9")["sdo"]) != protocol.CHANNELS:
            raise RuntimeError("Frozen model or F9 profile differs from the protocol")
        with (STUDY / "acquisition.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if args.command == "package":
                report = analysis.run(args.output, bundle)
                if report["measurement"] != "live" or not all(
                        report["progress"][stage]["complete"] for stage in ("pilot", "main")):
                    raise RuntimeError("Only a qualified live pilot and main series can be packaged")
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
                write_json(args.output / f"main-report-{stamp}.json", report)
                package(args.output, report)
                return 0
            for sig in (signal.SIGHUP, signal.SIGTERM):
                signal.signal(sig, request_stop)
            args.output.mkdir(parents=True, exist_ok=True)
            return record(args, (protocol, pdo_row, analysis), bundle, trials)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    sys.exit(main())
