from collections import Counter
from .common import check


def lookup(graph):
    index = {}
    for eid, (left, right) in enumerate(graph["edges"]):
        index[left, right] = index[right, left] = eid
    check(len(index) == 2 * len(graph["edges"]), "simple graph")
    return index


def verify_paths(graph, failed, paths, total, index=None):
    index = index or lookup(graph)
    probes = set(graph["probes"])
    counts = [0] * len(graph["edges"])
    lengths = []
    odd = set()
    for path in paths:
        check(len(path) > 1 and path[0] in probes and path[-1] in probes, "endpoints")
        check(all(type(vertex) is int for vertex in path), "vertex")
        lengths.append(len(path) - 1)
        for left, right in zip(path, path[1:]):
            counts[index[left, right]] += 1
    check([eid for eid, count in enumerate(counts) if not count] == failed, "coverage")
    for eid, count in enumerate(counts):
        if count % 2:
            odd.symmetric_difference_update(graph["edges"][eid])
    check(odd <= probes and sum(lengths) == total, "parity or hops")
    return dict(
        valid=True,
        path_count=len(paths),
        max_hops=max(lengths),
        mean_hops=total / len(paths),
        distribution={str(length): num for length, num in Counter(lengths).items()},
    )
