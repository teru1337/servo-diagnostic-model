"""Final read-only audit of the completed A/B acquisition."""
import csv
import hashlib
import json
import math
from pathlib import Path

BASE=Path(__file__).resolve().parent
SCENARIOS=('IDLE_OFF','HOLD_ON','CW_300','CCW_300','REV_300')
CHANNELS=('statusword','mode_display','error_code','position','velocity','current','torque','dc_bus_voltage','drive_temp')

def rows(path):
    with path.open(encoding='utf-8',newline='') as stream:
        return list(csv.DictReader(stream))

def audit():
    a=rows(BASE/'A/manifest.csv');b=rows(BASE/'B/manifest.csv')
    assert len(a)==45 and len(b)==36,(len(a),len(b))
    assert len({r['session_id'] for r in a})==45
    assert len({r['block_id'] for r in b})==36
    for d in ('D1','D2','D3'):
        for s in SCENARIOS:assert sum(r['drive']==d and r['scenario']==s for r in a)==3
    pairs={r['pair_id'] for r in b};assert len(pairs)==18
    for pair in pairs:
        members=[r for r in b if r['pair_id']==pair]
        assert len(members)==2
        assert len({(r['drive'],r['scenario'],r['repeat']) for r in members})==1
        repeat=int(members[0]['repeat'])
        ordered=sorted(members,key=lambda r:int(r['order']))
        assert [int(r['order']) for r in ordered]==[1,2]
        assert [r['profile'] for r in ordered]==(['full','statusword_velocity'] if repeat==1 else ['statusword_velocity','full'])
    evidence=[]
    for series,manifest in [('A',a),('B',b)]:
        for record in manifest:
            samples=rows(BASE/series/record['samples']);events=rows(BASE/series/record['events'])
            profile=record.get('profile','full')
            required=CHANNELS if profile=='full' else ('statusword','velocity')
            identity=record.get('session_id',record.get('block_id'))
            assert samples and all(r['session_id']==identity for r in samples)
            assert all(math.isfinite(float(r[k])) for r in samples for k in ('ts',)+required)
            assert all(0<=int(r['statusword'])<=65535 for r in samples)
            ts=[float(r['ts']) for r in samples];assert all(y>x for x,y in zip(ts,ts[1:]))
            assert sum(e['event']=='recording_start' for e in events)==1
            assert sum(e['event']=='recording_end' for e in events)==1
            if record['scenario']!='IDLE_OFF':assert any(e['event']=='servo_off' for e in events)
            if record['scenario'] in ('CW_300','CCW_300','REV_300'):assert any(e['event']=='velocity_stop' for e in events)
            if series=='B':cycle_path=BASE/'B'/record['cycles']
            else:
                dbname=Path(record['samples']).name.removeprefix('telemetry_').removesuffix('.csv')
                cycle_path=(BASE/'A'/record['samples']).parent.parent/'raw'/f'{dbname}.cycles.csv'
            cycles=rows(cycle_path);assert len(cycles)==len(samples)
            assert [float(c['ts']) for c in cycles]==ts,'Acquisition/export time order mismatch'
            expected=12 if profile=='full' else 2
            assert all(int(c['requested'])==expected and int(c['succeeded'])==expected and int(c['errors'])==0 for c in cycles)
            assert all(int(c['last_value_ready_ns'])>=int(c['first_read_start_ns']) for c in cycles)
            evidence.append({'series':series,'session_id':identity,'samples':len(samples),'profile':profile,'cycle_objects':expected,'sample_sha256':hashlib.sha256((BASE/series/record['samples']).read_bytes()).hexdigest()})
    result={'passed':True,'A_sessions':len(a),'B_blocks':len(b),'B_pairs':len(pairs),'checked_sample_rows':sum(r['samples'] for r in evidence),'checks':'coverage, unique IDs, pair order, finite fields, integer statusword, acquisition/export timestamps, events, actual SDO counts, communication errors','sessions':evidence}
    (BASE/'logs/final_audit.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({k:v for k,v in result.items() if k!='sessions'},ensure_ascii=False,indent=2))
    return result
if __name__=='__main__':audit()
