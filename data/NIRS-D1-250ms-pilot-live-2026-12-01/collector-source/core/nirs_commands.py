"""Commands for confirmed Delta NIRS units; retain the app's PP/PID commands."""
import struct
import time
from core import servo_commands as commands

POWER_OFF = commands.POWER_OFF
SET_VELOCITY = commands.SET_VELOCITY

def POWER_ON(controller):
    ctrl=commands._ctrl(controller)
    if ctrl.statusword() & commands.SW_FAULT_BIT:
        raise RuntimeError('Drive fault: inspect the stand; no automatic reset in NIRS')
    return commands.POWER_ON(ctrl)

def _set_profile(controller,index,rpm_per_s):
    ctrl=commands._ctrl(controller)
    value=int(rpm_per_s)
    if not 0<value<=commands.MAX_PROFILE_ACCEL:
        raise ValueError('Profile rate outside allowed range')
    ramp_ms=round(3_000_000/value)
    if not 1<=ramp_ms<=65500:
        raise ValueError('Delta profile ramp time outside range')
    ctrl.slave.sdo_write(index,0,struct.pack('<I',ramp_ms))
    actual=int.from_bytes(ctrl.slave.sdo_read(index,0),'little')
    if actual!=ramp_ms:
        raise RuntimeError(f'Profile readback mismatch at {index:x}: {actual} != {ramp_ms}')

def SET_PROFILE_ACCEL(controller,rpm_per_s):
    _set_profile(controller,0x6083,rpm_per_s)

def SET_PROFILE_DECEL(controller,rpm_per_s):
    _set_profile(controller,0x6084,rpm_per_s)

def STOP_VELOCITY(controller,timeout=2.0,poll_period=0.05):
    ctrl=commands._ctrl(controller)
    commands._require_pv(ctrl)
    ctrl.write_sdo_target_velocity(0)
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        actual=int.from_bytes(ctrl.slave.sdo_read(0x606C,0),'little',signed=True)/10
        if abs(actual)<commands.STOP_VELOCITY_EPS:
            return True
        time.sleep(poll_period)
    return False
