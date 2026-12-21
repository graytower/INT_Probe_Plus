"""Four-method whole-history inference. No event-level resampling or imputation."""

import math
import numpy as np

METHODS = ("original", "cold", "warm", "hybrid")
CONTRASTS = ("original/cold", "original/warm", "original/hybrid", "cold/hybrid", "warm/hybrid")
SEED = 202610230405


def _finite(values):
    a = np.asarray(list(values), dtype=float)
    if a.ndim != 1 or not np.all(np.isfinite(a)):
        raise ValueError("finite observations required")
    return a


def nearest_rank(values, p):
    a = _finite(values)
    if not 0 <= p <= 1:
        raise ValueError("invalid probability")
    return (
        float(np.partition(a, max(0, math.ceil(p * len(a)) - 1))[max(0, math.ceil(p * len(a)) - 1)])
        if len(a)
        else None
    )


def describe(values):
    a = _finite(values)
    if np.any(a < 0):
        raise ValueError("negative duration")
    r = dict(
        n=len(a),
        mean_ms=float(a.mean()) if len(a) else None,
        max_ms=float(a.max()) if len(a) else None,
        total_ms=float(a.sum()),
    )
    r.update({f"p{p}_ms": nearest_rank(a, p / 100) for p in (10, 50, 90, 95, 99)})
    r["slowest_5pct_time_fraction"] = (
        float(np.sort(a)[-math.ceil(0.05 * len(a)) :].sum() / a.sum())
        if len(a) and a.sum()
        else None
    )
    return r


def samples(n, repetitions=2000, seed=SEED):
    return np.random.Generator(np.random.PCG64(np.random.SeedSequence(seed))).integers(
        0, n, (repetitions, n)
    )


def interval(draws, level=0.95):
    a = np.asarray(draws, dtype=float)
    a = a[np.isfinite(a)]
    return (
        [float(x) for x in np.quantile(a, [(1 - level) / 2, 1 - (1 - level) / 2])]
        if len(a)
        else None
    )


def paired_history_bootstrap(events, lifecycle, hybrid_key="hybrid", repetitions=2000, seed=SEED):
    keys = METHODS
    names = sorted(events)
    if not names or set(names) != set(lifecycle) or repetitions < 1:
        raise ValueError("paired histories required")
    for h in names:
        if any(m not in events[h] or m not in lifecycle[h] for m in keys):
            raise ValueError("unpaired method history")
        if len({len(events[h][m]) for m in keys}) != 1 or not len(events[h]["original"]):
            raise ValueError("paired event counts required")
        for m in keys:
            _finite(events[h][m])
            if not math.isfinite(lifecycle[h][m]) or lifecycle[h][m] <= 0:
                raise ValueError("positive lifecycle required")
    draws = samples(len(names), repetitions, seed)

    def calculate(indices):
        a = {m: np.concatenate([events[names[i]][m] for i in indices]) for m in keys}
        costs = {m: sum(lifecycle[names[i]][m] for i in indices) for m in keys}
        return (
            {m: float(a[m].mean()) for m in keys},
            {c: costs[c.split("/")[0]] / costs[c.split("/")[1]] for c in CONTRASTS},
            {
                m + "-hybrid": nearest_rank(a[m], 0.95) - nearest_rank(a["hybrid"], 0.95)
                for m in keys[:-1]
            },
        )

    point = calculate(range(len(names)))
    boot = [calculate(ix) for ix in draws]
    result = dict(
        histories=len(names),
        history_names=names,
        repetitions=repetitions,
        seed=seed,
        resampling_unit="whole_paired_history",
    )
    for j, label in enumerate(("means", "lifecycle_ratios", "tail_differences")):
        result[label] = {
            key: dict(
                estimate=float(value),
                ci95=interval([b[j][key] for b in boot]),
                valid_bootstrap=repetitions,
            )
            for key, value in point[j].items()
        }
    for c, r in result["lifecycle_ratios"].items():
        r["candidate_relative_cost_change"] = 1 / r["estimate"] - 1
        r["candidate_relative_cost_change_ci95"] = [1 / r["ci95"][1] - 1, 1 / r["ci95"][0] - 1]
        r["bonferroni_ci983333"] = interval([b[1][c] for b in boot], 1 - 0.05 / 3)
    return result
