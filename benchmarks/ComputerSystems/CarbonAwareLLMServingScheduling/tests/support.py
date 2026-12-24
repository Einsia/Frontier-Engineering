"""Shared synthetic fixtures for the carbon-aware scheduler tests."""

from __future__ import annotations

from copy import deepcopy
from typing import Any


def synthetic_config(*, region_count: int = 2, pue: float = 1.5) -> dict[str, Any]:
    ids = ["clean_region", "dirty_region"][:region_count]
    regions = {
        "clean_region": {
            "display_name": "Clean region",
            "mean_ci_g_per_kwh": 50.0,
            "p10_ci_g_per_kwh": 30.0,
            "p90_ci_g_per_kwh": 70.0,
            "pue": pue,
            "phase_hours": 3.0,
        },
        "dirty_region": {
            "display_name": "Dirty region",
            "mean_ci_g_per_kwh": 400.0,
            "p10_ci_g_per_kwh": 330.0,
            "p90_ci_g_per_kwh": 470.0,
            "pue": pue,
            "phase_hours": 15.0,
        },
    }
    rtt_ms = {src: {dst: (2.0 if src == dst else 80.0) for dst in ids} for src in ids}
    return {
        "region_order": ids,
        "regions": {rid: deepcopy(regions[rid]) for rid in ids},
        "rtt_ms": rtt_ms,
        "capacity_profiles": {
            "normal": {
                "gpus": {rid: 1 for rid in ids},
                "batch_limit": 4,
                "kv_tokens_per_gpu": 32768,
            }
        },
        "source_region_weights": {rid: 1.0 for rid in ids},
        "forecast": {
            "sample_interval_s": 300.0,
            "horizon_samples": 13,
            "relative_error_amplitude": 0.12,
        },
        "energy": {
            "idle_w_per_gpu": 72.25358627535056,
            "coefficients": {
                "e0": 4.025327102045092,
                "e0_p": -0.6369436730751885,
                "e0_plo": 0.3486207858286433,
                "e_d": 0.03341914419701777,
                "e_kv": 4.096921025855792e-05,
                "e_att": 5.357408508267394e-07,
                "e_p": 0.024173281697732068,
                "e_pr": 0.0,
            },
            "prefill_plateau_tokens": 128,
        },
        "latency": {
            "ttft": {
                "b0": 14.625316074608383,
                "b1": 0.021500151688564784,
                "b2": 0.044955955723694846,
                "b3": -0.0036523744162194525,
                "b4": 0.03673059463417672,
                "b5": 1.2112012200138356e-06,
                "k1": 192.0,
                "k2": 1024.0,
                "seq_len_max": 14336.0,
                "prefill_tokens_per_step_max": 32768.0,
            },
            "tpot": {
                "c0": 14.591246572443556,
                "c1": 0.06104374451634029,
                "c2": 0.00010092278446353139,
                "c3": 7.146239644561321e-05,
                "c4": 0.0,
                "c5": 1.1586411260977592e-08,
                "bs_max": 512.0,
                "kv_max": 102848.0,
            },
        },
        "episode": {
            "arrival_window_s": 2.0,
            "window_start_s": 0.0,
            "drain_s": 10.0,
            "decision_tick_s": 0.5,
            "decision_interval_s": 0.5,
            "max_wait_s": 1.0,
            "ttft_slo_ms": 3000.0,
            "tpot_slo_ms": 100.0,
            "forecast_horizon_s": 3600.0,
        },
        "worker": {
            "decision_timeout_s": 2.0,
            "handshake_timeout_s": 5.0,
            "episode_timeout_s": 20.0,
            "max_actions_per_call": 4096,
            "max_observation_bytes": 4000000,
            "max_response_bytes": 4000000,
        },
    }


def synthetic_scenario(
    *,
    gpus: int = 1,
    batch_limit: int = 4,
    kv_tokens_per_gpu: int = 32768,
) -> dict[str, Any]:
    return {
        "id": "synthetic",
        "split": "dev",
        "window_index": 0,
        "seed": 7,
        "capacity": {
            "gpus": {"clean_region": gpus, "dirty_region": gpus},
            "batch_limit": batch_limit,
            "kv_tokens_per_gpu": kv_tokens_per_gpu,
        },
        "ci_phase_shift_h": 0.0,
        "ci_amplitude_scale": 1.0,
        "ci_noise_scale": 1.0,
        "load_scale": 1,
    }


def synthetic_fixture(requests: list[list[float]] | None = None) -> dict[str, Any]:
    rows = requests or [[0.0, 16, 4], [0.5, 32, 4]]
    return {
        "provenance": {"warning": "synthetic test fixture"},
        "windows": [{"source_start_s": 0, "source_rows": len(rows), "requests": rows}],
    }


class FirstRegionPolicy:
    """Simple valid policy used by simulator tests."""

    def decide_actions(self, observation: dict[str, Any]) -> list[dict[str, Any]]:
        region = str(observation["regions"][0]["region_id"])
        return [
            {
                "request_id": str(request["request_id"]),
                "region": region,
                "release_at_s": float(request["arrived_at_s"]),
            }
            for request in observation["requests"]
        ]


def simple_observation() -> dict[str, Any]:
    return {
        "time_s": 0.0,
        "max_wait_s": 1.0,
        "regions": [
            {
                "region_id": "clean_region",
                "carbon_intensity_g_per_kwh": 50.0,
                "available_slots": 4,
                "running_requests": 0,
                "queued_requests": 0,
            }
        ],
        "requests": [
            {
                "request_id": "req_1",
                "arrived_at_s": 0.0,
                "latest_release_s": 1.0,
                "input_tokens": 16,
                "source_region": "clean_region",
            }
        ],
    }
