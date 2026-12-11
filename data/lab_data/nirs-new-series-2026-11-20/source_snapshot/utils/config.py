# config.py
"""
Конфигурационный файл для приложения управления сервоприводом.
Хранит константы и настройки, которые могут использоваться по всему проекту.
"""

# =======================
# Сетевые настройки
# =======================
ETH_INTERFACE = "eth1, eth2, eth3"  # отдельные интерфейсы пользователя


# =======================
# Настройки команд упавления/чтения
# =======================

SLAVE_INDEX = 0
DRIVE_INDICES = (0, 1, 2)  # три привода в EtherCAT-цепочке
SUBINDEX = 0


COMMAND_POWER_ADDR = 0x221E #Адрес регистра задания значения питания привода
COMMAND_MOVE_EN_ADDR = 0x2507 #Адрес регистра запуска команды движения
COMMAND_MOVE_POS_ADDR= 0x2603 #Адрес регистра значение команды движения
COMMAND_POS_ADDR = 0x6064  #Адрес регистра со значением текущей позиции

# =======================
# CiA 402 (DS402) стандартные объекты
# =======================
CONTROLWORD_ADDR = 0x6040       # Controlword - управление состоянием привода
STATUSWORD_ADDR = 0x6041        # Statusword - статус привода
MODES_OF_OPERATION_ADDR = 0x6060  # Modes of operation - режим работы
TARGET_POSITION_ADDR = 0x607A   # Target position - целевая позиция (CSP/PP режимы)

# Profile Position параметры (пишутся по SDO при инициализации)
PROFILE_VELOCITY  = 50_000_000     # 0x6081, inc/s
PROFILE_ACCEL_MS  = 500         # 0x6083, ms
PROFILE_DECEL_MS  = 500         # 0x6084, ms


# =======================
# Profile Velocity (PV) — лабораторные сценарии через CLI
# =======================
# Множитель пересчёта rpm -> единицы 0x60FF (TargetVelocity, int32).
# По умолчанию 1 — на ASDA-B3-E значение пишется в RPM напрямую.
# Если на стенде окажется inc/s — поменять только здесь, остальной код
# (SET_VELOCITY и т.п.) не трогать.
VEL_SCALE = 1


# =======================
# Настройки временных параметров
# =======================

DT_TIME = 0.02



# =======================
# Настройки единиц измерения
# =======================

PRECESION_SCALER = 466.03377 # Умножить для перевода в единицы привода
                             # Разделить для перевода в диапазон [-36000;36000]


# =======================
# Настройки параметров ПИД-регулятора
# =======================


PID_DT = 0.05
PID_KP = 1.5
PID_KD = 1.5
PID_KI = 0.02
PID_ARRIVAL_TOLERANCE_PX = 20.0
PID_CONTROL_DEADBAND_PX = 20.0
PID_DWELL_S = 2.0
PID_MIN_EFFECTIVE_TILT_CDEG = 20.0  # 0.2°: пробный нижний предел наклона
PID_FINE_PULSE_TILT_CDEG = 20.0
PID_FINE_WINDOW_PX = 30.0
PID_FINE_SPEED_PX_S = 8.0
PID_FINE_PULSE_ON_S = 0.3
PID_FINE_PULSE_OFF_S = 0.5
PID_FINE_STALL_INTERVAL_S = 0.8
PID_FINE_STALL_STEP_CDEG = 10.0  # +0.1° при отсутствии движения к цели
PID_FINE_STALL_PROGRESS_PX = 1.5
PID_FINE_STALL_MAX_TILT_CDEG = 300.0  # до 3°, дополнительно ограничивается настройкой PID



# =======================
# Настройки параметров MPC-регулятора
# =======================


MPC_DT = 0.06

# Калибровка камеры из текущей копии регулятора (проверить после установки балки).
PX_MIN = 420.0
PX_MAX = 850.0
PX_RANGE = PX_MAX - PX_MIN
L = 0.448
BALL_CENTER_PX = (PX_MIN + PX_MAX) / 2
CONTROL_DIRECTION = 1
MAX_TILT_CDEG = 300
PID_MAX_SELECTABLE_TILT_CDEG = 1000  # верхняя граница настройки в окне PID: 10°
BALL_POSITION_TIMEOUT_S = 0.25

