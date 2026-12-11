"""Bounded communication diagnosis; no Servo ON or motion."""
import json,sys,time,traceback
from pathlib import Path
import pysoem
base=Path(__file__).resolve().parent
report=[]
for interface in ['eth0','eth1','eth3']:
 entry={'interface':interface};report.append(entry)
 master=pysoem.Master();opened=False
 try:
  entry['stage']='open';master.open(interface);opened=True
  entry['stage']='config_init';entry['count']=master.config_init()
  entry['stage']='state_check_PREOP'
  entry['state']=master.state_check(pysoem.PREOP_STATE,500000)
  if entry['state']!=pysoem.PREOP_STATE:raise RuntimeError('PREOP not reached')
  entry['stage']='read_2312'
  entry['P3_018']=int.from_bytes(master.slaves[0].sdo_read(0x2312,0),'little')
  entry['stage']='read_603f'
  entry['error_code']=int.from_bytes(master.slaves[0].sdo_read(0x603f,0),'little')
  entry['stage']='complete'
 except Exception as exc:
  entry['exception']=repr(exc);entry['traceback']=traceback.format_exc()
  print(entry['traceback'],flush=True)
 finally:
  if opened:master.close()
 print(json.dumps(entry,ensure_ascii=False),flush=True)
(base/'logs/communication_diagnosis.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
sys.exit(0 if all(r['stage']=='complete' for r in report) else 1)
