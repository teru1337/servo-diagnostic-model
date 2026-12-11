import csv, struct, tempfile, unittest
from pathlib import Path
from types import SimpleNamespace
from core.ethercat_driver import EtherCATController
from core.nirs_telemetry import TelemetryLogger
from core.telemetry import SIGNALS
from tools.run_nirs_series import verify
class Slave:
 def __init__(self):
  self.values={idx:struct.pack(fmt,0) for idx,sub,fmt,name,desc in SIGNALS}
  self.values.update({0x606C:struct.pack('<i',3000),0x2011:struct.pack('<H',14),0x2012:struct.pack('<H',16)})
  self.calls=[];self.fail=None
 def sdo_read(self,index,sub):
  self.calls.append(index)
  if self.fail==index:raise RuntimeError('simulated link error')
  return self.values[index]
 def sdo_write(self,index,sub,value):self.values[index]=value
class Tests(unittest.TestCase):
 def make(self,path,profile):
  slave=Slave();ctrl=EtherCATController(SimpleNamespace(slaves=[slave]))
  return TelemetryLogger(ctrl,db_path=path,profile=profile,velocity_scale=10),slave
 def test_pair_reads_only_two_real_objects(self):
  with tempfile.TemporaryDirectory() as d:
   logger,slave=self.make(Path(d)/'data.sqlite3','statusword_velocity');logger._probe();slave.calls=[]
   row=logger._read_sample();logger.cycle_stream.close()
   self.assertEqual(slave.calls,[0x6041,0x606C]);self.assertEqual(row['velocity'],300)
   with Path(d,'data.cycles.csv').open() as f:c=list(csv.DictReader(f))[0]
   self.assertEqual(c['requested'],'2');self.assertEqual(c['succeeded'],'2')
   self.assertGreaterEqual(int(c['last_value_ready_ns']),int(c['first_read_start_ns']))
 def test_probe_missing_required_signal_aborts(self):
  with tempfile.TemporaryDirectory() as d:
   logger,slave=self.make(Path(d)/'data.sqlite3','full');slave.fail=0x6078
   with self.assertRaisesRegex(RuntimeError,'unavailable'):logger._probe()
 def test_error_persisted_and_no_retry(self):
  with tempfile.TemporaryDirectory() as d:
   logger,slave=self.make(Path(d)/'data.sqlite3','statusword_velocity');logger._probe();slave.fail=0x606C;slave.calls=[]
   with self.assertRaisesRegex(RuntimeError,'SDO read failed'):logger._read_sample()
   logger.cycle_stream.close()
   with Path(d,'data.cycles.csv').open() as f:c=list(csv.DictReader(f))[0]
   self.assertEqual(c['errors'],'1');self.assertEqual(c['succeeded'],'1');self.assertEqual(slave.calls.count(0x606C),1)
 def test_rejects_disabled_holding_and_backward_time(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)
   (p/'samples.csv').write_text('ts,statusword,velocity,error_code\n2,0,0,0\n1,0,0,0\n')
   (p/'events.csv').write_text('ts,event,target_rpm\n1,recording_start,0\n3,recording_end,0\n')
   (p/'cycles.csv').write_text('first_read_start_ns,last_value_ready_ns,requested,succeeded,errors,application_retries\n1,2,2,2,0,0\n3,4,2,2,2,0,0\n')
   r=verify(p/'samples.csv',p/'events.csv',p/'cycles.csv','HOLD_ON','statusword_velocity')
   self.assertFalse(r['usable']);self.assertTrue(any('HOLD not enabled' in e for e in r['errors']));self.assertIn('non-increasing sample time',r['errors'])
if __name__=='__main__':unittest.main()

class SerializationTests(unittest.TestCase):
 def test_sdo_waits_for_the_same_lock_as_pdo(self):
  import threading
  from core.ethercat_driver import EtherCATController
  entered=threading.Event();started=threading.Event()
  class Device:
   def sdo_read(self,*args):entered.set();return b'\x00\x00'
  ctrl=EtherCATController(SimpleNamespace(slaves=[Device()]))
  def read():started.set();ctrl.slave.sdo_read(0x6041,0)
  with ctrl._lock:
   thread=threading.Thread(target=read,daemon=True);thread.start()
   self.assertTrue(started.wait(1));self.assertFalse(entered.wait(.05))
  thread.join(1);self.assertFalse(thread.is_alive());self.assertTrue(entered.is_set())
 def test_nirs_velocity_and_ramp_use_confirmed_delta_units(self):
  from core import nirs_commands
  slave=Slave();ctrl=EtherCATController(SimpleNamespace(slaves=[slave]),mode='pv')
  ctrl.velocity_scale=10;ctrl.set_controlword(15)
  nirs_commands.SET_VELOCITY(ctrl,300)
  self.assertEqual(int.from_bytes(slave.values[0x60FF],'little',signed=True),3000)
  nirs_commands.SET_PROFILE_ACCEL(ctrl,300);nirs_commands.SET_PROFILE_DECEL(ctrl,300)
  self.assertEqual(int.from_bytes(slave.values[0x6083],'little'),10000)
  self.assertEqual(int.from_bytes(slave.values[0x6084],'little'),10000)
 def test_nirs_refuses_fault_without_automatic_reset(self):
  from core import nirs_commands
  slave=Slave();slave.input=struct.pack('<Hi',8,0)
  ctrl=EtherCATController(SimpleNamespace(slaves=[slave]))
  with self.assertRaisesRegex(RuntimeError,'no automatic reset'):nirs_commands.POWER_ON(ctrl)
  self.assertEqual(ctrl.controlword(),0)

class CleanupTests(unittest.TestCase):
 def test_sigint_is_deferred_through_shutdown_and_handler_is_restored(self):
  import signal
  from tools.collect_nirs_sessions import _defer_cleanup_interrupts
  original=signal.getsignal(signal.SIGINT)
  with _defer_cleanup_interrupts() as state:
   signal.getsignal(signal.SIGINT)(signal.SIGINT,None)
   self.assertTrue(state['requested'])
  self.assertIs(signal.getsignal(signal.SIGINT),original)
