"""Deterministic simulator accounting and SLO tests."""

from __future__ import annotations

import json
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
    @staticmethod
    def _run_tick(
        sim: LLMServingSimulator,
        requests: list[Any],
        now_s: float,
        *,
        region: str = "clean_region",
    ) -> tuple[list[tuple[float, float]], float]:
        pending = list(requests)
        actions = FirstRegionPolicy().decide_actions(sim._observation(now_s, pending))
        sim._apply_actions(
            sim._validate_actions(actions, pending, now_s),
            pending,
        )
        sim._begin_tick()
        sim._move_released(now_s)
        sim._admit(region, now_s)
        sim._progress(region, now_s)
        sim._audit_tick(now_s, sim.tick_s)
        gpu = sim.regions[region].gpus[0]
        return sorted(gpu.busy_intervals_this_tick), gpu.busy_s_this_tick


    def test_request_ids_do_not_expose_window_or_scenario_identity(self) -> None:
        config = synthetic_config()
        fixture = synthetic_fixture([[0.0, 16, 4], [0.5, 32, 4]])
        scenarios = [
            synthetic_scenario(),
            {
                **synthetic_scenario(),
                "id": "different_scenario",
                "window_index": 1,
                "seed": 999,
            },
        ]
        fixtures = [
            fixture,
            {
                **fixture,
                "windows": [
                    fixture["windows"][0],
                    {
                        "source_start_s": 0,
                        "source_rows": 2,
                        "requests": [[0.0, 64, 8], [0.5, 128, 16]],
                    },
                ],
            },
        ]
        all_ids: list[str] = []
        observations: list[dict[str, Any]] = []
        simulators: list[LLMServingSimulator] = []
        for scenario, episode_fixture in zip(scenarios, fixtures):
            sim = LLMServingSimulator(config, scenario, episode_fixture)
            simulators.append(sim)
            observation = sim._observation(
                0.0,
                [request for request in sim.requests if request.arrived_at_s == 0.0],
            )
            observations.append(observation)
            visible_ids = [
                str(request["request_id"])
                for request in observation["requests"]
            ]
            rendered = json.dumps(observation)
            self.assertNotIn('"window_index"', rendered)
            self.assertNotIn('"scenario_id"', rendered)
            self.assertNotIn('"seed"', rendered)
            self.assertNotIn("w00_", rendered)
            self.assertNotIn("w01_", rendered)
            for request_id in visible_ids:
                self.assertRegex(request_id, r"^req_[0-9a-f]{16}$")
                self.assertNotIn("w", request_id)
            all_ids.extend(str(request.request_id) for request in sim.requests)

        first_ids = {request.request_id for request in simulators[0].requests}
        second_ids = {request.request_id for request in simulators[1].requests}
        self.assertEqual(len(all_ids), len(set(all_ids)))
        self.assertTrue(first_ids.isdisjoint(second_ids))

        # Two independent episodes of the same scenario must also produce
        # different ids, so candidates cannot precompute a scenario->id map
        # from the public scenario configuration.
        same_run_a = LLMServingSimulator(config, scenarios[0], fixtures[0])
        same_run_b = LLMServingSimulator(config, scenarios[0], fixtures[0])
        same_a = {request.request_id for request in same_run_a.requests}
        same_b = {request.request_id for request in same_run_b.requests}
        self.assertEqual(len(same_a), len(same_run_a.requests))
        self.assertEqual(len(same_b), len(same_run_b.requests))
        self.assertTrue(same_a.isdisjoint(same_b))
        for observation in observations:
            rendered = json.dumps(observation)
            self.assertNotIn("window_index", rendered)
            self.assertNotIn("scenario_id", rendered)
            self.assertNotIn("seed", rendered)

    def test_valid_request_id_containing_seed_like_digits_is_allowed(self) -> None:
        config = synthetic_config()
        scenario = synthetic_scenario()
        fixture = synthetic_fixture([[0.0, 16, 4]])
        sim = LLMServingSimulator(config, scenario, fixture)
        request = sim.requests[0]
        request.request_id = "req_1001000000000000"
        observation = sim._observation(0.0, [request])
        rendered = json.dumps(observation)
        self.assertIn("req_1001000000000000", rendered)
        self.assertRegex(
            str(observation["requests"][0]["request_id"]),
            r"^req_[0-9a-f]{16}$",
        )
        self.assertNotIn('"window_index"', rendered)
        self.assertNotIn('"scenario_id"', rendered)
        self.assertNotIn('"seed"', rendered)

    def test_request_ids_are_opaque_to_region_selection(self) -> None:
        class IdPrefixPolicy:
            def decide_actions(self, observation: dict[str, Any]) -> list[dict[str, Any]]:
                region = str(observation["regions"][0]["region_id"])
                for request in observation["requests"]:
                    prefix = str(request["request_id"])[:3]
                    if prefix == "w01":
                        region = str(observation["regions"][1]["region_id"])
                return [
                    {
                        "request_id": str(request["request_id"]),
                        "region": region,
                        "release_at_s": float(request["arrived_at_s"]),
                    }
                    for request in observation["requests"]
                ]

        config = synthetic_config()
        config["rtt_ms"] = {
            src: {dst: 2.0 for dst in config["region_order"]}
            for src in config["region_order"]
        }
        scenario = synthetic_scenario()
        fixture = synthetic_fixture([[0.0, 16, 4]])
        first = run_episode(IdPrefixPolicy(), scenario, config=config, fixture=fixture)
        second = run_episode(IdPrefixPolicy(), scenario, config=config, fixture=fixture)
        self.assertTrue(first.valid, first.failure_reason)
        self.assertTrue(second.valid, second.failure_reason)
        self.assertEqual(first.operational_carbon_g, second.operational_carbon_g)

    def test_late_completion_is_invalid_at_exact_deadline(self) -> None:
        config = synthetic_config()
        config["rtt_ms"] = {
            src: {dst: 2.0 for dst in config["region_order"]}
            for src in config["region_order"]
        }
        config["episode"]["decision_tick_s"] = 0.01
        config["episode"]["decision_interval_s"] = 0.01
        scenario = synthetic_scenario(gpus=1, batch_limit=1, kv_tokens_per_gpu=32768)
        scenario["arrival_window_s"] = 2.0
        scenario["drain_s"] = 0.0
        fixture = synthetic_fixture([[0.0, 1, 2]])
        sim = LLMServingSimulator(config, scenario, fixture)
        sim._ttft_ms = lambda total, batch, sum_sq: 100.0
        sim._tpot_ms = lambda batch, total_kv: 2150.0
        result = sim.run(FirstRegionPolicy())
        self.assertFalse(result.valid)
        self.assertIn("drain deadline", result.failure_reason)
        self.assertEqual(result.requests_completed, 0)
        self.assertLessEqual(max((r.completed_at_s or 0.0) for r in sim.requests), 2.0 + 1e-9)

    def test_deadline_exact_completion_is_valid(self) -> None:
        config = synthetic_config()
        config["rtt_ms"] = {
            src: {dst: 2.0 for dst in config["region_order"]}
            for src in config["region_order"]
        }
        config["episode"]["decision_tick_s"] = 0.01
        config["episode"]["decision_interval_s"] = 0.01
        scenario = synthetic_scenario(gpus=1, batch_limit=1, kv_tokens_per_gpu=32768)
        scenario["arrival_window_s"] = 2.0
        scenario["drain_s"] = 0.0
        fixture = synthetic_fixture([[0.0, 1, 2]])
        sim = LLMServingSimulator(config, scenario, fixture)
        sim._ttft_ms = lambda total, batch, sum_sq: 0.0
        # First token at RTT=2 ms; one decode step of 1998 ms completes
        # exactly at the inclusive 2.0 s drain deadline.
        sim._tpot_ms = lambda batch, total_kv: 1998.0
        result = sim.run(FirstRegionPolicy())
        self.assertTrue(result.valid, result.failure_reason)
        self.assertEqual(result.requests_completed, 1)
        self.assertAlmostEqual(sim.requests[0].completed_at_s or 0.0, 2.0, places=9)

    def test_prefill_completion_exactly_at_deadline_is_valid(self) -> None:
        config = synthetic_config()
        config["rtt_ms"] = {
            src: {dst: 0.0 for dst in config["region_order"]}
            for src in config["region_order"]
        }
        config["episode"]["decision_tick_s"] = 0.01
        config["episode"]["decision_interval_s"] = 0.01
        scenario = synthetic_scenario(gpus=1, batch_limit=1, kv_tokens_per_gpu=32768)
        scenario["arrival_window_s"] = 2.0
        scenario["drain_s"] = 0.0
        fixture = synthetic_fixture([[0.0, 1, 1]])
        sim = LLMServingSimulator(config, scenario, fixture)
        sim._ttft_ms = lambda total, batch, sum_sq: 2000.0
        result = sim.run(FirstRegionPolicy())
        self.assertTrue(result.valid, result.failure_reason)
        self.assertEqual(result.requests_completed, 1)
        self.assertEqual(sim.requests[0].phase, "done")
        self.assertAlmostEqual(sim.requests[0].first_token_at_s or 0.0, 2.0, places=9)
        self.assertAlmostEqual(sim.requests[0].completed_at_s or 0.0, 2.0, places=9)

    def test_completion_slightly_before_deadline_is_valid(self) -> None:
        config = synthetic_config()
        config["rtt_ms"] = {
            src: {dst: 2.0 for dst in config["region_order"]}
            for src in config["region_order"]
        }
        config["episode"]["decision_tick_s"] = 0.01
        config["episode"]["decision_interval_s"] = 0.01
        scenario = synthetic_scenario(gpus=1, batch_limit=1, kv_tokens_per_gpu=32768)
        scenario["arrival_window_s"] = 2.0
        scenario["drain_s"] = 0.0
        fixture = synthetic_fixture([[0.0, 1, 2]])
        sim = LLMServingSimulator(config, scenario, fixture)
        sim._ttft_ms = lambda total, batch, sum_sq: 0.0
        # First token at RTT=2 ms; one 1997 ms decode step completes 1 ms
        # before the 2.0 s drain deadline.
        sim._tpot_ms = lambda batch, total_kv: 1997.0
        result = sim.run(FirstRegionPolicy())
        self.assertTrue(result.valid, result.failure_reason)
        self.assertEqual(result.requests_completed, 1)
        self.assertAlmostEqual(sim.requests[0].completed_at_s or 0.0, 1.999, places=9)

    def test_completion_slightly_after_deadline_is_invalid(self) -> None:
        config = synthetic_config()
        config["rtt_ms"] = {
            src: {dst: 2.0 for dst in config["region_order"]}
            for src in config["region_order"]
        }
        config["episode"]["decision_tick_s"] = 0.01
        config["episode"]["decision_interval_s"] = 0.01
        scenario = synthetic_scenario(gpus=1, batch_limit=1, kv_tokens_per_gpu=32768)
        scenario["arrival_window_s"] = 2.0
        scenario["drain_s"] = 0.0
        fixture = synthetic_fixture([[0.0, 1, 2]])
        sim = LLMServingSimulator(config, scenario, fixture)
        sim._ttft_ms = lambda total, batch, sum_sq: 0.0
        # First token at RTT=2 ms; one 1999 ms decode step would complete at
        # 2.001 s. The final tick is clipped at 2.0 s, so it must remain
        # incomplete and the request must never be recorded after the deadline.
        sim._tpot_ms = lambda batch, total_kv: 1999.0
        result = sim.run(FirstRegionPolicy())
        self.assertFalse(result.valid)
        self.assertIn("drain deadline", result.failure_reason)
        self.assertEqual(result.requests_completed, 0)
        self.assertIsNone(sim.requests[0].completed_at_s)
        self.assertEqual(sim.requests[0].generated_tokens, 1)

    def test_final_tick_is_truncated_at_deadline(self) -> None:
        config = synthetic_config()
        config["rtt_ms"] = {
            src: {dst: 2.0 for dst in config["region_order"]}
            for src in config["region_order"]
        }
        config["episode"]["decision_tick_s"] = 0.5
        config["episode"]["decision_interval_s"] = 0.5
        scenario = synthetic_scenario(gpus=1, batch_limit=1, kv_tokens_per_gpu=32768)
        scenario["arrival_window_s"] = 1.0
        scenario["drain_s"] = 0.0
        fixture = synthetic_fixture([[0.0, 1, 4]])
        sim = LLMServingSimulator(config, scenario, fixture)
        sim._ttft_ms = lambda total, batch, sum_sq: 0.0
        sim._tpot_ms = lambda batch, total_kv: 400.0
        result = sim.run(FirstRegionPolicy())
        self.assertFalse(result.valid)
        self.assertGreater(result.grid_energy_kwh, 0.0)
        self.assertLessEqual(result.idle_energy_kwh, 1e-4)
        self.assertLessEqual(sim.requests[0].completed_at_s or 0.0, 1.0 + 1e-9)

    def test_prefill_and_decode_intervals_do_not_overlap_in_a_tick(self) -> None:
        config = synthetic_config()
        config["rtt_ms"] = {src: {dst: 2.0 for dst in config["region_order"]} for src in config["region_order"]}
        config["episode"]["decision_tick_s"] = 0.3
        config["episode"]["decision_interval_s"] = 0.3
        sim = LLMServingSimulator(
            config,
            synthetic_scenario(),
            synthetic_fixture([[0.0, 16, 3], [0.3, 16, 2]]),
        )
        sim._ttft_ms = lambda total, batch, sum_sq: 50.0
        sim._tpot_ms = lambda batch, total_kv: 50.0

        intervals, busy_s = self._run_tick(sim, [sim.requests[0]], 0.0)
        self.assertEqual(len(intervals), 2)
        self.assertAlmostEqual(intervals[0][0], 0.0)
        self.assertAlmostEqual(intervals[0][1], 0.05)
        self.assertAlmostEqual(intervals[1][0], 0.052)
        self.assertAlmostEqual(intervals[1][1], 0.152)
        self.assertAlmostEqual(busy_s, 0.15)

        intervals, busy_s = self._run_tick(sim, [sim.requests[1]], 0.3)
        self.assertEqual(len(intervals), 2)
        self.assertAlmostEqual(intervals[0][0], 0.3)
        self.assertAlmostEqual(intervals[0][1], 0.35)
        self.assertAlmostEqual(intervals[1][0], 0.352)
        self.assertAlmostEqual(intervals[1][1], 0.402)
        self.assertAlmostEqual(busy_s, 0.1)

    def test_decode_start_is_not_delayed_by_rtt_until_tick_end(self) -> None:
        config = synthetic_config()
        config["rtt_ms"] = {src: {dst: 2.0 for dst in config["region_order"]} for src in config["region_order"]}
        config["episode"]["decision_tick_s"] = 0.5
        config["episode"]["decision_interval_s"] = 0.5
        sim = LLMServingSimulator(
            config,
            synthetic_scenario(),
            synthetic_fixture([[0.0, 16, 2]]),
        )
        sim._ttft_ms = lambda total, batch, sum_sq: 50.0
        sim._tpot_ms = lambda batch, total_kv: 50.0
        self._run_tick(sim, [sim.requests[0]], 0.0)
        request = sim.requests[0]
        self.assertEqual(request.phase, "done")
        self.assertAlmostEqual(request.completed_at_s, 0.102, places=9)

    def test_busy_and_idle_partition_every_tick(self) -> None:
        config = synthetic_config()
        config["episode"]["decision_tick_s"] = 0.1
        config["episode"]["decision_interval_s"] = 0.1
        sim = LLMServingSimulator(
            config,
            synthetic_scenario(),
            synthetic_fixture([[0.0, 16, 32], [0.15, 32, 16]]),
        )
        sim._ttft_ms = lambda total, batch, sum_sq: 50.0
        sim._tpot_ms = lambda batch, total_kv: 50.0
        observed: list[tuple[float, list[tuple[float, float]], float]] = []
        original_audit = sim._audit_tick

        def audit(now_s: float, dt_s: float) -> None:
            original_audit(now_s, dt_s)
            for state in sim.regions.values():
                for gpu in state.gpus:
                    observed.append(
                        (
                            now_s,
                            sorted(gpu.busy_intervals_this_tick),
                            gpu.busy_s_this_tick,
                        )
                    )

        sim._audit_tick = audit  # type: ignore[method-assign]
        result = sim.run(FirstRegionPolicy())
        self.assertTrue(result.valid, result.failure_reason)
        self.assertTrue(observed)
        for now_s, intervals, busy_s in observed:
            previous_end = now_s
            for start_s, end_s in intervals:
                self.assertGreaterEqual(start_s, now_s - 1e-9)
                self.assertLessEqual(end_s, now_s + sim.tick_s + 1e-9)
                self.assertLessEqual(previous_end, start_s + 1e-9)
                previous_end = end_s
            self.assertAlmostEqual(
                busy_s,
                sum(end - start for start, end in intervals),
                places=9,
            )
            self.assertLessEqual(busy_s, sim.tick_s + 1e-9)
            self.assertAlmostEqual(
                busy_s + max(0.0, sim.tick_s - busy_s),
                sim.tick_s,
                places=9,
            )

    def test_equivalent_decode_time_is_independent_of_tick_partition(self) -> None:
        fixture = synthetic_fixture([[0.0, 16, 40]])
        observed: list[tuple[Any, float]] = []
        for tick_s in (0.06, 0.1, 0.3):
            config = synthetic_config()
            config["rtt_ms"] = {src: {dst: 2.0 for dst in config["region_order"]} for src in config["region_order"]}
            config["episode"]["decision_tick_s"] = tick_s
            config["episode"]["decision_interval_s"] = tick_s
            sim = LLMServingSimulator(config, synthetic_scenario(), fixture)
            sim._ttft_ms = lambda total, batch, sum_sq: 50.0
            sim._tpot_ms = lambda batch, total_kv: 50.0
            result = sim.run(FirstRegionPolicy())
            self.assertTrue(result.valid, result.failure_reason)
            request = sim.completed[0]
            self.assertEqual(request.generated_tokens, request.output_tokens)
            self.assertAlmostEqual(request.decode_progress, 0.0, places=9)
            observed.append((result, sim.completed[0].completed_at_s))

        first = observed[0][0]
        for result, completed_at_s in observed[1:]:
            self.assertEqual(result.requests_completed, first.requests_completed)
            self.assertAlmostEqual(
                result.active_energy_kwh,
                first.active_energy_kwh,
                delta=2e-9,
            )
            self.assertAlmostEqual(completed_at_s, observed[0][1], places=9)
            self.assertAlmostEqual(result.ttft_p99_ms, first.ttft_p99_ms, places=6)

    def test_fractional_decode_progress_carries_across_ticks(self) -> None:
        config = synthetic_config()
        sim = LLMServingSimulator(
            config,
            synthetic_scenario(),
            synthetic_fixture([[0.0, 16, 8]]),
        )
        sim._ttft_ms = lambda total, batch, sum_sq: 50.0
        sim._tpot_ms = lambda batch, total_kv: 50.0
        request = sim.requests[0]
        request.phase = "decode"
        request.generated_tokens = 1
        request.first_token_at_s = 0.0
        request.decode_progress = 0.0
        gpu = sim.regions["clean_region"].gpus[0]
        gpu.running[request.request_id] = request
        sim._begin_tick()
        for start_s in (0.0, 0.03, 0.06, 0.09):
            sim._record_decode_interval(
                "clean_region",
                gpu,
                [request],
                start_s,
                start_s + 0.03,
            )
        self.assertEqual(request.generated_tokens, 3)
        self.assertAlmostEqual(request.decode_progress, 0.4, places=9)
        sim._record_decode_interval("clean_region", gpu, [request], 0.12, 0.15)
        self.assertEqual(request.generated_tokens, 4)
        self.assertEqual(request.phase, "decode")
        self.assertAlmostEqual(request.decode_progress, 0.0, places=9)

    def test_tick_audit_rejects_overlapping_busy_intervals(self) -> None:
        config = synthetic_config()
        sim = LLMServingSimulator(
            config,
            synthetic_scenario(),
            synthetic_fixture([[0.0, 16, 2]]),
        )
        gpu = sim.regions["clean_region"].gpus[0]
        gpu.busy_intervals_this_tick = [(0.0, 0.3), (0.2, 0.4)]
        with self.assertRaisesRegex(RuntimeError, "overlapping busy intervals"):
            sim._audit_tick(0.0, 0.5)

    def test_fixed_seed_replay_is_deterministic(self) -> None:
        config = synthetic_config()
        scenario = synthetic_scenario()
        fixture = synthetic_fixture()
        first = run_episode(FirstRegionPolicy(), scenario, config=config, fixture=fixture)
        second = run_episode(FirstRegionPolicy(), scenario, config=config, fixture=fixture)
        self.assertEqual(first.as_dict(), second.as_dict())

    def test_randomized_request_ids_do_not_change_the_score(self) -> None:
        config = synthetic_config()
        scenario = synthetic_scenario()
        fixture = synthetic_fixture()
        first_sim = LLMServingSimulator(config, scenario, fixture)
        second_sim = LLMServingSimulator(config, scenario, fixture)
        first_ids = [request.request_id for request in first_sim.requests]
        second_ids = [request.request_id for request in second_sim.requests]
        self.assertTrue(first_ids)
        self.assertNotEqual(first_ids, second_ids)
        self.assertEqual(
            first_sim.run(FirstRegionPolicy()).as_dict(),
            second_sim.run(FirstRegionPolicy()).as_dict(),
        )

    def test_prefill_spanning_ticks_records_each_busy_interval(self) -> None:
        config = synthetic_config()
        config["rtt_ms"] = {
            src: {dst: 2.0 for dst in config["region_order"]}
            for src in config["region_order"]
        }
        config["episode"]["decision_tick_s"] = 0.1
        config["episode"]["decision_interval_s"] = 0.1
        sim = LLMServingSimulator(
            config,
            synthetic_scenario(),
            synthetic_fixture([[0.0, 16, 8]]),
        )
        sim._ttft_ms = lambda total, batch, sum_sq: 250.0
        sim._tpot_ms = lambda batch, total_kv: 50.0

        observed: list[tuple[float, list[tuple[float, float]], float]] = []
        original_audit = sim._audit_tick

        def audit(now_s: float, dt_s: float) -> None:
            original_audit(now_s, dt_s)
            gpu = sim.regions["clean_region"].gpus[0]
            observed.append(
                (now_s, sorted(gpu.busy_intervals_this_tick), gpu.busy_s_this_tick)
            )

        sim._audit_tick = audit  # type: ignore[method-assign]
        result = sim.run(FirstRegionPolicy())

        self.assertTrue(result.valid, result.failure_reason)
        prefill_busy = 0.0
        for now_s, intervals, busy_s in observed:
            self.assertLessEqual(busy_s, sim.tick_s + 1e-9)
            previous_end = now_s
            for start_s, end_s in intervals:
                self.assertGreaterEqual(start_s, now_s - 1e-9)
                self.assertLessEqual(end_s, now_s + sim.tick_s + 1e-9)
                self.assertGreaterEqual(start_s, previous_end - 1e-9)
                previous_end = end_s
            if now_s < 0.25 - 1e-9:
                prefill_busy += min(
                    sim.tick_s,
                    max(0.0, min(now_s + sim.tick_s, 0.25) - max(now_s, 0.0)),
                )
        self.assertAlmostEqual(prefill_busy, 0.25, places=9)
        self.assertGreaterEqual(
            next(busy_s for now_s, _, busy_s in observed if now_s == 0.1),
            0.099999,
        )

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
