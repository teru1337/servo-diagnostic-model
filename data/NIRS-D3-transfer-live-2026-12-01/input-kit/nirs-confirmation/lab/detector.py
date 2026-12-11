"""Causal, two-channel reversal detector for a single drive telemetry stream."""

import argparse
import csv
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
import sys


@dataclass(frozen=True, slots=True)
class DetectorConfig:
    speed_threshold_rpm: float = 10.0
    confirmations: int = 3
    stop_threshold_rpm: float = 1.0
    stop_confirmations: int = 3
    confirmation_gap_s: float = 0.15
    reset_gap_s: float = 0.35
    max_change_s: float = 2.0

    def __post_init__(self):
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and isfinite(v)
                   for v in (self.speed_threshold_rpm, self.stop_threshold_rpm,
                             self.confirmation_gap_s, self.reset_gap_s, self.max_change_s)):
            raise ValueError("Detector thresholds must be finite numbers")
        if not 0 <= self.stop_threshold_rpm < self.speed_threshold_rpm:
            raise ValueError("Stop threshold must be below the speed threshold")
        if not 0 < self.confirmation_gap_s <= self.reset_gap_s <= self.max_change_s:
            raise ValueError("Invalid confirmation, reset, or reversal horizon")
        if any(type(n) is not int or n < 1 for n in (self.confirmations, self.stop_confirmations)):
            raise ValueError("Confirmation lengths must be positive integers")


@dataclass(frozen=True, slots=True)
class Detection:
    timestamp: float
    direction: int | None


def number(value):
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if isfinite(parsed) else None


class ReversalDetector:
    """Emit once, at the observation that confirms the new direction."""

    def __init__(self, config=DetectorConfig()):
        self.config = config
        self.reset()

    def reset(self):
        """Start a new independent session."""
        self._last_ts = None
        self._forget_direction()

    def _clear_confirmation(self):
        self._pending_sign = 0
        self._pending_count = 0

    def _forget_direction(self):
        self._direction = 0
        self._last_direction_ts = None
        self._stop_count = 0
        self._clear_confirmation()

    def update(self, timestamp, statusword, velocity) -> Detection | None:
        """Process one sample. Statusword and velocity are the only channels."""
        t = number(timestamp)
        if t is None or (self._last_ts is not None and t <= self._last_ts):
            self._forget_direction()
            return None
        elapsed = 0.0 if self._last_ts is None else t - self._last_ts
        self._last_ts = t
        cfg = self.config
        word, speed = number(statusword), number(velocity)
        if (speed is None or word is None or not word.is_integer() or
                not 0 <= word <= 65535 or (int(word) & 0x006F) != 0x0027):
            self._forget_direction()
            return None
        if elapsed > cfg.reset_gap_s:
            self._forget_direction()
        elif elapsed > cfg.confirmation_gap_s:
            self._clear_confirmation()
            self._stop_count = 0

        if abs(speed) <= cfg.stop_threshold_rpm:
            self._stop_count += 1
            if self._stop_count >= cfg.stop_confirmations:
                self._forget_direction()
        else:
            self._stop_count = 0

        sign = int(speed > cfg.speed_threshold_rpm) - int(speed < -cfg.speed_threshold_rpm)
        if not sign:
            self._clear_confirmation()
            return None
        if sign == self._direction:
            self._last_direction_ts = t
            self._clear_confirmation()
            return None
        if sign == self._pending_sign:
            self._pending_count += 1
        else:
            self._pending_sign, self._pending_count = sign, 1
        if self._pending_count < cfg.confirmations:
            return None

        reversal = (self._last_direction_ts is not None and
                    t - self._last_direction_ts <= cfg.max_change_s)
        self._direction = sign
        self._last_direction_ts = t
        self._clear_confirmation()
        return Detection(t, sign) if reversal else None


def detections(rows, config=DetectorConfig()):
    detector = ReversalDetector(config)
    for row in rows:
        event = detector.update(row["ts"], row["statusword"], row["velocity"])
        if event is not None:
            yield event


def main():
    parser = argparse.ArgumentParser(description="Read one servo session CSV and emit reversal events.")
    parser.add_argument("session", type=Path)
    args = parser.parse_args()
    with args.session.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        fields = reader.fieldnames or ()
        if not {"ts", "statusword", "velocity"} <= set(fields):
            parser.error("CSV needs ts, statusword and velocity")
        if len(fields) != len(set(fields)):
            parser.error("CSV contains duplicate column names")
        identity = None
        detector = ReversalDetector()
        writer = csv.writer(sys.stdout, lineterminator="\n")
        writer.writerow(("ts", "new_direction"))
        for row in reader:
            key = row.get("session_id"), row.get("device_id")
            if identity is None:
                identity = key
            elif key != identity:
                parser.error("CSV contains multiple sessions or devices")
            event = detector.update(row["ts"], row["statusword"], row["velocity"])
            if event is not None:
                writer.writerow((event.timestamp, "CW" if event.direction == 1 else "CCW"))


if __name__ == "__main__":
    main()
