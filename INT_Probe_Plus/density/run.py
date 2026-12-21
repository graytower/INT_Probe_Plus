"""Replay the 42-pod FatTree experiment at five probe densities."""

import argparse
import os
from pathlib import Path
import sys
from uuid import uuid4

from src.common import BINS, ROOT, check, settings, write
from src.inputs import load_sequence, verify_inputs
from src.summary import summarize


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="new result directory")
    parser.add_argument("--cpu", type=int, help="logical CPU (default: first allowed)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check-inputs", action="store_true", help="verify the inputs only")
    mode.add_argument("--smoke", action="store_true", help="one failure and restoration")
    args = parser.parse_args()
    if args.check_inputs:
        config = verify_inputs()
        for item in config["warmup"] + config["formal_sequences"]:
            load_sequence(item)
        print("Verified two warm-ups, 80 histories and 6,400 paired events.")
        return

    if args.output is None:
        parser.error("--output is required to run the experiment")
    if not sys.platform.startswith("linux"):
        parser.error("The experiment requires Linux.")
    available = os.sched_getaffinity(0)
    cpu = min(available) if args.cpu is None else args.cpu
    if cpu not in available:
        parser.error(f"Choose one of the allowed CPUs: {sorted(available)}")
    for name in set(BINS.values()):
        binary = ROOT / name
        if not binary.is_file() or not os.access(binary, os.X_OK):
            parser.error(f"Build the executable first: {binary}")
    output = args.output.resolve()
    if output.exists():
        parser.error(f"Output already exists: {output}")

    from src.audit import audit
    from src.replay import history, replay

    os.sched_setaffinity(0, {cpu})
    config = verify_inputs()
    config.update(settings(cpu), mode="smoke" if args.smoke else "formal")
    if args.smoke:
        config["warmup"] = []
        config["formal_sequences"] = [dict(config["formal_sequences"][0], steps=2)]

    output.mkdir(parents=True, exist_ok=False)
    run_id = uuid4().hex
    write(output / "run.json", dict(run_id=run_id, **config))
    # Run all four methods on one extra event each for G1 and G4.
    # Only the formal histories are included in the statistics.
    for item in config["warmup"]:
        history(output, load_sequence(item), config, run_id, warmup=True)
    replay(output, config, run_id)
    raw, life, _, counts = audit(output, config, run_id)
    check(counts["paired_events"] == (2 if args.smoke else 6400), "incomplete run")
    summarize(output, raw, life, smoke=args.smoke)
    print(f"Results: {output}")


if __name__ == "__main__":
    main()
