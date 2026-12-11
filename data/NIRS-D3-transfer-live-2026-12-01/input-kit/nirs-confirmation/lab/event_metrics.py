"""Direction-aware, one-to-one scoring within command-anchored intervals."""

from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass
from math import isfinite
from statistics import median, quantiles

from detector import Detection


@dataclass(frozen=True, slots=True)
class Command:
    timestamp: float
    direction: int


@dataclass(frozen=True, slots=True)
class Match:
    outcome: str
    command: Command | None
    detection: Detection | None

    @property
    def delay_ms(self):
        if self.outcome == "hit":
            return (self.detection.timestamp - self.command.timestamp) * 1000
        return None


def match_events(commands, detections, horizon_s):
    """Match the first correctly directed detection in each nonoverlapping interval."""
    if isinstance(horizon_s, bool) or not isfinite(horizon_s) or horizon_s <= 0:
        raise ValueError("Event horizon must be finite and positive")
    commands, detections = tuple(commands), tuple(detections)
    if any(not isfinite(c.timestamp) or type(c.direction) is not int
           or c.direction not in (-1, 1) for c in commands):
        raise ValueError("Invalid command event")
    times = [c.timestamp for c in commands]
    if any(a + horizon_s >= b for a, b in zip(times, times[1:])):
        raise ValueError("Event intervals must be ordered and disjoint")
    if any(not isfinite(d.timestamp) or (d.direction is not None and
           (type(d.direction) is not int or d.direction not in (-1, 1))) for d in detections):
        raise ValueError("Invalid detection event")

    matches = []
    used = set()
    for event in sorted(detections, key=lambda d: d.timestamp):
        i = bisect_right(times, event.timestamp) - 1
        if i < 0 or event.timestamp > times[i] + horizon_s:
            matches.append(Match("outside_interval", None, event))
            continue
        command = commands[i]
        if event.direction is not None and event.direction != command.direction:
            matches.append(Match("wrong_direction", command, event))
        elif i in used:
            matches.append(Match("duplicate", command, event))
        else:
            matches.append(Match("hit", command, event))
            used.add(i)
    matches.extend(Match("miss", command, None)
                   for i, command in enumerate(commands) if i not in used)
    return matches


def event_metrics(matches):
    counts = Counter(m.outcome for m in matches)
    hits, misses = counts["hit"], counts["miss"]
    targets = hits + misses
    extras = counts["outside_interval"] + counts["duplicate"] + counts["wrong_direction"]
    delays = [m.delay_ms for m in matches if m.outcome == "hit"]
    directions = Counter((m.command.direction, m.outcome) for m in matches
                         if m.outcome in ("hit", "miss"))
    return {
        "targets": targets,
        "hits": hits,
        "missed": misses,
        "extra": extras,
        "outside_interval": counts["outside_interval"],
        "duplicates": counts["duplicate"],
        "wrong_direction": counts["wrong_direction"],
        "recall": hits / targets if targets else None,
        "precision": hits / (hits + extras) if hits + extras else None,
        "median_ms": median(delays) if delays else None,
        "p95_ms": (quantiles(delays, n=20, method="inclusive")[-1] if len(delays) > 1
                   else next(iter(delays), None)),
        "cw_targets": directions[1, "hit"] + directions[1, "miss"],
        "cw_hits": directions[1, "hit"],
        "ccw_targets": directions[-1, "hit"] + directions[-1, "miss"],
        "ccw_hits": directions[-1, "hit"],
    }


def window_detections(windows):
    """A contiguous sequence of REV window predictions emits one event at its first close."""
    previous_reversal = None
    for start, last_ts, predicted in windows:
        if predicted != "REV":
            previous_reversal = None
            continue
        if previous_reversal is None or start != previous_reversal + 20:
            yield Detection(last_ts, None)
        previous_reversal = start
