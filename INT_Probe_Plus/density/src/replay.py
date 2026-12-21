"""Serial interleaving, physical reconstruction, immutable per-history evidence."""

import gzip
import json
import math
import os
from pathlib import Path
from .common import IDS, check, write, sha, utc, cell
from .inputs import load_sequence
from collections import Counter
from .runtime import Runtime, clock


def prepare_graph(graph):
    n = graph["n"]
    probes = set(graph["probes"])
    check(
        probes and len(probes) == len(graph["probes"]) and all(0 <= p < n for p in probes),
        "invalid S",
    )
    lookup = {}
    degree = [0] * n
    for i, (u, v) in enumerate(graph["edges"]):
        check(0 <= u < n and 0 <= v < n and u != v and (u, v) not in lookup, "non-simple edge")
        lookup[u, v] = lookup[v, u] = i
        degree[u] += 1
        degree[v] += 1
    return graph["edges"], probes, lookup, degree


def inspect_walks(physical, row, failed):
    edges, probes, lookup, base = physical
    paths = row["paths"]
    check(type(paths) is list and paths, "no paths")
    degree = base.copy()
    forbidden = set(failed)
    for i in forbidden:
        u, v = edges[i]
        degree[u] -= 1
        degree[v] -= 1
    q = sum(d % 2 for v, d in enumerate(degree) if v not in probes)
    check(row.get("q", q) == q, "odd count")
    covered = bytearray(len(edges))
    parity = bytearray(len(degree))
    hops = 0
    for path in paths:
        check(
            type(path) is list and len(path) >= 2 and path[0] in probes and path[-1] in probes,
            "probe endpoints",
        )
        u = path[0]
        check(type(u) is int, "vertex")
        for v in path[1:]:
            eid = lookup.get((u, v))
            if type(v) is not int or eid is None or eid in forbidden:
                raise ValueError(f"bad hop {u}-{v} at offset {hops}")
            covered[eid] = 1
            parity[u] ^= 1
            parity[v] ^= 1
            hops += 1
            u = v
    alive = len(edges) - len(forbidden)
    check(sum(covered) == alive, "missing live edge")
    check(not any(odd for v, odd in enumerate(parity) if v not in probes), "odd nonprobe")
    check(hops == row["total_length"] == alive + row["extra_cost"], "length")
    return dict(
        m=alive,
        q=q,
        path_count=len(paths),
        longest_path=max(map(len, paths)) - 1,
        independent_validation=dict(
            valid=True,
            covered=alive,
            hops=hops,
            extra=hops - alive,
            failed_traversals=0,
            nonprobe_odd=0,
            optimality_checked=False,
        ),
    )


def conditions(cpu):
    fields = {}
    for block in Path("/proc/cpuinfo").read_text().split("\n\n"):
        entries = dict(
            tuple(part.strip() for part in line.split(":", 1))
            for line in block.splitlines()
            if ":" in line
        )
        if entries.get("processor") == str(cpu):
            fields = entries
            break
    return dict(
        utc=utc(),
        cpu=cpu,
        model=fields.get("model name"),
        affinity=sorted(os.sched_getaffinity(0)),
        loadavg=os.getloadavg(),
    )


def line(f, obj):
    f.write(json.dumps(obj, allow_nan=False, separators=(",", ":")) + "\n")
    f.flush()


def history(root, seq, protocol, run_id, *, warmup=False):
    begin = clock()
    name = seq["name"]
    out = (root / "warmup" if warmup else root / "results/confirmation") / name
    out.mkdir(parents=True, exist_ok=False)
    write(
        out / "STARTED.json",
        dict(
            run_id=run_id,
            sequence_name=name,
            input_hash=seq["input_hash"],
            **conditions(protocol["cpu"]),
        ),
    )
    graph = seq["graph"]
    physical = prepare_graph(graph)
    keys = list(IDS)
    config = dict(protocol, budget=protocol["hybrid_budget_us"][cell(seq)])
    runtimes = {key: Runtime(key, graph, seq["suite"], config, out) for key in keys}
    costs = {key: [] for key in keys}
    width = len(keys)
    n = len(seq["events"])
    orders = [seq["initialization_order"], *seq["orders"], seq["close_order"]]
    counts = dict(initializations=0, events=0, closes=0)
    validation_ns = archive_ns = 0
    slot = {}
    current = None
    try:
        with (
            (out / "records.jsonl").open("x") as records,
            (out / "lifecycle.jsonl").open("x") as life,
            gzip.open(out / "paths.jsonl.gz", "xt", encoding="utf8", compresslevel=1) as archive,
        ):
            for step, order in enumerate(orders):
                op = "INIT" if step == 0 else "CLOSE" if step == n + 1 else "EVENT"
                event = seq["events"][step - 1] if op == "EVENT" else None
                case = event["case_id"] if event else name + ("-init" if not step else "-close")
                objectives = set()
                for pos, key in enumerate([method for method in order if method in keys]):
                    slot = dict(
                        sequence_name=name,
                        step=step,
                        case_id=case,
                        policy_key=key,
                        request_order=pos,
                    )
                    current = runtimes[key]
                    row = current.call(
                        op,
                        event["fail_edges"] if event else (),
                        event["restore_edges"] if event else (),
                    )
                    row.update(
                        **slot,
                        run_id=run_id,
                        k=seq["k"],
                        suite=seq["suite"],
                        density_pct=seq["density_pct"],
                        trajectory_id=seq["trajectory_id"],
                        history_id=seq["history_id"],
                        actual_density=seq["actual_density"],
                        probe_hash=seq["probe_hash"],
                        mode=protocol["mode"],
                        input_hash=event["input_hash"] if event else seq["input_hash"],
                        event_type=event["event_type"]
                        if event
                        else "initialization"
                        if not step
                        else "close",
                    )
                    costs[key].append(row["service_ms"])
                    if op != "CLOSE":
                        start = clock()
                        check(
                            current.failed == (event["failed_after"] if event else []),
                            "unexpected failure set",
                        )
                        row.update(inspect_walks(physical, row, current.failed))
                        row["distribution"] = {
                            str(length): number
                            for length, number in Counter(
                                len(path) - 1 for path in row["paths"]
                            ).items()
                        }
                        if event:
                            check(
                                row["q"] == event["q"] and row["m"] == event["active_links"],
                                "event invariant",
                            )
                            row["edge_id"] = event["edge_id"]
                        objectives.add(row["total_length"])
                        check(len(objectives) == 1, f"objective disagreement {case} {key}")
                        t = clock()
                        row.update(path_ref=f"{case}:{key}", validation_ms=(t - start) / 1e6)
                        line(archive, dict(path_ref=row["path_ref"], paths=row["paths"]))
                        del row["paths"]
                        end = clock()
                        row["archive_ms"] = (end - t) / 1e6
                        validation_ns += t - start
                        archive_ns += end - t
                    line(records if event else life, row)
                    counts[
                        {"INIT": "initializations", "EVENT": "events", "CLOSE": "closes"}[op]
                    ] += 1
                if not warmup and step and step <= n and step % 10 == 0:
                    print(f"{utc()} {name} {step}/{n} events paired", flush=True)
        check(
            counts == dict(initializations=width, events=width * n, closes=width),
            "incomplete history",
        )
        totals = {}
        for k, c in costs.items():
            totals[k] = dict(
                initialization_ms=c[0],
                service_ms=math.fsum(c[1:-1]),
                close_ms=c[-1],
                history_ms=math.fsum(c),
            )
        write(out / "totals.json", totals)
        done = dict(
            complete=True,
            stop_reason=None,
            planned_method_events=n * width,
            run_id=run_id,
            stderr={file.name: sha(file) for file in out.glob("*.stderr")},
            started_sha256=sha(out / "STARTED.json"),
            records_sha256=sha(out / "records.jsonl"),
            lifecycle_sha256=sha(out / "lifecycle.jsonl"),
            paths_sha256=sha(out / "paths.jsonl.gz"),
            totals_sha256=sha(out / "totals.json"),
            validation_ms=validation_ns / 1e6,
            archive_ms=archive_ns / 1e6,
            wall_ms=(clock() - begin) / 1e6,
            **counts,
            **conditions(protocol["cpu"]),
        )
        write(out / "COMPLETED.json", done)
        return done
    except BaseException as exc:
        paid = (clock() - begin) / 1e6
        last = getattr(current, "last_start", None)
        if current and current.last_reply is not None:
            write(out / "rejected_response.json", current.last_reply)
        write(
            out / "FAILED.json",
            dict(
                run_id=run_id,
                location=slot,
                error=repr(exc),
                completed=counts,
                elapsed_ms=paid,
                attempt_elapsed_ms=(clock() - last) / 1e6 if last else None,
                successful_and_attempted_service_ms=costs,
                missing_event_slots=width * n - counts["events"],
                worker_evidence=getattr(exc, "evidence", None),
                partial_output=getattr(exc, "partial_output", None),
                exit_code=getattr(exc, "exit_code", None),
            ),
        )
        raise
    finally:
        cleanup = {key: r.abort() for key, r in runtimes.items()}
        if not (out / "COMPLETED.json").exists():
            write(out / "reaped.json", cleanup)


def replay(root, protocol, run_id):
    items = protocol["formal_sequences"]
    for i, item in enumerate(items, 1):
        print(f"{utc()} history {i}/{len(items)} loading {item['name']}", flush=True)
        seq = load_sequence(item)
        done = history(root, seq, protocol, run_id)
        print(
            f"{utc()} history {i}/{len(items)} complete {item['name']} wall={done['wall_ms'] / 1000:.3f}s",
            flush=True,
        )
