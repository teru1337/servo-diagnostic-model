"""Position-only comparison for directions near a window close."""

DIRECTIONS = ("CW", "CCW")


def increments(position):
    values = [int(value) for value in position]
    half = 1 << 31
    if not all(-half <= value < half for value in values):
        raise ValueError("Position outside signed 32-bit range")
    steps = [(b - a + half) % (2 * half) - half for a, b in zip(values, values[1:])]
    if -half in steps:
        raise ValueError("Ambiguous displacement on cyclic position counter")
    return steps


def direction_from_steps(steps, deadband):
    observed = [step for step in steps if abs(step) > deadband]
    if 2 * len(observed) <= len(steps):
        return None
    if all(step > 0 for step in observed):
        return "CW"
    if all(step < 0 for step in observed):
        return "CCW"
    return None


def reference_label(original, steps, deadband):
    return direction_from_steps(steps, deadband) if original in DIRECTIONS else original
