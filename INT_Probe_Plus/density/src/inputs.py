"""Load the fixed histories in the measured order and verify the experiment design."""

from collections import defaultdict
from functools import lru_cache
from itertools import product
import hashlib
import json

from . import design
from .common import ROOT, check, digest, read, sha
from .topology import make_topology, with_probes

PROTOCOL = ROOT / "inputs" / "protocol.json"
PROTOCOL_SHA256 = "1b17516eb943ce37e1641d3812bba5d0a43019f1ff975be64a88652a153d5209"
TOPOLOGY_SHA256 = "d381c0fcabe7ba564b589d74ba319ed874eecf4dc66f8c04b6d23f0a77145fcc"
DENSITIES = (10, 25, 50, 75, 90)


@lru_cache(maxsize=1)
def topology():
    """Reconstruct the shared topology using the original edge numbering."""
    graph = make_topology(42)
    payload = (json.dumps(graph, indent=2) + "\n").encode()
    check(hashlib.sha256(payload).hexdigest() == TOPOLOGY_SHA256, "topology checksum")
    check(
        all(tuple(edge) == design.endpoints(42, i) for i, edge in enumerate(graph["edges"])),
        "physical edge numbering",
    )
    return graph


def read_sequence(item):
    path = ROOT / item["path"]
    check(sha(path) == item["sha256"], f"wrong checksum for {path.name}")
    seq = read(path)
    check(seq["name"] == item["name"] and seq["k"] == 42, "unexpected sequence")
    return seq


def load_sequence(item):
    seq = read_sequence(item)
    graph = with_probes(topology(), seq["probes"])
    check(digest(graph) == seq["graph_hash"], "graph checksum")
    # A smoke test is a prefix of a paper history. Its metadata stays separate.
    if "steps" in item:
        seq["events"] = seq["events"][: item["steps"]]
    return dict(seq, graph=graph, orders=[event["order"] for event in seq["events"]])


def verify_trace(seq, warmup):
    """Replay the deterministic design and check all prefixes, degrees and links."""
    history = seq["history_id"]
    stream = history + 3000 if warmup else history
    ref = design._history(42, seq["density_pct"], seq["suite"], stream)
    if warmup:
        ref.update(
            name="warmup-" + ref["name"].rsplit("-h", 1)[0] + f"-h{history:03d}",
            history_id=history,
            stream_id=stream,
            events=ref["events"][:1],
        )
    check(all(seq[k] == v for k, v in ref.items() if k != "events"), "probe or method order")
    probes = set(seq["probes"])
    check(
        seq["probe_hash"] == digest(ref["probes"]) and seq["actual_density"] == len(probes) / 882,
        "probe set or density",
    )
    header = dict(seq, events=[])
    prefix = header.pop("input_hash")
    check(digest(header) == prefix, "sequence header")

    # Connectivity of the common subgraph implies connectivity after each event.
    graph = topology()
    excluded = {event["edge_id"] for event in seq["events"]}
    adjacent = [[] for _ in graph["nodes"]]
    degree = [0] * graph["n"]
    for edge, (u, v) in enumerate(graph["edges"]):
        degree[u] += 1
        degree[v] += 1
        if edge not in excluded:
            adjacent[u].append(v)
            adjacent[v].append(u)
    seen = {0}
    queue = [0]
    for u in queue:
        for v in adjacent[u]:
            if v not in seen:
                seen.add(v)
                queue.append(v)
    check(len(seen) == graph["n"], "disconnected common graph")

    failed = set()
    for row, expected in zip(seq["events"], ref["events"], strict=True):
        event = row.copy()
        actual = event.pop("input_hash")
        check(digest(event) == actual and event["prefix_hash"] == prefix, "event checksum")
        prefix = actual
        check(
            all(event[k] == v for k, v in expected.items())
            and event["failed_before"] == sorted(failed)
            and event["case_id"] == f"{seq['name']}-s{expected['step']:03d}",
            "event order",
        )
        edge = event["edge_id"]
        down = edge not in failed
        check(
            down == (event["event_type"] == "failure")
            and event["fail_edges"] == ([edge] if down else [])
            and event["restore_edges"] == ([] if down else [edge]),
            "link transition",
        )
        failed.symmetric_difference_update([edge])
        for v in graph["edges"][edge]:
            degree[v] += -1 if down else 1
        check(
            event["failed_after"] == sorted(failed)
            and event["active_links"] == len(graph["edges"]) - len(failed)
            and event["q"] == sum(d % 2 for v, d in enumerate(degree) if v not in probes),
            "degree or edge count",
        )


def verify_inputs():
    check(sha(PROTOCOL) == PROTOCOL_SHA256, "protocol checksum")
    config = read(PROTOCOL)
    check(
        set(config["hybrid_budget_us"]) == {f"k42-d{d:03d}" for d in DENSITIES}, "density budgets"
    )
    check(len(config["warmup"]) == 2 and len(config["formal_sequences"]) == 80, "history count")
    groups = defaultdict(dict)
    for item in config["warmup"]:
        verify_trace(read_sequence(item), warmup=True)
    for item in config["formal_sequences"]:
        seq = read_sequence(item)
        verify_trace(seq, warmup=False)
        groups[seq["suite"], seq["history_id"]][seq["density_pct"]] = seq
    check(set(groups) == set(product(("G1", "G4"), range(8))), "failure regimes or history IDs")
    for group in groups.values():
        check(set(group) == set(DENSITIES), "density grid")
        previous = set()
        traces = set()
        for density in DENSITIES:
            seq = group[density]
            check(previous < set(seq["probes"]), "non-nested probe sets")
            previous = set(seq["probes"])
            traces.add(
                tuple((e["event_type"], e["edge_id"], tuple(e["order"])) for e in seq["events"])
            )
        check(len(traces) == 1, "unpaired density histories")
    return config
