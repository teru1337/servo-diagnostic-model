"""Compare frozen detector evidence and final labels on constructed timing cases."""

import json

from capture_publications import WAIT_NS
from detector import DetectorConfig
from link import WindowFinalizer, assign, confirmations


def compare(gap_a_ms, gap_b_ms, direction=1, missing=False):
    cfg = DetectorConfig()
    stamps = [i*100 for i in range(20)]
    stamps += [1900+gap_a_ms, 1900+gap_a_ms+gap_b_ms]
    rows = [dict(cycle_id=i+1, ts=t/1000, statusword=567,
                 velocity=direction*(300 if i < 19 else -300)) for i,t in enumerate(stamps)]
    if missing:
        rows.pop(20)
    # The strict acquisition contract must reject the missing original slot.
    candidate = WindowFinalizer(cfg)
    actual = []
    emitted = []
    try:
        for row in rows:
            _, windows = candidate.update_with_callbacks(
                row, emitted.append, (lambda: "CW") if row["cycle_id"] == 20 else None)
            actual.extend(windows)
    except ValueError as error:
        if not missing or "contiguous" not in str(error):
            raise
        return dict(usable=False, reason="missing_slot")
    actual.extend(candidate.advance(3.0))
    reference = tuple(confirmations(rows,cfg))
    _, baseline = assign(reference, [r["ts"] for r in rows], cfg)
    return dict(usable=True, early_directions=[e.direction for e in emitted],
                early_unchanged=tuple(emitted)==reference,
                baseline_window="REV" if 0 in baseline else "CW",
                candidate_window=actual[0].prediction,
                wait_ms=WAIT_NS/1e6)


def main():
    cases = {
        "regular_100_100": compare(100,100),
        "boundary_125_125": compare(125,125),
        "late_140_140": compare(140,140),
        "late_other_direction": compare(140,140,-1),
        "detector_gap_170_100": compare(170,100),
        "missing_slot": compare(100,100,missing=True),
    }
    print(json.dumps(dict(mode="synthetic", cases=cases), indent=2))


if __name__ == "__main__":
    main()
