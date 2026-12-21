"""Check every archived path and solver transition independently of the timer."""

import gzip, math, json
from collections import Counter, defaultdict
from .common import ROOT, check, sha, read, digest, settings, IDS, BINS
from .common import ARCHIVES, cell
from .inputs import load_sequence
from .routes import lookup, verify_paths


def match(row, **values):
    for key, value in values.items():
        check(
            key in row and row[key] == value and type(row[key]) is type(value),
            (key, row.get(key), value),
        )


def rows(folder, width):
    life = [json.loads(line) for line in (folder / "lifecycle.jsonl").read_bytes().splitlines()]
    check(len(life) == width * 2, "lifecycle")
    return (
        life[:width]
        + [json.loads(line) for line in (folder / "records.jsonl").read_bytes().splitlines()]
        + life[width:]
    )


def timing(row):
    for key, value in {**row, **row.get("stages_ms", {})}.items():
        if (key.endswith("_ms") and key != "stages_ms") or key in row.get("stages_ms", {}):
            if key == "B_ms" and value is None:
                continue
            check(
                type(value) in (int, float)
                and math.isfinite(value)
                and 0 <= value
                and (key in ("B_ms", "validation_ms", "archive_ms") or value <= row["service_ms"]),
                key,
            )
    elapsed = row["service_ms"]
    check(
        elapsed > 0
        and elapsed == (row["ended_ns"] - row["started_ns"]) / 1e6
        and elapsed < 120000
        and abs(
            elapsed
            - sum(
                row[field + "_ms"]
                for field in ["preparation", "transport_and_native", "admission_commit"]
            )
        )
        < 1e-7,
        "clock",
    )
    if row["fallback_completed"]:
        check(
            abs(
                row["transport_and_native_ms"]
                - sum(
                    row[field + "_ms"]
                    for field in ["attempt", "retirement", "restart", "bootstrap"]
                )
            )
            < 1e-7,
            "attempt clock",
        )


def identity(row, key, suite, budget, bootstrap):
    binary = str(ROOT / BINS[key])
    args = [binary, "--ready", "--limits", suite[1], "1", "1", "1", "0"]
    if key == "cold":
        args.append("--cold-update")
    if budget:
        args.extend(["--budget-us", str(budget)])
    if bootstrap:
        args.append("--bootstrap-current-state")
    worker = row["worker_identity"]
    match(
        worker,
        pid=row["pid"],
        argv=args,
        exe=binary,
        binary_sha256=row["binary_sha256"],
        affinity=[row["cpu"]],
        ready=dict(type="ready", protocol="pd-v1", policy_id=IDS[key]),
    )
    check(worker["pid"] > 0 and worker["start_ticks"] > 0, "worker")
    return (worker["pid"], worker["start_ticks"])


def interrupt(row, old, path, step, budget):
    proof = read(path)
    match(row, interrupt=proof, old_pid=old["pid"], worker_generation=old["worker_generation"] + 1)
    match(row["reap"], exit_code=125, reaped=True, cleanup_failure=False, already_closed=False)
    match(
        proof,
        type="policy_budget_exhausted",
        status="policy_budget_exhausted",
        worker_generation=old["worker_generation"],
        request_id=f"r{old['worker_generation']}-{step}",
        F_after_hash=row["F_after_hash"],
    )
    check(
        proof["phase"] in ["prepare", "StartUpdate", "UpdateCost", "FinishUpdate", "Solve"]
        and proof["limit_ms"] == budget / 1000 <= proof["elapsed_ms"] <= row["attempt_ms"]
        and abs(proof["overshoot_ms"] - proof["elapsed_ms"] + budget / 1000) < 1e-7
        and len(path.read_bytes().splitlines()) == 1,
        "signal",
    )


def solver(row, key, step, fallback, budget, old, seq, event):
    init = step == 0
    failed = event["failed_after"] if event else []
    count = len(seq["graph"]["edges"]) - len(failed)
    odd = event["q"] if event else 882 - len(seq["probes"])
    match(
        row,
        type="initialization" if init else "bootstrap_result" if fallback else "event_result",
        failed_ids=failed,
        failed_count_before=len(failed if fallback else event["failed_before"] if event else []),
        failed_count_after=len(failed),
        m=count,
        q=odd,
        total_length=count + row["extra_cost"],
        objective=row["total_length"],
    )
    check(
        row["extra_cost"] >= 0
        and 0 < row["optimization_ms"] <= row["native_compute_ms"] <= row["service_ms"],
        "solver time",
    )
    if key == "original":
        match(
            row,
            method=IDS[key],
            full_recompute_index=step + 1,
            matching_called=odd > 0,
            closure_nodes=2 * odd,
            closure_edges=odd**2,
            state_reuse=False,
            commit_branch="original_full_recompute",
        )
        stages = (
            "graph_prepare closure_envelope matching_build Solve augmentation_decode Euler cleanup"
        )
    else:
        cold = key == "cold"
        calls = 0 if init or fallback or cold else old["start_update_calls"] + 1
        late = bool(budget and not fallback and not init and row["optimization_ms"] > budget / 1000)
        match(
            row,
            method="compact_cold" if cold else "incremental_persistent",
            matcher_rebuilt=init or cold or fallback,
            matcher_generation=step + 1 if cold else 1,
            healthy_solve_calls=int(init),
            current_solve_calls=int(not init),
            start_update_calls=calls,
            finish_update_calls=calls,
            state_reuse=not (init or cold or fallback),
            state_hash_before="" if init or fallback else old["state_hash_after"],
            state_hash_after=row["state_hash"],
            matching_called=True,
            matcher_skipped=False,
            completed_after_budget=late,
            commit_branch="fixed_initialization"
            if init
            else "bootstrap_current_state"
            if fallback
            else "cold_rebuild"
            if cold
            else "warm_update",
        )
        check(
            row["B_ms"] == (budget / 1000 if budget else None)
            and abs(row["overshoot_ms"] - (row["optimization_ms"] - budget / 1000 if late else 0))
            < 1e-7,
            "budget",
        )
        if not init:
            match(row, aux_structure_hash=old["aux_structure_hash"])
        stages = (
            "fixed_build"
            if init or fallback
            else "event_prepare StartUpdate UpdateCost FinishUpdate cold_rebuild"
        ) + " Solve decode_route audit_hash"
    check(set(row["stages_ms"]) == set(stages.split()), "stages")


def audit(root, config, run_id):
    mode = config["mode"]
    items = config["formal_sequences"]
    setting = settings(config["cpu"])
    match(config, **setting)
    keys = list(IDS)
    width = len(keys)
    base = root / "results/confirmation"
    check(
        set(path.name for path in base.iterdir()) == {item["name"] for item in items}, "history set"
    )
    workers = set()
    generations = set()
    stats = Counter(failures=0, missing=0)
    histories = []
    raw = []
    life = []
    end = 0
    for item in items:
        seq = load_sequence(item)
        name = seq["name"]
        folder = base / name
        print("audit", name, flush=True)
        check(not (folder / "FAILED.json").exists(), "failed")
        graph = seq["graph"]
        index = lookup(graph)
        size = len(seq["events"])
        marker = folder / "COMPLETED.json"
        done = read(marker)
        match(
            done,
            run_id=run_id,
            complete=True,
            stop_reason=None,
            planned_method_events=size * width,
            events=size * width,
            initializations=width,
            closes=width,
            started_sha256=sha(folder / "STARTED.json"),
            affinity=[setting["cpu"]],
            stderr={path.name: sha(path) for path in folder.glob("*.stderr")},
            **{field: sha(folder / file) for file, field in ARCHIVES.items()},
        )
        match(
            read(folder / "STARTED.json"),
            run_id=run_id,
            sequence_name=name,
            input_hash=seq["input_hash"],
            affinity=[setting["cpu"]],
        )
        records = rows(folder, width)
        check(len(records) == (size + 2) * width, "count")
        previous = {}
        costs = defaultdict(list)
        errors = set()
        with gzip.open(folder / "paths.jsonl.gz", "rt") as stream:
            for step, order in enumerate(
                [seq["initialization_order"], *seq["orders"], seq["close_order"]]
            ):
                close = step == size + 1
                event = seq["events"][step - 1] if 0 < step <= size else None
                case = event["case_id"] if event else name + ("-close" if close else "-init")
                failed = (
                    seq["events"][step - 1]["failed_after"]
                    if event
                    else seq["events"][-1]["failed_after"]
                    if close
                    else []
                )
                objective = set()
                aux = set()
                for pos, key in enumerate([key for key in order if key in keys]):
                    row = records[step * width + pos]
                    old = previous.get(key)
                    generation = row["worker_generation"]
                    budget = config["hybrid_budget_us"][cell(seq)] if key == "hybrid" else None
                    fallback = row["type"] == "bootstrap_result"
                    match(
                        row,
                        sequence_name=name,
                        case_id=case,
                        step=step,
                        policy_key=key,
                        policy_id=IDS[key],
                        status="ok",
                        request_order=pos,
                        run_id=run_id,
                        mode=mode,
                        cpu=setting["cpu"],
                        binary_sha256=setting["binary_sha256"][key],
                        B_us=budget,
                        request_id=f"r{generation}-{step}",
                        F_after_hash=digest(failed),
                        fallback_triggered=fallback,
                        fallback_completed=fallback,
                        event_type=event["event_type"]
                        if event
                        else "close"
                        if close
                        else "initialization",
                        input_hash=(event or seq)["input_hash"],
                        **{
                            field: seq[field]
                            for field in [
                                "k",
                                "density_pct",
                                "suite",
                                "history_id",
                                "trajectory_id",
                                "actual_density",
                                "probe_hash",
                            ]
                        },
                    )
                    if event:
                        match(row, edge_id=event["edge_id"])
                    timing(row)
                    check(row["started_ns"] >= end, "serial")
                    end = row["ended_ns"]
                    costs[key].append(row["service_ms"])
                    if fallback:
                        check(key == "hybrid" and event, "illegal fallback")
                        interrupt(
                            row,
                            old,
                            folder / f"{key}-{old['worker_generation']}.stderr",
                            step,
                            budget,
                        )
                        stats["fallbacks"] += 1
                    else:
                        check("interrupt" not in row and "reap" not in row, "extra attempt")
                    if step == 0 or fallback:
                        worker = identity(row, key, seq["suite"], budget, fallback)
                        check(
                            generation not in generations and worker not in workers,
                            "duplicate worker",
                        )
                        generations.add(generation)
                        workers.add(worker)
                        errors.add(f"{key}-{generation}.stderr")
                    else:
                        match(row, worker_generation=old["worker_generation"], pid=old["pid"])
                        check("worker_identity" not in row, "extra startup")
                    previous[key] = row
                    if close:
                        match(row, type="cleanup", exit_code=0, commit_branch="close")
                        check(not (folder / f"{key}-{generation}.stderr").stat().st_size, "stderr")
                        stats["closes"] += 1
                        life.append(row)
                        continue
                    solver(row, key, step, fallback, budget, old, seq, event)
                    if key != "original":
                        aux.add((row["aux_structure_hash"], row["aux_cost_hash"]))
                    payload = json.loads(next(stream))
                    ref = case + ":" + key
                    match(payload, path_ref=ref)
                    result = verify_paths(
                        graph, failed, payload["paths"], row["total_length"], index
                    )
                    match(
                        row,
                        path_ref=ref,
                        path_count=result["path_count"],
                        longest_path=result["max_hops"],
                        distribution=result["distribution"],
                        independent_validation=dict(
                            valid=True,
                            covered=row["m"],
                            hops=row["total_length"],
                            extra=row["extra_cost"],
                            failed_traversals=0,
                            nonprobe_odd=0,
                            optimality_checked=False,
                        ),
                    )
                    objective.add(row["total_length"])
                    stats["path_payloads"] += 1
                    stats["completed_method_requests" if step else "initializations"] += 1
                    (raw if step else life).append(row)
                if not close:
                    check(len(objective) == len(aux) == 1, "objectives or fixed costs")
                if event:
                    stats["paired_events"] += 1
            check(not stream.read() and set(done["stderr"]) == errors, "unexpected payload")
        totals = read(folder / "totals.json")
        check(set(totals) == set(keys), "total methods")
        for key, values in costs.items():
            match(
                totals[key],
                initialization_ms=values[0],
                service_ms=math.fsum(values[1:-1]),
                close_ms=values[-1],
                history_ms=math.fsum(values),
            )
        histories.append(dict(name=name, completed_sha256=sha(marker)))
        stats["completed_histories"] += 1
    check(
        len(workers) == stats["initializations"] + stats["fallbacks"]
        and stats["initializations"] == stats["closes"] == width * len(items)
        and stats["completed_method_requests"] == width * stats["paired_events"] == len(raw)
        and stats["path_payloads"] == len(raw) + stats["initializations"],
        "starts or counts",
    )
    return raw, life, histories, dict(stats, worker_starts=len(workers))
