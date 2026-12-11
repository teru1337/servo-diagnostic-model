"""План и поштучный сбор размеченных сессий трёх EtherCAT-приводов.

Запуск одной сессии в отдельном процессе; основной UI должен быть закрыт.
Не создаёт искусственных неисправностей и не помечает переходы как норму.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import signal
import threading
import csv
import struct
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from core.csv_schema import ALLOWED_REGIME_LABELS, ALLOWED_RISK_LABELS
from core.lab_export import export_samples_to_csv
from core.lab_session import LabSessionMetadata, append_experiment
from tools.validate_lab_csv import validate_csv

DEFAULT_PLAN = Path("protocols/three_drive_sessions.csv")
DEFAULT_OUTPUT = Path("lab_data/three_drive")
PLAN_COLUMNS = (
    "case_id", "drive_number", "interface", "repeat", "dataset_split",
    "scenario", "regime_label", "risk_label", "duration_s", "settle_s",
    "target_rpm", "acceleration", "deceleration", "half_period_s",
    "load_type", "direction", "operator_note",
)

# Режимы с достоверной меткой на всём интервале записи. Для постоянной
# скорости логгер запускается лишь после достижения целевой скорости.
SCENARIOS = {
    "IDLE_OFF": ("idle", "normal", 60, 0, 0, "none",
                 "Servo OFF, вал неподвижен"),
    "HOLD_ON": ("holding", "normal", 60, 3, 0, "none",
                "Servo ON, удержание текущей позиции"),
    "CW_300": ("constant_speed", "normal", 60, 10, 300, "cw",
               "Установившееся вращение по часовой стрелке"),
    "CCW_300": ("constant_speed", "normal", 60, 10, -300, "ccw",
                "Установившееся вращение против часовой стрелки"),
    "REV_300": ("reversal", "transition", 60, 0, 300, "both",
                "Реверс каждые 10 с; переходный режим"),
}


@dataclass(frozen=True)
class Case:
    case_id: str
    drive_number: int
    interface: str
    repeat: int
    dataset_split: str
    scenario: str
    regime_label: str
    risk_label: str
    duration_s: float
    settle_s: float
    target_rpm: int
    acceleration: int
    deceleration: int
    half_period_s: float
    load_type: str
    direction: str
    operator_note: str

    @classmethod
    def from_row(cls, row: dict[str, str]) -> "Case":
        case = cls(
            case_id=row["case_id"], drive_number=int(row["drive_number"]),
            interface=row["interface"].strip(), repeat=int(row["repeat"]),
            dataset_split=row["dataset_split"], scenario=row["scenario"],
            regime_label=row["regime_label"], risk_label=row["risk_label"],
            duration_s=float(row["duration_s"]), settle_s=float(row["settle_s"]),
            target_rpm=int(row["target_rpm"]), acceleration=int(row["acceleration"]),
            deceleration=int(row["deceleration"]),
            half_period_s=float(row["half_period_s"]),
            load_type=row["load_type"], direction=row["direction"],
            operator_note=row["operator_note"],
        )
        if (case.scenario not in SCENARIOS or case.regime_label not in ALLOWED_REGIME_LABELS
                or case.risk_label not in ALLOWED_RISK_LABELS
                or case.drive_number not in (1, 2, 3) or not case.interface
                or case.dataset_split not in ("train", "test")
                or case.duration_s <= 0 or case.settle_s < 0
                or case.acceleration <= 0 or case.deceleration <= 0
                or case.half_period_s <= 0):
            raise ValueError(f"Некорректная строка плана: {case.case_id}")
        expected_regime, expected_risk, _duration, _settle, expected_rpm, expected_direction, _note = SCENARIOS[case.scenario]
        matched_rpm = abs(case.target_rpm) if case.scenario == "REV_300" else case.target_rpm
        if ((case.regime_label, case.risk_label) != (expected_regime, expected_risk)
                or matched_rpm != expected_rpm or case.direction != expected_direction):
            raise ValueError(f"Метки не соответствуют сценарию {case.case_id}")
        return case


def prepare_plan(path: Path, interfaces: list[str]) -> list[Case]:
    if len(interfaces) != 3 or len(set(interfaces)) != 3 or any(not s for s in interfaces):
        raise ValueError("Нужны три различных EtherCAT-интерфейса")
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    for drive_number, interface in enumerate(interfaces, start=1):
        for scenario, (regime, risk, duration, settle, rpm, direction, note) in SCENARIOS.items():
            for repeat in (1, 2, 3):
                row = dict(
                    case_id=f"D{drive_number}_{scenario}_R{repeat:02d}",
                    drive_number=drive_number, interface=interface, repeat=repeat,
                    dataset_split="test" if repeat == 3 else "train",
                    scenario=scenario, regime_label=regime, risk_label=risk,
                    duration_s=duration, settle_s=settle, target_rpm=rpm,
                    acceleration=300, deceleration=300, half_period_s=10,
                    load_type="no_load", direction=direction, operator_note=note,
                )
                rows.append(row)
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=PLAN_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    return [Case.from_row(row) for row in rows]


def load_plan(path: Path) -> list[Case]:
    with path.open(newline="", encoding="utf-8") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != list(PLAN_COLUMNS):
            raise ValueError("Неверный заголовок плана сессий")
        cases = [Case.from_row(row) for row in reader]
    ids = [case.case_id for case in cases]
    if len(ids) != len(set(ids)):
        raise ValueError("В плане повторяются case_id")
    return cases


def _check_health(controller, logger=None, checkpoint=None) -> None:
    if checkpoint is not None:
        checkpoint()
    if logger is not None and logger.error is not None:
        raise RuntimeError(f"Ошибка логгера: {logger.error}")
    pump = controller._pump
    if pump is None or pump.error is not None or not pump.is_alive():
        raise RuntimeError(f"Ошибка EtherCAT PDO: {pump.error if pump else 'остановлен'}")
    if controller.statusword() & 0x0008:
        raise RuntimeError("Привод сообщил Fault в statusword")


def _wait(seconds: float, controller, logger=None, checkpoint=None) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        _check_health(controller, logger, checkpoint)
        interval = 0.005 if checkpoint is not None else 0.1
        time.sleep(min(interval, max(0, deadline - time.monotonic())))
    _check_health(controller, logger, checkpoint)


def _wait_for_speed(controller, rpm: int, timeout: float) -> None:
    """Не размечать разгон как постоянную скорость."""
    deadline = time.monotonic() + timeout
    stable = 0
    tolerance = max(15, abs(rpm) * 0.1)
    while time.monotonic() < deadline:
        _check_health(controller)
        raw = controller.slave.sdo_read(0x606C, 0)
        actual = struct.unpack("<i", raw[:4])[0] / 10
        stable = stable + 1 if abs(actual - rpm) <= tolerance else 0
        if stable >= 5:
            return
        time.sleep(0.2)
    raise RuntimeError(f"Скорость {rpm} RPM не стабилизировалась за {timeout} с")


def _write_events(path: Path, events: list[tuple[float, str, int]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(("ts", "event", "target_rpm"))
        writer.writerows(events)


def _wait_for_logger_signal(event, seconds, controller, logger, checkpoint=None):
    deadline = time.monotonic() + seconds
    interval = 0.005 if checkpoint is not None else 0.05
    while not event.wait(timeout=interval):
        _check_health(controller, logger, checkpoint)
        if time.monotonic() > deadline:
            raise RuntimeError("Истёк срок ожидания готовности логгера")
    _check_health(controller, logger, checkpoint)


class PhaseCommands:
    """Anchor reversals to completed sample slots and keep the original write times."""

    def __init__(self, anchor_slots, target_phase_ms):
        self.anchors = {slot: threading.Event() for slot in anchor_slots}
        self.anchor_times = {}
        self.target_phase_ns = target_phase_ms * 1_000_000
        self.commands = []

    def observe_anchor(self, slot, ready_ns):
        if slot in self.anchors:
            self.anchor_times[slot] = ready_ns
            self.anchors[slot].set()

    def reversal_due(self, index, controller, logger, checkpoint=None):
        slot = tuple(self.anchors)[index - 1]
        deadline = logger.schedule_start_ns + slot * logger.period_ns
        _wait_for_logger_signal(self.anchors[slot], max(0, (deadline - time.perf_counter_ns()) / 1e9),
                                controller, logger, checkpoint)
        return self.anchor_times[slot] + self.target_phase_ns

    def command(self, due, issue, done, target):
        self.commands.append(dict(seq=len(self.commands), due_ns=due, issue_ns=issue,
                                  done_ns=done, target_rpm=target))


@contextmanager
def _defer_cleanup_interrupts():
    """Finish STOP/Servo OFF even if SIGINT arrives during normal cleanup."""
    state = {"requested": False}
    previous = None
    if threading.current_thread() is threading.main_thread():
        def defer(_signum, _frame):
            state["requested"] = True
        previous = signal.signal(signal.SIGINT, defer)
    try:
        yield state
    finally:
        if previous is not None:
            signal.signal(signal.SIGINT, previous)


def run_case(case: Case, *, output_dir: Path, operator: str,
             max_rpm: int | None, max_acceleration: int | None,
             allow_motion: bool, period_ms: int = 100, profile: str = "full",
             scheduled_logger=None, on_velocity_command=None, phase_capture=None,
             checkpoint=None) -> tuple[int, str]:
    """Выполнить одну сессию. Возвращает (код, идентификатор сессии)."""
    if period_ms < 50 or period_ms > 2000:
        raise ValueError("period_ms должен быть в диапазоне 50..2000")
    motion = case.target_rpm != 0
    if phase_capture is not None and (case.scenario != "REV_300" or scheduled_logger is None):
        raise ValueError("Фазовая запись требует REV_300 и слотового логгера")
    if motion:
        if not allow_motion or max_rpm is None or max_acceleration is None:
            raise ValueError("Для движения нужны --allow-motion, --max-rpm и --max-acceleration")
        if (abs(case.target_rpm) > max_rpm or max_rpm > 1500
                or max(case.acceleration, case.deceleration) > max_acceleration
                or max_acceleration > 5000):
            raise ValueError("Сценарий превышает подтверждённые пределы стенда")

    from core import ethercat_driver, nirs_commands as servo_commands
    from core.nirs_telemetry import TelemetryLogger

    session_id = f"{case.case_id}_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}"
    db_path = output_dir / "raw" / f"{session_id}.sqlite3"
    csv_path = output_dir / "exports" / f"telemetry_{session_id}.csv"
    events_path = output_dir / "events" / f"{session_id}_events.csv"
    journal = output_dir / "experiments.csv"
    for folder in (db_path.parent, csv_path.parent, events_path.parent):
        folder.mkdir(parents=True, exist_ok=True)
    meta = LabSessionMetadata(
        experiment_id=case.scenario, session_id=session_id,
        device_id=f"drive-{case.drive_number}@{case.interface}",
        experiment_type=case.scenario.lower(), regime_label=case.regime_label,
        risk_label=case.risk_label, load_type=case.load_type,
        direction=case.direction,
        target_velocity=str(case.target_rpm) if motion else "0",
        acceleration_cmd=str(case.acceleration) if motion else "",
        deceleration_cmd=str(case.deceleration) if motion else "",
        operator_comment=f"{case.operator_note}; case={case.case_id}; interface={case.interface}",
    )
    meta.require_valid()
    mode = "pv" if motion else "pp"
    ctrl = None
    logger = None
    powered = False
    events: list[tuple[float, str, int]] = []
    record_started = None
    record_finished = None
    status = "ok"
    stop_condition = "timer"

    def issue_velocity(target, due_ns=None):
        stamped = time.perf_counter_ns()
        done = None
        try:
            servo_commands.SET_VELOCITY(ctrl, target)
            done = time.perf_counter_ns()
        finally:
            if phase_capture is not None:
                phase_capture.command(stamped if due_ns is None else due_ns, stamped, done, target)
        events.append((time.time(), "velocity_command", target))
        if on_velocity_command is not None:
            on_velocity_command(stamped, target)
        return stamped

    try:
        if checkpoint is not None:
            checkpoint()
        print(f"[{case.case_id}] подключение {case.interface}, режим {mode}")
        ctrl = ethercat_driver.setup_ethercat_controller(case.interface, mode=mode, expected_identity=(477, 24704))
        ctrl.velocity_scale = 10
        # P3.018 -> OD 2312h. Младший полубайт X задаёт единицу 60FF/606C.
        # Без этого условия масштабирование RPM и метки опыта неверны.
        p3_018 = int.from_bytes(ctrl.slave.sdo_read(0x2312, 0), "little")
        if p3_018 & 0xF:
            raise RuntimeError(
                f"P3.018.X={p3_018 & 0xF}: протокол требует 0 (0.1 RPM)"
            )
        if phase_capture is not None:
            phase_capture.check_pdo(ctrl)
        if case.scenario != "IDLE_OFF":
            if not motion:
                # В PP до Servo ON цель должна совпасть с текущей позицией.
                ctrl.set_target_position(ctrl.position_actual())
            else:
                ctrl.write_sdo_target_velocity(0)
            # Даже если POWER_ON завершится ошибкой посередине CiA402-перехода,
            # в finally отправим POWER_OFF.
            powered = True
            servo_commands.POWER_ON(ctrl)
        if motion:
            servo_commands.SET_PROFILE_ACCEL(ctrl, case.acceleration)
            servo_commands.SET_PROFILE_DECEL(ctrl, case.deceleration)
            if phase_capture is not None:
                phase_capture.save_setup(ctrl, session_id=session_id)
            first_command_ns = issue_velocity(case.target_rpm)
            if case.scenario != "REV_300":
                _wait_for_speed(ctrl, case.target_rpm, max(15, case.settle_s))
                _wait(case.settle_s, ctrl)
                _wait_for_speed(ctrl, case.target_rpm, 2)
        elif case.settle_s:
            _wait(case.settle_s, ctrl)
        logger_factory = scheduled_logger if scheduled_logger is not None else TelemetryLogger
        logger = logger_factory(ctrl, db_path=db_path, period_s=period_ms / 1000,
                                velocity_scale=10, profile=profile)
        logger.start()
        record_started = time.time()
        if scheduled_logger is not None:
            _wait_for_logger_signal(logger.ready, 5, ctrl, logger, checkpoint)
            if case.scenario == "REV_300":
                if abs(logger.schedule_start_ns - first_command_ns) > 5_000_000_000:
                    raise RuntimeError("Запись началась слишком поздно после первой команды")
                for index in range(1, 6):
                    if phase_capture is None:
                        command_ns = first_command_ns + round(index * case.half_period_s * 1e9)
                    else:
                        command_ns = phase_capture.reversal_due(index, ctrl, logger)
                    _wait(max(0, (command_ns - time.perf_counter_ns()) / 1e9), ctrl, logger, checkpoint)
                    if logger.finished.is_set() or time.perf_counter_ns() + 3_100_000_000 > logger.schedule_end_ns:
                        raise RuntimeError("До конца записи осталось менее трёх секунд")
                    issue_velocity(case.target_rpm * (-1 if index % 2 else 1), command_ns)
            _wait_for_logger_signal(logger.finished, case.duration_s + 5, ctrl, logger, checkpoint)
        elif case.scenario == "REV_300":
            deadline = time.monotonic() + case.duration_s
            target = -case.target_rpm
            while time.monotonic() < deadline:
                _wait(min(case.half_period_s, max(0, deadline - time.monotonic())), ctrl, logger)
                if time.monotonic() >= deadline:
                    break
                issue_velocity(target)
                target = -target
        else:
            _wait(case.duration_s, ctrl, logger)
    except KeyboardInterrupt:
        status = "interrupted"
        stop_condition = "operator_interrupt"
        print(f"[{case.case_id}] остановлено оператором")
    except Exception as exc:
        import traceback
        traceback.print_exc()
        status = f"error:{exc!r}"
        stop_condition = "error"
        print(f"[{case.case_id}] ошибка: {exc}")
    finally:
        with _defer_cleanup_interrupts() as cleanup_signal:
            record_finished = time.time()
            # Граница размеченной сессии — до остановки двигателя. Иначе в
            # constant_speed попадают отсчёты торможения после команды STOP.
            if logger is not None:
                try:
                    logger.stop()
                except Exception as exc:
                    status = f"error:logger_stop:{exc!r}"
                if logger.first_ts is not None:
                    events.append((logger.first_ts, "recording_start", case.target_rpm))
                events.append((time.time(), "recording_end", case.target_rpm))
                if logger.error is not None:
                    status = f"error:logger:{logger.error!r}"
            if ctrl is not None:
                if motion and powered:
                    try:
                        if not servo_commands.STOP_VELOCITY(ctrl):
                            raise RuntimeError("Normal velocity stop not confirmed")
                        events.append((time.time(), "velocity_stop", 0))
                    except Exception as exc:
                        status = f"error:STOP_VELOCITY:{exc!r}"
                if powered:
                    try:
                        servo_commands.POWER_OFF(ctrl)
                        if (ctrl.statusword() & 0x006F) != 0x0021:
                            raise RuntimeError("Servo OFF state not confirmed")
                        events.append((time.time(), "servo_off", 0))
                    except Exception as exc:
                        status = f"error:POWER_OFF:{exc!r}"
            if ctrl is not None:
                ethercat_driver.close_ethercat_controller(ctrl)
            _write_events(events_path, sorted(events, key=lambda row: row[0]))
        if cleanup_signal["requested"]:
            status = "interrupted"
            stop_condition = "operator_interrupt"

    duration_actual = (record_finished - record_started) if record_started else 0
    sample_rate_hz = 1000 / period_ms
    date_start = datetime.fromtimestamp(record_started or record_finished).strftime("%Y-%m-%d %H:%M:%S")
    if status == "ok":
        try:
            result = export_samples_to_csv(db_path, csv_path, meta)
            report = validate_csv(csv_path)
            if not report.ok or result.row_count < 2:
                raise RuntimeError(f"CSV не прошёл проверку: {report.errors}")
            duration_actual = result.duration_s
            if result.duration_s > 0:
                sample_rate_hz = (result.row_count - 1) / result.duration_s
            print(f"[{case.case_id}] CSV: {csv_path} ({result.row_count} строк)")
        except Exception as exc:
            status = f"error:export:{exc!r}"
            stop_condition = "error"
    if status.startswith("error:"):
        stop_condition = "error"
    append_experiment(
        journal, meta, file_name=db_path.name,
        date_start=date_start,
        date_end=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        operator=operator,
        recording_purpose="testing" if case.dataset_split == "test" else "training",
        dataset_split=case.dataset_split,
        duration_s=f"{duration_actual:.3f}", sample_rate_hz=f"{sample_rate_hz:.3f}",
        stop_condition=stop_condition, session_status=status,
    )
    print(f"[{case.case_id}] статус={status}, журнал={journal}")
    return (0 if status == "ok" else 1), session_id


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, default=DEFAULT_PLAN)
    parser.add_argument("--prepare", action="store_true", help="Создать новый план без подключения")
    parser.add_argument("--interfaces", nargs=3, metavar=("ETH1", "ETH2", "ETH3"),
                        help="Интерфейсы для --prepare")
    parser.add_argument("--list", action="store_true", help="Показать план без подключения")
    parser.add_argument("--run", metavar="CASE_ID", help="Выполнить одну сессию")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--operator", default="")
    parser.add_argument("--period-ms", type=int, default=100)
    parser.add_argument("--allow-motion", action="store_true")
    parser.add_argument("--max-rpm", type=int)
    parser.add_argument("--max-acceleration", type=int)
    args = parser.parse_args(argv)
    if args.prepare:
        if not args.interfaces:
            parser.error("Для --prepare нужны --interfaces ETH1 ETH2 ETH3")
        cases = prepare_plan(args.plan, args.interfaces)
        print(f"Подготовлен план: {args.plan} ({len(cases)} сессий)")
        return 0
    cases = load_plan(args.plan)
    if args.list or not args.run:
        for case in cases:
            print(f"{case.case_id:22} {case.interface:6} {case.regime_label:15} "
                  f"{case.risk_label:12} {case.dataset_split}")
        return 0
    case = next((case for case in cases if case.case_id == args.run), None)
    if case is None:
        parser.error(f"Сессия {args.run!r} отсутствует в {args.plan}")
    code, _session_id = run_case(
        case, output_dir=args.output_dir, operator=args.operator,
        max_rpm=args.max_rpm, max_acceleration=args.max_acceleration,
        allow_motion=args.allow_motion, period_ms=args.period_ms,
    )
    return code


if __name__ == "__main__":
    sys.exit(main())
