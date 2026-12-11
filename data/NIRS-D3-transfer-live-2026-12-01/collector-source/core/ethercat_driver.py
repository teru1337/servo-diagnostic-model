###
### Программный модуль предназначен для связи с сервоприводом
### Delta ASDA-B3/B3A в исполнении E через EtherCAT (CoE), Profile Position.
### Требование для EtherCAT CoE: на приводе P1-01 = 0x0C.
###

import pysoem
import struct
import threading
import time

from utils import config


# ---- PDO layout (после config_map для ASDA-B3-E) -------------------------
# RxPDO (master -> slave), 6 байт: Controlword(2) | TargetPosition(4)
# TxPDO (slave -> master), 6 байт: Statusword(2)  | PositionActual(4)
RX_LEN = 6
TX_LEN = 6


class _PdoPump(threading.Thread):
    """Фоновый поток, поддерживающий циклический PDO-обмен."""

    def __init__(self, controllers, period_s=0.002):
        super().__init__(daemon=True)
        self.controllers = (controllers if isinstance(controllers, list)
                            else [controllers])
        self.ctrl = self.controllers[0]
        self.period = period_s
        self._stop_event = threading.Event()
        self.error = None
        self.capture = None

    def run(self):
        try:
            while not self._stop_event.is_set():
                with self.ctrl._lock:
                    for controller in self.controllers:
                        controller._slave.output = bytes(controller._out)
                    capture = self.capture
                    if capture is None:
                        self.ctrl._master.send_processdata()
                        self.ctrl._master.receive_processdata(2000)
                    else:
                        slave, expected_wkc, observe = capture
                        send_ns = time.perf_counter_ns()
                        self.ctrl._master.send_processdata()
                        wkc = self.ctrl._master.receive_processdata(2000)
                        ready_ns = time.perf_counter_ns()
                        image = bytes(slave.input[:2]) if wkc == expected_wkc else b""
                if capture is not None:
                    observe(send_ns, ready_ns, wkc, image)
                time.sleep(self.period)
        except Exception as e:
            self.error = e

    def stop(self):
        self._stop_event.set()


class _SerializedSlave:
    """Serialize mailbox I/O against the PDO pump on the same SOEM master."""
    def __init__(self, slave, lock):
        object.__setattr__(self, '_raw', slave)
        object.__setattr__(self, '_io_lock', lock)
    def sdo_read(self, *args, **kwargs):
        with self._io_lock:
            return self._raw.sdo_read(*args, **kwargs)
    def sdo_write(self, *args, **kwargs):
        with self._io_lock:
            return self._raw.sdo_write(*args, **kwargs)
    def __getattr__(self, name):
        return getattr(self._raw, name)
    def __setattr__(self, name, value):
        setattr(self._raw, name, value)


class EtherCATController:
    """Высокоуровневая обёртка над pysoem.Master с фоновым PDO-обменом.

    Хранит «желаемый» Controlword и Target Position в выходном буфере,
    читает Statusword и Position Actual из входного буфера.
    """

    MODE_PP = 1
    MODE_PV = 3

    def __init__(self, master, slave_index=0, mode='pp', lock=None):
        self._master = master
        self.slave_index = slave_index
        self._slave = master.slaves[slave_index]
        self._out = bytearray(RX_LEN)         # CW=0, TargetPos=0
        self._lock = lock if lock is not None else threading.RLock()
        self._io_slave = _SerializedSlave(self._slave, self._lock)
        self._pump = None
        self._cw = 0
        self._target = 0
        # Текущий режим работы (для совместимости со старым кодом — 'pp').
        # 'pp' — Profile Position (target идёт через PDO 0x607A);
        # 'pv' — Profile Velocity (target velocity 0x60FF пишется через SDO,
        #        PDO-маппинг при этом НЕ перепрограммируется — см. ТЗ).
        self.mode = mode

    # -------- запись в выходной буфер --------
    def set_controlword(self, value):
        with self._lock:
            self._cw = value & 0xFFFF
            struct.pack_into('<H', self._out, 0, self._cw)

    def set_target_position(self, value):
        with self._lock:
            self._target = int(value)
            struct.pack_into('<i', self._out, 2, self._target)

    # -------- чтение входного буфера --------
    def statusword(self):
        return struct.unpack('<H', bytes(self._slave.input[0:2]))[0]

    def position_actual(self):
        return struct.unpack('<i', bytes(self._slave.input[2:6]))[0]

    def controlword(self):
        """Текущее значение Controlword в выходном буфере (последнее заданное)."""
        with self._lock:
            return self._cw

    def is_connected(self):
        """Проверить OP-состояние через тот же master, что обслуживает PDO."""
        if self._pump is None or not self._pump.is_alive() or self._pump.error:
            return False
        with self._lock:
            self._master.read_state()
            return all(slave.state == pysoem.OP_STATE
                       for slave in self._master.slaves)

    # -------- запись TargetVelocity по SDO (PV-режим) --------
    def write_sdo_target_velocity(self, rpm):
        """Записать 0x60FF (Target velocity), int32. Используется в PV-режиме.

        Значение масштабируется множителем config.VEL_SCALE (по умолчанию 1 —
        ASDA-B3-E принимает значение в RPM напрямую). Знак RPM = направление.
        """
        val = int(round(int(rpm) * getattr(self, "velocity_scale", config.VEL_SCALE)))
        data = struct.pack('<i', val)
        with self._lock:
            self._slave.sdo_write(0x60FF, 0, data)

    # -------- старт / стоп фонового потока --------
    def start_pump(self, period_s=0.002):
        if self._pump is None:
            self._pump = _PdoPump(self, period_s)
            self._pump.start()

    def stop_pump(self):
        if self._pump is not None:
            self._pump.stop()
            self._pump.join(timeout=1.0)
            if self._pump.is_alive():
                raise RuntimeError("PDO pump did not stop")
            self._pump = None

    # -------- доступ для совместимости со старым кодом --------
    @property
    def master(self):
        return self._master

    @property
    def slave(self):
        return self._io_slave

    def capture_statusword_pdo(self, expected_wkc, observe):
        with self._lock:
            self._pump.capture = (self._slave, expected_wkc, observe)


def setup_ethercat_controller(ifname='eth0', mode='pp', expected_identity=None):
    """Инициализация EtherCAT, переход в OP и запуск фонового PDO-потока.

    Параметры:
        ifname: имя сетевого интерфейса для pysoem.
        mode:   'pp' (Profile Position, по умолчанию) или 'pv'
                (Profile Velocity). PDO-маппинг при этом НЕ перепрограммируется
                — остаётся 6 байт RxPDO: CW(2) + TargetPosition(4). Меняется
                только Mode of Operation (0x6060) и значение self.mode у
                возвращаемого контроллера.

    Возвращает экземпляр EtherCATController. Старый код, ожидавший master,
    может работать через .master — но запись CW/TargetPos должна идти
    через методы контроллера.
    """
    return setup_ethercat_controllers(ifname, mode, (config.SLAVE_INDEX,), expected_identity=expected_identity)[0]


def setup_ethercat_controllers(ifname='eth0', mode='pp', slave_indices=None, expected_identity=None):
    """Подключить указанные приводы через один master и один PDO-поток."""
    if mode not in ('pp', 'pv'):
        raise ValueError(f"mode must be 'pp' or 'pv', got {mode!r}")
    indices = tuple(config.DRIVE_INDICES if slave_indices is None else slave_indices)
    if not indices or len(set(indices)) != len(indices) or min(indices) < 0:
        raise ValueError("slave_indices must be distinct non-negative indices")

    master = pysoem.Master()
    try:
        master.open(ifname)
    except RuntimeError as e:
        # На Windows pysoem кидает RuntimeError, если адаптер занят
        # другим процессом (UI main.py, другой CLI-запуск, packet capture).
        raise RuntimeError(
            f"Не удалось открыть EtherCAT-адаптер {ifname!r}: {e}. "
            f"Возможно, адаптер занят другим процессом (UI main.py, "
            f"другой CLI-запуск, packet capture). Закройте конкурирующее "
            f"приложение и повторите."
        ) from e

    try:
        count = master.config_init()
        if count <= max(indices):
            raise RuntimeError(
                f"Найдено приводов: {count}; требуется минимум {max(indices) + 1}"
            )

        if expected_identity is not None:
            if count != 1 or (master.slaves[0].man, master.slaves[0].id) != tuple(expected_identity):
                raise RuntimeError("NIRS inventory mismatch: expected one ASDA-B3-E")
            if master.state_check(pysoem.PREOP_STATE, 500_000) != pysoem.PREOP_STATE:
                raise RuntimeError("PREOP not reached before mailbox reads")
            p3 = int.from_bytes(master.slaves[0].sdo_read(0x2312, 0), 'little')
            fault = int.from_bytes(master.slaves[0].sdo_read(0x603F, 0), 'little')
            if p3 & 15 or fault:
                raise RuntimeError(f"Preflight failed: P3.018.X={p3 & 15}, error={fault}")
        print(f"Slaves found: {count}")
        for i, slave in enumerate(master.slaves):
            print(f"[{i}] name={slave.name}, man={hex(slave.man)}, id={hex(slave.id)}")

        master.config_map()
        if master.state_check(pysoem.SAFEOP_STATE, 50_000) != pysoem.SAFEOP_STATE:
            master.read_state()
            for s in master.slaves:
                print(f"  AL: {hex(s.al_status)}")
            raise RuntimeError("Failed to reach SAFE-OP")

        # Все обнаруженные slave должны получать валидный PDO и в OP, даже
        # когда приложение управляет только выбранными индексами.
        shared_lock = threading.RLock()
        controllers = []
        for index, slave in enumerate(master.slaves):
            if len(slave.output) != RX_LEN or len(slave.input) != TX_LEN:
                raise RuntimeError(
                    f"Slave {index}: unexpected PDO layout: "
                    f"out={len(slave.output)} in={len(slave.input)}"
                )
            controllers.append(EtherCATController(master, index, mode=mode,
                                                  lock=shared_lock))

        mode_val = EtherCATController.MODE_PV if mode == 'pv' else EtherCATController.MODE_PP
        for index in indices:
            slave = master.slaves[index]
            slave.sdo_write(config.MODES_OF_OPERATION_ADDR, 0,
                            struct.pack('b', mode_val))
            print(f"[ethercat] slave {index}: MoO set to {mode_val}")

    # Профильные параметры (тоже не в PDO). В PV-режиме оркестратор позже
    # перепишет 0x6083/0x6084 явно через SET_PROFILE_ACCEL/DECEL — здесь
    # ставим дефолтные значения из config как baseline.
            try:
                slave.sdo_write(0x6081, 0, struct.pack('<I', config.PROFILE_VELOCITY))
                slave.sdo_write(0x6083, 0, struct.pack('<I', config.PROFILE_ACCEL_MS))
                slave.sdo_write(0x6084, 0, struct.pack('<I', config.PROFILE_DECEL_MS))
            except Exception as e:
                print(f"  slave {index}: warn: profile params: {e}")

    # Прайминг PDO-кадров до перехода в OP — нужно, чтобы slave увидел
    # валидный output в момент входа в OP (иначе словим AL.180 watchdog).
        for _ in range(20):
            for controller in controllers:
                controller.slave.output = bytes(controller._out)
            master.send_processdata()
            master.receive_processdata(2000)
            time.sleep(0.002)

        master.state = pysoem.OP_STATE
        master.write_state()
        deadline = time.time() + 3.0
        while time.time() < deadline:
            for controller in controllers:
                controller.slave.output = bytes(controller._out)
            master.send_processdata()
            master.receive_processdata(2000)
            if master.state_check(pysoem.OP_STATE, 50_000) == pysoem.OP_STATE:
                break
            master.write_state()
            time.sleep(0.002)

        master.read_state()
        for index in indices:
            slave = master.slaves[index]
            if slave.state != pysoem.OP_STATE:
                raise RuntimeError(
                    f"Slave {index} failed to reach OP: "
                    f"state={slave.state} AL={hex(slave.al_status)}"
                )

        pump = _PdoPump(controllers, period_s=0.002)
        for controller in controllers:
            controller._pump = pump
        pump.start()
        print("EtherCAT OP reached, PDO pump started.")
        return [controllers[index] for index in indices]
    except Exception:
        master.close()
        raise


def setup_ethercat_controllers_on_interfaces(ifnames, mode='pp'):
    """Подключить по одному приводу (slave 0) на каждом EtherCAT-интерфейсе.

    У каждого интерфейса собственный pysoem.Master и собственный PDO-поток.
    При ошибке подключения очередного интерфейса уже открытые закрываются.
    """
    names = tuple(ifnames)
    if len(names) != 3 or any(not name for name in names):
        raise ValueError("Укажите ровно три имени EtherCAT-интерфейсов")
    if len(set(names)) != len(names):
        raise ValueError("Имена EtherCAT-интерфейсов должны различаться")

    drives = []
    try:
        for index, name in enumerate(names):
            drive = setup_ethercat_controllers(name, mode, (0,))[0]
            drive.drive_index = index
            drive.interface_name = name
            drives.append(drive)
    except Exception:
        close_ethercat_controllers(drives)
        raise
    return drives


def close_ethercat_controllers(controllers):
    """Закрыть каждый EtherCAT-master ровно один раз."""
    seen = set()
    for controller in controllers:
        master_id = id(controller.master)
        if master_id in seen:
            continue
        seen.add(master_id)
        close_ethercat_controller(controller)


# ---- read/write SDO для всего, что не в PDO -----------------------------

def read_dint_variable(controller_or_master, slave_index, index, subindex):
    master = _as_master(controller_or_master)
    device = master.slaves[slave_index]
    raw_data = device.sdo_read(index, subindex)
    return int.from_bytes(raw_data, byteorder='little', signed=True)


def write_variable(controller_or_master, slave_index, index, subindex, data):
    master = _as_master(controller_or_master)
    device = master.slaves[slave_index]
    device.sdo_write(index, subindex,
                     int(data).to_bytes(4, byteorder='little', signed=True))


def close_ethercat_controller(controller_or_master):
    """Аккуратно остановить PDO-обмен и закрыть pysoem-мастер.

    На Windows pysoem иногда не отпускает сетевой адаптер сразу — даём
    ему до 2 с (фактическая блокирующая задержка ~0.3 с после close,
    плюс ретраи write_state/close в этом окне). Это снижает вероятность
    того, что следующий запуск (или UI) словит "адаптер занят".
    """
    t0 = time.time()
    deadline = t0 + 2.0

    if isinstance(controller_or_master, EtherCATController):
        ctrl = controller_or_master
        try:
            ctrl.stop_pump()
        except Exception as e:  # noqa: BLE001
            print(f"[ethercat] stop_pump warn: {e}")

        # Перевод в INIT — с короткими ретраями, пока укладываемся в дедлайн.
        while True:
            try:
                ctrl.master.state = pysoem.INIT_STATE
                ctrl.master.write_state()
                break
            except Exception as e:  # noqa: BLE001
                if time.time() >= deadline:
                    print(f"[ethercat] write_state(INIT) warn: {e}")
                    break
                time.sleep(0.05)

        # Закрытие мастера — то же самое: ретраи в окне 2 с.
        while True:
            try:
                ctrl.master.close()
                break
            except Exception as e:  # noqa: BLE001
                if time.time() >= deadline:
                    print(f"[ethercat] master.close warn: {e}")
                    break
                time.sleep(0.05)

        # Дополнительная фиксированная пауза, чтобы драйвер реально отпустил
        # handle до возврата управления оператору (Windows-специфично).
        time.sleep(min(0.3, max(0.0, deadline - time.time())))
        elapsed_ms = int((time.time() - t0) * 1000)
        print(f"[ethercat] adapter released (waited {elapsed_ms} ms)")
    else:
        try:
            controller_or_master.close()
        except Exception as e:  # noqa: BLE001
            print(f"[ethercat] master.close warn: {e}")
        time.sleep(0.3)
        elapsed_ms = int((time.time() - t0) * 1000)
        print(f"[ethercat] adapter released (waited {elapsed_ms} ms)")


def _as_master(obj):
    if isinstance(obj, EtherCATController):
        return obj.master
    return obj
