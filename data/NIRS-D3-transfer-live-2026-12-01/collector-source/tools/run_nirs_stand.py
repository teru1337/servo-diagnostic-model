"""One operator-started NIRS confirmation block, using the existing drive control."""

import argparse
import csv
import fcntl
import hashlib
import importlib.metadata
import json
import platform
import subprocess
import sys
from bisect import bisect_right
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

from core.nirs_stand_sampling import SlottedTelemetryLogger
from core.telemetry import SIGNALS
from tools.collect_nirs_sessions import Case, SCENARIOS, run_case


PROJECT = Path(__file__).resolve().parents[1]
STUDY = PROJECT / "lab_data" / "nirs-stand-confirmation-2026-11-23"
PORTS = ("eth1", "eth0", "eth3")
# Keep historical physical-drive labels. PORTS controls connection order only.
DRIVE_AT_PORT = {"eth1": "D2", "eth0": "D1", "eth3": "D3"}
PROFILE_ORDER = {"D1": ("F9", "V", "I"), "D2": ("V", "I", "F9"), "D3": ("I", "F9", "V")}
PERIOD_NS = 100_000_000
IDENTITY = (477, 24704)
FROZEN_SHA256 = "c2c02351f01169bcc2aab21e619ef4ec15adebed8a103cff3e310ac52a3b69fa"
MANIFEST_FIELDS = ("session_id", "drive", "scenario", "samples", "events", "planned_cycles", "shift")
PDO_POLICY = "stock-pp-pv-pdo-2ms-shared-master-lock"
SOURCE_FILES = (
    "core/ethercat_driver.py", "core/nirs_commands.py", "core/nirs_telemetry.py",
    "core/nirs_stand_sampling.py", "core/telemetry.py", "core/servo_commands.py",
    "tools/collect_nirs_sessions.py", "tools/run_nirs_stand.py", "utils/config.py",
)


@dataclass(frozen=True)
class Trial:
    trial_id: str
    phase: str
    series: str
    drive: str
    port: str
    scenario: str
    shift: str
    profile: str
    planned_cycles: int
    target_rpm: int
    matched_group: str
    order: int

    def case(self, load):
        regime, risk, _, settle, _, direction, note = SCENARIOS[self.scenario]
        return Case.from_row(dict(
            case_id=self.trial_id, drive_number=self.drive[1:], interface=self.port,
            repeat=1, dataset_split="test", scenario=self.scenario, regime_label=regime,
            risk_label=risk, duration_s=self.planned_cycles * PERIOD_NS / 1e9,
            settle_s=settle, target_rpm=self.target_rpm, acceleration=300, deceleration=300,
            half_period_s=10, load_type=load, direction=direction, operator_note=note,
        ))


def trials():
    def trial(phase, series, port, scenario, tag, *, shift="pilot", profile="F9",
              cycles=600, rpm=None, group=None, order=1):
        drive = DRIVE_AT_PORT[port]
        run_id = f"{phase}-{series}-{drive}-{tag}"
        return Trial(run_id, phase, series, drive, port, scenario, shift, profile,
                     cycles, SCENARIOS[scenario][4] if rpm is None else rpm,
                     group or run_id, order)

    first = PORTS[0]
    for scenario in SCENARIOS:
        yield trial("pilot", "A", first, scenario, scenario,
                    cycles=600 if scenario == "REV_300" else 100)
    yield trial("pilot", "B1", first, "REV_300", "CW", profile="V")
    for order, name in enumerate(PROFILE_ORDER[DRIVE_AT_PORT[first]], start=1):
        yield trial("pilot", "B2", first, "HOLD_ON", name, profile=name,
                    group="pilot-hold", order=order)

    for shift in (1, 2):
        shift_id = f"shift-{shift}"
        for port in PORTS:
            for scenario in SCENARIOS:
                if scenario != "REV_300":
                    yield trial("main", "A", port, scenario, f"{scenario}-S{shift}", shift=shift_id)
            for repeat in range(1, 6):
                rpm = 300 if (shift + repeat) % 2 == 0 else -300
                yield trial("main", "A", port, "REV_300", f"REV-S{shift}-R{repeat}",
                            shift=shift_id, rpm=rpm)
    for port in PORTS:
        drive = DRIVE_AT_PORT[port]
        for name, rpm in (("CW", 300), ("CCW", -300)):
            yield trial("main", "B1", port, "REV_300", name, profile="V", rpm=rpm,
                        shift="timing")
        for repeat in (1, 2):
            sequence = PROFILE_ORDER[drive]
            if repeat == 2:
                sequence = sequence[::-1]
            for order, name in enumerate(sequence, start=1):
                yield trial("main", "B2", port, "HOLD_ON", f"R{repeat}-{name}", profile=name,
                            shift="timing", group=f"main-{drive}-hold-{repeat}", order=order)


def csv_write(path, fields, rows, mode="x"):
    with path.open(mode, encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def write_json(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")


def load_bundle():
    sys.path[:0] = [str(STUDY / "numpy-2.3.5"), str(STUDY / "kit")]
    from frozen_model import FrozenModels
    bundle = FrozenModels(STUDY / "kit")
    if bundle.manifest_sha256 != FROZEN_SHA256:
        raise RuntimeError("frozen.json differs from the supplied, verified snapshot")
    return bundle


def check_links(ports):
    routes = json.loads(subprocess.check_output(["ip", "-json", "route", "show", "table", "all"]))
    routed = {route.get("dev") for route in routes if route.get("type") != "multicast"}
    indices = {}
    for port in ports:
        adapter = Path("/sys/class/net") / port
        if port in routed or (adapter / "carrier").read_text().strip() != "1":
            raise RuntimeError(f"{port}: нужен отдельный активный порт EtherCAT без IP-маршрутов")
        indices[int((adapter / "ifindex").read_text())] = port
    for line in Path("/proc/net/packet").read_text().splitlines()[1:]:
        fields = line.split()
        if len(fields) > 4 and fields[3].lower() in ("88a4", "0003"):
            if int(fields[4]) in indices:
                raise RuntimeError(f"{indices[int(fields[4])]} используется другим клиентом")


def inventory():
    """Initialize EtherCAT discovery in PREOP and read identity and scale."""
    import pysoem

    check_links(PORTS)
    devices = []
    for port in PORTS:
        master = pysoem.Master()
        opened = False
        item = {"interface": port, "drive": DRIVE_AT_PORT[port]}
        devices.append(item)
        try:
            master.open(port)
            opened = True
            if master.config_init() != 1:
                raise RuntimeError("Expected exactly one EtherCAT slave")
            if master.state_check(pysoem.PREOP_STATE, 500_000) != pysoem.PREOP_STATE:
                raise RuntimeError("PREOP not reached")
            slave = master.slaves[0]
            item.update(name=slave.name, vendor=slave.man, product=slave.id, revision=slave.rev)
            for name, index, subindex in (
                ("serial_1018_04", 0x1018, 4), ("p3_018", 0x2312, 0),
                ("statusword", 0x6041, 0), ("error_code", 0x603F, 0),
                ("accel_raw", 0x6083, 0), ("decel_raw", 0x6084, 0),
                ("monitor_1", 0x2011, 0), ("monitor_2", 0x2012, 0),
            ):
                raw = slave.sdo_read(index, subindex)
                if not raw:
                    raise RuntimeError(f"Empty SDO read {index:x}:{subindex}")
                item[name] = int.from_bytes(raw, "little")
            item["p3_018_x"] = item["p3_018"] & 15
            if ((slave.man, slave.id) != IDENTITY or item["p3_018_x"] or item["error_code"]
                    or item["statusword"] & 12):
                raise RuntimeError("Expected B3-E, Servo OFF, no error and speed scale 0.1 RPM")
        except Exception as exc:
            item["error"] = repr(exc)
        finally:
            if opened:
                master.close()
        print(json.dumps(item, ensure_ascii=False), flush=True)
    folder = STUDY / "inventory"
    folder.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    target = folder / f"devices-{stamp}.json"
    write_json(target, {"timestamp_utc": stamp, "devices": devices})
    print(target)
    return int(any("error" in device for device in devices))


def save_setup(bundle, inventory_path, load):
    import numpy
    from timing import select_signals

    data = json.loads(inventory_path.read_text(encoding="utf-8"))
    devices = {entry["interface"]: entry for entry in data["devices"]}
    if set(devices) != set(PORTS) or any(
        "error" in entry or entry["drive"] != DRIVE_AT_PORT[interface]
        or entry["p3_018_x"] != 0 or (entry["vendor"], entry["product"]) != IDENTITY
        for interface, entry in devices.items()
    ):
        raise ValueError("EtherCAT inventory is incomplete or incompatible with the drive mapping")
    setup = dict(
        computer=platform.node(), platform=platform.platform(), python=sys.version,
        numpy=numpy.__version__, soem=importlib.metadata.version("pysoem"),
        collector_sha256={name: hashlib.sha256((PROJECT / name).read_bytes()).hexdigest()
                          for name in SOURCE_FILES}, model_bundle_sha256=bundle.manifest_sha256,
        drive_map=DRIVE_AT_PORT, connection_order=PORTS, load=load, period_ns=PERIOD_NS,
        velocity="606Ch / 10, RPM with P3.018.X=0", current="unscaled raw 6078h",
        pdo_policy=PDO_POLICY, pdo=dict(sleep_s=0.002, rx_bytes=6, tx_bytes=6, io_lock="same per master"),
        profiles={name: [dict(object=f"{index:04x}:{subindex}", channel=channel)
                         for index, subindex, _, channel, _ in select_signals(bundle, name, SIGNALS)]
                  for name in ("F9", "V", "I", "F12")},
        inventory=data,
    )
    setup_id = "setup-" + hashlib.sha256(json.dumps(setup, sort_keys=True).encode()).hexdigest()[:16]
    folder = STUDY / "setups"
    folder.mkdir(exist_ok=True)
    target = folder / f"{setup_id}.json"
    if not target.exists():
        write_json(target, dict(setup_id=setup_id, **setup))
    return setup_id


def elapsed_seconds(stamp):
    seconds, nanos = divmod(stamp, 1_000_000_000)
    return f"{seconds}.{nanos:09d}"


class Capture:
    """Adapt the shared SDO cycle to the archive's quality and timing formats."""

    def __init__(self, bundle, trial, setup_id):
        from canonical import CHANNELS
        from timing import TimingObserver, select_signals

        self.trial = trial
        self.channels = CHANNELS
        self.signals = select_signals(bundle, trial.profile, SIGNALS)
        self.samples = []
        self.commands = []
        self.observer = None
        if trial.series != "A":
            self.observer = TimingObserver(bundle, dict(
                run_id=trial.trial_id, matched_group=trial.matched_group,
                comparison="events" if trial.series == "B1" else "profiles",
                profile=trial.profile, order=trial.order, drive=trial.drive,
                scenario=trial.scenario, setup_id=setup_id, pdo_policy=PDO_POLICY,
                period_ns=PERIOD_NS, planned_cycles=trial.planned_cycles,
            ))

    def observe(self, slot, sample, start_ns, ready_ns, attempts, succeeded, errors, retries):
        scenario = self.trial.scenario
        word = sample["statusword"]
        if scenario == "IDLE_OFF" and word & 4:
            raise RuntimeError("Operation enabled during IDLE_OFF")
        if scenario != "IDLE_OFF" and word & 0x6F != 0x27:
            raise RuntimeError("Operation not enabled during the recording")
        speed = sample.get("velocity")
        if speed is not None and scenario != "REV_300":
            limit = 30 if self.trial.target_rpm else 5
            if abs(speed - self.trial.target_rpm) > limit:
                raise RuntimeError("Velocity inconsistent with the selected steady state")
        if self.observer is not None:
            self.observer.observe(slot, sample, start_ns, ready_ns, attempts, succeeded, errors, retries)
        else:
            self.samples.append(dict(cycle_id=slot, ts=elapsed_seconds(ready_ns),
                                     **{name: sample[name] for name in self.channels}))

    def command(self, stamp, target):
        self.commands.append(dict(issue_ns=stamp, target_rpm=target))


def save_quality_session(bundle, trial, capture, folder, session_id):
    from quality import analyze_session

    samples = folder / "samples.csv"
    events = folder / "events-monotonic.csv"
    commands = [dict(ts=elapsed_seconds(c["issue_ns"]), event="velocity_command",
                     target_rpm=c["target_rpm"]) for c in capture.commands]
    csv_write(samples, ("cycle_id", "ts", *capture.channels), capture.samples)
    csv_write(events, ("ts", "event", "target_rpm"), commands)
    metadata = dict(session_id=session_id, drive=trial.drive, scenario=trial.scenario,
                    planned_cycles=trial.planned_cycles, shift=trial.shift)
    result = analyze_session(bundle, metadata, capture.samples, commands, "known")
    coverage = dict(result["coverage"], complete=result["complete"])
    if trial.scenario == "REV_300":
        window_starts = [float(row["ts"]) for row in capture.samples
                         if (row["cycle_id"] - 1) % bundle.config["window"]["samples"] == 0]
        phases = []
        for event in commands[1:]:
            t = float(event["ts"])
            preceding = bisect_right(window_starts, t) - 1
            phases.append(t - window_starts[preceding] if preceding >= 0 else None)
        coverage["reversal_phase_after_first_sample_s"] = phases
    write_json(folder / "coverage.json", coverage)
    if not result["complete"]:
        raise RuntimeError(f"Incomplete quality session: {coverage}")
    root = STUDY / trial.phase / "A"
    manifest = root / "manifest.csv"
    temporary = manifest.with_suffix(".tmp")
    old = []
    if manifest.exists():
        with manifest.open(encoding="utf-8", newline="") as stream:
            old = list(csv.DictReader(stream))
    csv_write(temporary, MANIFEST_FIELDS, old + [dict(
        metadata, samples=str(samples.relative_to(root)), events=str(events.relative_to(root)),
    )], mode="w")
    temporary.replace(manifest)


def record(trial, args, bundle):
    from timing_report import analyze_trace

    setup_id = save_setup(bundle, args.inventory, args.load_setup)
    check_links((trial.port,))
    root = STUDY / trial.phase / trial.series
    parent = root / "attempts"
    parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    folder = parent / f"{trial.trial_id}-{stamp}"
    if any(parent.glob(f"{trial.trial_id}-*/accepted.json")):
        raise ValueError(f"This planned block is already recorded: {trial.trial_id}")
    manifest = root / "manifest.csv"
    if manifest.exists():
        with manifest.open(encoding="utf-8", newline="") as stream:
            if any(Path(row["samples"]).parent.name.startswith(trial.trial_id + "-")
                   for row in csv.DictReader(stream)):
                raise ValueError(f"This session is already in the manifest: {trial.trial_id}")
    folder.mkdir()
    capture = Capture(bundle, trial, setup_id)
    write_json(folder / "attempt.json", dict(trial=asdict(trial), setup_id=setup_id,
                                            operator=args.operator, started_utc=stamp))
    logger = partial(SlottedTelemetryLogger, planned_cycles=trial.planned_cycles,
                     signals=capture.signals, on_cycle=capture.observe)
    try:
        code, session_id = run_case(
            trial.case(args.load_setup), output_dir=folder, operator=args.operator,
            max_rpm=args.max_rpm, max_acceleration=args.max_acceleration,
            allow_motion=args.allow_motion, period_ms=PERIOD_NS // 1_000_000, profile=trial.profile,
            scheduled_logger=logger, on_velocity_command=capture.command,
        )
        if code:
            raise RuntimeError(f"Collector stopped with code {code}. See {folder / 'experiments.csv'}")
        if trial.series == "A":
            save_quality_session(bundle, trial, capture, folder, session_id)
        else:
            trace = capture.observer.finish(capture.commands if trial.series == "B1" else ())
            trace_path = folder / "timing.json"
            write_json(trace_path, trace)
            result = analyze_trace(bundle, trace)
            write_json(folder / "timing-check.json", result)
            if not result["complete"]:
                raise RuntimeError(f"Incomplete timing block: {result['coverage']}")
        write_json(folder / "accepted.json", {"session_id": session_id, "setup_id": setup_id})
    except (Exception, KeyboardInterrupt) as exc:
        write_json(folder / "excluded.json", {"reason": repr(exc), "commands": capture.commands})
        raise
    print(f"Принята запись {trial.trial_id}: {folder}")


def report(phase, bundle):
    from lab_io import checksum
    from quality import run as quality_report
    from timing_report import summarise

    directory = STUDY / phase
    a = directory / "A"
    timing_files = sorted(p.parent / "timing.json" for category in ("B1", "B2")
                          for p in (directory / category / "attempts").glob("*/accepted.json"))
    if not (a / "manifest.csv").exists() and not timing_files:
        raise ValueError(f"No completed blocks in {phase}")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    if (a / "manifest.csv").exists():
        target = directory / f"quality-{stamp}.json"
        write_json(target, quality_report(a, shadow=True, bundle=bundle))
        print(target)
    if timing_files:
        traces = [json.loads(p.read_text(encoding="utf-8")) for p in timing_files]
        timing = summarise(bundle, traces)
        timing["input_sha256"] = {str(p.relative_to(directory)): checksum(p) for p in timing_files}
        target = directory / f"timing-{stamp}.json"
        write_json(target, timing)
        print(target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="Verify models and print the experiment plan without equipment")
    commands.add_parser("probe", help="Read inventory in PREOP from the operator's terminal")
    reports = commands.add_parser("report", help="Build reports for completed sessions of one phase")
    reports.add_argument("phase", choices=("pilot", "main"))
    run = commands.add_parser("run", help="Record one preplanned block")
    run.add_argument("trial_id")
    run.add_argument("--inventory", required=True, type=Path)
    run.add_argument("--operator", required=True)
    run.add_argument("--load-setup", required=True)
    run.add_argument("--allow-motion", action="store_true")
    run.add_argument("--max-rpm", type=int)
    run.add_argument("--max-acceleration", type=int)
    args = parser.parse_args()
    plan = {trial.trial_id: trial for trial in trials()}
    if args.command == "check":
        bundle = load_bundle()
        print(f"SHA-256 frozen.json: {bundle.manifest_sha256}; models: {len(bundle.models)}")
        for trial in plan.values():
            print(trial.trial_id, trial.port, trial.scenario, trial.profile, trial.target_rpm)
        return 0
    if args.command == "report":
        report(args.phase, load_bundle())
        return 0
    with (STUDY / "acquisition.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.command == "probe":
            return inventory()
        if args.trial_id not in plan:
            parser.error("Unknown trial. Use check to see the plan.")
        if not args.operator.strip() or not args.load_setup.strip():
            parser.error("Record the operator and the actual mechanical load")
        record(plan[args.trial_id], args, load_bundle())
    return 0


if __name__ == "__main__":
    sys.exit(main())
