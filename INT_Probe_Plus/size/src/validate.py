"""Independent physical-walk validation and tiny exhaustive optimality oracle.

This module imports no solver, generator or matching implementation. A physical
edge may occur in many walks; the underlying physical graph must be simple.
"""

from collections import Counter, deque
from itertools import combinations
import hashlib
import json


def _hash(value):
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        ).encode()
    ).hexdigest()


def _physical_graph(graph, probes, failed_edges):
    errors = []
    n = graph.get("n")
    if type(n) is not int or n < 1:
        return None, ["invalid_vertex_count"]
    edges = graph.get("edges")
    if not isinstance(edges, list):
        return None, ["invalid_edges"]
    lookup = {}
    for eid, pair in enumerate(edges):
        if (
            not isinstance(pair, (list, tuple))
            or len(pair) != 2
            or any(type(v) is not int or not 0 <= v < n for v in pair)
        ):
            errors.append("invalid_physical_endpoints")
            continue
        u, v = sorted(pair)
        if u == v:
            errors.append("physical_self_loop")
        if (u, v) in lookup:
            errors.append("parallel_physical_edges")
        lookup[u, v] = eid
    probes = list(probes)
    failed = list(failed_edges)
    if (
        not probes
        or len(set(probes)) != len(probes)
        or any(type(v) is not int or not 0 <= v < n for v in probes)
    ):
        errors.append("invalid_probes")
    if len(set(failed)) != len(failed) or any(
        type(e) is not int or not 0 <= e < len(edges) for e in failed
    ):
        errors.append("invalid_failed_ids")
    if errors:
        return None, sorted(set(errors))
    alive = set(range(len(edges))) - set(failed)
    adj = [[] for _ in range(n)]
    for eid in alive:
        u, v = edges[eid]
        adj[u].append(v)
        adj[v].append(u)
    seen = {0}
    queue = deque([0])
    while queue:
        for v in adj[queue.popleft()]:
            if v not in seen:
                seen.add(v)
                queue.append(v)
    return dict(
        n=n, edges=edges, lookup=lookup, alive=alive, probes=set(probes), connected=len(seen) == n
    ), []


def tiny_extra_edge_oracle(graph, probes, failed_edges=(), max_edges=22):
    """Enumerate unit-cost extra-edge subsets independently of both native solvers.

    Duplicating an edge twice changes no parity and costs two, so some optimum
    has multiplicity at most one for each *additional* alive edge. Coverage of
    the connected base graph is fixed. Non-probe even degrees are sufficient:
    merge probes to one vertex, take an Euler circuit, and split at probes.
    """
    physical, errors = _physical_graph(graph, probes, failed_edges)
    if errors:
        return dict(status="invalid_input", errors=errors, extra_cost=None)
    if not physical["connected"]:
        return dict(status="disconnected_out_of_scope", errors=[], extra_cost=None)
    alive = sorted(physical["alive"])
    if len(alive) > max_edges:
        return dict(status="oracle_size_limit", errors=[], extra_cost=None, max_edges=max_edges)
    degree = Counter(v for eid in alive for v in physical["edges"][eid])
    nonprobe = [v for v in range(physical["n"]) if v not in physical["probes"]]
    positions = {v: i for i, v in enumerate(nonprobe)}
    target = sum(1 << positions[v] for v in nonprobe if degree[v] % 2)
    masks = {}
    for eid in alive:
        mask = 0
        for v in physical["edges"][eid]:
            if v in positions:
                mask ^= 1 << positions[v]
        masks[eid] = mask
    examined = 0
    for size in range(len(alive) + 1):
        for chosen in combinations(alive, size):
            examined += 1
            parity = 0
            for eid in chosen:
                parity ^= masks[eid]
            if parity == target:
                return dict(
                    status="ok",
                    extra_cost=size,
                    total_length=len(alive) + size,
                    extra_edges=list(chosen),
                    subsets_examined=examined,
                    independent=True,
                )
    raise AssertionError("duplicating every alive edge must satisfy all parity constraints")


def validate_result(
    graph,
    probes,
    failed_edges,
    result,
    *,
    check_optimality=True,
    oracle_max_edges=22,
    policy_id=None,
):
    """Reconstruct every traversed physical edge from full node-list paths.

    A large graph receives a feasibility certificate only; objective_equal=None
    explicitly means the independent tiny oracle did not establish optimality.
    A paired equality check must be performed by the experiment runner.
    """
    trusted = policy_id if policy_id is not None else result.get("policy_id", result.get("method"))
    original = {"original", "original_full_route_fixed", "original_full"}
    compact = {
        "cold",
        "warm",
        "hybrid",
        "always_compact_cold",
        "always_warm",
        "budgeted_warm_cold",
        "compact_cold",
        "incremental_persistent",
    }
    if trusted not in original | compact:
        raise ValueError("Unknown validation method/policy: " + str(trusted))
    physical, errors = _physical_graph(graph, probes, failed_edges)
    out = dict(
        valid=False,
        status="invalid_output",
        errors=errors,
        coverage_ok=False,
        continuity_ok=False,
        alive_edges_only=False,
        endpoint_ok=False,
        parity_ok=False,
        objective_ok=False,
        objective_equal=None,
        optimality_checked=False,
        penalty_internal_ok=None,
        failed_ports_ok=None,
        actual_total_length=None,
        actual_extra_cost=None,
        failed_hash=_hash(sorted(failed_edges)),
    )
    if errors:
        out["status"] = "invalid_input"
        return out
    if not physical["connected"]:
        out["status"] = "disconnected_out_of_scope"
        out["errors"] = ["fixed_vertex_graph_disconnected"]
        return out
    paths = result.get("paths")
    if not isinstance(paths, list):
        out["errors"] = ["missing_full_paths"]
        return out
    counts = Counter()
    visits = Counter()
    length = 0
    continuous = True
    alive_only = True
    endpoint = True
    for path in paths:
        if (
            not isinstance(path, list)
            or len(path) < 2
            or any(type(v) is not int or not 0 <= v < physical["n"] for v in path)
        ):
            continuous = False
            endpoint = False
            errors.append("invalid_node_path")
            continue
        if path[0] not in physical["probes"] or path[-1] not in physical["probes"]:
            endpoint = False
        length += len(path) - 1
        for u, v in zip(path, path[1:]):
            pair = (min(u, v), max(u, v))
            eid = physical["lookup"].get(pair)
            if eid is None:
                continuous = False
                continue
            counts[eid] += 1
            visits[u] += 1
            visits[v] += 1
            if eid not in physical["alive"]:
                alive_only = False
    declared_ids = result.get("path_edge_ids", result.get("edge_paths"))
    if declared_ids is not None:
        reconstructed = [
            [physical["lookup"].get((min(u, v), max(u, v))) for u, v in zip(path, path[1:])]
            for path in paths
        ]
        if declared_ids != reconstructed:
            errors.append("path_edge_ids_mismatch")
    coverage = physical["alive"].issubset(counts)
    parity = all(visits[v] % 2 == 0 for v in range(physical["n"]) if v not in physical["probes"])
    actual_extra = sum(max(counts[eid] - 1, 0) for eid in physical["alive"])
    cost = result.get("extra_cost")
    reported_length = result.get("total_length", result.get("path_total_length"))
    objective = (
        type(cost) is int
        and cost >= 0
        and type(reported_length) is int
        and reported_length == length
        and cost == actual_extra
        and length == len(physical["alive"]) + cost
    )
    out.update(
        coverage_ok=coverage,
        continuity_ok=continuous,
        alive_edges_only=alive_only,
        endpoint_ok=endpoint,
        parity_ok=parity,
        objective_ok=objective,
        actual_total_length=length,
        actual_extra_cost=actual_extra,
        uncovered_edge_ids=sorted(physical["alive"] - set(counts)),
        dead_traversed_edge_ids=sorted(set(counts) - physical["alive"]),
    )
    for ok, name in [
        (coverage, "uncovered_alive_edges"),
        (continuous, "noncontinuous_or_invalid_path"),
        (alive_only, "failed_edge_traversal"),
        (endpoint, "nonprobe_path_endpoint"),
        (parity, "nonprobe_odd_traversal_degree"),
        (objective, "objective_accounting_mismatch"),
    ]:
        if not ok:
            errors.append(name)
    declared_hash = result.get("failed_hash", result.get("failed_after_hash"))
    if declared_hash is not None and declared_hash != out["failed_hash"]:
        errors.append("failed_set_hash_mismatch")
    if "penalty_internal_edge_count" in result:
        value = result["penalty_internal_edge_count"]
        out["penalty_internal_ok"] = type(value) is int and value == 0
        if not out["penalty_internal_ok"]:
            errors.append("penalty_internal_matching_edge")
    if "failed_ports_ok" in result:
        out["failed_ports_ok"] = result["failed_ports_ok"] is True
        if not out["failed_ports_ok"]:
            errors.append("failed_ports_not_forced_paired")
    if check_optimality:
        oracle = tiny_extra_edge_oracle(graph, probes, failed_edges, max_edges=oracle_max_edges)
        out["oracle_status"] = oracle["status"]
        if oracle["status"] == "ok":
            out["optimality_checked"] = True
            out["oracle_extra_cost"] = oracle["extra_cost"]
            out["objective_equal"] = cost == oracle["extra_cost"]
            if not out["objective_equal"]:
                errors.append("nonoptimal_extra_cost")
    if trusted in compact:
        if (
            type(result.get("penalty_internal_edge_count")) is not int
            or result["penalty_internal_edge_count"] != 0
        ):
            errors.append("compact_penalty_internal_edge_count_missing_or_invalid")
        if result.get("failed_ports_ok") is not True:
            errors.append("compact_failed_ports_ok_missing_or_invalid")
        auxiliary = validate_auxiliary(graph, probes, failed_edges, result)
        out["auxiliary_validation"] = auxiliary
        errors.extend(auxiliary["errors"])
    out["errors"] = sorted(set(errors))
    out["valid"] = not out["errors"]
    out["status"] = "ok" if out["valid"] else "invalid_output"
    return out


def _fnv64(values):
    h = 1469598103934665603
    for value in values:
        for b in int(value).to_bytes(8, "little", signed=False):
            h = ((h ^ b) * 1099511628211) & ((1 << 64) - 1)
    return f"{h:016x}"


def recompute_auxiliary(graph, probes, failed_edges):
    """Rebuild fixed degree-three gadget independently from physical input only.

    No incremental ledger, cached native costs or native descriptor is consumed.
    """
    n = graph["n"]
    probes = set(probes)
    failed = set(failed_edges)
    groups0 = [[] for _ in range(n + 1)]
    physical_ports = {}
    opt = 0
    for eid, (u, v) in enumerate(graph["edges"]):
        if u in probes and v in probes:
            continue
        p = 2 * opt
        opt += 1
        physical_ports[eid] = p
        groups0[n if u in probes else u].append(p)
        groups0[n if v in probes else v].append(p + 1)
    groups = []
    virtual = []
    next_port = 2 * opt

    def attach(g, lo, hi, parent):
        nonlocal next_port
        if hi - lo == 1:
            groups[parent].append(g[lo])
            return
        child = len(groups)
        port = next_port
        next_port += 2
        groups.append([])
        groups[parent].append(port)
        groups[child].append(port + 1)
        virtual.append(port)
        mid = lo + (hi - lo) // 2
        attach(g, lo, mid, child)
        attach(g, mid, hi, child)

    for v, g in enumerate(groups0):
        if v < n and v in probes:
            continue
        if len(g) <= 3:
            groups.append(g[:])
            continue
        root = len(groups)
        groups.append([])
        d = len(g)
        c1 = d // 3
        c2 = 2 * d // 3
        attach(g, 0, c1, root)
        attach(g, c1, c2, root)
        attach(g, c2, d, root)
    edges = []
    costs = []
    blocked = []
    dead_ports = {p + j for eid, p in physical_ports.items() if eid in failed for j in (0, 1)}
    big = len(graph["edges"]) + 1
    for eid, p in physical_ports.items():
        edges.append([p, p + 1])
        costs.append(0 if eid in failed else 1)
        blocked.append(0)
    for p in virtual:
        edges.append([p, p + 1])
        costs.append(0)
        blocked.append(0)
    for g in groups:
        for i, u in enumerate(g):
            for v in g[i + 1 :]:
                b = int(u in dead_ports) + int(v in dead_ports)
                edges.append([u, v])
                costs.append(big if b else 0)
                blocked.append(b)
    return dict(
        aux_nodes=next_port,
        aux_edges=len(edges),
        edges=edges,
        costs=costs,
        blocked=blocked,
        physical_ports=physical_ports,
        aux_structure_hash=_fnv64(x for e in edges for x in e),
        aux_cost_hash=_fnv64(costs),
        hash_scheme="fnv1a64-le-u64-offset1469598103934665603",
    )


def validate_auxiliary(graph, probes, failed_edges, result):
    expected = recompute_auxiliary(graph, probes, failed_edges)
    errors = []
    for k in ("aux_structure_hash", "aux_cost_hash"):
        if result.get(k) != expected[k]:
            errors.append(k + "_mismatch_or_missing")
    return dict(
        valid=not errors,
        errors=errors,
        aux_structure_hash=expected["aux_structure_hash"],
        aux_cost_hash=expected["aux_cost_hash"],
    )
