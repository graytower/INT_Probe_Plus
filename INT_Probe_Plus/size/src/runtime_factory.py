"""Strict policy-key routing; unknown or inconsistent identities never run."""

from .policy_runtime import PolicyRuntime
from .original_runtime import OriginalRuntime

POLICY_IDS = {
    "original": "original_full_route_fixed",
    "cold": "always_compact_cold",
    "warm": "always_warm",
    "hybrid": "budgeted_warm_cold",
}


def create_runtime(**kwargs):
    spec = kwargs["policy_spec"]
    key = spec.get("policy_key")
    if key not in POLICY_IDS:
        raise ValueError("Unknown policy_key: " + str(key))
    if spec.get("policy_id") != POLICY_IDS[key]:
        raise ValueError("policy_key/policy_id mismatch")
    return (OriginalRuntime if key == "original" else PolicyRuntime)(**kwargs)
