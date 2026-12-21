"""Experiment paths, method identifiers and shared I/O."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile

ROOT = Path(__file__).resolve().parents[1]
IDS = {
    "original": "original_full_route_fixed",
    "cold": "always_compact_cold",
    "warm": "always_warm",
    "hybrid": "budgeted_warm_cold",
}
BINS = {
    key: "bin/" + ("original" if key == "original" else "incremental") + "_adapter" for key in IDS
}
ARCHIVES = {
    "records.jsonl": "records_sha256",
    "paths.jsonl.gz": "paths_sha256",
    "lifecycle.jsonl": "lifecycle_sha256",
    "totals.json": "totals_sha256",
}


def cell(seq):
    return f"k{seq['k']}-d{seq['density_pct']:03d}"


def settings(cpu):
    return dict(
        cpu=cpu,
        timeout_s=120,
        debug=False,
        binaries=BINS,
        binary_sha256={key: sha(ROOT / path) for key, path in BINS.items()},
    )


def check(ok, msg):
    if not ok:
        raise ValueError(str(msg))


def utc():
    return datetime.now(timezone.utc).isoformat()


def sha(path):
    with Path(path).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def digest(obj):
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def read(path):
    return json.loads(Path(path).read_bytes())


def write(path, obj):
    path = Path(path)
    path.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf8", dir=path.parent, delete=False
    ) as tmp:
        json.dump(obj, tmp, ensure_ascii=False, allow_nan=False, indent=2)
        tmp.write("\n")
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)
