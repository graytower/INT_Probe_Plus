"""Tabulate validated histories and resample entire paired histories."""

import csv
import json
from collections import defaultdict
from statistics import fmean

from .common import read_json, write_json
from .statistics import METHODS, describe, paired_history_bootstrap


def write_csv(path, rows):
    with path.open("x", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def summarize(output, items, *, smoke=False):
    events, histories, summary = [], [], []
    cells = defaultdict(dict)
    count = 2 if smoke else 80
    for item in items:
        directory = output / item["name"]
        loc = dict(k=item["k"], density_pct=50, suite=item["suite"], history_id=item["history_id"])
        totals = read_json(directory / "totals.json")
        if len(totals) != len(METHODS) or {t["policy_key"] for t in totals} != set(METHODS):
            raise ValueError(f"Missing method in {directory}")
        times, costs = {}, {}
        for t in totals:
            key = t["policy_key"]
            if not t["complete"] or t["completed_events"] != count:
                raise ValueError(f"Incomplete history in {directory}")
            times[key] = []
            costs[key] = t["lifecycle_service_ms"]
            histories.append(
                dict(
                    loc,
                    policy_key=key,
                    initialization_ms=t["initialization_service_ms"],
                    event_ms=t["event_service_ms"],
                    close_ms=t["close_service_ms"],
                    history_ms=costs[key],
                )
            )

        lengths = {}
        with (directory / "records.jsonl").open(encoding="utf-8") as stream:
            for line in stream:
                row = json.loads(line)
                key, step = row["policy_key"], row["step"]
                if (
                    row["status"] != "ok"
                    or not row["independent_validation"]["valid"]
                    or step != len(times[key]) + 1
                    or row["sequence_name"] != item["name"]
                    or lengths.setdefault(step, row["total_length"]) != row["total_length"]
                ):
                    raise ValueError(f"Unpaired or invalid event in {directory} at {step}")
                times[key].append(row["service_ms"])
                stages = row.get("stages_ms", {})
                # Charge fallback restarts in service_ms. The stage breakdown
                # describes only the native solve that returned the cover.
                maintenance = None
                if "StartUpdate" in stages:
                    maintenance = sum(
                        stages[n] for n in ("StartUpdate", "UpdateCost", "FinishUpdate")
                    )
                events.append(
                    dict(
                        loc,
                        step=step,
                        policy_key=key,
                        service_ms=row["service_ms"],
                        total_length=row["total_length"],
                        fallback_triggered=row["fallback_triggered"],
                        event_type=row["event_type"],
                        edge_id=row["edge_id"],
                        solve_ms=stages.get("Solve"),
                        maintenance_ms=maintenance,
                    )
                )
        if any(len(t) != count for t in times.values()):
            raise ValueError(f"Incomplete event set in {directory}")
        cells[item["k"], item["suite"]][item["name"]] = (times, costs)

    paired = {}
    for (k, suite), cell in cells.items():
        times = {h: pair[0] for h, pair in cell.items()}
        costs = {h: pair[1] for h, pair in cell.items()}
        low = high = None
        if not smoke:
            seed = [2026102304, 500, 1 if suite == "G1" else 4, k, 0, 0, 5, 0]
            boot = paired_history_bootstrap(times, costs, repetitions=2000, seed=seed)
            paired[f"k{k}_{suite}"] = boot
        for key in METHODS:
            rows = [r for r in events if (r["k"], r["suite"], r["policy_key"]) == (k, suite, key)]
            stats = describe(r["service_ms"] for r in rows)
            if not smoke:
                low, high = boot["means"][key]["ci95"]
            summary.append(
                dict(
                    k=k,
                    density_pct=50,
                    suite=suite,
                    policy_key=key,
                    events=stats["n"],
                    mean_ms=stats["mean_ms"],
                    p95_ms=stats["p95_ms"],
                    history_ms=fmean(c[key] for c in costs.values()),
                    fallbacks=sum(r["fallback_triggered"] for r in rows),
                    p50_ms=stats["p50_ms"],
                    mean_low_ms=low,
                    mean_high_ms=high,
                    slowest_5pct_time_fraction=stats["slowest_5pct_time_fraction"],
                )
            )

    write_csv(output / "events.csv", events)
    write_csv(output / "histories.csv", histories)
    write_csv(output / "summary.csv", summary)
    if not smoke:
        write_json(output / "paired.json", paired, exclusive=True)
