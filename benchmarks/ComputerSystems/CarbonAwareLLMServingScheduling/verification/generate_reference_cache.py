"""Generate the trusted deterministic RoundRobin reference cache."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from evaluator import CACHE_PATH, TASK_ROOT, VERIFICATION_DIR, _compute_references
from simulator import load_scenario_ids


def main() -> None:
    digest = hashlib.sha256()
    for path in (
        TASK_ROOT / "references" / "config.json",
        TASK_ROOT / "references" / "workload_fixtures.json",
        VERIFICATION_DIR / "scenario_config.json",
        VERIFICATION_DIR / "simulator.py",
        VERIFICATION_DIR / "benchmark_core.py",
    ):
        digest.update(path.read_bytes())
    ids = load_scenario_ids()
    results = _compute_references(ids)
    payload = {
        "input_sha256": digest.hexdigest(),
        "generator": "verification/generate_reference_cache.py",
        "policy_note": (
            "RoundRobin reference only. Region order is lexicographically sorted, "
            "matching the upstream Carbon-SLO round_robin.py pointer behavior."
        ),
        "metrics_note": (
            "The cache stores deterministic per-episode accounting only. "
            "Carbon savings are always recomputed against the candidate workload."
        ),
        "scenarios": {
            scenario_id: {"round_robin": result.as_dict()}
            for scenario_id, result in results.items()
        },
    }
    serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    CACHE_PATH.write_bytes(serialized.encode("utf-8"))
    print(f"wrote {CACHE_PATH} ({len(ids)} scenarios)")


if __name__ == "__main__":
    main()
