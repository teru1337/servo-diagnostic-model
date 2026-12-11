"""Verbatim research functions extracted by freeze.py."""
from fractions import Fraction

import numpy as np


LABELS = ("OFF", "HOLD", "CW", "CCW", "REV")
NAMES = ("BA", "warnings", "HOLD", "REV")


CHANNELS=('statusword','mode_display','error_code','position','velocity','current','torque','dc_bus_voltage','drive_temp')


FEATURES=('mean','std','min','max','delta')


def features(rows, channels=CHANNELS):
    result={}
    for channel in channels:
        values=np.array([float(r[channel]) if r.get(channel) not in (None,'') else np.nan for r in rows])
        if not np.isfinite(values).all():
            raise ValueError('Missing or nonnumeric value in '+channel)
        if channel=='position': values=values-values[0]
        for name,value in zip(FEATURES,(values.mean(),values.std(),values.min(),values.max(),values[-1]-values[0])):
            result[channel+'__'+name]=float(value)
    return result


def labeled_windows(data, commands, scenario):
    """Yield the fixed five-state labels for complete, non-overlapping windows."""
    if scenario == 'REV_300':
        if len(commands) != 6 or any(a[0] >= b[0] or a[1] * b[1] >= 0
                                     for a, b in zip(commands, commands[1:])):
            raise ValueError('Expected six alternating velocity commands')
        first, last = float(data[0]['ts']), float(data[-1]['ts'])
        if abs(first - commands[0][0]) > 5 or not all(first <= t <= last for t, _ in commands[1:]):
            raise ValueError('Velocity command outside the recording')
    for start in range(0, len(data) - 19, 20):
        window = data[start:start+20]
        t0, t1 = float(window[0]['ts']), float(window[-1]['ts'])
        if scenario != 'REV_300':
            label = {'CW_300':'CW','CCW_300':'CCW','HOLD_ON':'HOLD','IDLE_OFF':'OFF'}[scenario]
        else:
            end = (float(data[start+20]['ts']) if start+20 < len(data)
                   else t1 + float(np.median(np.diff([float(row['ts']) for row in window]))))
            if any(max(0.0, min(end, t+2.0) - max(t0, t)) >= 1.0 for t, _ in commands[1:]):
                label = 'REV'
            else:
                prior = [target for t, target in commands if t <= t1]
                if not prior:
                    continue
                label = 'CW' if prior[-1] > 0 else 'CCW'
        yield start, label, window


def bit_features(window):
    words = np.array([float(row["statusword"]) for row in window])
    if not np.all(np.isfinite(words) & (words >= 0) & (words <= 65535)
                  & (words == np.floor(words))):
        raise ValueError("Invalid statusword")
    bits = (words.astype(np.uint16)[:, None] >> np.arange(16)) & 1
    return {f"statusword__bit{j:02d}_{stat}": float(value)
            for stat, values in (("fraction", bits.mean(axis=0)),
                                 ("transitions", (bits[1:] != bits[:-1]).sum(axis=0)))
            for j, value in enumerate(values)}


def metrics(rows, pred, alarms):
    matrix = np.zeros((5, 5), dtype=int)
    groups = {name: {"windows": 0, "warnings": 0, "episodes": 0}
              for name in ("REV", "outside_REV")}
    previous = None
    for row, p, warning in zip(rows, pred, alarms, strict=True):
        matrix[LABELS.index(row["label"]), p] += 1
        stratum = "REV" if row["label"] == "REV" else "outside_REV"
        group = groups[stratum]
        group["windows"] += 1
        start = int(row["start_index"])
        key = row["session_id"], stratum, start
        if warning:
            group["warnings"] += 1
            group["episodes"] += int(previous != (*key[:2], start - 20))
        previous = key if warning else None
    return {"matrix": matrix.tolist(), "warnings": int(sum(alarms)), "warning_groups": groups}


def values(stats):
    matrix = stats["matrix"]
    totals = [sum(row) for row in matrix]
    if not all(totals):
        return None
    recall = [Fraction(row[i], totals[i]) for i, row in enumerate(matrix)]
    return sum(recall) / 5, Fraction(stats["warnings"], sum(totals)), recall[1], recall[4]


def losses(stats, reference):
    a, b = values(stats), values(reference)
    return None if a is None else tuple((ref - cur) * sign
                                       for cur, ref, sign in zip(a, b, (1, -1, 1, 1)))


def failed(stats, reference):
    delta = losses(stats, reference)
    return None if delta is None else [k for k, x in zip(NAMES, delta) if 50*x > 1]
