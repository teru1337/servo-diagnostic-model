"""Record one operator-started D3 transfer block, then score the completed campaign."""

import argparse
import csv
import fcntl
import json
import platform
import signal
import sys
from datetime import datetime, timezone
from functools import partial
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from statistics import median

from core.nirs_stand_sampling import SlottedTelemetryLogger
from tools.collect_nirs_sessions import PhaseCommands, run_case
from tools.run_nirs_d1_phase import access_check, digest, recording_metadata, request_stop
from tools.run_nirs_d1_publications import snapshot
from tools.run_nirs_stand import (
    Capture as QualityCapture, DRIVE_AT_PORT, IDENTITY, PDO_POLICY, PORTS, STUDY,
    Trial, csv_write, elapsed_seconds, write_json,
)

D3_PORT = next(port for port, drive in DRIVE_AT_PORT.items() if drive == "D3")
FIELDS = ("session_id", "setup_id", "shift", "samples", "events")
EVENT_FIELDS = ("ts", "event", "target_rpm", "done_ts")


class TransferCapture(PhaseCommands):
    def __init__(self, bundle, scorer, trial, folder, setup, phase):
        super().__init__(scorer.ANCHORS, phase)
        self.quality = QualityCapture(bundle, trial, setup["setup_id"])
        self.samples = self.quality.samples
        self.channels = self.quality.channels
        self.folder, self.setup = folder, setup
        self.rpm = trial.target_rpm

    def observe(self, slot, sample, start, ready, attempts, succeeded, errors, retries):
        if (tuple(attempts) != self.channels or succeeded != len(self.channels)
                or errors or retries or slot != len(self.samples) + 1):
            raise ValueError(f"Incomplete F9 acquisition at slot {slot}")
        self.quality.observe(slot, sample, start, ready, attempts, succeeded, errors, retries)
        self.observe_anchor(slot, ready)

    def check_pdo(self, controller):
        if controller.statusword() & 0x000C:
            raise RuntimeError("D3 must be Servo OFF with no Fault before the session")
        device = self.setup["device"]
        slave = controller.slave
        if ((slave.man, slave.id, slave.rev) != (device["vendor"], device["product"], device["revision"])
                or controller.master.expected_wkc <= 0):
            raise RuntimeError("D3 identity or expected PDO working counter differs from the preflight")

    def save_setup(self, controller, *, session_id):
        slave = controller.slave
        ramps = {f"{index:04x}:00": int.from_bytes(slave.sdo_read(index, 0), "little")
                 for index in (0x6083, 0x6084)}
        if self.rpm and set(ramps.values()) != {10000}:
            raise RuntimeError(f"Unexpected D3 ramp readback: {ramps}")
        write_json(self.folder / "hardware.json", dict(
            session_id=session_id, setup_id=self.setup["setup_id"], mode=controller.mode.upper(),
            ramps_ms=ramps, expected_wkc=controller.master.expected_wkc,
            pdo_sleep_ms=controller._pump.period*1000,
        ))

    def write_exports(self):
        csv_write(self.folder / "samples.csv", ("cycle_id", "ts", *self.channels), self.samples)
        commands = [dict(ts=elapsed_seconds(c["issue_ns"]), event="velocity_command",
                         target_rpm=c["target_rpm"], done_ts=elapsed_seconds(c["done_ns"]))
                    for c in self.commands if c["done_ns"] is not None]
        csv_write(self.folder / "events.csv", EVENT_FIELDS, commands)
        write_json(self.folder / "commands.json", self.commands)

    def check_reversals(self):
        values = [(float(s["ts"]), float(s["velocity"])) for s in self.samples]
        result = []
        for command in self.commands[1:]:
            issue, done = command["issue_ns"]/1e9, command["done_ns"]/1e9
            rpm = command["target_rpm"]
            before = [v for t, v in values if issue-.5 <= t <= issue-.1]
            after = [v for t, v in values if done+2.5 <= t <= done+3]
            if (min(len(before), len(after)) < 3 or abs(median(before)+rpm) > 30
                    or abs(median(after)-rpm) > 30):
                raise ValueError(f"Measured speed did not confirm reversal {command['seq']}")
            result.append(dict(seq=command["seq"], before_rpm=median(before), after_rpm=median(after)))
        return result


def setup_passport(args, scorer, bundle, numpy):
    inventory = json.loads(args.inventory.read_bytes())
    devices = inventory["devices"]
    if tuple(d["interface"] for d in devices) != PORTS or any(
        item.get("error") or item["drive"] != DRIVE_AT_PORT[item["interface"]]
        or (item["vendor"], item["product"]) != IDENTITY or item["p3_018_x"]
        or item["error_code"] or item["statusword"] & 12 for item in devices
    ):
        raise ValueError("A successful PREOP inventory for eth1, eth0, eth3 is required")
    device = next(d for d in devices if d["interface"] == D3_PORT)
    sources = snapshot(args.output, "tools/run_nirs_d1_publications.py", "tools/run_nirs_d3_transfer.py")
    setup = dict(
        drive="D3", interface=D3_PORT, physical_label=args.physical_label, load=args.load,
        operator=args.operator, metadata_evidence=args.metadata_evidence,
        interface_association="confirmed by operator at start", measurement="live",
        connection_order=PORTS, port_map=DRIVE_AT_PORT, device=device,
        inventory_timestamp_utc=inventory["timestamp_utc"], inventory_sha256=digest(args.inventory),
        profile="F9", sdo_channels=scorer.CHANNELS, period_ms=100, planned_cycles=scorer.CYCLES,
        velocity_divisor=10, current_scale="raw", clock="perf_counter_ns",
        modes={"IDLE_OFF": "PP Servo OFF", "HOLD_ON": "PP", "CW_300": "PV", "CCW_300": "PV", "REV_300": "PV"},
        ramp_rpm_per_s=300, specified_ramp_readback_ms=10000, pdo_policy=PDO_POLICY,
        model_bundle_sha256=bundle.manifest_sha256,
        model_sha256={v: bundle.model("drive-3", v)[1] for v in ("F", "V", "I")},
        collector_revision=sources["revision"], collector_sha256=sources["files"],
        plan_sha256=digest(args.kit / "nirs-transfer" / "plan.csv"), scorer_sha256=digest(Path(scorer.__file__)),
        host=platform.node(), python=platform.python_version(), numpy=numpy.__version__, pysoem=version("pysoem"),
    )
    setup["setup_id"] = sha256(json.dumps(setup, sort_keys=True).encode()).hexdigest()[:16]
    path = args.output / "setup.json"
    if path.exists():
        if json.loads(path.read_bytes())["setup_id"] != setup["setup_id"]:
            raise ValueError("The campaign setup changed; sessions cannot be mixed")
    else:
        write_json(path, setup)
    return setup


def record(args, entry, block, scorer, bundle, setup):
    name = entry["trial_id"]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    folder = args.output / "attempts" / f"{name}-{stamp}"
    folder.mkdir(parents=True)
    trial = Trial(name, "main", "A", "D3", D3_PORT, entry["scenario"], block, "F9", scorer.CYCLES,
                  int(entry["start_rpm"]), "", 1)
    capture = TransferCapture(bundle, scorer, trial, folder, setup, int(entry["phase_ms"] or 0))
    write_json(folder / "attempt.json", dict(entry, shift=block, started_utc=stamp, setup_id=setup["setup_id"]))
    logger = partial(SlottedTelemetryLogger, planned_cycles=scorer.CYCLES,
                     signals=capture.quality.signals, on_cycle=capture.observe)
    try:
        try:
            access_check((D3_PORT,))
            status, session = run_case(
                trial.case(args.load), output_dir=folder, operator=args.operator, max_rpm=300,
                max_acceleration=300, allow_motion=args.allow_motion, profile="F9",
                scheduled_logger=logger, phase_capture=capture,
            )
        finally:
            capture.write_exports()
        if status:
            raise RuntimeError(f"{name}: collector stopped with code {status}; see experiments.csv")
        paths = {key: (folder/f"{key}.csv").relative_to(args.output).as_posix()
                 for key in ("samples","events")}
        manifest_entry = dict(entry, session_id=session, setup_id=setup["setup_id"], shift=block, **paths)
        samples = scorer.read_csv(folder/"samples.csv", ("cycle_id", "ts", *scorer.CHANNELS))
        events = scorer.read_csv(folder/"events.csv", EVENT_FIELDS)
        score = scorer.score_case(bundle, manifest_entry, samples, events)
        actual = capture.check_reversals()
        windows = len(score["forecast"]["F"])
        if windows != 29:
            raise ValueError(f"{name}: expected 29 comparable windows, got {windows}")
        write_json(folder / "validation.json", dict(coverage=score["coverage"], windows=windows,
                    scheduled_reversals=actual, rev_windows=sum(r["label"] == "REV" for r in score["forecast"]["F"])))
        print(f"{name}: принято, 600 отсчётов, {windows} окон, {len(actual)} проверенных реверсов.", flush=True)
        return manifest_entry
    except (Exception, KeyboardInterrupt) as exc:
        write_json(folder / "excluded.json", {"reason": repr(exc), "commands": capture.commands})
        raise


def run_block(args, scorer, bundle, setup, plan):
    path = args.output / "manifest.csv"
    fields = (*plan[0], *FIELDS)
    prior = scorer.read_csv(path, fields) if path.exists() else []
    selected = {row["trial_id"]: row for row in prior}
    block = f"block-{args.block}"
    pending = [row for row in plan if row["trial_id"] not in selected]
    if pending and int(pending[0]["block"]) < args.block:
        raise ValueError(f"Finish block {pending[0]['block']} before block {args.block}")
    started = datetime.now(timezone.utc).isoformat()
    for entry in pending:
        if int(entry["block"]) != args.block:
            continue
        try:
            session = record(args, entry, block, scorer, bundle, setup)
        except ValueError as exc:
            print(f"{entry['trial_id']}: проверка выгрузки не пройдена ({exc}); повтор после штатного останова.", flush=True)
            session = record(args, entry, block, scorer, bundle, setup)
        selected[entry["trial_id"]] = session
        tmp = path.with_suffix(".tmp")
        csv_write(tmp, fields, (selected[r["trial_id"]] for r in plan if r["trial_id"] in selected), mode="w")
        tmp.replace(path)
    block_path = args.output / f"{block}.json"
    if not block_path.exists():
        write_json(block_path, dict(block=block, block_run_start_utc=started,
                    finished_utc=datetime.now(timezone.utc).isoformat(),
                    trials=[r["trial_id"] for r in plan if int(r["block"]) == args.block]))
    if len(selected) == len(plan) and not (args.output/"transfer-summary.json").exists():
        write_json(args.output/"transfer-summary.json", scorer.run(args.output))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kit", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--inventory", required=True, type=Path)
    parser.add_argument("--block", required=True, type=int, choices=(1, 2, 3))
    parser.add_argument("--operator")
    parser.add_argument("--physical-label")
    parser.add_argument("--load")
    parser.add_argument("--confirm-d3-on-eth3", action="store_true", required=True)
    parser.add_argument("--allow-motion", action="store_true", required=True)
    args = parser.parse_args()
    args.kit, args.output, args.inventory = (p.resolve() for p in (args.kit, args.output, args.inventory))
    args.metadata_evidence = recording_metadata(args, drive="D3", interface=D3_PORT)
    sys.path[:0] = [str(args.kit/"nirs-transfer"), str(STUDY/"numpy-2.3.5")]
    import numpy
    import score_transfer as scorer

    try:
        if numpy.__version__ != "2.3.5":
            raise ValueError("The frozen models require NumPy 2.3.5")
        bundle = scorer.FrozenModels()
        plan = scorer.plan()
        with (args.kit/"nirs-transfer"/"plan.csv").open(newline="", encoding="utf-8") as file:
            if list(csv.DictReader(file)) != plan or bundle.manifest_sha256 != scorer.FROZEN_SHA:
                raise ValueError("The plan or frozen model bundle differs from the transfer protocol")
        for sig in (signal.SIGHUP, signal.SIGTERM):
            signal.signal(sig, request_stop)
        with (STUDY/"acquisition.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            access_check(PORTS)
            args.output.mkdir(parents=True, exist_ok=True)
            setup = setup_passport(args, scorer, bundle, numpy)
            run_block(args, scorer, bundle, setup, plan)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"{exc}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
