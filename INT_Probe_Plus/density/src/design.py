"""Generate the physical events and nested ToR probe sets for one history."""

import hashlib
import json


MASTER_SEED = 2026121206
METHODS = ("original", "cold", "warm", "hybrid")
WILLIAMS = tuple(tuple(METHODS[(i + j) % 4] for j in (0, 1, 3, 2)) for i in range(4))


class _Stream:
    """SHA-256 counter stream. Rejection before modulo avoids rounding bias."""

    def __init__(self, purpose, *keys):
        self.label = json.dumps([MASTER_SEED, purpose, *keys], separators=(",", ":")).encode(
            "ascii"
        )
        self.counter = 0

    def below(self, n):
        if not 0 < n <= 1 << 256:
            raise ValueError("invalid random range")
        limit = (1 << 256) - ((1 << 256) % n)
        while True:
            data = self.label + self.counter.to_bytes(8, "big")
            self.counter += 1
            x = int.from_bytes(hashlib.sha256(data).digest(), "big")
            if x < limit:
                return x % n

    def shuffled(self, values):
        items = list(values)
        for i in range(len(items) - 1, 0, -1):
            j = self.below(i + 1)
            items[i], items[j] = items[j], items[i]
        return items


def endpoints(k, edge_id):
    """Invert the lexicographic physical edge ordering in topology.py."""
    if k != 42 or not 0 <= edge_id < k**3 // 2:
        raise ValueError("unsupported k or edge ID")
    b = k // 2
    split = b * b * k
    if edge_id < split:
        core, pod = divmod(edge_id, k)
        return core, b * b + pod * b + core // b
    agg, offset = divmod(edge_id - split, b)
    return b * b + agg, 3 * b * b + (agg // b) * b + offset


def _orders(k, suite, h, direction):
    rng = _Stream("timing", k, suite, h, direction)
    while True:
        yield from rng.shuffled(WILLIAMS)


def _trace(k, suite, h):
    """Uniform live-edge failures and uniform restorations, starting healthy."""
    total = k**3 // 2
    cap = {"G1": 1, "G4": 4}[suite]
    rng = _Stream("events", k, suite, h)
    orders = {d: _orders(k, suite, h, d) for d in ("failure", "restoration")}
    failed = []
    for step in range(1, 81):
        if not failed or (len(failed) < cap and rng.below(2) == 0):
            direction = "failure"
            # Convert a uniform live-edge rank into a physical ID.
            eid = rng.below(total - len(failed))
            for blocked in failed:
                if blocked <= eid:
                    eid += 1
            failed.append(eid)
            failed.sort()
        else:
            direction = "restoration"
            eid = failed.pop(rng.below(len(failed)))
        yield step, direction, eid, total - len(failed), next(orders[direction])


def _history(k, pct, suite, h):
    # Excluding pct from each stream key pairs physical events and probe prefixes.
    b = k // 2
    tors = range(3 * b * b, 5 * b * b)
    permutation = _Stream("probes", k, suite, h).shuffled(tors)
    count = (len(tors) * pct + 50) // 100  # nearest integer, exact halves up
    probes = set(permutation[:count])
    # Core and aggregation degrees are even. Only ToRs can be odd initially.
    odd = set(tors) - probes if b % 2 else set()
    events = []
    for step, direction, eid, active, order in _trace(k, suite, h):
        odd.symmetric_difference_update(v for v in endpoints(k, eid) if v not in probes)
        events.append(
            dict(
                step=step,
                event_type=direction,
                edge_id=eid,
                q=len(odd),
                active_links=active,
                order=list(order),
            )
        )
    setup = WILLIAMS[h % 4]
    return dict(
        name=f"k{k}-d{pct:03d}-{suite}-h{h:03d}",
        k=k,
        density_pct=pct,
        suite=suite,
        history_id=h,
        probes=sorted(probes),
        events=events,
        initialization_order=list(setup),
        close_order=list(setup),
    )
