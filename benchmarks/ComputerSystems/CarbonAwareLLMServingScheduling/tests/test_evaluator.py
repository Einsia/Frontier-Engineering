"""Evaluator, provenance-aligned metric, and scoring integration tests."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TEST_ROOT = Path(__file__).resolve().parent
TASK_ROOT = TEST_ROOT.parent
VERIFICATION_DIR = TASK_ROOT / "verification"
if str(VERIFICATION_DIR) not in sys.path:
    sys.path.insert(0, str(VERIFICATION_DIR))
if str(TEST_ROOT) not in sys.path:
    sys.path.insert(0, str(TEST_ROOT))

import evaluator  # noqa: E402
from benchmark_core import (  # noqa: E402
    INVALID_SCORE,
    RoundRobinPolicy,
    ScenarioScore,
    aggregate_scores,
    score_scenario,
)
from simulator import EpisodeResult  # noqa: E402
from support import synthetic_config  # noqa: E402


def episode(
    carbon_g: float,
    *,
    valid: bool = True,
    ttft_p99_ms: float = 100.0,
    completion_rate: float = 1.0,
) -> EpisodeResult:
    return EpisodeResult(
        scenario_id="dev_base",
        valid=valid,
        failure_reason="" if valid else "invalid",
        requests_total=10,
        requests_completed=10 if valid else 9,
        completion_rate=completion_rate,
        operational_carbon_g=carbon_g,
        work_attributable_carbon_g=carbon_g,
        grid_energy_kwh=0.0,
        active_energy_kwh=0.0,
        idle_energy_kwh=0.0,
        ttft_p50_ms=50.0,
        ttft_p90_ms=90.0,
        ttft_p99_ms=ttft_p99_ms,
        tpot_p99_ms=20.0,
        ttft_violations=1,
        tpot_violations=1,
        either_slo_violations=2,
        ttft_slo_violation_fraction=0.2,
        tpot_slo_violation_fraction=0.3,
        either_slo_violation_fraction=0.4,
        max_wait_violations=0,
        decision_calls=1,
        actions_received=10,
        mean_ttft_ms=55.0,
        mean_tpot_ms=20.0,
        per_region={},
    )


class EvaluatorTests(unittest.TestCase):
    def test_invalid_candidate_gets_sentinel_score(self) -> None:
        candidate = evaluator._rejected_result("dev_base", "invalid candidate")
        score = score_scenario(
            scenario_id="dev_base",
            candidate=candidate,
            round_robin=episode(100.0),
            config=synthetic_config(),
        )
        self.assertFalse(score.valid)
        self.assertEqual(score.score, INVALID_SCORE)
        self.assertEqual(score.reduction_fraction, 0.0)

    def test_round_robin_scores_zero(self) -> None:
        baseline = episode(100.0)
        score = score_scenario(
            scenario_id="dev_base",
            candidate=baseline,
            round_robin=baseline,
            config=synthetic_config(),
        )
        self.assertTrue(score.valid)
        self.assertEqual(score.score, 0.0)

    def test_sub_microgram_serialization_noise_scores_zero(self) -> None:
        score = score_scenario(
            scenario_id="dev_base",
            candidate=episode(100.0),
            round_robin=episode(100.0000004),
            config=synthetic_config(),
        )
        self.assertEqual(score.score, 0.0)
        self.assertEqual(score.reduction_fraction, 0.0)

    def test_ten_percent_carbon_saving_scores_ten(self) -> None:
        score = score_scenario(
            scenario_id="dev_base",
            candidate=episode(90.0),
            round_robin=episode(100.0),
            config=synthetic_config(),
        )
        self.assertAlmostEqual(score.score, 10.0)
        self.assertAlmostEqual(score.reduction_fraction, 0.10)

    def test_zero_baseline_does_not_divide_by_zero(self) -> None:
        score = score_scenario(
            scenario_id="dev_base",
            candidate=episode(0.0),
            round_robin=episode(0.0),
            config=synthetic_config(),
        )
        self.assertEqual(score.score, 0.0)
        self.assertEqual(score.reduction_fraction, 0.0)

    def test_aggregate_requires_all_scenarios_valid(self) -> None:
        valid = ScenarioScore(
            "a", "dev", 100.0, 80.0, 20.0, True, 0.2,
            1.0, 10.0, 20.0, 30.0, 20.0, 0.0, 0.0, 0.0,
        )
        invalid = ScenarioScore(
            "b", "holdout", 100.0, 0.0, INVALID_SCORE, False, 0.0,
            0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        )
        metrics = aggregate_scores([valid, invalid], config=synthetic_config())
        self.assertEqual(metrics["combined_score"], INVALID_SCORE)
        self.assertEqual(metrics["valid"], 0.0)

    def test_aggregate_uses_mean_savings_when_all_valid(self) -> None:
        scores = [
            ScenarioScore(
                "a", "dev", 100.0, 90.0, 10.0, True, 0.1,
                1.0, 10.0, 20.0, 30.0, 20.0, 0.0, 0.0, 0.0,
            ),
            ScenarioScore(
                "b", "dev", 100.0, 80.0, 20.0, True, 0.2,
                1.0, 10.0, 20.0, 30.0, 20.0, 0.0, 0.0, 0.0,
            ),
        ]
        metrics = aggregate_scores(scores, config=synthetic_config())
        self.assertAlmostEqual(metrics["combined_score"], 15.0)
        self.assertEqual(metrics["valid"], 1.0)

    def test_round_robin_uses_sorted_region_ids(self) -> None:
        observation = {
            "regions": [{"region_id": "us_pjm"}, {"region_id": "br_south"}],
            "requests": [
                {"request_id": "r1", "arrived_at_s": 0.0},
                {"request_id": "r2", "arrived_at_s": 0.0},
            ],
        }
        actions = RoundRobinPolicy().decide_actions(observation)
        self.assertEqual([a["region"] for a in actions], ["br_south", "us_pjm"])

    def test_lowest_carbon_baseline_selects_minimum_and_tiebreaks(self) -> None:
        baseline_path = TASK_ROOT / "baseline" / "lowest_carbon_region.py"
        spec = importlib.util.spec_from_file_location(
            "carbon_lowest_carbon_region_baseline",
            baseline_path,
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        baseline = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(baseline)
        observation = {
            "regions": [
                {
                    "region_id": "us_pjm",
                    "carbon_intensity_g_per_kwh": 120.0,
                },
                {
                    "region_id": "us_miso",
                    "carbon_intensity_g_per_kwh": 40.0,
                },
                {
                    "region_id": "br_south",
                    "carbon_intensity_g_per_kwh": 40.0,
                },
            ],
            "requests": [
                {
                    "request_id": "r1",
                    "arrived_at_s": 1.25,
                },
                {
                    "request_id": "r2",
                    "arrived_at_s": 2.75,
                },
            ],
        }
        baseline.reset_policy()
        actions = baseline.decide_actions(observation)
        self.assertEqual([a["region"] for a in actions], ["br_south", "br_south"])
        self.assertEqual(
            [a["release_at_s"] for a in actions],
            [1.25, 2.75],
        )

    def test_holdout_rows_hide_reference_details(self) -> None:
        row = {
            "scenario_id": "holdout_a",
            "split": "holdout",
            "valid": True,
            "ttft_p50_ms": 10.0,
            "ttft_p90_ms": 20.0,
            "ttft_p99_ms": 120.0,
            "tpot_p99_ms": 20.0,
            "completion_rate": 1.0,
            "ttft_slo_violation_fraction": 0.0,
            "tpot_slo_violation_fraction": 0.0,
            "either_slo_violation_fraction": 0.0,
            "failure_reason": "",
            "operational_carbon_g": 999.0,
            "per_region": {"a": {"operational_carbon_g": 999.0}},
            "scoring": {
                "score": 73.0,
                "baseline_carbon_g": 500.0,
                "candidate_carbon_g": 135.0,
            },
        }
        public = evaluator._public_scenario_row(row, "holdout")
        rendered = json.dumps(public)
        self.assertEqual(public["score"], 73.0)
        self.assertEqual(public["candidate_ttft_p99_ms"], 120.0)
        self.assertNotIn("operational_carbon_g", rendered)
        self.assertNotIn("baseline_carbon_g", rendered)
        self.assertNotIn("candidate_carbon_g", rendered)

    def test_evaluation_artifacts_include_machine_readable_provenance(self) -> None:
        metrics, artifacts = evaluator.evaluate(
            TASK_ROOT / "scripts" / "init.py",
            scenario_ids=["dev_base"],
            unsafe_local=True,
        )
        self.assertEqual(metrics["combined_score"], 0.0)
        contract = artifacts["evaluation_provenance"]
        self.assertEqual(contract["reference_policy"], "round_robin")
        self.assertEqual(contract["repository_revision"], "34428ee4829828ff9c593a7b403f4c337af82a36")
        self.assertIn("adaptation", contract["formula_classification"].lower())
        self.assertFalse(contract["slo_miss_invalidates_scenario"])
        self.assertIn("independent host energy", contract["carbon_accounting"]["excludes"])
        self.assertIn("does not start a GPU", contract["simulator"])
        self.assertEqual(artifacts["worker_isolation"], "unsafe-local")
        note = artifacts["scoring_note"].lower()
        self.assertIn("benchmark-normalized adaptation", note)
        self.assertNotIn("paper's operational-carbon percentage saving", note)

    def test_default_evaluation_fails_closed_before_loading_assets(self) -> None:
        sentinel = RuntimeError("protected asset loader was reached")
        with mock.patch.object(
            evaluator,
            "validate_isolation_backend",
            side_effect=evaluator.IsolationUnavailable("test backend unavailable"),
        ), mock.patch.object(
            evaluator,
            "load_public_config",
            side_effect=sentinel,
        ), mock.patch.object(
            evaluator,
            "load_scenario_ids",
            side_effect=sentinel,
        ), mock.patch.object(
            evaluator,
            "_load_cached_references",
            side_effect=sentinel,
        ), mock.patch.object(
            evaluator,
            "evaluation_provenance",
            side_effect=sentinel,
        ):
            with self.assertRaises(evaluator.IsolationUnavailable):
                evaluator.evaluate(TASK_ROOT / "scripts" / "init.py")

    def test_stale_reference_cache_is_rejected(self) -> None:
        stale_cache = {
            "input_sha256": "cb6fa3720b81ebc9ecdea051bd85ec0ff401dcbbf288c7eda73b91730a98a021",
            "scenarios": {"dev_base": {"round_robin": {"scenario_id": "dev_base"}}},
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "trusted_reference_results.json"
            path.write_text(json.dumps(stale_cache), encoding="utf-8")
            with mock.patch.object(evaluator, "CACHE_PATH", path):
                references, status = evaluator._load_cached_references(["dev_base"])
        self.assertEqual(references, {})
        self.assertEqual(status, "cache_stale")

    def test_starter_is_valid_on_real_dev_base(self) -> None:
        starter_path = TASK_ROOT / "scripts" / "init.py"
        spec = importlib.util.spec_from_file_location("carbon_starter", starter_path)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        starter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(starter)
        starter.reset_policy()
        scenario = evaluator.load_scenario("dev_base")
        candidate = evaluator.run_episode(starter, scenario)
        self.assertTrue(candidate.valid, candidate.failure_reason)
        self.assertEqual(candidate.completion_rate, 1.0)


if __name__ == "__main__":
    unittest.main()
