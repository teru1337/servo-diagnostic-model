"""Read and verify the frozen lab configuration, then run its window models."""

from hashlib import sha256
import json
from pathlib import Path

import numpy as np

from canonical import CHANNELS, FEATURES, LABELS, bit_features, features
from detector import DetectorConfig, number
from models import anomaly_score, predict_classifier

ROOT = Path(__file__).resolve().parent


def read_bundle(root=ROOT):
    root = Path(root).resolve()
    raw = (root / "frozen.json").read_bytes()
    config = json.loads(raw)
    if config["schema"] != "nirs-lab-confirmation-v1" or config["numpy"] != np.__version__:
        raise ValueError(f"Wrong bundle version or NumPy version ({np.__version__})")
    if tuple(config["labels"]) != LABELS or config["window"]["samples"] != 20:
        raise ValueError("Unexpected classes or window size")
    data = {}
    for name, digest in config["files"].items():
        path = (root / name).resolve()
        if not path.is_relative_to(root):
            raise ValueError(f"Snapshot path outside bundle: {name}")
        payload = path.read_bytes()
        if sha256(payload).hexdigest() != digest:
            raise ValueError(f"Snapshot checksum differs: {name}")
        data[name] = payload
    return config, sha256(raw).hexdigest(), data


class FrozenModels:
    def __init__(self, root=ROOT):
        self.config, self.manifest_sha256, data = read_bundle(root)
        self.detector = DetectorConfig(**self.config["detector"])
        self.models = {}
        for block, entries in self.config["model_blocks"].items():
            for variant, key in self.config["variants"].items():
                entry = entries[key]
                model = json.loads(data[entry["path"]])
                channels = tuple(model["channels"])
                expects = {"F": CHANNELS, "V": ("statusword", "velocity"),
                           "I": ("statusword", "current")}[variant]
                columns = [f"statusword__bit{j:02d}_{stat}"
                           for stat in ("fraction", "transitions") for j in range(16)]
                columns.extend(f"{name}__{feature}" for name in channels[1:] for feature in FEATURES)
                if (channels != expects or model["columns"] != columns
                        or model["representation"] != "bits" or tuple(model["labels"]) != LABELS
                        or not all(model[k] == entry[k] for k in ("channels", "depth", "quantile", "threshold"))
                        or number(model["threshold"]) is None):
                    raise ValueError(f"Invalid model metadata: {block}/{variant}")
                self.models[block, variant] = model, self.config["files"][entry["path"]]

    def profile(self, profile):
        return self.config["benchmark_profiles"][profile]

    def model(self, block, variant):
        return self.models[block, variant]


def valid_channel(name, value):
    v = number(value)
    return v is not None and (name != "statusword" or (v.is_integer() and 0 <= v <= 65535))


def predict_window(model, rows):
    if len(rows) != 20:
        raise ValueError("Window needs exactly 20 readings")
    values = features(rows, model["channels"][1:])
    values.update(bit_features(rows))
    x = np.array([[values[column] for column in model["columns"]]])
    if not np.isfinite(x).all():
        raise ValueError("Nonfinite extracted features")
    label = LABELS[predict_classifier(model["classifier"], x)[0]]
    warning = bool(anomaly_score(model["detector"], x)[0] > model["threshold"])
    return label, warning

