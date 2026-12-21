"""Full-recompute author algorithm with the common supervised lifecycle."""

from .policy_runtime import PolicyRuntime, admit_physical, physical_digest
from .worker import remaining_seconds, WorkerProtocolError


class OriginalRuntime(PolicyRuntime):
    def __init__(self, **kwargs):
        spec = dict(kwargs["policy_spec"])
        if spec.get("policy_id") != "original_full_route_fixed":
            raise ValueError("Unknown original policy_id")
        kwargs["policy_spec"] = {**spec, "policy_id": "always_compact_cold"}
        super().__init__(**kwargs)
        self.policy_spec = spec
        self.original_recompute_index = 0
        if kwargs.get("command") is None:
            self.command_base = [
                str(kwargs.get("binary") or self.root / "bin" / "original_adapter")
            ]

    def _command(self, bootstrap):
        cmd = (
            self.command_base
            + ["--ready", "--limits"]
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
        if self.cpu is not None:
            cmd = ["taskset", "-c", str(self.cpu)] + cmd
        return cmd

    def _admit(self, raw, request_id, failed, deadline):
        admit_physical(self, raw, request_id, failed, deadline)
        if (
            raw.get("method") != "original_full_route_fixed"
            or raw.get("commit_branch") != "original_full_recompute"
            or raw.get("state_reuse") is not False
        ):
            raise WorkerProtocolError("Original method/recompute/state-reuse claim invalid")
        if (
            type(raw.get("full_recompute_index")) is not int
            or raw["full_recompute_index"] != self.original_recompute_index + 1
        ):
            raise WorkerProtocolError("Original fresh-instance counter mismatch")

    def _commit(self, raw, failed, branch, deadline):
        digest = physical_digest(raw, failed)
        remaining_seconds(deadline)
        self.original_recompute_index = raw["full_recompute_index"]
        self.failed_edges = list(failed)
        self.committed_state_hash = digest
        self.aux_structure_hash = None
        self.auxiliary_state_hash = None
        self.state_origin = "original_full_recompute"
        self.since_cold_commit = 0

    def _success(self, row, raw, branch):
        # Parent metadata formatter has compact-specific auxiliary requirements;
        # pass only a shallow metadata view, retaining the original native payload.
        view = {
            **raw,
            "aux_structure_hash": None,
            "aux_cost_hash": None,
            "matcher_generation": None,
        }
        super()._success(row, view, raw["commit_branch"])
        row.update(
            native_result=raw,
            budget_clock_scope="not_applicable_original_no_soft_budget",
            auxiliary_state_hash=None,
            aux_not_applicable_reason="original has no compact auxiliary graph or persistent matcher",
        )

    def _snapshot(self):
        return {**super()._snapshot(), "original_recompute_index": self.original_recompute_index}
