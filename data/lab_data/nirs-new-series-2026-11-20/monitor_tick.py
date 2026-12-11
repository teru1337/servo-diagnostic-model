import csv,json,time
from pathlib import Path
BASE=Path(__file__).resolve().parent
initial=len(list((BASE/'logs').glob('quality_*.json')))
deadline=time.monotonic()+45
while time.monotonic()<deadline:
    current=len(list((BASE/'logs').glob('quality_*.json')))
    if current!=initial:break
    if any('Traceback' in p.read_text(errors='replace') for p in (BASE/'logs').glob('worker_D*.log')):break
    time.sleep(1)
records=[json.loads(p.read_text()) for p in sorted((BASE/'logs').glob('quality_*.json'))]
print('usable_A',sum(r['usable'] and '_PAIR' not in r['case_id'] for r in records),'usable_B',sum(r['usable'] and '_PAIR' in r['case_id'] for r in records),'failures',[r['case_id'] for r in records if not r['usable']])
for drive in ('D1','D2','D3'):
    p=BASE/'logs'/f'worker_{drive}.log'
    lines=p.read_text(errors='replace').splitlines() if p.exists() else []
    key=[line for line in lines if 'подключение' in line or 'статус=' in line or 'ошибка:' in line]
    print(drive,key[-1] if key else 'waiting')
    if any('Traceback' in line for line in lines):print('\n'.join(lines[-20:]))

import contextlib,io
from summarize_collection import summarize
with contextlib.redirect_stdout(io.StringIO()):
    summarize()
