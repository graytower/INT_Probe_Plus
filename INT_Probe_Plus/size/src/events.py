"""Check a physical event before submitting it to the solvers."""

from .topology import stable_hash

LIMIT_KEYS = (
    "max_active_failures",
    "max_new_failures_per_event",
    "max_restores_per_event",
    "max_changes_per_event",
    "allow_empty",
)


def normalize_limits(limits):
    out = {k: limits[k] for k in LIMIT_KEYS}
    if (
        any(type(out[k]) is not int or out[k] < 0 for k in LIMIT_KEYS[:-1])
        or type(out["allow_empty"]) is not bool
    ):
        raise ValueError("invalid limits")
    return out


def _adjacency(graph):
    a = [[] for _ in range(graph["n"])]
    for i, (u, v) in enumerate(graph["edges"]):
        a[u].append((v, i))
        a[v].append((u, i))
    return a


def is_connected(graph, failed_edges=(), adjacency=None):
    a = adjacency if adjacency is not None else _adjacency(graph)
    failed = set(failed_edges)
    seen = {0}
    stack = [0]
    while stack:
        for v, e in a[stack.pop()]:
            if e not in failed and v not in seen:
                seen.add(v)
                stack.append(v)
    return len(seen) == graph["n"]


def apply_event(
    graph,
    failed_before,
    fail_edges,
    restore_edges,
    *,
    max_active_failures,
    max_new_failures_per_event,
    max_restores_per_event,
    max_changes_per_event,
    allow_empty,
    adjacency=None,
):
    limits = normalize_limits(
        dict(
            max_active_failures=max_active_failures,
            max_new_failures_per_event=max_new_failures_per_event,
            max_restores_per_event=max_restores_per_event,
            max_changes_per_event=max_changes_per_event,
            allow_empty=allow_empty,
        )
    )
    before, fail, restore = map(list, (failed_before, fail_edges, restore_edges))
    reason = None
    if any(
        any(type(e) is not int or not 0 <= e < len(graph["edges"]) for e in g)
        for g in (before, fail, restore)
    ):
        reason = "invalid_physical_edge_id"
    elif any(len(set(g)) != len(g) for g in (before, fail, restore)):
        reason = "duplicate_physical_edge_id"
    elif set(fail) & set(restore):
        reason = "fail_restore_overlap"
    elif set(fail) & set(before):
        reason = "fail_already_failed"
    elif set(restore) - set(before):
        reason = "restore_alive_edge"
    elif len(fail) > max_new_failures_per_event:
        reason = "new_failures_per_event_exceeded"
    elif len(restore) > max_restores_per_event:
        reason = "restores_per_event_exceeded"
    elif len(fail) + len(restore) > max_changes_per_event:
        reason = "changes_per_event_exceeded"
    elif not allow_empty and not fail and not restore:
        reason = "empty_event"
    elif len(before) > max_active_failures:
        reason = "before_exceeds_fault_bound"
    after = sorted((set(before) - set(restore)) | set(fail)) if reason is None else None
    if after is not None and len(after) > max_active_failures:
        reason = "after_exceeds_fault_bound"
    status = "illegal_event" if reason else "ok"
    if not reason and not is_connected(graph, before, adjacency):
        status = "disconnected_out_of_scope"
        reason = "before_fixed_vertex_graph_disconnected"
    if not reason and not is_connected(graph, after, adjacency):
        status = "disconnected_out_of_scope"
        reason = "fixed_vertex_graph_disconnected"
    return dict(
        status=status,
        reason=reason,
        committed=status == "ok",
        failed_before=sorted(before) if all(type(x) is int for x in before) else before,
        fail_edges=sorted(fail) if all(type(x) is int for x in fail) else fail,
        restore_edges=sorted(restore) if all(type(x) is int for x in restore) else restore,
        failed_after=after if status == "ok" else None,
        proposed_failed_after=after,
        limits=limits,
        limits_hash=stable_hash(limits),
    )


def initial_prefix_hash(graph, probes, suite_id, placement_id, sequence_id):
    return stable_hash(
        dict(
            topology_hash=graph["topology_hash"],
            probe_hash=stable_hash(sorted(probes)),
            suite_id=suite_id,
            placement_id=placement_id,
            sequence_id=sequence_id,
        )
    )


def verify_event_log(graph, probes, log=None, *, limits=None):
    if log is None:
        log = probes
        probes = graph["probes"]
    errors = []
    failed = []
    previous = None
    adj = _adjacency(graph)
    for i, e in enumerate(log):
        try:
            bound = normalize_limits(e.get("limits", limits))
            transition = apply_event(
                graph, failed, e["fail_edges"], e["restore_edges"], **bound, adjacency=adj
            )
            if previous is None:
                previous = initial_prefix_hash(
                    graph, probes, e["suite_id"], e["placement_id"], e["sequence_id"]
                )
            body = {k: v for k, v in e.items() if k not in ("prefix_hash", "input_hash")}
            checks = dict(
                topology_hash=e["topology_hash"] == graph["topology_hash"],
                probe_hash=e["probe_hash"] == stable_hash(sorted(probes)),
                limits_hash=e["limits_hash"] == stable_hash(bound),
                prefix_previous_hash=e["prefix_previous_hash"] == previous,
                prefix_hash=e["prefix_hash"] == stable_hash(dict(previous=previous, event=body)),
                input_hash=e["input_hash"]
                == stable_hash({k: v for k, v in e.items() if k != "input_hash"}),
                transition=transition["status"] == "ok"
                and transition["failed_after"] == e["failed_after"]
                and e["failed_before"] == failed,
                counts=(
                    e["a"],
                    e["r"],
                    e["changed_count"],
                    e["failed_count_before"],
                    e["failed_count_after"],
                )
                == (
                    len(e["fail_edges"]),
                    len(e["restore_edges"]),
                    len(e["fail_edges"]) + len(e["restore_edges"]),
                    len(failed),
                    len(e["failed_after"]),
                ),
            )
            errors.extend(f"event[{i}]:{k}" for k, v in checks.items() if not v)
            failed = transition["failed_after"]
            previous = e["prefix_hash"]
        except (KeyError, TypeError, ValueError) as ex:
            errors.append(f"event[{i}]:{ex}")
            break
    return dict(valid=not errors, errors=errors, n_events=len(log), final_prefix_hash=previous)
