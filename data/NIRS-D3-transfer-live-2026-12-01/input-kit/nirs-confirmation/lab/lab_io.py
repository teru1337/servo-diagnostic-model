"""Read strict experiment tables and keep their references inside the recording."""

import csv
from hashlib import file_digest, sha256
import json
from pathlib import Path


def resolve_inside(root, relative):
    root = Path(root).resolve()
    child = (root / relative).resolve()
    if Path(relative).is_absolute() or not child.is_relative_to(root) or child == root:
        raise ValueError(f"Invalid recording path: {relative}")
    return child


def read_csv(path, required=()):
    with Path(path).open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        fields = reader.fieldnames or ()
        if len(fields) != len(set(fields)) or not set(required) <= set(fields):
            raise ValueError(f"Missing or duplicate columns in {path}")
        rows = list(reader)
        if any(None in row or None in row.values() for row in rows):
            raise ValueError(f"Malformed CSV row in {path}")
    return rows


def checksum(path):
    with Path(path).open("rb") as stream:
        return file_digest(stream, sha256).hexdigest()


def write_json(path, payload):
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    with Path(path).open("x", encoding="utf-8") as stream:
        stream.write(serialized)

