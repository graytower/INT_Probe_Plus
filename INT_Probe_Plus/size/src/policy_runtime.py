"""Real persistent three-policy state machines and enclosing service clocks."""

from __future__ import annotations
import hashlib
import json
import math
import os
from pathlib import Path
import time
from .events import _adjacency, apply_event, normalize_limits
from .worker import (
    Worker,
    WorkerError,
    WorkerExited,
    WorkerProtocolError,
    HardTimeout,
    remaining_seconds,
)

POLICIES = ("always_compact_cold", "always_warm", "budgeted_warm_cold")
BUDGET_CLOCK_SCOPE = (
    "native command parsed through exact optimization complete; excludes decode/output"
)


def stable_hash(value):
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        ).encode()
    ).hexdigest()


def admit_physical(runtime, raw, request_id, failed, deadline):
    if (
        raw.get("request_id") != request_id
        or raw.get("worker_generation") != runtime.generation
        or raw.get("F_after_hash") != stable_hash(failed)
    ):
        raise WorkerProtocolError("Response identity/generation/F_after_hash mismatch")
    if raw.get("status") != "ok":
        raise WorkerProtocolError("Native returned non-success status: " + str(raw.get("status")))
    if raw.get("failed_ids") != failed:
        raise WorkerProtocolError("Native failed_ids differ from authoritative candidate")
    if raw.get("failed_count_after", len(failed)) != len(failed):
        raise WorkerProtocolError("Native failed count mismatch")
    if not isinstance(raw.get("paths"), list):
        raise WorkerProtocolError("Native full paths missing")
    if type(raw.get("extra_cost")) is not int or raw["extra_cost"] < 0:
        raise WorkerProtocolError("Invalid objective cost")
    length = raw.get("total_length", raw.get("objective"))
    if (
        type(length) is not int
        or length != len(runtime.graph["edges"]) - len(failed) + raw["extra_cost"]
    ):
        raise WorkerProtocolError("Native objective accounting mismatch")
    probes = set(getattr(runtime, "probes", runtime.graph.get("probes", [])))
    for path in raw["paths"]:
        if (
            not isinstance(path, list)
            or len(path) < 2
            or any(type(v) is not int or not 0 <= v < runtime.graph["n"] for v in path)
        ):
            raise WorkerProtocolError("Invalid full path node structure")
        if path[0] not in probes or path[-1] not in probes:
            raise WorkerProtocolError("Invalid full path probe endpoint")
    remaining_seconds(deadline)


def physical_digest(raw, failed):
    return stable_hash(
        dict(
            F_after=failed,
            extra_cost=raw["extra_cost"],
            total_length=raw.get("total_length", raw.get("objective")),
            paths=raw["paths"],
        )
    )


class PolicyRuntime:
    def __init__(
        self,
        *,
        root=None,
        limits,
        policy_spec,
        log_directory=None,
        cpu=None,
        binary=None,
        command=None,
    ):
        self.root = Path(root or Path(__file__).resolve().parents[1])
        self.limits = normalize_limits(limits)
        self.policy_spec = dict(policy_spec)
        if self.policy_spec["policy_id"] not in POLICIES:
            raise ValueError("Unknown policy_id")
        self.log_directory = Path(log_directory or self.root / "results" / "stderr")
        self.log_directory.mkdir(parents=True, exist_ok=True)
        self.command_base = (
            list(command)
            if command is not None
            else [str(binary or self.root / "bin" / "incremental_adapter")]
        )
        self.cpu = cpu
        self.worker = None
        self.generation = 0
        self.request_counter = 0
        self.failed_edges = []
        self.failed = False
        self.since_cold_commit = 0
        self.graph = None
        self.state_origin = "uninitialized"
        self.committed_state_hash = None
        self.auxiliary_state_hash = None
        self.aux_structure_hash = None
        self.instance_tag = f"{os.getpid()}-{time.monotonic_ns()}"

    def _deadline(self, hard_deadline_ns, begin):
        return (
            min(begin + 120_000_000_000, hard_deadline_ns)
            if hard_deadline_ns is not None
            else begin + 120_000_000_000
        )

    def _next_request(self):
        self.request_counter += 1
        return str(self.request_counter)

    def _command(self, bootstrap):
        b = self.policy_spec.get("B_ms")
        budget_us = -1
        if self.policy_spec["policy_id"] == "budgeted_warm_cold":
            budget_us = self.policy_spec.get("B_us")
            if budget_us is None:
                budget_us = -1 if b is None else math.ceil(float(b) * 1000)
            if type(budget_us) is not int:
                raise ValueError("B_us must be integer microseconds")
        if budget_us < -1:
            raise ValueError("Invalid negative policy budget")
        cmd = (
            self.command_base
            + ["--ready", "--budget-us", str(budget_us), "--limits"]
            + [
                str(int(self.limits[k]))
                for k in (
                    "max_active_failures",
                    "max_new_failures_per_event",
                    "max_restores_per_event",
                    "max_changes_per_event",
                    "allow_empty",
                )
            ]
        )
        if self.policy_spec["policy_id"] == "always_compact_cold":
            cmd.append("--cold-update")
        if bootstrap:
            cmd.append("--bootstrap-current-state")
        if self.cpu is not None:
            cmd = ["taskset", "-c", str(self.cpu)] + cmd
        return cmd

    def _header(self, kind, request_id, failed, deadline):
        return f"{kind} {request_id} {self.generation} {stable_hash(failed)} {remaining_seconds(deadline):.9f}"

    def _spawn_current(self, failed, request_id, deadline, bootstrap):
        remaining_seconds(deadline)
        log = self.log_directory / f"{self.instance_tag}-g{self.generation}-r{request_id}.log"
        self.worker = Worker(self._command(bootstrap), log, deadline)
        payload = (
            self._header("INIT", request_id, failed, deadline)
            + f" {self.graph['n']} {len(self.graph['edges'])} {len(self.probes)} {len(failed)}\n"
            + "".join(f"{u} {v}\n" for u, v in self.graph["edges"])
            + " ".join(map(str, self.probes))
            + "\n"
            + " ".join(map(str, failed))
            + "\n"
        )
        raw = self.worker.request_until(payload, deadline)
        self._admit(raw, request_id, failed, deadline)
        return raw

    def _admit(self, raw, request_id, failed, deadline):
        admit_physical(self, raw, request_id, failed, deadline)
        if not raw.get("aux_structure_hash") or not raw.get("aux_cost_hash"):
            raise WorkerProtocolError("Required auxiliary state hash missing")
        if (
            self.aux_structure_hash is not None
            and raw["aux_structure_hash"] != self.aux_structure_hash
        ):
            raise WorkerProtocolError("Fixed auxiliary structure changed")
        remaining_seconds(deadline)

    def _commit(self, raw, failed, branch, deadline):
        # Build the potentially expensive fingerprint before mutating authority.
        # A timeout here invalidates the worker, but cannot commit the candidate.
        committed_hash = physical_digest(raw, failed)
        auxiliary_hash = stable_hash(
            dict(
                aux_structure_hash=raw["aux_structure_hash"],
                aux_cost_hash=raw["aux_cost_hash"],
                state_hash=raw.get("state_hash"),
            )
        )
        remaining_seconds(deadline)
        self.failed_edges = list(failed)
        self.aux_structure_hash = raw["aux_structure_hash"]
        self.state_origin = (
            "cold_bootstrap"
            if branch == "cold_bootstrap"
            else ("resident_cold" if branch == "resident_cold" else self.state_origin)
        )
        self.since_cold_commit = (
            0
            if branch in ("cold_bootstrap", "resident_cold", "healthy_initialization")
            else self.since_cold_commit + 1
        )
        # This is an admitted physical/primal fingerprint, never a serialized dual/blossom state.
        self.committed_state_hash = committed_hash
        self.auxiliary_state_hash = auxiliary_hash

    def _base(self, request_id):
        return dict(
            policy_id=self.policy_spec["policy_id"],
            alpha=self.policy_spec.get("alpha"),
            C_k=self.policy_spec.get("C_k"),
            B_ms=self.policy_spec.get("B_ms"),
            build_hash=self.policy_spec.get("build_hash"),
            binary_sha256=self.policy_spec.get("binary_sha256"),
            B_us=self.policy_spec.get("B_us"),
            policy_key=self.policy_spec.get("policy_key"),
            request_id=request_id,
            worker_generation_before=self.generation,
            worker_generation_after=self.generation,
            F_before=list(self.failed_edges),
            F_after=list(self.failed_edges),
            failed_count_before=len(self.failed_edges),
            failed_count_after=len(self.failed_edges),
            limits_hash=stable_hash(self.limits),
            since_cold_commit_before=self.since_cold_commit,
            since_cold_commit_after=self.since_cold_commit,
            state_origin=self.state_origin,
            commit_branch=None,
            committed_state_hash=self.committed_state_hash,
            budget_clock_scope=BUDGET_CLOCK_SCOPE,
            status="pending",
            fallback_triggered=False,
            fallback_completed=False,
            fallback_reason=None,
            hard_timeout=False,
            missing_suffix_reason=None,
            policy_exit_evidence=None,
            exit_code=None,
            trigger_phase=None,
            native_attempt_elapsed_ms=None,
            overshoot_ms=None,
            completed_after_budget=False,
            controller_prepare_ms=0.0,
            warm_dispatch_wait_ms=0.0,
            terminate_reap_ms=0.0,
            cold_spawn_bootstrap_ms=0.0,
            admission_commit_ms=0.0,
            cleanup_grace_ms=0.0,
            independent_validation=None,
            native_result=None,
        )

    def _success(self, row, raw, branch):
        row.update(
            status="ok",
            native_result=raw,
            F_after=list(self.failed_edges),
            failed_count_after=len(self.failed_edges),
            worker_generation_after=self.generation,
            matcher_generation=raw.get("matcher_generation"),
            state_origin=self.state_origin,
            commit_branch=branch,
            since_cold_commit_after=self.since_cold_commit,
            committed_state_hash=self.committed_state_hash,
            auxiliary_state_hash=self.auxiliary_state_hash,
            aux_structure_hash=raw["aux_structure_hash"],
            aux_cost_hash=raw["aux_cost_hash"],
            objective=raw.get("objective", raw.get("total_length")),
            extra_cost=raw["extra_cost"],
            total_length=raw.get("total_length", raw.get("objective")),
            optimization_ms=raw.get("optimization_ms"),
            native_compute_ms=raw.get("native_compute_ms", raw.get("compute_total_ms")),
            state_reuse=raw.get("state_reuse"),
            completed_after_budget=raw.get("completed_after_budget", False),
        )
        if not row["fallback_triggered"]:
            row["overshoot_ms"] = raw.get("overshoot_ms", 0.0)
            row["native_attempt_elapsed_ms"] = raw.get("optimization_ms")

    def _failure(self, row, exc, deadline):
        self.failed = True
        row.update(
            status=getattr(exc, "status", "controller_error"),
            error=repr(exc),
            hard_timeout=isinstance(exc, HardTimeout),
            missing_suffix_reason=getattr(exc, "status", "controller_error"),
            exit_code=getattr(exc, "exit_code", None),
            partial_output=getattr(exc, "partial_output", None),
        )
        evidence = getattr(exc, "evidence", None)
        if evidence is not None:
            row["worker_exit_evidence"] = evidence
        if getattr(exc, "exit_code", None) == 124:
            matched = [
                e
                for e in evidence or []
                if e.get("type") == "hard_timeout"
                and e.get("request_id") == row["request_id"]
                and e.get("worker_generation") == self.generation
                and e.get("F_after_hash") == stable_hash(row["F_after"])
            ]
            if len(matched) == 1:
                row.update(
                    status="hard_timeout",
                    hard_timeout=True,
                    missing_suffix_reason="hard_timeout",
                    hard_timeout_evidence=matched[0],
                )
        cleanup = getattr(exc, "cleanup", None) or row.get("cleanup")
        if self.worker is not None:
            begin = time.monotonic_ns()
            current = self.worker.terminate_and_reap(deadline)
            row["terminate_reap_ms"] += (time.monotonic_ns() - begin) / 1e6
            if not current.get("already_closed"):
                cleanup = current
        if cleanup:
            row["cleanup"] = cleanup
            row["cleanup_grace_ms"] = cleanup["cleanup_grace_ms"]
            if cleanup["cleanup_failure"]:
                row["status"] = "cleanup_failure"

    def _snapshot(self):
        return {
            key: getattr(self, key)
            for key in (
                "failed_edges",
                "aux_structure_hash",
                "since_cold_commit",
                "state_origin",
                "committed_state_hash",
                "auxiliary_state_hash",
            )
        }

    def _finalize(self, row, begin, deadline, snapshot=None):
        # End service only after response metadata and lifecycle cleanup are done.
        # If that final work crossed the deadline, undo controller admission and
        # retire the native generation; a late exact result is not a success.
        end = time.monotonic_ns()
        if row["status"] in ("ok", "cleanup_failure") and end >= deadline:
            if snapshot is not None:
                for key, value in snapshot.items():
                    setattr(self, key, value)
                row.update(
                    committed_state_hash=self.committed_state_hash,
                    state_origin=self.state_origin,
                    since_cold_commit_after=self.since_cold_commit,
                    fallback_completed=False,
                )
            if row.get("native_result") is not None:
                row["unadmitted_native_result"] = row.pop("native_result")
                row["native_result"] = None
            self._failure(
                row,
                HardTimeout("Absolute deadline exhausted before final service completion"),
                deadline,
            )
            end = time.monotonic_ns()
        row["service_ms"] = (end - begin) / 1e6
        return row

    def initialize(
        self,
        graph,
        probes=None,
        policy_spec=None,
        hard_deadline_ns=None,
        *,
        failed_after=None,
        bootstrap=False,
    ):
        begin = time.monotonic_ns()
        deadline = self._deadline(hard_deadline_ns, begin)
        rid = self._next_request()
        row = self._base(rid)
        snapshot = self._snapshot()
        if self.graph is not None:
            raise ValueError("Runtime already initialized")
        if policy_spec is not None:
            self.policy_spec = dict(policy_spec)
            row = self._base(rid)
        self.graph = graph
        self.probes = list(probes if probes is not None else graph["probes"])
        self.adjacency = _adjacency(graph)
        failed = sorted(failed_after or [])
        try:
            remaining_seconds(deadline)
            if failed and not bootstrap:
                raise ValueError("Nonempty initial state requires explicit bootstrap")
            transition = apply_event(
                graph,
                [],
                failed,
                [],
                max_active_failures=self.limits["max_active_failures"],
                max_new_failures_per_event=self.limits["max_active_failures"],
                max_restores_per_event=0,
                max_changes_per_event=self.limits["max_active_failures"],
                allow_empty=True,
                adjacency=self.adjacency,
            )
            if transition["status"] != "ok":
                raise ValueError("Invalid bootstrap physical state: " + str(transition["reason"]))
            row["controller_prepare_ms"] = (time.monotonic_ns() - begin) / 1e6
            phase = time.monotonic_ns()
            raw = self._spawn_current(failed, rid, deadline, bootstrap)
            row["cold_spawn_bootstrap_ms"] = (time.monotonic_ns() - phase) / 1e6
            phase = time.monotonic_ns()
            branch = "cold_bootstrap" if bootstrap else "healthy_initialization"
            self.state_origin = branch
            self._commit(raw, failed, branch, deadline)
            self._success(row, raw, branch)
            row["admission_commit_ms"] = (time.monotonic_ns() - phase) / 1e6
        except (WorkerError, OSError, ValueError) as exc:
            self._failure(row, exc, deadline)
        return self._finalize(row, begin, deadline, snapshot)

    def _policy_evidence(self, exc, rid, failed):
        if exc.exit_code != 125 or self.policy_spec["policy_id"] != "budgeted_warm_cold":
            return None
        budget = self.policy_spec.get("B_us")
        budget = budget / 1000 if budget is not None else self.policy_spec.get("B_ms")
        if budget is None or budget <= 0:
            return None
        records = [
            e
            for e in (exc.evidence or [])
            if e.get("type") == "policy_budget_exhausted"
            and e.get("request_id") == rid
            and e.get("worker_generation") == self.generation
            and e.get("F_after_hash") == stable_hash(failed)
        ]
        if len(records) != 1:
            return None
        e = records[0]
        if (
            not isinstance(e.get("elapsed_ms"), (int, float))
            or not math.isfinite(e["elapsed_ms"])
            or e["elapsed_ms"] < 0
        ):
            return None
        if (
            not isinstance(e.get("limit_ms"), (int, float))
            or not math.isfinite(e["limit_ms"])
            or abs(e["limit_ms"] - math.ceil(budget * 1000) / 1000) > 0.0011
        ):
            return None
        if e.get("phase") not in ("prepare", "StartUpdate", "UpdateCost", "FinishUpdate", "Solve"):
            return None
        if e.get("status") != "policy_budget_exhausted":
            return None
        return e

    def apply_event(self, event, hard_deadline_ns=None):
        begin = time.monotonic_ns()
        deadline = self._deadline(hard_deadline_ns, begin)
        rid = self._next_request()
        row = self._base(rid)
        snapshot = self._snapshot()
        for key in (
            "suite",
            "k",
            "split",
            "sequence_id",
            "case_id",
            "input_hash",
            "request_order",
            "ever_failed_count",
        ):
            if key in event:
                row[key] = event[key]
        try:
            remaining_seconds(deadline)
            if self.failed or self.worker is None:
                raise WorkerProtocolError("Runtime has no admissible committed worker")
            if "limits" in event and normalize_limits(event["limits"]) != self.limits:
                raise ValueError("Event limits differ from runtime limits")
            if "failed_before" in event and event["failed_before"] != self.failed_edges:
                raise ValueError("Event failed_before differs from committed physical state")
            fail, restore = event["fail_edges"], event["restore_edges"]
            transition = apply_event(
                self.graph,
                self.failed_edges,
                fail,
                restore,
                **self.limits,
                adjacency=self.adjacency,
            )
            row.update(a=len(fail), r=len(restore))
            if transition["status"] != "ok":
                row.update(
                    status=transition["status"],
                    error=transition["reason"],
                    controller_prepare_ms=(time.monotonic_ns() - begin) / 1e6,
                )
                row["service_ms"] = (time.monotonic_ns() - begin) / 1e6
                return row
            candidate = transition["failed_after"]
            row["F_after"] = candidate
            row["failed_count_after"] = len(candidate)
            if "failed_after" in event and event["failed_after"] != candidate:
                raise ValueError("Event candidate failed_after mismatch")
            row["controller_prepare_ms"] = (time.monotonic_ns() - begin) / 1e6
            direct_cold = (
                self.policy_spec["policy_id"] == "budgeted_warm_cold"
                and self.policy_spec.get("B_ms") == 0
            )
            raw = None
            if direct_cold:
                row.update(fallback_triggered=True, fallback_reason="zero_budget_direct_cold")
            else:
                phase = time.monotonic_ns()
                try:
                    payload = (
                        self._header("EVENT", rid, candidate, deadline)
                        + f" {len(fail)} {len(restore)} "
                        + " ".join(map(str, fail + restore))
                        + "\n"
                    )
                    raw = self.worker.request_until(payload, deadline)
                except WorkerExited as exc:
                    evidence = self._policy_evidence(exc, rid, candidate)
                    if evidence is None:
                        raise
                    row.update(
                        fallback_triggered=True,
                        fallback_reason="policy_budget_exhausted",
                        policy_exit_evidence=evidence,
                        exit_code=125,
                        trigger_phase=evidence["phase"],
                        native_attempt_elapsed_ms=evidence["elapsed_ms"],
                        overshoot_ms=max(0.0, evidence["elapsed_ms"] - evidence["limit_ms"]),
                    )
                finally:
                    row["warm_dispatch_wait_ms"] = (time.monotonic_ns() - phase) / 1e6
            if row["fallback_triggered"]:
                phase = time.monotonic_ns()
                cleanup = self.worker.terminate_and_reap(deadline)
                row["terminate_reap_ms"] = (time.monotonic_ns() - phase) / 1e6
                row["cleanup"] = cleanup
                row["cleanup_grace_ms"] = cleanup["cleanup_grace_ms"]
                if not cleanup["reaped"]:
                    raise WorkerError("Old worker could not be reaped")
                remaining_seconds(deadline)
                self.generation += 1
                phase = time.monotonic_ns()
                try:
                    raw = self._spawn_current(candidate, rid, deadline, True)
                finally:
                    row["cold_spawn_bootstrap_ms"] = (time.monotonic_ns() - phase) / 1e6
                branch = "cold_bootstrap"
            else:
                if self.policy_spec["policy_id"] == "always_compact_cold":
                    branch = "reuse_unchanged" if raw.get("state_reuse", False) else "resident_cold"
                else:
                    branch = "warm"
            phase = time.monotonic_ns()
            self._admit(raw, rid, candidate, deadline)
            self._commit(raw, candidate, branch, deadline)
            self._success(row, raw, branch)
            row["fallback_completed"] = row["fallback_triggered"]
            row["admission_commit_ms"] = (time.monotonic_ns() - phase) / 1e6
        except (WorkerError, OSError, ValueError, KeyError) as exc:
            self._failure(row, exc, deadline)
        row["worker_generation_after"] = self.generation
        return self._finalize(row, begin, deadline, snapshot)

    def close(self, hard_deadline_ns=None):
        begin = time.monotonic_ns()
        deadline = self._deadline(hard_deadline_ns, begin)
        rid = self._next_request()
        row = self._base(rid)
        try:
            if self.worker is None or self.worker.closed:
                row["status"] = "ok" if not self.failed else "already_failed"
            else:
                raw = self.worker.request_until(
                    self._header("CLOSE", rid, self.failed_edges, deadline) + "\n", deadline
                )
                if (
                    raw.get("request_id") != rid
                    or raw.get("worker_generation") != self.generation
                    or raw.get("F_after_hash") != stable_hash(self.failed_edges)
                    or raw.get("status") != "ok"
                ):
                    raise WorkerProtocolError("Invalid close acknowledgement")
                cleanup = self.worker.terminate_and_reap(deadline, force=False)
                row.update(
                    status="ok"
                    if cleanup["reaped"] and cleanup["exit_code"] == 0
                    else "cleanup_failure",
                    cleanup=cleanup,
                    native_result=raw,
                    exit_code=cleanup["exit_code"],
                    cleanup_grace_ms=cleanup["cleanup_grace_ms"],
                )
        except (WorkerError, OSError) as exc:
            self._failure(row, exc, deadline)
        return self._finalize(row, begin, deadline)
