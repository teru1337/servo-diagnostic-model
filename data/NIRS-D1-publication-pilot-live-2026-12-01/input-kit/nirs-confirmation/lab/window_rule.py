"""Prespecified ablation: replace the window classifier by a state/speed rule."""

from statistics import median

from frozen_model import valid_channel


def classify(rows):
    if len(rows) != 20:
        raise ValueError("Window needs exactly 20 readings")
    if any(not valid_channel(k, row.get(k))
           for row in rows for k in ("statusword", "velocity")):
        raise ValueError("Invalid state/speed reading")
    enabled = sum((int(float(row["statusword"])) & 0x006F) == 0x0027 for row in rows)
    if enabled <= len(rows) // 2:
        return "OFF"
    moving = [float(row["velocity"]) for row in rows if abs(float(row["velocity"])) > 10]
    if not moving:
        return "HOLD"
    return "CW" if (median(moving) or moving[-1]) > 0 else "CCW"

