"""Merge validated manifests and report collection coverage without model inference."""
import csv
import json
import statistics
import sqlite3
from pathlib import Path

BASE=Path(__file__).resolve().parent
SCENARIOS=('IDLE_OFF','HOLD_ON','CW_300','CCW_300','REV_300')

def summarize():
    records=[]
    for p in sorted((BASE/'logs').rglob('quality_*.json')):
        r=json.loads(p.read_text(encoding='utf-8'))
        r['series']=p.name.split('_')[1]
        records.append(r)
    for series in ('A','B'):
        columns=['session_id','drive','scenario','samples','events'] if series=='A' else ['block_id','pair_id','drive','scenario','repeat','profile','order','samples','cycles','events']
        temp=BASE/series/'manifest.tmp'
        with temp.open('w',encoding='utf-8',newline='') as f:
            writer=csv.DictWriter(f,fieldnames=columns);writer.writeheader()
            for r in records:
                if r['series']==series and r['usable']:writer.writerow({c:r[c] for c in columns})
        temp.replace(BASE/series/'manifest.csv')
    coverage=[{'drive':d,'scenario':s,'planned':3,'usable':sum(r['usable'] and r['series']=='A' and r['drive']==d and r['scenario']==s for r in records)} for d in ('D1','D2','D3') for s in SCENARIOS]
    with (BASE/'coverage.csv').open('w',encoding='utf-8',newline='') as f:
        w=csv.DictWriter(f,fieldnames=['drive','scenario','planned','usable']);w.writeheader();w.writerows(coverage)
    a=[r for r in records if r['series']=='A' and r['usable']]
    b=[r for r in records if r['series']=='B' and r['usable']]
    pairs={r['pair_id'] for r in b if sum(t['pair_id']==r['pair_id'] for t in b)==2}
    timing=[]
    for drive in ('D1','D2','D3'):
        for scenario in ('HOLD_ON','CW_300','CCW_300'):
            for profile in ('full','statusword_velocity'):
                blocks=[r for r in b if r['drive']==drive and r['scenario']==scenario and r['profile']==profile]
                values=[]
                for block in blocks:
                    with (BASE/'B'/block['cycles']).open(encoding='utf-8',newline='') as f:
                        values.extend((int(c['last_value_ready_ns'])-int(c['first_read_start_ns']))/1e6 for c in csv.DictReader(f))
                if values:
                    values.sort();pos=.95*(len(values)-1);i=int(pos)
                    p95=values[i]+(values[min(i+1,len(values)-1)]-values[i])*(pos-i)
                    timing.append(dict(drive=drive,scenario=scenario,profile=profile,blocks=len(blocks),cycles=len(values),median_read_ms=statistics.median(values),p95_read_ms=p95))
    paired=[]
    for pair in sorted(pairs):
        full=next(r for r in b if r['pair_id']==pair and r['profile']=='full')
        two=next(r for r in b if r['pair_id']==pair and r['profile']=='statusword_velocity')
        paired.append(dict(pair_id=pair,drive=full['drive'],scenario=full['scenario'],full_median_ms=full['read_median_ms'],pair_median_ms=two['read_median_ms'],reduction_percent=100*(1-two['read_median_ms']/full['read_median_ms'])))
    if timing:
        with (BASE/'B'/'read_timing.csv').open('w',encoding='utf-8',newline='') as f:
            w=csv.DictWriter(f,fieldnames=list(timing[0]));w.writeheader();w.writerows(timing)
    if paired:
        with (BASE/'B'/'paired_read_comparison.csv').open('w',encoding='utf-8',newline='') as f:
            w=csv.DictWriter(f,fieldnames=list(paired[0]));w.writeheader();w.writerows(paired)
    raw_inventory=[]
    all_cycle_errors=0
    for series in ('A','B'):
        for db in sorted((BASE/series).rglob('*.sqlite3')):
            entry={'series':series,'path':str(db.relative_to(BASE)),'rows':0,'first_ts':None,'last_ts':None,'cycle_errors':0}
            try:
                with sqlite3.connect(db.as_uri()+'?mode=ro',uri=True) as conn:
                    entry['rows'],entry['first_ts'],entry['last_ts']=conn.execute('SELECT count(*), min(ts), max(ts) FROM samples').fetchone()
            except sqlite3.Error as exc:entry['error']=repr(exc)
            cycles=db.with_suffix('.cycles.csv')
            if cycles.exists():
                with cycles.open(encoding='utf-8',newline='') as f:
                    entry['cycle_errors']=sum(int(r['errors']) for r in csv.DictReader(f) if r.get('errors'))
            all_cycle_errors+=entry['cycle_errors'];raw_inventory.append(entry)
    if raw_inventory:
        with (BASE/'raw_inventory.csv').open('w',encoding='utf-8',newline='') as f:
            w=csv.DictWriter(f,fieldnames=['series','path','rows','first_ts','last_ts','cycle_errors','error']);w.writeheader();w.writerows(raw_inventory)
    summary={'raw_sample_rows_all_attempts':sum(r['rows'] for r in raw_inventory),'recorded_cycle_errors_all_attempts':all_cycle_errors,'read_timing':timing,'paired_median_reduction_percent':statistics.median(r['reduction_percent'] for r in paired) if paired else None,'communication_errors_completed':sum(r.get('communication_errors',0) for r in records),'quality_violations_completed':sum(r.get('missing_or_invalid_count',0) for r in records),'absolute_path':str(BASE),'A_usable':len(a),'A_planned':45,'B_usable':len(b),'B_planned':36,'B_complete_pairs':len(pairs),'B_planned_pairs':18,'usable_samples_A':sum(r.get('sample_count',0) for r in a),'usable_samples_B':sum(r.get('sample_count',0) for r in b),'samples_total':sum(r.get('sample_count',0) for r in a+b),'failed_sessions':[{k:r.get(k) for k in ('case_id','drive','series','errors')} for r in records if not r['usable']],'coverage':coverage,'full_decision_latency':'not measured: archived models unavailable','load':'same stands confirmed; quantitative load not specified','incomplete':len(a)!=45 or len(b)!=36}
    (BASE/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({k:v for k,v in summary.items() if k!='coverage'},ensure_ascii=False,indent=2))
    return summary
if __name__=='__main__':summarize()
