"""Evaluator for carbon-aware LLM serving scheduling.

Public metric basis:
- Carbon-SLO, "Dissecting the Carbon-SLO Tension in Geo-Distributed LLM
  Serving" (arXiv:2610.14571), evaluates request-level TTFT/TPOT SLO violation
  fractions, TTFT percentiles, and operational-carbon savings against RR.
- BurstGPT (arXiv:2401.17644) supplies the workload traces.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import traceback
from pathlib import Path
from typing import Any

VERIFICATION_DIR = Path(__file__).resolve().parent
TASK_ROOT = VERIFICATION_DIR.parent
if str(VERIFICATION_DIR) not in sys.path:
    sys.path.insert(0, str(VERIFICATION_DIR))

from benchmark_core import (  # noqa: E402
    INVALID_SCORE,
    RoundRobinPolicy,
    aggregate_scores,
    evaluation_provenance,
    score_scenario,
)
from policy_runner import (  # noqa: E402
    IsolationUnavailable,
    WorkerFailure,
    run_candidate_on_episode,
    validate_isolation_backend,
)
from simulator import (  # noqa: E402
    EpisodeResult,
    load_fixture,
    load_public_config,
    load_scenario,
    load_scenario_ids,
    run_episode,
)

CACHE_PATH = VERIFICATION_DIR / "trusted_reference_results.json"


def _fingerprint() -> str:
    digest = hashlib.sha256()
    for path in (
        TASK_ROOT / "references" / "config.json",
        TASK_ROOT / "references" / "workload_fixtures.json",
        VERIFICATION_DIR / "scenario_config.json",
        VERIFICATION_DIR / "simulator.py",
        VERIFICATION_DIR / "benchmark_core.py",
    ):
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _result_from_dict(row: dict[str, Any]) -> EpisodeResult:
    fields = set(EpisodeResult.__dataclass_fields__)
    return EpisodeResult(**{key: value for key, value in row.items() if key in fields})


def _load_cached_references(ids: list[str]) -> tuple[dict[str, EpisodeResult], str]:
    if not CACHE_PATH.is_file():
        return {}, "cache_missing"
    try:
        data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}, "cache_unreadable"
    if data.get("input_sha256") != _fingerprint():
        return {}, "cache_stale"
    scenarios = data.get("scenarios")
    if not isinstance(scenarios, dict):
        return {}, "cache_malformed"
    out: dict[str, EpisodeResult] = {}
    for scenario_id in ids:
        entry = scenarios.get(scenario_id)
        if not isinstance(entry, dict) or not isinstance(entry.get("round_robin"), dict):
            return {}, "cache_incomplete"
        try:
            out[scenario_id] = _result_from_dict(entry["round_robin"])
        except TypeError:
            return {}, "cache_incompatible"
    return out, "hit"


def _compute_references(ids: list[str]) -> dict[str, EpisodeResult]:
    public = load_public_config()
    fixture = load_fixture()
    out: dict[str, EpisodeResult] = {}
    for scenario_id in ids:
        scenario = load_scenario(scenario_id, public_config=public)
        out[scenario_id] = run_episode(
            RoundRobinPolicy(), scenario, config=public, fixture=fixture
        )
    return out


def _rejected_result(scenario_id: str, reason: str) -> EpisodeResult:
    return EpisodeResult(
        scenario_id=scenario_id,
        valid=False,
        failure_reason=reason,
        requests_total=0,
        requests_completed=0,
        completion_rate=0.0,
        operational_carbon_g=0.0,
        work_attributable_carbon_g=0.0,
        grid_energy_kwh=0.0,
        active_energy_kwh=0.0,
        idle_energy_kwh=0.0,
        ttft_p50_ms=0.0,
        ttft_p90_ms=0.0,
        ttft_p99_ms=0.0,
        tpot_p99_ms=0.0,
        ttft_violations=0,
        tpot_violations=0,
        either_slo_violations=0,
        ttft_slo_violation_fraction=0.0,
        tpot_slo_violation_fraction=0.0,
        either_slo_violation_fraction=0.0,
        max_wait_violations=0,
        decision_calls=0,
        actions_received=0,
        mean_ttft_ms=0.0,
        mean_tpot_ms=0.0,
        per_region={},
    )


def _public_scenario_row(row: dict[str, Any], split: str) -> dict[str, Any]:
    """Keep holdout carbon/reference details out of public artifacts."""

    if split != "holdout":
        return row
    scoring = row.get("scoring", {})
    return {
        "scenario_id": row["scenario_id"],
        "split": split,
        "score": scoring.get("score", INVALID_SCORE),
        "valid": row["valid"],
        "failure_reason": row.get("failure_reason", ""),
        "candidate_completion_rate": row.get("completion_rate", 0.0),
        "candidate_ttft_p50_ms": row.get("ttft_p50_ms", 0.0),
        "candidate_ttft_p90_ms": row.get("ttft_p90_ms", 0.0),
        "candidate_ttft_p99_ms": row.get("ttft_p99_ms", 0.0),
        "candidate_tpot_p99_ms": row.get("tpot_p99_ms", 0.0),
        "candidate_ttft_slo_violation_fraction": row.get(
            "ttft_slo_violation_fraction", 0.0
        ),
        "candidate_tpot_slo_violation_fraction": row.get(
            "tpot_slo_violation_fraction", 0.0
        ),
        "candidate_either_slo_violation_fraction": row.get(
            "either_slo_violation_fraction", 0.0
        ),
    }


def evaluate(
    candidate_path: Path,
    *,
    scenario_ids: list[str] | None = None,
    unsafe_local: bool = False,
) -> tuple[dict[str, float], dict[str, Any]]:
    started = time.monotonic()
    # This must be the first substantive evaluator action. In particular, do
    # not load public/trusted assets or inspect scenarios before establishing
    # that the requested candidate isolation mode is available.
    validate_isolation_backend(unsafe_local=unsafe_local)
    public = load_public_config()
    all_ids = load_scenario_ids()
    ids = scenario_ids or all_ids
    unknown = sorted(set(ids) - set(all_ids))
    if unknown:
        raise ValueError(f"unknown scenario ids: {', '.join(unknown)}")

    references, cache_status = _load_cached_references(ids)
    reference_elapsed_s = 0.0
    if cache_status != "hit":
        reference_started = time.monotonic()
        references = _compute_references(ids)
        reference_elapsed_s = time.monotonic() - reference_started

    scores = []
    candidate_rows: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []
    candidate_elapsed_s = 0.0
    traceback_text = ""
    for scenario_id in ids:
        scenario = load_scenario(scenario_id, public_config=public)
        split = str(scenario["split"])
        run_started = time.monotonic()
        error_type = ""
        timing: dict[str, Any] | None = None
        try:
            candidate, timing = run_candidate_on_episode(
                candidate_path,
                scenario_id=scenario_id,
                config=public,
                unsafe_local=unsafe_local,
            )
        except Exception as exc:
            traceback_text = traceback.format_exc()
            candidate = _rejected_result(
                scenario_id,
                f"candidate worker failure: {type(exc).__name__}: {exc}",
            )
            error_type = type(exc).__name__
            if isinstance(exc, WorkerFailure):
                failures.append(
                    {
                        "scenario_id": scenario_id,
                        "error_type": error_type,
                        "message": str(exc),
                    }
                )
        finally:
            candidate_elapsed_s += (
                float(timing["elapsed_s"])
                if timing is not None
                else time.monotonic() - run_started
            )

        score = score_scenario(
            scenario_id=scenario_id,
            candidate=candidate,
            round_robin=references[scenario_id],
            config=public,
        )
        scores.append(score)
        row = candidate.as_dict()
        row["scoring"] = score.as_dict()
        if error_type:
            row["failure_reason"] = f"{error_type}: {row['failure_reason']}"
        candidate_rows.append(_public_scenario_row(row, split))

    metrics = aggregate_scores(scores, config=public)
    metrics.update(
        {
            "scenarios_total": float(len(scores)),
            "scenarios_valid": float(sum(1 for item in scores if item.valid)),
            "candidate_operational_carbon_g_mean": float(
                sum(item.candidate_carbon_g for item in scores) / max(1, len(scores))
            ),
            "round_robin_operational_carbon_g_mean": float(
                sum(item.baseline_carbon_g for item in scores) / max(1, len(scores))
            ),
            "mean_carbon_reduction_fraction": float(
                sum(item.reduction_fraction for item in scores) / max(1, len(scores))
            ),
            "carbon_savings_vs_round_robin_pct": metrics[
                "mean_carbon_savings_vs_round_robin_pct"
            ],
            "ttft_slo_violation_fraction": metrics["mean_ttft_slo_violation_fraction"],
            "tpot_slo_violation_fraction": metrics["mean_tpot_slo_violation_fraction"],
            "either_slo_violation_fraction": metrics["mean_either_slo_violation_fraction"],
            "completion_rate": metrics["mean_completion_rate"],
            "ttft_p50_ms": metrics["mean_ttft_p50_ms"],
            "ttft_p90_ms": metrics["mean_ttft_p90_ms"],
            "ttft_p99_ms": metrics["mean_ttft_p99_ms"],
            "candidate_runtime_s": candidate_elapsed_s,
            "reference_runtime_s": reference_elapsed_s,
            "runtime_s": time.monotonic() - started,
            "worker_failures": float(len(failures)),
            "reference_cache_hit": 1.0 if cache_status == "hit" else 0.0,
        }
    )
    artifacts = {
        "scenario_scores": [_public_scenario_row(item.as_dict(), item.split) for item in scores],
        "candidate_episodes": candidate_rows,
        "worker_failures": failures,
        "reference_cache_status": cache_status,
        "worker_isolation": (
            "unsafe-local" if unsafe_local else "bubblewrap-af-unix"
        ),
        "evaluation_provenance": evaluation_provenance(public),
        "scoring_note": (
            "combined_score is a benchmark-normalized adaptation of Carbon-SLO's "
            "same-load operational-carbon savings versus RoundRobin. The score formula "
            "is 100 * (C_RR - C_CAND) / C_RR; the paper reports the savings comparison "
            "but does not define this scalar benchmark score verbatim. TTFT/TPOT "
            "violations are request-level diagnostics, not a custom penalty. Protocol "
            "or drain-deadline failures invalidate the scenario. Holdout carbon/reference "
            "details are withheld."
        ),
        "carbon_scope": (
            "operational_carbon_g includes active prefill/decode energy, GPU idle energy, "
            "and PUE. It excludes independent host energy and lifecycle emissions. This is "
            "a reduced-boundary benchmark-normalized adaptation, not an exact reproduction "
            "of the paper's total operational-carbon accounting."
        ),
    }
    if traceback_text:
        artifacts["exception_traceback"] = traceback_text
    return metrics, artifacts


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate carbon-aware LLM serving policy")
    parser.add_argument("program", help="Path to candidate Python program")
    parser.add_argument("--metrics-out", default="", help="Optional metrics JSON path")
    parser.add_argument("--artifacts-out", default="", help="Optional artifacts JSON path")
    parser.add_argument(
        "--scenario",
        action="append",
        default=None,
        help="Optional scenario id for debugging; repeat to select multiple scenarios",
    )
    parser.add_argument(
        "--unsafe-local",
        action="store_true",
        help=(
            "Development-only escape hatch: run candidates on the host filesystem "
            "and localhost TCP. Do not use as evidence of candidate isolation."
        ),
    )
    args = parser.parse_args()

    try:
        metrics, artifacts = evaluate(
            Path(args.program),
            scenario_ids=args.scenario,
            unsafe_local=args.unsafe_local,
        )
    except IsolationUnavailable as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if args.metrics_out:
        _write_json(Path(args.metrics_out), metrics)
    if args.artifacts_out:
        _write_json(Path(args.artifacts_out), artifacts)
    print(json.dumps(metrics, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
