"""Trusted scoring and the RoundRobin reference for carbon-aware serving.

The objective is a benchmark-normalized adaptation of Carbon-SLO's same-load
operational-carbon comparison against RoundRobin. The benchmark score is
``100 * (C_RR - C_CAND) / C_RR``; the cited paper reports carbon savings but
does not define this exact benchmark score. TTFT and TPOT misses are reported
as request-level diagnostics rather than an invented scalar penalty.

The carbon boundary includes active prefill/decode energy, GPU idle energy, and
PUE. It deliberately excludes independent host energy and lifecycle emissions,
so it is a reduced-boundary adaptation, not a complete reproduction of the
paper's total operational-carbon accounting.
"""

from __future__ import annotations

import json
import statistics
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from simulator import (
    EpisodeResult,
    load_fixture,
    load_public_config,
    load_scenario,
    load_scenario_ids,
    run_episode,
)

INVALID_SCORE = -1e18
PROVENANCE_PATH = Path(__file__).resolve().parents[1] / "references" / "provenance.json"


def evaluation_provenance(config: dict[str, Any]) -> dict[str, Any]:
    """Return the machine-readable evaluator contract from provenance.json."""

    data = json.loads(PROVENANCE_PATH.read_text(encoding="utf-8"))
    contract = data.get("evaluator_contract")
    if not isinstance(contract, dict):
        raise ValueError("provenance.json is missing evaluator_contract")
    episode = config.get("episode", {})
    return {
        "source": "references/provenance.json#evaluator_contract",
        "paper": contract["paper"],
        "paper_url": contract["paper_url"],
        "repository": contract["repository"],
        "repository_revision": contract["repository_revision"],
        "reference_policy": contract["reference_policy"],
        "reference_workload": contract["reference_workload"],
        "paper_metric": contract["paper_metric"],
        "score_formula": contract["score_formula"],
        "formula_classification": contract["formula_classification"],
        "slo_budgets_ms": {
            "ttft": float(episode["ttft_slo_ms"]),
            "tpot": float(episode["tpot_slo_ms"]),
        },
        "slo_diagnostics": list(contract["slo_diagnostics"]),
        "slo_miss_invalidates_scenario": bool(
            contract["slo_miss_invalidates_scenario"]
        ),
        "ttft_scope": contract["ttft_scope"],
        "carbon_accounting": contract["carbon_accounting"],
        "scenario_inputs": contract["scenario_inputs"],
        "simulator": contract["simulator"],
    }


@dataclass(frozen=True)
class ScenarioScore:
    scenario_id: str
    split: str
    baseline_carbon_g: float
    candidate_carbon_g: float
    score: float
    valid: bool
    reduction_fraction: float
    candidate_completion_rate: float
    candidate_ttft_p50_ms: float
    candidate_ttft_p90_ms: float
    candidate_ttft_p99_ms: float
    candidate_tpot_p99_ms: float
    candidate_ttft_slo_violation_fraction: float
    candidate_tpot_slo_violation_fraction: float
    candidate_either_slo_violation_fraction: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "scenario_id": self.scenario_id,
            "split": self.split,
            "baseline_carbon_g": round(self.baseline_carbon_g, 6),
            "candidate_carbon_g": round(self.candidate_carbon_g, 6),
            "score": round(self.score, 6),
            "valid": self.valid,
            "reduction_fraction": round(self.reduction_fraction, 9),
            "carbon_savings_vs_round_robin_pct": round(100.0 * self.reduction_fraction, 9),
            "candidate_completion_rate": round(self.candidate_completion_rate, 9),
            "candidate_ttft_p50_ms": round(self.candidate_ttft_p50_ms, 6),
            "candidate_ttft_p90_ms": round(self.candidate_ttft_p90_ms, 6),
            "candidate_ttft_p99_ms": round(self.candidate_ttft_p99_ms, 6),
            "candidate_tpot_p99_ms": round(self.candidate_tpot_p99_ms, 6),
            "candidate_ttft_slo_violation_fraction": round(
                self.candidate_ttft_slo_violation_fraction, 9
            ),
            "candidate_tpot_slo_violation_fraction": round(
                self.candidate_tpot_slo_violation_fraction, 9
            ),
            "candidate_either_slo_violation_fraction": round(
                self.candidate_either_slo_violation_fraction, 9
            ),
        }


class RoundRobinPolicy:
    """Match Carbon-SLO's sorted-region round-robin reference behavior."""

    def __init__(self) -> None:
        self.index = 0

    def reset_policy(self) -> None:
        self.index = 0

    def decide_actions(self, observation: dict[str, Any]) -> list[dict[str, Any]]:
        regions = sorted(str(r["region_id"]) for r in observation["regions"])
        if not regions:
            raise ValueError("observation contains no serving regions")
        actions: list[dict[str, Any]] = []
        for request in observation["requests"]:
            region = regions[self.index % len(regions)]
            self.index += 1
            actions.append(
                {
                    "request_id": request["request_id"],
                    "region": region,
                    "release_at_s": request["arrived_at_s"],
                }
            )
        return actions


REFERENCE_POLICIES = {"round_robin": RoundRobinPolicy}


def scenario_split(scenario_id: str) -> str:
    scenario = load_scenario(scenario_id)
    return str(scenario["split"])


def reference_result(name: str, scenario_id: str) -> EpisodeResult:
    config = load_public_config()
    scenario = load_scenario(scenario_id, public_config=config)
    return run_episode(
        REFERENCE_POLICIES[name](),
        scenario,
        config=config,
        fixture=load_fixture(),
    )


def score_scenario(
    *,
    scenario_id: str,
    candidate: EpisodeResult,
    round_robin: EpisodeResult,
    config: dict[str, Any] | None = None,
) -> ScenarioScore:
    """Score one episode with the benchmark-normalized RoundRobin comparison.

    ``score = 100 * (C_RR - C_candidate) / C_RR``.  Thus the RoundRobin
    reference scores 0 and a 10% operational-carbon reduction scores 10.
    This algebraic form mirrors Carbon-SLO's same-load carbon-savings versus
    RoundRobin, but its use as this benchmark's scalar score is an adaptation,
    not a formula stated verbatim in the paper. Invalid protocol/completion
    outcomes receive ``INVALID_SCORE``. SLO misses remain diagnostics and do
    not by themselves invalidate an episode.
    """

    public = config or load_public_config()
    # Cached references are stored at six decimals. Round both sides to the
    # same precision so identical policies cannot acquire floating-point
    # "savings" from serialization alone.
    baseline_carbon = round(float(round_robin.operational_carbon_g), 6)
    candidate_carbon = round(float(candidate.operational_carbon_g), 6)

    if not candidate.valid or not round_robin.valid:
        reduction = 0.0
        score = INVALID_SCORE
    elif baseline_carbon <= 1e-9:
        reduction = 0.0
        score = 0.0
    else:
        reduction = (baseline_carbon - candidate_carbon) / baseline_carbon
        score = 100.0 * reduction

    scenario = load_scenario(scenario_id, public_config=public)
    return ScenarioScore(
        scenario_id=scenario_id,
        split=str(scenario["split"]),
        baseline_carbon_g=baseline_carbon,
        candidate_carbon_g=candidate_carbon,
        score=score,
        valid=bool(candidate.valid and round_robin.valid),
        reduction_fraction=reduction,
        candidate_completion_rate=candidate.completion_rate,
        candidate_ttft_p50_ms=candidate.ttft_p50_ms,
        candidate_ttft_p90_ms=candidate.ttft_p90_ms,
        candidate_ttft_p99_ms=candidate.ttft_p99_ms,
        candidate_tpot_p99_ms=candidate.tpot_p99_ms,
        candidate_ttft_slo_violation_fraction=candidate.ttft_slo_violation_fraction,
        candidate_tpot_slo_violation_fraction=candidate.tpot_slo_violation_fraction,
        candidate_either_slo_violation_fraction=candidate.either_slo_violation_fraction,
    )


def aggregate_scores(
    scores: Iterable[ScenarioScore],
    config: dict[str, Any] | None = None,
) -> dict[str, float]:
    del config  # Kept in the signature for callers and future compatible configs.
    values = list(scores)
    if not values:
        return {"combined_score": INVALID_SCORE, "valid": 0.0, "scenarios_total": 0.0}
    all_valid = all(item.valid for item in values)
    combined = statistics.fmean(item.score for item in values) if all_valid else INVALID_SCORE
    return {
        "combined_score": float(combined),
        "valid": 1.0 if all_valid else 0.0,
        "mean_carbon_savings_vs_round_robin_pct": (
            float(statistics.fmean(100.0 * item.reduction_fraction for item in values))
            if all_valid
            else 0.0
        ),
        "mean_ttft_slo_violation_fraction": float(
            statistics.fmean(item.candidate_ttft_slo_violation_fraction for item in values)
        ),
        "mean_tpot_slo_violation_fraction": float(
            statistics.fmean(item.candidate_tpot_slo_violation_fraction for item in values)
        ),
        "mean_either_slo_violation_fraction": float(
            statistics.fmean(item.candidate_either_slo_violation_fraction for item in values)
        ),
        "mean_completion_rate": float(
            statistics.fmean(item.candidate_completion_rate for item in values)
        ),
        "mean_ttft_p50_ms": float(statistics.fmean(item.candidate_ttft_p50_ms for item in values)),
        "mean_ttft_p90_ms": float(statistics.fmean(item.candidate_ttft_p90_ms for item in values)),
        "mean_ttft_p99_ms": float(statistics.fmean(item.candidate_ttft_p99_ms for item in values)),
        "mean_tpot_p99_ms": float(statistics.fmean(item.candidate_tpot_p99_ms for item in values)),
    }


def evaluate_candidate_policy(
    policy_factory: Any,
    *,
    scenario_ids: list[str] | None = None,
) -> tuple[dict[str, float], dict[str, Any]]:
    """Evaluate one fresh policy object per scenario."""

    public = load_public_config()
    fixture = load_fixture()
    ids = scenario_ids or load_scenario_ids()
    scenario_scores: list[ScenarioScore] = []
    candidate_rows: list[dict[str, Any]] = []
    for scenario_id in ids:
        scenario = load_scenario(scenario_id, public_config=public)
        try:
            policy = policy_factory(scenario_id)
        except TypeError:
            policy = policy_factory()
        candidate = run_episode(policy, scenario, config=public, fixture=fixture)
        round_robin = run_episode(RoundRobinPolicy(), scenario, config=public, fixture=fixture)
        scenario_scores.append(
            score_scenario(
                scenario_id=scenario_id,
                candidate=candidate,
                round_robin=round_robin,
                config=public,
            )
        )
        candidate_rows.append(candidate.as_dict())
    metrics = aggregate_scores(scenario_scores, config=public)
    metrics.update(
        {
            "scenarios_total": float(len(scenario_scores)),
            "scenarios_valid": float(sum(1 for item in scenario_scores if item.valid)),
            "candidate_operational_carbon_g_mean": float(
                statistics.fmean(item.candidate_carbon_g for item in scenario_scores)
            )
            if scenario_scores
            else 0.0,
            "round_robin_operational_carbon_g_mean": float(
                statistics.fmean(item.baseline_carbon_g for item in scenario_scores)
            )
            if scenario_scores
            else 0.0,
        }
    )
    artifacts = {
        "scenario_scores": [item.as_dict() for item in scenario_scores],
        "candidate_episodes": candidate_rows,
        "evaluation_provenance": evaluation_provenance(public),
        "scoring_note": (
            "combined_score is a benchmark-normalized adaptation of Carbon-SLO's "
            "same-load operational-carbon savings versus RoundRobin. The score "
            "formula is 100 * (C_RR - C_CAND) / C_RR; the paper reports the "
            "savings comparison but does not define this scalar benchmark score "
            "verbatim. TTFT/TPOT misses are request-level diagnostics; protocol "
            "and drain-deadline failures invalidate a scenario."
        ),
    }
    return metrics, artifacts
