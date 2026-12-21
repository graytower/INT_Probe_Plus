"""Deterministic undirected physical graphs. List position is the physical edge ID."""

from copy import deepcopy
import hashlib
import json


def stable_hash(value):
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        ).encode("utf-8")
    ).hexdigest()


def graph_from_edges(n, edges, probes=(), *, nodes=None, k=None):
    """Build a simple physical graph; reject loops/parallel edges rather than lose IDs."""
    if type(n) is not int or n < 1:
        raise ValueError("n must be a positive integer")
    pairs = []
    for edge in edges:
        if len(edge) != 2 or any(type(x) is not int or not 0 <= x < n for x in edge):
            raise ValueError("invalid physical endpoints")
        u, v = sorted(edge)
        if u == v:
            raise ValueError("physical self loops are unsupported")
        pairs.append([u, v])
    if len({tuple(e) for e in pairs}) != len(pairs):
        raise ValueError("parallel physical edges are unsupported: node paths cannot identify them")
    pairs.sort()
    metadata = (
        deepcopy(nodes)
        if nodes is not None
        else [dict(id=i, role="generic", pod=None, group=None, index=i) for i in range(n)]
    )
    if len(metadata) != n or [v["id"] for v in metadata] != list(range(n)):
        raise ValueError("nodes must be in consecutive ID order")
    edge_metadata = []
    for edge_id, (u, v) in enumerate(pairs):
        a, b = metadata[u], metadata[v]
        roles = {a["role"], b["role"]}
        layer = (
            "core_aggregation"
            if roles == {"core", "aggregation"}
            else "aggregation_tor"
            if roles == {"aggregation", "tor"}
            else "generic"
        )
        pod = next((x.get("pod") for x in (a, b) if x.get("pod") is not None), None)
        tor = next((x["id"] for x in (a, b) if x["role"] == "tor"), None)
        edge_metadata.append(
            dict(edge_id=edge_id, u=u, v=v, layer=layer, pod=pod, tor=tor, tor_is_probe=False)
        )
    graph = dict(
        schema_version=1, k=k, n=n, edges=pairs, nodes=metadata, edge_metadata=edge_metadata
    )
    graph["topology_hash"] = stable_hash(dict(k=k, n=n, edges=pairs, nodes=metadata))
    return with_probes(graph, probes)


def make_topology(k):
    """Switch-only k-pod FatTree: core first, aggregation next, ToR last."""
    if type(k) is not int or k < 2 or k % 2:
        raise ValueError("k must be an even integer >= 2")
    h = k // 2
    nodes = []
    core = {}
    aggregation = {}
    tor = {}
    for group in range(h):
        for index in range(h):
            core[group, index] = len(nodes)
            nodes.append(dict(id=len(nodes), role="core", group=group, index=index, pod=None))
    for pod in range(k):
        for index in range(h):
            aggregation[pod, index] = len(nodes)
            nodes.append(dict(id=len(nodes), role="aggregation", pod=pod, index=index, group=index))
    for pod in range(k):
        for index in range(h):
            tor[pod, index] = len(nodes)
            nodes.append(dict(id=len(nodes), role="tor", pod=pod, index=index, group=None))
    edges = []
    for pod in range(k):
        for index in range(h):
            agg = aggregation[pod, index]
            edges.extend([agg, tor[pod, j]] for j in range(h))
            edges.extend([agg, core[index, j]] for j in range(h))
    return graph_from_edges(len(nodes), edges, nodes=nodes, k=k)


def with_probes(graph, probes):
    probes = list(probes)
    if len(probes) != len(set(probes)) or any(
        type(v) is not int or not 0 <= v < graph["n"] for v in probes
    ):
        raise ValueError("invalid or duplicate probe nodes")
    result = deepcopy(graph)
    result["probes"] = sorted(probes)
    result["probe_hash"] = stable_hash(result["probes"])
    selected = set(probes)
    for node in result["nodes"]:
        node["is_probe"] = node["id"] in selected
    for edge in result["edge_metadata"]:
        edge["tor_is_probe"] = edge["tor"] in selected
    return result
