"""Cross-check old observations and sweep two post-window intervals."""
from collections import Counter
import csv
from io import StringIO
import json
from pathlib import Path
import sys
from zipfile import ZipFile

from capture_publications import WAIT_NS
from frozen_model import FrozenModels
from link import WINDOW, assign, confirmations
from stress_250 import compare

study, output = map(Path, sys.argv[1:])
readers = (
    (study/'NIRS-D1-publication-pilot-live-2026-12-01.zip', 'D1 V'),
    (study/'NIRS-D3-transfer-live-2026-12-01.zip', 'D3 F9'),
)
bundle=FrozenModels()
result={}
for file, group in readers:
    traces = []
    with ZipFile(file) as z:
        if group == 'D1 V':
            for name in ('d1-725-plus.json','d1-775-minus.json','d1-775-plus.json','d1-725-minus.json'):
                trace=json.loads(z.read(name))
                assert trace['mode']=='live'
                origin=trace['clock_origin_ns']
                traces.append((name, [dict(cycle_id=r['cycle_id'], ts=(r['last_value_ready_ns']-origin)/1e9,
                    **r['values']) for r in trace['samples']]))
        else:
            manifest=list(csv.DictReader(StringIO(z.read('manifest.csv').decode())))
            for entry in manifest:
                if entry['scenario']=='REV_300':
                    traces.append((entry['trial_id'], list(csv.DictReader(StringIO(z.read(entry['samples']).decode())))))
    evidence=[]
    for name,rows in traces:
        stamps=[float(row['ts']) for row in rows]
        hits=tuple(confirmations(rows,bundle.detector))
        _, linked=assign(hits,stamps,bundle.detector)
        for start, hit in linked.items():
            delay=round((hit.timestamp-stamps[start+WINDOW-1])*1e9)
            evidence.append(dict(session=name,start_slot=start+1,confirmation_slot=hit.slot+1,
                                 confirmation_offset_ns=delay))
    result[group]=dict(archive=file.name,sessions=len(traces),linked_windows=len(evidence),
        max_confirmation_offset_ns=max(r['confirmation_offset_ns'] for r in evidence),
        after_cutoff=[r for r in evidence if r['confirmation_offset_ns']>WAIT_NS])

sweep = Counter()
boundary_misses = []
for first in range(100, 151):
    for second in range(100, 151):
        a=compare(first,second)
        differs=a['baseline_window']!=a['candidate_window']
        sweep['different' if differs else 'same']+=1
        assert a['early_unchanged']
        if not a['early_directions']:
            assert 150 in (first,second)
            boundary_misses.append([first,second])
        assert differs == (bool(a['early_directions']) and first+second>250), (first,second,a)
payload=dict(wait_ns=WAIT_NS,historical_confirmation=result,
             synthetic_sweep=dict(per_gap_range_ms=[100,150],integer_ms=True,**sweep,
                                  no_confirmation_pairs_at_150_ms=boundary_misses))
(output/'replay-and-sweep.json').write_text(json.dumps(payload,ensure_ascii=False,indent=2)+'\n')
print(json.dumps(result,ensure_ascii=False,indent=2),dict(sweep), len(boundary_misses))
