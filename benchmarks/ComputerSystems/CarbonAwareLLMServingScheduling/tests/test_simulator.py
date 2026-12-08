"""Deterministic simulator accounting and SLO tests."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Any

TEST_ROOT = Path(__file__).resolve().parent
TASK_ROOT = TEST_ROOT.parent
VERIFICATION_DIR = TASK_ROOT / "verification"
if str(VERIFICATION_DIR) not in sys.path:
    sys.path.insert(0, str(VERIFICATION_DIR))
if str(TEST_ROOT) not in sys.path:
    sys.path.insert(0, str(TEST_ROOT))

from simulator import LLMServingSimulator, run_episode  # noqa: E402
from support import FirstRegionPolicy, synthetic_config, synthetic_fixture, synthetic_scenario  # noqa: E402


class ReleaseAtPolicy:
    def __init__(self, release_at_s: float) -> None:
        self.release_at_s = release_at_s

    def decide_actions(self, observation: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {
                "request_id": str(request["request_id"]),
                "region": "clean_region",
                "release_at_s": self.release_at_s,
            }
            for request in observation["requests"]
        ]


class SimulatorTests(unittest.TestCase):
    def test_fixed_seed_replay_is_deterministic(self) -> None:
        config = synthetic_config()
        scenario = synthetic_scenario()
        fixture = synthetic_fixture()
        first = run_episode(FirstRegionPolicy(), scenario, config=config, fixture=fixture)
        second = run_episode(FirstRegionPolicy(), scenario, config=config, fixture=fixture)
        self.assertEqual(first.as_dict(), second.as_dict())

    def test_energy_and_pue_accounting(self) -> None:
        config = synthetic_config(pue=1.5)
        scenario = synthetic_scenario()
        fixture = synthetic_fixture([[0.0, 16, 4]])
        sim = LLMServingSimulator(config, scenario, fixture)
        result = sim.run(FirstRegionPolicy())
        region = result.per_region["clean_region"]
        direct_grid_kwh = (result.active_energy_kwh + result.idle_energy_kwh) * 1.5
        self.assertAlmostEqual(result.grid_energy_kwh, direct_grid_kwh, places=9)
        expected_carbon = sum(
            (
                state.active_energy_j + state.idle_energy_j
            )
            * 1.5
            / 3.6e6
            * sim.carbon.true_ci(rid, 0.0)
            for rid, state in sim.regions.items()
        )
        self.assertGreater(result.operational_carbon_g, 0.0)
        self.assertGreater(region["idle_energy_kwh"], 0.0)
        self.assertAlmostEqual(result.operational_carbon_g, expected_carbon, delta=0.2)

    def test_drain_deadline_marks_incomplete_run_invalid(self) -> None:
        config = synthetic_config()
        scenario = synthetic_scenario(gpus=1, batch_limit=1, kv_tokens_per_gpu=32768)
        scenario["drain_s"] = 0.1
        fixture = synthetic_fixture([[0.0, 256, 256]])
        result = run_episode(FirstRegionPolicy(), scenario, config=config, fixture=fixture)
        self.assertFalse(result.valid)
        self.assertIn("drain deadline", result.failure_reason)

    def test_ttft_slo_violation_is_reported_not_invalid(self) -> None:
        config = synthetic_config()
        config["episode"]["ttft_slo_ms"] = 1.0
        scenario = synthetic_scenario()
        fixture = synthetic_fixture([[0.0, 16, 4]])
        result = run_episode(FirstRegionPolicy(), scenario, config=config, fixture=fixture)
        self.assertTrue(result.valid, result.failure_reason)
        self.assertEqual(result.ttft_slo_violation_fraction, 1.0)
        self.assertGreater(result.ttft_p50_ms, 0.0)
        self.assertGreaterEqual(result.ttft_p99_ms, result.ttft_p90_ms)
        self.assertGreaterEqual(result.ttft_p90_ms, result.ttft_p50_ms)

    def test_tpot_slo_violation_is_reported_not_invalid(self) -> None:
        config = synthetic_config()
        config["episode"]["tpot_slo_ms"] = 1.0
        scenario = synthetic_scenario()
        fixture = synthetic_fixture([[0.0, 16, 8]])
        result = run_episode(FirstRegionPolicy(), scenario, config=config, fixture=fixture)
        self.assertTrue(result.valid, result.failure_reason)
        self.assertEqual(result.tpot_slo_violation_fraction, 1.0)

    def test_either_slo_fraction_uses_request_id_union(self) -> None:
        config = synthetic_config()
        config["episode"]["ttft_slo_ms"] = 1.0
        config["episode"]["tpot_slo_ms"] = 1.0
        scenario = synthetic_scenario()
        fixture = synthetic_fixture([[0.0, 16, 8], [0.5, 32, 8]])
        result = run_episode(FirstRegionPolicy(), scenario, config=config, fixture=fixture)
        self.assertTrue(result.valid, result.failure_reason)
        self.assertEqual(result.requests_completed, 2)
        self.assertEqual(result.completion_rate, 1.0)
        self.assertEqual(result.ttft_slo_violation_fraction, 1.0)
        self.assertEqual(result.tpot_slo_violation_fraction, 1.0)
        self.assertEqual(result.either_slo_violation_fraction, 1.0)
        self.assertLessEqual(result.either_slo_violation_fraction, 1.0)

    def test_observation_hides_output_lengths_and_future_state(self) -> None:
        config = synthetic_config()
        scenario = synthetic_scenario()
        fixture = synthetic_fixture([[0.0, 16, 99], [2.0, 32, 88]])
        sim = LLMServingSimulator(config, scenario, fixture)
        sim._build_requests(fixture)
        pending = [req for req in sim.requests if req.arrived_at_s == 0.0]
        observation = sim._observation(0.0, pending)
        serialized = str(observation)
        self.assertNotIn("output_tokens", serialized)
        self.assertNotIn("future", serialized)
        self.assertEqual(len(observation["requests"]), len(pending))
        self.assertNotIn("99", observation["requests"][0].values())
        region_keys = set(observation["regions"][0])
        self.assertNotIn("operational_carbon_g", region_keys)
        self.assertNotIn("scenario_id", observation)

    def test_latest_allowed_release_is_admissible(self) -> None:
        config = synthetic_config()
        scenario = synthetic_scenario()
        fixture = synthetic_fixture([[0.0, 16, 4]])
        result = run_episode(
            ReleaseAtPolicy(1.0),
            scenario,
            config=config,
            fixture=fixture,
        )
        self.assertEqual(result.max_wait_violations, 0)
        self.assertGreaterEqual(result.ttft_p99_ms, 1000.0)


if __name__ == "__main__":
    unittest.main()
