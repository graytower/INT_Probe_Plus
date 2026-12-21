"""Replay the four-method FatTree size comparison on one Linux CPU."""

import argparse
import gzip
import hashlib
import json
import os
import shutil
import sys

from pathlib import Path

from src.common import ROOT, read_json, write_json
from src.events import verify_event_log
from src.run_policies import BUDGETS, METHODS, run_sequence, specs_for
from src.summary import summarize
from src.topology import make_topology, with_probes


def schedule():
    histories = read_json(ROOT / "inputs" / "schedule.json")
    expected = [(k, suite, h) for h in range(8) for k in (30, 42) for suite in ("G1", "G4")]
    if [(x["k"], x["suite"], x["history_id"]) for x in histories] != expected:
        raise ValueError("Unexpected size comparison schedule")
    return histories


def load_history(item):
    # Topology is deterministic. Restore the full JSON before checking its hash.
    path = ROOT / "inputs" / (item["name"] + ".json.gz")
    with gzip.open(path, "rt", encoding="utf-8") as source:
        data = json.load(source)
    if any(data[key] != item[key] for key in ("name", "k", "suite", "history_id")):
        raise ValueError(f"Wrong history in {path}")
    data["graph"] = with_probes(make_topology(data["k"]), data["graph"]["probes"])
    raw = json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    if hashlib.sha256(raw.encode("utf-8")).hexdigest() != item["file_sha256"]:
        raise ValueError(f"Input checksum mismatch in {path}")
    if len(data["events"]) != 80 or len(data["orders"]) != 80:
        raise ValueError(f"Incomplete history in {path}")
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="new result directory")
    parser.add_argument("--cpu", type=int, help="logical CPU (default: first allowed)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--smoke", action="store_true", help="one failure and restoration")
    mode.add_argument("--check-inputs", action="store_true", help="verify the inputs only")
    args = parser.parse_args()
    items = schedule()
    if args.check_inputs:
        for item in items:
            history = load_history(item)
            graph = history["graph"]
            check = verify_event_log(graph, graph["probes"], history["events"])
            if not check["valid"]:
                raise ValueError((item["name"], check["errors"]))
        print("Verified 32 histories and 2,560 paired events.")
        return

    if args.output is None:
        parser.error("--output is required to run the experiment")
    if not sys.platform.startswith("linux") or not shutil.which("taskset"):
        parser.error("The experiment requires Linux and taskset.")
    allowed = os.sched_getaffinity(0)
    cpu = args.cpu if args.cpu is not None else min(allowed)
    if cpu not in allowed:
        parser.error(f"Choose one of the allowed CPUs: {sorted(allowed)}")
    for name in ("original_adapter", "incremental_adapter"):
        binary = ROOT / "bin" / name
        if not binary.is_file() or not os.access(binary, os.X_OK):
            parser.error(f"Build the executable first: {binary}")
    os.sched_setaffinity(0, {cpu})
    output = args.output.resolve()
    if output.exists():
        parser.error(f"Output already exists: {output}")
    output.mkdir(parents=True, exist_ok=False)
    if args.smoke:
        items = items[:1]
    count = 2 if args.smoke else 80
    write_json(
        output / "run.json",
        dict(
            cpu=cpu,
            smoke=args.smoke,
            histories=len(items),
            events_per_history=count,
            budget_us=BUDGETS,
        ),
        exclusive=True,
    )
    for item in items:
        history = load_history(item)
        if args.smoke:
            history["events"] = history["events"][:count]
            history["orders"] = history["orders"][:count]
        specs = specs_for(METHODS, k=item["k"], root=ROOT)
        totals = run_sequence(history, ROOT, output / item["name"], specs)
        if any(not row["complete"] for row in totals):
            raise RuntimeError(f"Invalid history. See {output / 'failure_ledger.jsonl'}")
    summarize(output, items, smoke=args.smoke)
    print(f"Results: {output}")


if __name__ == "__main__":
    main()
