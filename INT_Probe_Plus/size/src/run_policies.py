"""Four independent serial runtimes and a complete planned-slot ledger."""

import gzip
import json
import os
from pathlib import Path
import time

from .common import ROOT, write_json, append_json, file_hash, utc
from .events import verify_event_log
from .validate import validate_result

METHODS = ["original", "cold", "warm", "hybrid"]
POLICIES = dict(
    zip(
        METHODS,
        ["original_full_route_fixed", "always_compact_cold", "always_warm", "budgeted_warm_cold"],
    )
)
BUDGETS = {30: 9880, 42: 163276}
REFERENCES = {30: 19.759740, 42: 326.550841}


def specs_for(keys, reference=None, build_hash=None, *, k=None, root=None):
    if len(set(keys)) != len(keys) or any(key not in POLICIES for key in keys):
        raise ValueError("Unknown or duplicate method key")
    if "hybrid" in keys and k not in BUDGETS:
        raise ValueError("Frozen hybrid budget requires k=30 or k=42")
    root = Path(root or ROOT)
    result = []
    for key in keys:
        binary = root / "bin" / ("original_adapter" if key == "original" else "incremental_adapter")
        digest = file_hash(binary) if binary.exists() else build_hash
        b = BUDGETS[k] if key == "hybrid" else None
        result.append(
            dict(
                policy_key=key,
                policy_id=POLICIES[key],
                alpha=0.5 if key == "hybrid" else None,
                C_k=REFERENCES.get(k),
                B_us=b,
                B_ms=b / 1000 if b is not None else None,
                build_hash=digest,
                binary_sha256=digest,
                binary=str(binary),
            )
        )
    return result


def _permutation(order, keys):
    if not isinstance(order, list) or len(order) != len(keys) or set(order) != set(keys):
        raise ValueError("Every order must be an exact method permutation")


def run_sequence(sequence, root, out, specs, *, runtime_cls=None, validator=None, budget=None):
    begin = time.perf_counter()
    root = Path(root)
    out = Path(out)
    keys = [s["policy_key"] for s in specs]
    if keys != METHODS:
        raise ValueError("Four-way specs must use original,cold,warm,hybrid order")
    for spec in specs:
        if spec["policy_id"] != POLICIES[spec["policy_key"]]:
            raise ValueError("Policy identity mismatch")
    if len(sequence["orders"]) != len(sequence["events"]):
        raise ValueError("Order/event count mismatch")
    for order in [sequence["initialization_order"], sequence["close_order"], *sequence["orders"]]:
        _permutation(order, keys)
    out.mkdir(parents=True, exist_ok=True)
    write_json(
        out / "STARTED.json",
        dict(utc=utc(), input_hash=sequence["input_hash"], attempt_id=1),
        exclusive=True,
    )
    if runtime_cls is None:
        from .runtime_factory import create_runtime

        runtime_cls = create_runtime
    check_start = time.perf_counter()
    checked = verify_event_log(sequence["graph"], sequence["graph"]["probes"], sequence["events"])
    input_validation_seconds = time.perf_counter() - check_start
    if not checked["valid"]:
        raise ValueError(checked)
    graph = sequence["graph"]
    specmap = {s["policy_key"]: s for s in specs}
    base = {k: sequence[k] for k in ("split", "suite", "k", "history_id", "placement_id")}
    base.update(
        cohort=sequence["split"],
        sequence_name=sequence["name"],
        sequence_id=sequence["name"],
        sequence_input_hash=sequence["input_hash"],
        probe_hash=graph["probe_hash"],
        attempt_id=1,
    )
    runtimes = {}
    dead = {}
    local_stop = None
    path_index = 0
    validation_seconds = 0.0
    archive_seconds = 0.0

    def identity(key):
        spec = specmap[key]
        return dict(
            base,
            policy_key=key,
            method=key,
            policy_id=spec["policy_id"],
            alpha=spec.get("alpha"),
            binary_sha256=spec.get("binary_sha256", spec.get("build_hash")),
            build_hash=spec.get("build_hash"),
        )

    totals = {
        key: dict(
            identity(key),
            planned_events=len(sequence["events"]),
            completed_events=0,
            failed_requests=0,
            missing_events=0,
            initialization_service_ms=0.0,
            event_service_ms=0.0,
            close_service_ms=0.0,
            initialization_status="not_started",
            close_status="not_started",
            complete=True,
        )
        for key in keys
    }
    paths = gzip.open(out / "paths.jsonl.gz", "wt", encoding="utf-8", compresslevel=1)
    (out.parent / "failure_ledger.jsonl").touch(exist_ok=True)

    def stop(reason):
        nonlocal local_stop
        if local_stop is None:
            local_stop = reason
        if budget:
            budget.stop(reason)

    def can_request():
        return local_stop is None and (budget is None or budget.allow())

    def reason():
        return local_stop or (budget.stop_reason if budget else None)

    def invoke(call):
        begin_ns = time.monotonic_ns()
        try:
            return dict(call())
        except Exception as exc:
            stop("controller_error")
            return dict(
                status="controller_error",
                service_ms=(time.monotonic_ns() - begin_ns) / 1e6,
                error=repr(exc),
                native_result=None,
                failed=True,
                missing_suffix_reason="controller_error",
            )

    def failure(row):
        append_json(
            out.parent / "failure_ledger.jsonl", dict(row, evidence_directory=str(out), utc=utc())
        )

    def archive_native(record, key, step):
        nonlocal path_index, archive_seconds
        native = record.pop("native_result", None)
        if native is None:
            return
        a = time.perf_counter()
        path_index += 1
        paths.write(
            json.dumps(dict(identity(key), step=step, native_result=native), separators=(",", ":"))
            + "\n"
        )
        paths.flush()
        record["path_ref"] = f"{out.name}/paths.jsonl.gz#{path_index}"
        for name, value in native.items():
            if (
                name not in ("paths", "edge_paths", "path_edge_ids", "extra_edge_ids", "type")
                and name not in record
            ):
                record[name] = value
        if key == "original":
            for name in ("aux_structure_hash", "aux_cost_hash", "matcher_generation"):
                record[name] = None
        archive_seconds += time.perf_counter() - a

    def check_native(record, failed, key):
        nonlocal validation_seconds
        if record.get("status") != "ok":
            return
        a = time.perf_counter()
        try:
            args = (graph, graph["probes"], failed, record.get("native_result", {}))
            v = (
                validator(*args)
                if validator is not None
                else validate_result(*args, policy_id=specmap[key]["policy_id"])
            )
        except Exception as exc:
            v = {"valid": False, "errors": [repr(exc)], "exception": True}
            record.update(status="independent_validation_error", failed=True)
        finally:
            validation_seconds += time.perf_counter() - a
        record["independent_validation"] = v
        if not v["valid"]:
            if record["status"] == "ok":
                record.update(status="independent_validation_failed", failed=True)
            stop("scientific_correctness_stop")

    def pair(rows):
        objectives = {
            (r.get("native_result") or {}).get("extra_cost", r.get("extra_cost"))
            for r in rows
            if r["status"] == "ok"
        }
        if len(objectives) > 1:
            stop("scientific_correctness_stop")
            for row in rows:
                if row["status"] == "ok":
                    row.update(status="paired_objective_mismatch", failed=True)

    def observe_failure(row, key):
        if row["status"] != "ok":
            totals[key]["complete"] = False
            dead[key] = row["status"]
            failure(row)
            if row["status"] == "cleanup_failure":
                stop("cleanup_failure")

    started = can_request()
    initial = []
    try:
        for key in sequence["initialization_order"]:
            if not can_request():
                row = dict(
                    identity(key),
                    step=0,
                    status="not_started_budget"
                    if reason() == "experiment_budget_stop"
                    else "not_started",
                    service_ms=None,
                    missing_suffix_reason=reason(),
                )
            else:

                def initialize():
                    runtime = runtime_cls(
                        root=root,
                        limits=sequence["limits"],
                        policy_spec=specmap[key],
                        log_directory=out / "workers" / key,
                        cpu=min(os.sched_getaffinity(0))
                        if hasattr(os, "sched_getaffinity")
                        else None,
                    )
                    runtimes[key] = runtime
                    return runtime.initialize(graph, graph["probes"])

                row = dict(invoke(initialize), **identity(key), step=0)
                check_native(row, [], key)
                if row["status"] == "cleanup_failure":
                    stop("cleanup_failure")
            initial.append(row)
        pair(initial)
        for row in initial:
            key = row["policy_key"]
            totals[key]["initialization_service_ms"] = row.get("service_ms") or 0.0
            totals[key]["initialization_status"] = row["status"]
            archive_native(row, key, 0)
            append_json(out / "lifecycle.jsonl", dict(row, lifecycle_phase="initialize"))
            observe_failure(row, key)
        for index, event in enumerate(sequence["events"]):
            event_rows = []
            for position, key in enumerate(sequence["orders"][index]):
                meta = dict(identity(key), request_order=position)
                for name in (
                    "case_id",
                    "input_hash",
                    "step",
                    "a",
                    "r",
                    "event_type",
                    "failed_before",
                    "failed_after",
                    "failed_count_before",
                    "failed_count_after",
                    "ever_failed_count",
                    "limits_hash",
                    "physical_edge_ids",
                    "edge_id",
                    "endpoints",
                    "edge_layer",
                    "pod",
                    "tor_is_probe",
                    "changed_edge_class",
                    "edge_u",
                    "edge_v",
                    "changed_edge_endpoints",
                    "changed_edge_metadata",
                ):
                    if name in event:
                        meta[name] = event[name]
                if not can_request() or key in dead:
                    status = (
                        "not_started_budget"
                        if not started and reason() == "experiment_budget_stop"
                        else "missing_suffix"
                    )
                    row = dict(
                        meta,
                        status=status,
                        service_ms=None,
                        missing_suffix_reason=reason() or dead.get(key),
                        F_before=event["failed_before"],
                        F_after=event["failed_after"],
                    )
                else:
                    row = invoke(lambda: runtimes[key].apply_event(event))
                    row.update(meta)
                    check_native(row, event["failed_after"], key)
                    native = row.get("native_result") or {}
                    row["objective"] = native.get(
                        "total_length", native.get("objective", row.get("objective"))
                    )
                    row["extra_cost"] = native.get("extra_cost", row.get("extra_cost"))
                    if row["status"] == "cleanup_failure":
                        stop("cleanup_failure")
                event_rows.append(row)
            pair(event_rows)
            for row in event_rows:
                key = row["policy_key"]
                totals[key]["event_service_ms"] += row.get("service_ms") or 0.0
                if row["status"] == "ok":
                    totals[key]["completed_events"] += 1
                elif row["status"] in ("missing_suffix", "not_started_budget"):
                    totals[key]["missing_events"] += 1
                else:
                    totals[key]["failed_requests"] += 1
                archive_native(row, key, event["step"])
                append_json(out / "records.jsonl", row)
                observe_failure(row, key)
    except BaseException as exc:
        # Unexpected controller failures are not silently resumed or spliced.
        stop("controller_interrupted")
        interrupted = dict(
            base,
            status="controller_interrupted",
            error=repr(exc),
            elapsed_seconds=time.perf_counter() - begin,
            utc=utc(),
        )
        write_json(out / "INTERRUPTED.json", interrupted, exclusive=True)
        failure(interrupted)
        raise
    finally:
        for key in sequence["close_order"]:
            if key in runtimes:
                close_start = time.monotonic_ns()
                try:
                    row = dict(runtimes[key].close(), **identity(key))
                except Exception as exc:
                    row = dict(
                        identity(key),
                        status="cleanup_failure",
                        service_ms=(time.monotonic_ns() - close_start) / 1e6,
                        error=repr(exc),
                    )
                totals[key]["close_service_ms"] = row.get("service_ms") or 0.0
            else:
                row = dict(
                    identity(key),
                    status="not_started",
                    service_ms=None,
                    missing_suffix_reason=reason(),
                )
            totals[key]["close_status"] = row["status"]
            append_json(out / "lifecycle.jsonl", dict(row, lifecycle_phase="close"))
            observe_failure(row, key)
        paths.close()
    result = []
    for key in keys:
        t = totals[key]
        t["complete"] = bool(t["complete"] and t["completed_events"] == t["planned_events"])
        t["lifecycle_service_ms"] = (
            t["initialization_service_ms"] + t["event_service_ms"] + t["close_service_ms"]
        )
        result.append(t)
    write_json(out / "totals.json", result, exclusive=True)
    if not (out / "records.jsonl").exists():
        (out / "records.jsonl").touch()
    completed = dict(
        complete=all(t["complete"] for t in result),
        elapsed_seconds=time.perf_counter() - begin,
        independent_validation_seconds=validation_seconds,
        input_validation_seconds=input_validation_seconds,
        path_archive_seconds=archive_seconds,
        records_sha256=file_hash(out / "records.jsonl"),
        paths_sha256=file_hash(out / "paths.jsonl.gz"),
        lifecycle_sha256=file_hash(out / "lifecycle.jsonl"),
        totals_sha256=file_hash(out / "totals.json"),
        planned_method_events=len(keys) * len(sequence["events"]),
        stop_reason=reason(),
    )
    write_json(out / "COMPLETED.json", completed, exclusive=True)
    print(
        json.dumps(
            dict(
                sequence=sequence["name"],
                complete=completed["complete"],
                elapsed_seconds=round(completed["elapsed_seconds"], 2),
            )
        ),
        flush=True,
    )
    return result
