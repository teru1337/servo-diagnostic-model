"""Authorized NIRS series. One process per independent adapter; stop on any failure."""
import argparse
import csv
import dataclasses
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import statistics
import subprocess
import sys
import time
from tools.collect_nirs_sessions import Case, prepare_plan, run_case
from core.nirs_telemetry import PROFILES

PROJECT = Path(__file__).resolve().parent.parent
BASE = PROJECT / 'lab_data' / 'nirs-new-series-2026-11-20'
MAPPING = {'D1':'eth0','D2':'eth1','D3':'eth3'}
CHANNELS = ('statusword','mode_display','error_code','position','velocity','current','torque','dc_bus_voltage','drive_temp')
SCENARIOS = ('IDLE_OFF','HOLD_ON','CW_300','CCW_300','REV_300')

def atomic_json(path, value):
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding='utf-8')
    temp.replace(path)

def percentile(values, q):
    s=sorted(values); pos=(len(s)-1)*q; i=int(pos)
    return s[i]+(s[min(i+1,len(s)-1)]-s[i])*(pos-i)

def verify(samples_path, events_path, cycles_path, scenario, profile):
    with samples_path.open(encoding='utf-8',newline='') as f: rows=list(csv.DictReader(f))
    with events_path.open(encoding='utf-8',newline='') as f: events=list(csv.DictReader(f))
    with cycles_path.open(encoding='utf-8',newline='') as f: cycles=list(csv.DictReader(f))
    errors=[]
    required=CHANNELS if profile=='full' else ('statusword','velocity')
    times=[]
    for i,row in enumerate(rows):
        try:
            ts=float(row['ts']);times.append(ts)
            if not math.isfinite(ts): raise ValueError('nonfinite time')
            for name in required:
                if not math.isfinite(float(row[name])): raise ValueError(name)
            sw=int(row['statusword'])
            if sw & 8 or (row['error_code'] and int(row['error_code'])): errors.append(f'fault row {i}')
            if scenario=='HOLD_ON' and (sw&0x6f)!=0x27: errors.append(f'HOLD not enabled row {i}')
            if scenario=='IDLE_OFF' and sw&4: errors.append(f'IDLE enabled row {i}')
            if scenario in ('HOLD_ON','IDLE_OFF') and abs(float(row['velocity']))>15: errors.append(f'unexpected motion row {i}')
            if scenario in ('CW_300','CCW_300'):
                target=300 if scenario=='CW_300' else -300
                if abs(float(row['velocity'])-target)>30: errors.append(f'steady speed mismatch row {i}')
        except (ValueError,KeyError,TypeError) as exc: errors.append(f'invalid sample {i}: {exc}')
    if len(rows)<2: errors.append('fewer than 2 samples')
    periods=[b-a for a,b in zip(times,times[1:])]
    if any(t<=0 for t in periods): errors.append('non-increasing sample time')
    starts=[float(e['ts']) for e in events if e['event']=='recording_start']
    ends=[float(e['ts']) for e in events if e['event']=='recording_end']
    if len(starts)!=1 or len(ends)!=1: errors.append('recording boundaries missing or duplicate')
    elif times and not (starts[0]<=times[0]<=times[-1]<=ends[0]): errors.append('samples outside boundaries')
    if scenario=='REV_300':
        commands=[e for e in events if e['event']=='velocity_command']
        if [int(e['target_rpm']) for e in commands]!=[300,-300,300,-300,300,-300]: errors.append('expected six alternating REV commands')
        if not any(float(r['velocity'])>0 for r in rows) or not any(float(r['velocity'])<0 for r in rows): errors.append('REV directions missing')
    if scenario in ('CW_300','CCW_300','REV_300') and not any(e['event']=='velocity_stop' for e in events): errors.append('normal velocity stop missing')
    durations=[]
    last_start=-1
    for c in cycles:
        start,end=int(c['first_read_start_ns']),int(c['last_value_ready_ns'])
        if end<start or start<=last_start: errors.append('invalid cycle time')
        last_start=start
        if int(c['requested'])!=len(PROFILES[profile]) or int(c['succeeded'])!=len(PROFILES[profile]) or int(c['errors']): errors.append('incomplete cycle')
        durations.append((end-start)/1e6)
    if len(cycles)!=len(rows): errors.append('cycle/sample count mismatch')
    return {'usable':not errors,'errors':errors[:25],'samples':len(rows),'missing_or_invalid_count':len(errors),
            'sample_duration_s':times[-1]-times[0] if len(times)>1 else None,
            'period_median_s':statistics.median(periods) if periods else None,
            'period_p95_s':percentile(periods,.95) if periods else None,
            'read_median_ms':statistics.median(durations) if durations else None,
            'read_p95_ms':percentile(durations,.95) if durations else None,
            'communication_errors':sum(int(c['errors']) for c in cycles),
            'application_retries':sum(int(c['application_retries']) for c in cycles),
            'full_decision_latency':'not measured: archived models unavailable'}

def save_manifest(series,drive):
    records=[json.loads(p.read_text()) for p in sorted((BASE/'logs').glob(f'quality_{series}_{drive}_*.json'))]
    cols=['session_id','drive','scenario','samples','events'] if series=='A' else ['block_id','pair_id','drive','scenario','repeat','profile','order','samples','cycles','events']
    path=BASE/series/f'manifest_{drive}.csv'
    with path.open('w',encoding='utf-8',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=cols);writer.writeheader()
        for r in records:
            if r['usable']:writer.writerow({c:r[c] for c in cols})

def record(case,series,drive,profile='full',pair_id='',repeat=0,order=0):
    key=case.case_id
    quality_path=BASE/'logs'/f'quality_{series}_{drive}_{key}.json'
    if quality_path.exists():
        previous=json.loads(quality_path.read_text())
        if previous['usable']: return
        raise RuntimeError(f'Previous failed attempt requires review: {key}')
    output=BASE/series/drive
    code,session_id=run_case(case,output_dir=output,operator='User confirmed in Codex chat 2026-11-20',
                    max_rpm=300,max_acceleration=300,allow_motion=True,period_ms=100,profile=profile)
    samples=output/'exports'/f'telemetry_{session_id}.csv'
    events=output/'events'/f'{session_id}_events.csv'
    cycles=output/'raw'/f'{session_id}.cycles.csv'
    report=verify(samples,events,cycles,case.scenario,profile) if code==0 else {'usable':False,'errors':['collector returned failure'],'samples':0}
    if code==0 and report.get('sample_duration_s',0)<case.duration_s-2:
        report['usable']=False;report['errors'].append('recording too short')
    report.update(collector_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),session_id=session_id,block_id=session_id,drive=drive,scenario=case.scenario,profile=profile,
                  pair_id=pair_id,repeat=repeat,order=order,
                  samples=str(samples.relative_to(BASE/series)),events=str(events.relative_to(BASE/series)),
                  cycles=str(cycles.relative_to(BASE/series)),sample_count=report['samples'],case_id=key)
    atomic_json(quality_path,report)
    save_manifest(series,drive)
    atomic_json(BASE/'logs'/f'progress_{drive}.json',{'last_case':key,'series':series,'quality':report,'updated_unix_s':time.time()})
    if not report['usable']:raise RuntimeError(f'Quality failure: {report["errors"]}')


def plans():
    path=BASE/'new_plan.csv'
    if not path.exists():
        cases=prepare_plan(path,list(MAPPING.values()))
        cases=[dataclasses.replace(c,case_id=c.case_id.replace('_R','_NEW_R'),dataset_split='test',load_type='same_stand_unquantified') for c in cases]
        with path.open('w',encoding='utf-8',newline='') as f:
            writer=csv.DictWriter(f,fieldnames=list(dataclasses.asdict(cases[0])));writer.writeheader();writer.writerows(dataclasses.asdict(c) for c in cases)
    from tools.collect_nirs_sessions import load_plan
    return load_plan(path)


def worker(drive,pilot=False):
    cases=[c for c in plans() if c.drive_number==int(drive[1:])]
    if pilot:
        record(next(c for c in cases if c.scenario=='IDLE_OFF' and c.repeat==1),'A',drive)
        return
    for case in cases: record(case,'A',drive)
    for scenario in ('HOLD_ON','CW_300','CCW_300'):
        template=next(c for c in cases if c.scenario==scenario)
        for repeat in (1,2):
            pair=f'{drive}_{scenario}_PAIR{repeat:02d}'
            for order,profile in enumerate(('full','statusword_velocity') if repeat==1 else ('statusword_velocity','full'),1):
                case=dataclasses.replace(template,case_id=f'{pair}_{order}_{profile}')
                record(case,'B',drive,profile,pair,repeat,order)


def supervisor():
    plans() # create shared plan before workers start
    streams=[];children=[]
    try:
        for drive in MAPPING:
            stream=(BASE/'logs'/f'worker_{drive}.log').open('a',buffering=1,encoding='utf-8');streams.append(stream)
            children.append(subprocess.Popen([sys.executable,'-u','-m','tools.run_nirs_series','--worker',drive],cwd=PROJECT,stdout=stream,stderr=subprocess.STDOUT,start_new_session=True))
        while any(c.poll() is None for c in children):
            if (BASE/'logs'/'STOP').exists():raise RuntimeError('Stop requested via logs/STOP')
            if any(c.poll() not in (None,0) for c in children):raise RuntimeError('Worker failed; stopping all drives')
            time.sleep(1)
        if any(c.returncode!=0 for c in children):raise RuntimeError('Worker failed')
    finally:
        for c in children:
            if c.poll() is None:os.killpg(c.pid,signal.SIGINT)
        for c in children:
            try:c.wait(timeout=20)
            except subprocess.TimeoutExpired:print('Worker did not stop; inspect terminal and stand immediately',flush=True)
        for stream in streams:stream.close()
    print('ALL SERIES COMPLETE',flush=True)

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--resume',action='store_true');group.add_argument('--session',action='store_true');group.add_argument('--pilot',action='store_true');group.add_argument('--worker',choices=list(MAPPING));group.add_argument('--all',action='store_true')
    args=parser.parse_args()
    if not args.worker:
        import fcntl
        lock_stream=(BASE/'logs'/'collection.lock').open('a')
        fcntl.flock(lock_stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
        interface_indices={int((Path('/sys/class/net')/name/'ifindex').read_text()) for name in MAPPING.values()}
        for line in Path('/proc/net/packet').read_text().splitlines()[1:]:
            fields=line.split()
            if len(fields)>4 and fields[3].lower()=='88a4' and int(fields[4]) in interface_indices:
                raise RuntimeError('EtherCAT adapter already used by another application')
    if args.resume:
        case=next(c for c in plans() if c.drive_number==2 and c.scenario=='IDLE_OFF' and c.repeat==2)
        record(case,'A','D2')
        print('SERIALIZED I/O PILOT COMPLETE: waiting for review',flush=True)
        gate=BASE/'logs'/'serialized_pilot_accepted.ok'
        deadline=time.monotonic()+600
        while not gate.exists():
            if time.monotonic()>deadline:raise RuntimeError('Pilot review timed out')
            time.sleep(1)
        supervisor()
    elif args.session:
        worker('D1',True)
        print('PILOT COMPLETE: waiting for file-quality review',flush=True)
        gate=BASE/'logs'/'pilot_quality_accepted.ok'
        deadline=time.monotonic()+600
        while not gate.exists():
            if time.monotonic()>deadline:raise RuntimeError('Pilot review timed out; no further recording started')
            time.sleep(1)
        supervisor()
    elif args.pilot:worker('D1',True)
    elif args.worker:worker(args.worker)
    else:supervisor()
