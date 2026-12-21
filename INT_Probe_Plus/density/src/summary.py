"""Report service times and paired reductions using whole-history resampling."""

import csv
from collections import defaultdict
import math
import random
from statistics import fmean

from .common import IDS, check, digest


CELL = ("k", "density_pct", "suite")
REPETITIONS = 2000
CONTRASTS = [
    ("cold", "warm"),
    ("warm", "hybrid"),
    ("cold", "hybrid"),
    ("original", "cold"),
    ("original", "warm"),
    ("original", "hybrid"),
]


def write_csv(path, rows):
    with path.open("x", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def rank(values, percent):
    return sorted(values)[math.ceil(len(values) * percent / 100) - 1]


def bootstrap(loc, histories):
    # All methods and densities in one failure regime share the same draws.
    seed = 2026121207 + 10 * loc["k"] + int(loc["suite"][1])
    rng = random.Random(seed)
    draws = [[rng.randrange(8) for _ in range(8)] for _ in range(REPETITIONS)]
    fingerprint = digest(draws)
    intervals, estimates, samples = {}, {}, {}
    for key, blocks in histories.items():

        def sample(draw):
            times = [value for i in draw for value in blocks[i]]
            return fmean(times), rank(times, 95)

        estimates[key] = sample(range(8))
        samples[key] = [sample(draw) for draw in draws]
        # Each history has 80 events. Fig. 23 resamples the eight history means.
        means = [fmean(blocks[i]) for i in range(8)]
        points = [fmean(means[i] for i in draw) for draw in draws]
        intervals[key] = rank(points, 2.5), rank(points, 97.5)

    comparisons = []
    for source, target in CONTRASTS:
        row = dict(
            loc,
            source=source,
            target=target,
            seed=seed,
            draw_sha256=fingerprint,
            repetitions=REPETITIONS,
        )
        for i, label in enumerate(("mean", "p95")):
            values = [100 * (1 - y[i] / x[i]) for x, y in zip(samples[source], samples[target])]
            row[label + "_pct"] = 100 * (1 - estimates[target][i] / estimates[source][i])
            row[label + "_low"] = rank(values, 2.5)
            row[label + "_high"] = rank(values, 97.5)
        comparisons.append(row)
    return intervals, comparisons


def summarize(output, raw, life, *, smoke=False):
    """Use only rows that passed the independent path and state checks."""
    events, histories, summary, comparisons = [], [], [], []
    cells = defaultdict(list)
    for row in raw:
        cells[tuple(row[field] for field in CELL)].append(row)
    lifecycle = {
        (row["sequence_name"], row["policy_key"], row["event_type"]): row["service_ms"]
        for row in life
    }
    count = 2 if smoke else 80
    n = 1 if smoke else 8
    check(len(cells) == (1 if smoke else 10), "missing density or failure regime")
    check(len(lifecycle) == len(life) == len(cells) * n * len(IDS) * 2, "lifecycle count")
    for group, rows in sorted(cells.items()):
        loc = dict(zip(CELL, group))
        costs = {key: defaultdict(list) for key in IDS}
        fallbacks = {key: 0 for key in IDS}
        names = {}
        for row in rows:
            h, key = row["history_id"], row["policy_key"]
            check(names.setdefault(h, row["sequence_name"]) == row["sequence_name"], "history ID")
            check(row["step"] == 1 + len(costs[key][h]), "event order")
            costs[key][h].append(row["service_ms"])
            fallbacks[key] += row["fallback_triggered"]
            events.append(
                dict(
                    loc,
                    history_id=h,
                    step=row["step"],
                    policy_key=key,
                    service_ms=row["service_ms"],
                    total_length=row["total_length"],
                    fallback_triggered=row["fallback_triggered"],
                    event_type=row["event_type"],
                    edge_id=row["edge_id"],
                    q=row["q"],
                )
            )
        for blocks in costs.values():
            check(
                set(blocks) == set(range(n)) and all(len(x) == count for x in blocks.values()),
                "incomplete paired histories",
            )
        if not smoke:
            intervals, pairs = bootstrap(loc, costs)
            comparisons.extend(pairs)
        for key, blocks in costs.items():
            totals = []
            for h in range(n):
                init = lifecycle[names[h], key, "initialization"]
                close = lifecycle[names[h], key, "close"]
                total = math.fsum([init, *blocks[h], close])
                totals.append(total)
                histories.append(
                    dict(
                        loc,
                        history_id=h,
                        policy_key=key,
                        initialization_ms=init,
                        event_ms=math.fsum(blocks[h]),
                        close_ms=close,
                        history_ms=total,
                    )
                )
            times = [time for h in range(n) for time in blocks[h]]
            low, high = (None, None) if smoke else intervals[key]
            summary.append(
                dict(
                    loc,
                    policy_key=key,
                    events=len(times),
                    mean_ms=fmean(times),
                    p95_ms=rank(times, 95),
                    history_ms=fmean(totals),
                    fallbacks=fallbacks[key],
                    p50_ms=rank(times, 50),
                    mean_low_ms=low,
                    mean_high_ms=high,
                    actual_density=rows[0]["actual_density"],
                )
            )

    write_csv(output / "events.csv", events)
    write_csv(output / "histories.csv", histories)
    write_csv(output / "summary.csv", summary)
    if not smoke:
        write_csv(output / "paired_comparisons.csv", comparisons)
