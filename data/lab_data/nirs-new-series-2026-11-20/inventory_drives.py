"""EtherCAT discovery and SDO reads; no PDO mapping, Servo ON or motion.
config_init performs EtherCAT initialization (may change communication state).
Run only with other EtherCAT clients closed. Routed interfaces are refused.
"""
import argparse
import datetime
import json
from pathlib import Path
import subprocess
import pysoem

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--interfaces', nargs='+', required=True)
parser.add_argument('--output', type=Path, required=True)
args = parser.parse_args()
if args.output.exists():
    parser.error('Output already exists; choose a new filename')
routes = json.loads(subprocess.check_output(['ip', '-json', 'route', 'show', 'table', 'all']))
# IPv6 multicast ff00::/8 is installed even on dedicated EtherCAT ports.
# It does not indicate ordinary IP connectivity. Keep refusing all other routes.
routed = {r.get('dev') for r in routes if r.get('type') != 'multicast'}
refused = routed.intersection(args.interfaces)
if refused:
    parser.error('Interfaces have IP routes; inspect cabling first: ' + ', '.join(sorted(refused)))
result = {'time': datetime.datetime.now(datetime.timezone.utc).isoformat(),
          'procedure': 'config_init then SDO reads; no OP request, PDO mapping or motion commands',
          'interfaces': []}
objects = [('identity_vendor',0x1018,1),('identity_product',0x1018,2),
           ('identity_revision',0x1018,3),('identity_serial',0x1018,4),
           ('statusword',0x6041,0),('error_code',0x603F,0),
           ('velocity_raw',0x606C,0),('mode_display',0x6061,0),
           ('P3_018',0x2312,0),('profile_acceleration_raw',0x6083,0),
           ('profile_deceleration_raw',0x6084,0),('monitor_P0_17',0x2011,0),
           ('monitor_P0_18',0x2012,0),('rated_current_raw',0x6075,0),
           ('rated_torque_raw',0x6076,0)]
for interface in args.interfaces:
    entry={'interface':interface,'slaves':[]}
    result['interfaces'].append(entry)
    master=pysoem.Master()
    opened=False
    try:
        master.open(interface)
        opened=True
        entry['slave_count']=master.config_init()
        for index,slave in enumerate(master.slaves):
            device={'index':index,'name':slave.name,'vendor':slave.man,
                    'product':slave.id,'revision':slave.rev,'objects':{}}
            entry['slaves'].append(device)
            for name,address,sub in objects:
                try:
                    raw=slave.sdo_read(address,sub)
                    device['objects'][name]={'address':hex(address),'subindex':sub,
                        'hex':raw.hex(),'value':int.from_bytes(raw,'little',signed=name in ('velocity_raw','mode_display'))}
                except Exception as exc:
                    device['objects'][name]={'error':repr(exc)}
    except Exception as exc:
        entry['error']=repr(exc)
    finally:
        if opened:
            try: master.close()
            except Exception as exc: entry['close_error']=repr(exc)
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps(result,ensure_ascii=False,indent=2))
