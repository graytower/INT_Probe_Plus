"""One supervised, persistent process per method per physical history."""

import ctypes
import math
import os
from pathlib import Path
import secrets
import time
from .common import ROOT, IDS, check, digest, sha
from .worker import Worker, WorkerExited, remaining_seconds

clock = time.monotonic_ns
getcpu = ctypes.CDLL(None).sched_getcpu
NATIVE_METHOD = {
    **IDS,
    "cold": "compact_cold",
    "warm": "incremental_persistent",
    "hybrid": "incremental_persistent",
}


def command(key, suite, protocol, bootstrap=False):
    cap = {"G1": "1", "G4": "4"}[suite]
    args = [str(ROOT / protocol["binaries"][key]), "--ready", "--limits", cap, "1", "1", "1", "0"]
    if key == "cold":
        args += ["--cold-update"]
    if key == "hybrid":
        args += ["--budget-us", str(protocol["budget"])]
        if bootstrap:
            args += ["--bootstrap-current-state"]
        if protocol["debug"]:
            args += protocol.get("hooks", [])
    return args


def evidence(exc, info, rid, generation, fhash, budget, debug=False):
    check(
        exc.exit_code == info["exit_code"] == 125
        and info["reaped"]
        and not info["cleanup_failure"]
        and not exc.partial_output
        and len(exc.evidence) == 1,
        "unclean exit",
    )
    item = exc.evidence[0]
    elapsed = item["elapsed_ms"]
    check(
        item["type"] == item["status"] == "policy_budget_exhausted"
        and item["request_id"] == rid
        and item["worker_generation"] == generation
        and item["F_after_hash"] == fhash
        and item["phase"] in ("prepare", "StartUpdate", "UpdateCost", "FinishUpdate", "Solve")
        and duration(elapsed)
        and item["limit_ms"] == budget / 1000
        and (debug or elapsed >= budget / 1000)
        and abs(item["overshoot_ms"] - max(0, elapsed - budget / 1000)) < 1e-7,
        "interrupt evidence",
    )
    return item


def process_identity(worker, key, suite, protocol, bootstrap):
    pid = worker.process.pid
    proc = Path("/proc") / str(pid)
    exe = os.readlink(proc / "exe")
    argv = (proc / "cmdline").read_bytes().rstrip(b"\0").decode().split("\0")
    fingerprint = sha(proc / "exe")
    cpus = sorted(os.sched_getaffinity(pid))
    ticks = int((proc / "stat").read_text().rsplit(")", 1)[1].split()[19])
    check(
        exe == str(ROOT / protocol["binaries"][key])
        and argv == command(key, suite, protocol, bootstrap),
        "wrong executable or argv",
    )
    check(
        cpus == [protocol["cpu"]] and fingerprint == protocol["binary_sha256"][key],
        "wrong binary hash or affinity",
    )
    check(
        worker.ready == dict(type="ready", protocol="pd-v1", policy_id=IDS[key]),
        "wrong native handshake",
    )
    return dict(
        pid=pid,
        exe=exe,
        argv=argv,
        binary_sha256=fingerprint,
        ready=worker.ready,
        affinity=cpus,
        start_ticks=ticks,
    )


def duration(ms):
    return type(ms) in (int, float) and math.isfinite(ms) and ms >= 0


class Runtime:
    def __init__(self, key, graph, suite, protocol, out):
        self.key, self.graph, self.suite, self.protocol, self.out = key, graph, suite, protocol, out
        self.timeout = protocol["timeout_s"]
        self.generation = secrets.randbits(62) + 1
        self.worker = None
        self.failed = []
        self.sequence = 0
        self.previous = ""
        self.updates = 0
        self.aux = None
        self.probes = set(graph["probes"])
        self.last_start = None
        self.last_reply = None

    def abort(self):
        if self.worker:
            return self.worker.terminate_and_reap(clock())

    def spawn(self, deadline, bootstrap):
        self.worker = Worker(
            command(self.key, self.suite, self.protocol, bootstrap),
            self.out / f"{self.key}-{self.generation}.stderr",
            deadline,
        )
        self.identity = process_identity(
            self.worker, self.key, self.suite, self.protocol, bootstrap
        )

    def call(self, op, fail=(), restore=()):
        start = self.last_start = clock()
        self.last_reply = None
        deadline = start + int(self.timeout * 1e9)
        key, g = self.key, self.graph
        rid = f"r{self.generation}-{self.sequence}"
        check((op == "INIT") == (self.worker is None), "worker lifecycle")
        if op == "INIT":
            self.spawn(deadline, False)
        else:
            check(not self.worker.closed, "closed generation")
        fail, restore = list(fail), list(restore)
        if op == "EVENT":
            check(
                len(fail + restore) == 1
                and not set(fail) & set(self.failed)
                and set(restore) <= set(self.failed),
                "invalid transition",
            )
        else:
            check(op in ("INIT", "CLOSE") and not fail + restore, "invalid request")
        candidate = sorted((set(self.failed) | set(fail)) - set(restore))
        fhash = digest(candidate)
        payload = f"{op} {rid} {self.generation} {fhash} {remaining_seconds(deadline):.9f}"
        if op == "INIT":
            payload += f" {g['n']} {len(g['edges'])} {len(g['probes'])} 0\n"
            payload += "".join(f"{u} {v}\n" for u, v in g["edges"]) + " ".join(
                map(str, g["probes"])
            )
        elif op == "EVENT":
            payload += f" {len(fail)} {len(restore)} " + " ".join(map(str, fail + restore))
        sent = clock()
        fallback = False
        attempt = {}
        try:
            row = self.worker.request_until(payload + "\n", deadline)
        except WorkerExited as exc:
            stopped = clock()
            info = self.worker.terminate_and_reap(deadline, force=False)
            check(
                key == "hybrid"
                and op == "EVENT"
                and len(self.worker.stderr_path.read_bytes().splitlines()) == 1,
                "unexpected worker exit",
            )
            proof = evidence(
                exc,
                info,
                rid,
                self.generation,
                fhash,
                self.protocol["budget"],
                self.protocol["debug"],
            )
            remaining_seconds(deadline)
            retired = clock()
            old_pid = self.identity["pid"]
            self.generation += 1
            self.spawn(deadline, True)
            restarted = clock()
            rid = f"r{self.generation}-{self.sequence}"
            payload = f"INIT {rid} {self.generation} {fhash} {remaining_seconds(deadline):.9f} {g['n']} {len(g['edges'])} {len(g['probes'])} {len(candidate)}\n"
            payload += (
                "".join(f"{left} {right}\n" for left, right in g["edges"])
                + " ".join(map(str, g["probes"] + candidate))
                + "\n"
            )
            row = self.worker.request_until(payload, deadline)
            fallback = True
            attempt = dict(
                interrupt=proof,
                reap=info,
                old_pid=old_pid,
                attempt_ms=(stopped - sent) / 1e6,
                retirement_ms=(retired - stopped) / 1e6,
                restart_ms=(restarted - retired) / 1e6,
            )
        self.last_reply = row
        received = clock()
        if fallback:
            attempt["bootstrap_ms"] = (received - restarted) / 1e6
        row.update(
            **attempt,
            fallback_triggered=fallback,
            fallback_completed=fallback,
            B_us=self.protocol["budget"] if key == "hybrid" else None,
        )
        check(
            row.get("type")
            == (
                "bootstrap_result"
                if fallback
                else {"INIT": "initialization", "EVENT": "event_result", "CLOSE": "cleanup"}[op]
            )
            and row.get("policy_id") == IDS[key]
            and row.get("status") == "ok"
            and row.get("worker_generation") == self.generation
            and row.get("request_id") == rid
            and row.get("F_after_hash") == fhash
            and not self.worker.buffer,
            "response identity",
        )
        if op == "CLOSE":
            check(duration(row["cleanup_ms"]), "close cost")
            info = self.worker.terminate_and_reap(deadline, force=False)
            check(
                info["reaped"]
                and info["exit_code"] == 0
                and self.worker.stderr_path.stat().st_size == 0,
                info,
            )
            row.update(exit_code=info["exit_code"], commit_branch="close")
        else:
            check(
                row["method"] == NATIVE_METHOD[key]
                and row["failed_ids"] == candidate
                and row["failed_count_before"] == len(candidate if fallback else self.failed)
                and row["failed_count_after"] == len(candidate),
                "physical state",
            )
            check(
                type(row.get("paths")) is list
                and all(type(p) is list and len(p) >= 2 for p in row["paths"])
                and "path_edge_ids" not in row
                and "extra_edge_ids" not in row,
                "missing or asymmetric paths",
            )
            check(
                type(row["extra_cost"]) is int
                and row["extra_cost"] >= 0
                and type(row["total_length"]) is int
                and row["total_length"]
                == row["objective"]
                == len(g["edges"]) - len(candidate) + row["extra_cost"]
                == sum(len(p) - 1 for p in row["paths"]),
                "wrong objective",
            )
            check(
                all(
                    duration(ms)
                    for ms in [
                        row["native_compute_ms"],
                        row["optimization_ms"],
                        *row["stages_ms"].values(),
                    ]
                ),
                "native times",
            )
            if key == "original":
                q = row["q"]
                check(
                    row["commit_branch"] == key + "_full_recompute"
                    and row["state_reuse"] is False
                    and row["full_recompute_index"] == self.sequence + 1
                    and row["matching_called"] is (q > 0)
                    and row["closure_nodes"] == 2 * q
                    and row["closure_edges"] == q * q,
                    "full recompute invariant",
                )
            else:
                change = any(not self.probes.issuperset(g["edges"][eid]) for eid in fail + restore)
                check(
                    row["B_ms"] == (row["B_us"] / 1000 if key == "hybrid" else None),
                    "native budget",
                )
                updated = 0 if fallback else self.updates + int(change)
                cold = key == "cold"
                rebuild = fallback or op == "INIT" or (change and cold)
                calls = 0 if cold else updated
                check(
                    row["matcher_generation"] == 1 + (updated if cold else 0)
                    and row["matcher_rebuilt"] is rebuild
                    and row["state_reuse"] is (not rebuild)
                    and row["start_update_calls"] == row["finish_update_calls"] == calls
                    and row["state_hash_before"] == ("" if fallback else self.previous)
                    and row["state_hash_after"] == row["state_hash"]
                    and (self.aux is None or row["aux_structure_hash"] == self.aux)
                    and row["current_solve_calls"] == int(change)
                    and row["healthy_solve_calls"]
                    == int(op == "INIT" and not row["matcher_skipped"]),
                    "fixed graph state drift",
                )
                row.update(
                    commit_branch="bootstrap_current_state"
                    if fallback
                    else "fixed_initialization"
                    if op == "INIT"
                    else "no_update"
                    if not change
                    else "cold_rebuild"
                    if cold
                    else "warm_update",
                    matching_called=bool(row["current_solve_calls"] + row["healthy_solve_calls"]),
                    closure_nodes=None,
                    closure_edges=None,
                )
                self.previous, self.aux, self.updates = (
                    row["state_hash_after"],
                    row["aux_structure_hash"],
                    updated,
                )
            self.failed = candidate
        self.sequence += 1
        cpu = getcpu()
        end = clock()
        remaining_seconds(deadline)
        check(cpu == self.protocol["cpu"], "controller migrated")
        row.update(
            policy_key=key,
            binary_sha256=self.identity["binary_sha256"],
            pid=self.identity["pid"],
            cpu=cpu,
            started_ns=start,
            ended_ns=end,
            service_ms=(end - start) / 1e6,
            preparation_ms=(sent - start) / 1e6,
            transport_and_native_ms=(received - sent) / 1e6,
            admission_commit_ms=(end - received) / 1e6,
        )
        if op == "INIT" or fallback:
            row["worker_identity"] = self.identity
        return row
