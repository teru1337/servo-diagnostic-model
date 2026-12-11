"""Window attribution by the first sample of the confirmed direction run."""

from collections import deque
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
import sys

KIT = str(Path(__file__).resolve().parent.parent / "nirs-confirmation/lab")
if KIT not in sys.path:
    sys.path.insert(0,KIT)
from detector import ReversalDetector
from canonical import LABELS

WINDOW = 20
EPS_S = 1e-9


@dataclass(frozen=True, slots=True)
class Confirmation:
    slot: int
    first_slot: int
    timestamp: float
    direction: int


class ConfirmationTracker:
    """Read each acquired slot exactly once and return an event upon confirmation."""

    def __init__(self, config):
        self.config = config
        self.recent = deque(maxlen=config.confirmations)
        self.detector = ReversalDetector(config)
        self.previous = None
        self.count = 0

    def update(self, sample):
        i = self.count
        stamp = float(sample["ts"])
        word, velocity = sample["statusword"], sample["velocity"]
        if (not isfinite(stamp) or (self.previous is not None and stamp <= self.previous)
                or int(sample.get("cycle_id", i+1)) != i+1):
            raise ValueError("Expected a contiguous, ordered acquisition")
        self.previous = stamp
        self.count += 1
        self.recent.append((i, stamp))
        hit = self.detector.update(stamp, word, velocity)
        if hit:
            slot, began = self.recent[0]
            if (len(self.recent) != self.config.confirmations
                    or stamp-began > wait_seconds(self.config)+EPS_S):
                raise ValueError("Detector confirmation exceeds its declared evidence interval")
            return Confirmation(i, slot, hit.timestamp, hit.direction)
        return None


def confirmations(rows, config):
    tracker = ConfirmationTracker(config)
    for sample in rows:
        hit = tracker.update(sample)
        if hit:
            yield hit


def wait_seconds(config):
    return (config.confirmations-1)*config.confirmation_gap_s


def assign(events, stamps, config):
    """Assign each confirmed event to at most one window for each scheme."""
    current, candidate = {}, {}
    for event in events:
        if not 0 <= event.first_slot <= event.slot < len(stamps):
            raise ValueError("Confirmation outside observed samples")
        if event.timestamp != stamps[event.slot] or event.slot-event.first_slot != config.confirmations-1:
            raise ValueError("Confirmation and evidence slots disagree")
        old = event.slot//WINDOW*WINDOW
        new = event.first_slot//WINDOW*WINDOW
        if old+WINDOW <= len(stamps):
            current.setdefault(old, event)
        if new+WINDOW <= len(stamps):
            if event.timestamp > stamps[new+WINDOW-1]+wait_seconds(config)+EPS_S:
                raise ValueError("Confirmation arrives after the modelled finalization deadline")
            candidate.setdefault(new, event)
    return current, candidate


def revised_label(legacy, linked):
    return "REV" if linked else legacy


@dataclass(frozen=True, slots=True)
class FinalWindow:
    start_slot: int
    prediction: str
    deadline: float


class WindowFinalizer:
    """Opt-in online candidate for contiguous 20-sample windows in one session."""

    def __init__(self, config):
        self.tracker = ConfirmationTracker(config)
        self.wait = 0.250
        self._pending = deque()
        self._marked = set()
        self._watermark = None
        self._last_finalized = -1

    def update(self, sample, legacy=None):
        """Provide the classifier result only on a closing slot. Return the early event immediately."""
        return self._update(sample, legacy)

    def update_with_callbacks(self, sample, publish_early, classify=None):
        """Publish confirmation before running the closing slot's classifier."""
        if not callable(publish_early):
            raise ValueError("An early publication callback is required")
        return self._update(sample, classify, publish_early)

    def _update(self, sample, legacy, publish_early=None):
        stamp = float(sample["ts"])
        count = self.tracker.count
        closing = (count+1) % WINDOW == 0
        input_ok = callable(legacy) if publish_early is not None else legacy in LABELS
        if ((closing and not input_ok) or (not closing and legacy is not None)
                or (self._watermark is not None and stamp <= self._watermark)):
            raise ValueError("Expected an ordered sample and the classifier label at window close")
        hit = self.tracker.update(sample)
        if hit:
            start = hit.first_slot//WINDOW*WINDOW
            already_closed = start <= self._last_finalized
            after_deadline = any(
                w.start_slot == start and round((stamp - w.deadline) * 1e9) > 0
                for w in self._pending
            )
            if not (already_closed or after_deadline):
                self._marked.add(start)
            if publish_early is not None:
                publish_early(hit)
        if closing:
            if publish_early is not None:
                legacy = legacy()
                if legacy not in LABELS:
                    raise ValueError("Unexpected classifier label")
            self._pending.append(FinalWindow(count+1-WINDOW,legacy,stamp+self.wait))
        return hit, self.advance(stamp)

    @property
    def next_deadline(self):
        return self._pending[0].deadline if self._pending else None

    def advance(self, stamp):
        """Publish windows at their deadline, after consuming any sample with the same timestamp."""
        if not isfinite(stamp) or (self._watermark is not None and stamp < self._watermark):
            raise ValueError("Finalization clock moved backwards")
        self._watermark = stamp
        ready = []
        while self._pending and self._pending[0].deadline <= stamp:
            window = self._pending.popleft()
            start = window.start_slot
            ready.append(FinalWindow(start,revised_label(window.prediction,start in self._marked),window.deadline))
            self._marked.discard(start)
            self._last_finalized = start
        return ready

