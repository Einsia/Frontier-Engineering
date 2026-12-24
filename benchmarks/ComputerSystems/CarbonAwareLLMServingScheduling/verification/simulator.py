"""Deterministic simulator for carbon-aware LLM request scheduling.

The simulator is intentionally CPU-only and dependency-free.  A policy sees
only a sanitized observation: request input lengths, regional load, current
carbon intensity and a noisy short-term forecast.  It does not see output
lengths, latent scenario parameters, true future carbon intensity or other
requests that have not arrived yet.

All physical energy values are per-GPU engine-step estimates from Carbon-SLO's
public analytical fit artifacts for Llama-3.1-8B at TP=1.  PUE, carbon-intensity
tapes, RTT and capacity profiles are explicitly synthetic scenario assumptions;
they are not observations of a named production datacenter.
"""

from __future__ import annotations

import hashlib
import heapq
import json
import math
import secrets
import statistics
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

BENCHMARK_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = BENCHMARK_ROOT / "references" / "config.json"
FIXTURE_PATH = BENCHMARK_ROOT / "references" / "workload_fixtures.json"
SCENARIO_PATH = Path(__file__).resolve().with_name("scenario_config.json")
EPS = 1e-9


class CandidateRejected(Exception):
    """The candidate produced an action the scorer refuses to score."""


@dataclass
class RequestState:
    request_id: str
    sequence: int
    arrived_at_s: float
    latest_release_s: float
    input_tokens: int
    output_tokens: int
    source_region: str
    assigned: bool = False
    region: str | None = None
    release_at_s: float | None = None
    phase: str = "pending"  # pending, waiting, prefill, decode, done
    generated_tokens: int = 0
    decode_progress: float = 0.0
    first_token_at_s: float | None = None
    completed_at_s: float | None = None
    kv_reserved_tokens: int = 0
    gpu_id: int | None = None
    prefill_started_at_s: float | None = None
    prefill_completed_at_s: float | None = None
    decode_started_at_s: float | None = None
    decode_accumulated_s: float = 0.0
    last_step_at_s: float = 0.0


@dataclass
class GPUState:
    gpu_id: int
    running: dict[str, RequestState] = field(default_factory=dict)
    kv_reserved_tokens: int = 0
    active_energy_j: float = 0.0
    idle_energy_j: float = 0.0
    prefill_energy_j: float = 0.0
    decode_energy_j: float = 0.0
    operational_carbon_g: float = 0.0
    work_carbon_g: float = 0.0
    prefill_until_s: float = 0.0
    last_phase: str = "idle"
    busy_s_this_tick: float = 0.0
    busy_intervals_this_tick: list[tuple[float, float]] = field(default_factory=list)

    @property
    def decoding(self) -> list[RequestState]:
        return [r for r in self.running.values() if r.phase == "decode"]

    @property
    def busy(self) -> bool:
        return bool(self.running) or self.prefill_until_s > EPS


@dataclass
class RegionState:
    region_id: str
    gpus: list[GPUState] = field(default_factory=list)
    queue: list[RequestState] = field(default_factory=list)
    release_heap: list[tuple[float, int, RequestState]] = field(default_factory=list)
    active_energy_j: float = 0.0
    idle_energy_j: float = 0.0
    prefill_energy_j: float = 0.0
    decode_energy_j: float = 0.0
    operational_carbon_g: float = 0.0
    work_carbon_g: float = 0.0

    @property
    def running(self) -> dict[str, RequestState]:
        out: dict[str, RequestState] = {}
        for gpu in self.gpus:
            out.update(gpu.running)
        return out

    @property
    def kv_reserved_tokens(self) -> int:
        return sum(gpu.kv_reserved_tokens for gpu in self.gpus)


@dataclass
class EpisodeResult:
    scenario_id: str
    valid: bool
    failure_reason: str
    requests_total: int
    requests_completed: int
    completion_rate: float
    operational_carbon_g: float
    work_attributable_carbon_g: float
    grid_energy_kwh: float
    active_energy_kwh: float
    idle_energy_kwh: float
    ttft_p50_ms: float
    ttft_p90_ms: float
    ttft_p99_ms: float
    tpot_p99_ms: float
    ttft_violations: int
    tpot_violations: int
    either_slo_violations: int
    ttft_slo_violation_fraction: float
    tpot_slo_violation_fraction: float
    either_slo_violation_fraction: float
    max_wait_violations: int
    decision_calls: int
    actions_received: int
    mean_ttft_ms: float
    mean_tpot_ms: float
    per_region: dict[str, dict[str, float]]

    def as_dict(self) -> dict[str, Any]:
        return {
            "scenario_id": self.scenario_id,
            "valid": bool(self.valid),
            "failure_reason": self.failure_reason,
            "requests_total": self.requests_total,
            "requests_completed": self.requests_completed,
            "completion_rate": round(self.completion_rate, 9),
            "operational_carbon_g": round(self.operational_carbon_g, 6),
            "work_attributable_carbon_g": round(self.work_attributable_carbon_g, 6),
            "grid_energy_kwh": round(self.grid_energy_kwh, 9),
            "active_energy_kwh": round(self.active_energy_kwh, 9),
            "idle_energy_kwh": round(self.idle_energy_kwh, 9),
            "ttft_p50_ms": round(self.ttft_p50_ms, 6),
            "ttft_p90_ms": round(self.ttft_p90_ms, 6),
            "ttft_p99_ms": round(self.ttft_p99_ms, 6),
            "tpot_p99_ms": round(self.tpot_p99_ms, 6),
            "ttft_violations": self.ttft_violations,
            "tpot_violations": self.tpot_violations,
            "either_slo_violations": self.either_slo_violations,
            "ttft_slo_violation_fraction": round(self.ttft_slo_violation_fraction, 9),
            "tpot_slo_violation_fraction": round(self.tpot_slo_violation_fraction, 9),
            "either_slo_violation_fraction": round(self.either_slo_violation_fraction, 9),
            "max_wait_violations": self.max_wait_violations,
            "decision_calls": self.decision_calls,
            "actions_received": self.actions_received,
            "mean_ttft_ms": round(self.mean_ttft_ms, 6),
            "mean_tpot_ms": round(self.mean_tpot_ms, 6),
            "per_region": self.per_region,
        }

def load_public_config() -> dict[str, Any]:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def load_fixture() -> dict[str, Any]:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def load_scenario_ids() -> list[str]:
    data = json.loads(SCENARIO_PATH.read_text(encoding="utf-8"))
    return [str(item["id"]) for item in data["scenarios"]]


def load_scenario(scenario_id: str, *, public_config: dict[str, Any] | None = None) -> dict[str, Any]:
    public = public_config or load_public_config()
    data = json.loads(SCENARIO_PATH.read_text(encoding="utf-8"))
    for item in data["scenarios"]:
        if item["id"] == scenario_id:
            scenario = dict(item)
            scenario["capacity"] = dict(public["capacity_profiles"][scenario["capacity_profile"]])
            return scenario
    raise KeyError(f"unknown scenario id: {scenario_id}")


def _stable_unit(*parts: Any) -> float:
    raw = "|".join(str(p) for p in parts).encode("utf-8")
    digest = hashlib.sha256(raw).digest()
    return int.from_bytes(digest[:8], "big") / float(2**64)


def _percentile(values: Iterable[float], q: float) -> float:
    ordered = sorted(float(v) for v in values)
    if not ordered:
        return 0.0
    if len(ordered) == 1:
        return ordered[0]
    q = min(1.0, max(0.0, q))
    pos = q * (len(ordered) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(ordered) - 1)
    frac = pos - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


class CarbonTape:
    """Synthetic regional carbon-intensity tape with a noisy forecast channel."""

    def __init__(self, config: dict[str, Any], scenario: dict[str, Any]):
        self.config = config
        self.scenario = scenario
        self.region_order = list(config["region_order"])
        self.forecast_cfg = config.get("forecast", {})

    def true_ci(self, region: str, t_s: float) -> float:
        info = self.config["regions"][region]
        mean = float(info["mean_ci_g_per_kwh"])
        p10 = float(info["p10_ci_g_per_kwh"])
        p90 = float(info["p90_ci_g_per_kwh"])
        phase_h = float(info["phase_hours"]) + float(self.scenario["ci_phase_shift_h"])
        amp = 0.5 * (p90 - p10) * float(self.scenario["ci_amplitude_scale"])
        theta = 2.0 * math.pi * (t_s / 86400.0 + phase_h / 24.0)
        shape = math.sin(theta) + 0.18 * math.sin(2.0 * theta + 0.7)
        noise_amp = 0.025 * mean * float(self.scenario["ci_noise_scale"])
        noise = noise_amp * math.sin(
            2.0 * math.pi * t_s / 2323.0
            + 2.0 * math.pi * _stable_unit(self.scenario["seed"], region)
        )
        return max(1.0, mean + amp * shape + noise)

    def forecast(self, region: str, t_s: float) -> list[float]:
        interval = float(self.forecast_cfg.get("sample_interval_s", 300.0))
        count = int(self.forecast_cfg.get("horizon_samples", 13))
        rel_amp = float(self.forecast_cfg.get("relative_error_amplitude", 0.12))
        values: list[float] = []
        for k in range(count):
            tau = t_s + k * interval
            truth = self.true_ci(region, tau)
            phase = 2.0 * math.pi * (
                0.73 * (tau / 3600.0)
                + 0.19 * k
                + _stable_unit(self.scenario["seed"], region, int(tau // interval))
            )
            error = rel_amp * float(self.scenario["ci_noise_scale"]) * math.sin(phase)
            values.append(max(1.0, truth * (1.0 + error)))
        return values


class LLMServingSimulator:
    def __init__(self, config: dict[str, Any], scenario: dict[str, Any], fixture: dict[str, Any]):
        self.config = config
        self.scenario = scenario
        self.fixture = fixture
        self._request_id_salt = secrets.token_bytes(16)
        self.region_order = list(config["region_order"])
        self.region_cfg = config["regions"]
        self.capacity = scenario["capacity"]
        self.episode_cfg = config["episode"]
        self.energy_cfg = config["energy"]
        self.latency_cfg = config["latency"]
        self.tick_s = float(self.episode_cfg["decision_tick_s"])
        self.max_wait_s = float(self.episode_cfg["max_wait_s"])
        self.ttft_slo_ms = float(self.episode_cfg["ttft_slo_ms"])
        self.tpot_slo_ms = float(self.episode_cfg["tpot_slo_ms"])
        self.arrival_window_s = float(
            scenario.get("arrival_window_s", self.episode_cfg["arrival_window_s"])
        )
        configured_start = scenario.get("window_start_s", self.episode_cfg.get("window_start_s"))
        self.window_start_s = (
            float(configured_start) if configured_start is not None else self._densest_slice_start()
        )
        self.drain_s = float(scenario.get("drain_s", self.episode_cfg["drain_s"]))
        self.carbon = CarbonTape(config, scenario)
        self.regions = {
            rid: RegionState(
                rid,
                gpus=[
                    GPUState(gpu_id=i)
                    for i in range(int(self.capacity["gpus"][rid]))
                ],
            )
            for rid in self.region_order
        }
        self.requests: list[RequestState] = []
        self.assigned_ids: set[str] = set()
        self.completed: list[RequestState] = []
        self.extrapolation_warnings: set[str] = set()
        self.decision_calls = 0
        self.actions_received = 0
        self._build_requests(fixture)

    def _densest_slice_start(self) -> float:
        """Pick the densest deterministic 30-minute slice from the source window."""

        window = self.fixture["windows"][int(self.scenario["window_index"])]
        arrivals = sorted(float(row[0]) for row in window["requests"])
        width = self.arrival_window_s
        best_start = 0.0
        best_count = -1
        for arrival in arrivals:
            start = min(max(0.0, arrival), 14400.0 - width)
            count = sum(1 for t in arrivals if start - EPS <= t < start + width - EPS)
            if count > best_count + EPS or (count == best_count and start < best_start):
                best_start, best_count = round(start, 6), count
        return best_start

    def _source_region(self, idx: int) -> str:
        weights = self.config.get("source_region_weights", {})
        total = sum(float(weights.get(rid, 1.0)) for rid in self.region_order)
        needle = _stable_unit(self.scenario["seed"], "source", idx) * total
        acc = 0.0
        for rid in self.region_order:
            acc += float(weights.get(rid, 1.0))
            if needle <= acc + EPS:
                return rid
        return self.region_order[-1]

    def _build_requests(self, fixture: dict[str, Any]) -> None:
        window = fixture["windows"][int(self.scenario["window_index"])]
        copies = int(self.scenario["load_scale"])
        # Request ids use a fresh random salt plus a monotonic internal
        # sequence number. They expose no window/scenario/split/seed/
        # source-row/copy identity and cannot be mapped back to the public
        # scenario_config.json before or during evaluation.
        sequence = 0
        window_end_s = self.window_start_s + self.arrival_window_s
        for source_idx, row in enumerate(window["requests"]):
            source_arrived, input_tokens, output_tokens = float(row[0]), int(row[1]), int(row[2])
            if source_arrived < self.window_start_s - EPS or source_arrived >= window_end_s - EPS:
                continue
            arrived = round(source_arrived - self.window_start_s, 6)
            for copy_idx in range(copies):
                request_digest = hashlib.sha256(
                    self._request_id_salt + f"|{sequence}".encode("utf-8")
                ).hexdigest()[:16]
                req = RequestState(
                    request_id=f"req_{request_digest}",
                    sequence=sequence,
                    arrived_at_s=arrived,
                    latest_release_s=round(arrived + self.max_wait_s, 6),
                    input_tokens=max(1, input_tokens),
                    output_tokens=max(1, output_tokens),
                    source_region=self._source_region(source_idx * copies + copy_idx),
                )
                self.requests.append(req)
                sequence += 1
        # Do not sort by the opaque id: request ids must never become an
        # implicit ordering signal. The internal sequence number preserves the
        # deterministic arrival/source order while ids stay opaque.
        self.requests.sort(key=lambda r: (r.arrived_at_s, r.sequence))

    def _region_slots(self, region: str) -> int:
        return int(self.capacity["gpus"][region]) * int(self.capacity["batch_limit"])

    def _region_kv_capacity(self, region: str) -> int:
        return int(self.capacity["gpus"][region]) * int(self.capacity["kv_tokens_per_gpu"])

    @property
    def prefill_tokens_per_gpu(self) -> int:
        envelope = float(
            self.latency_cfg["ttft"].get(
                "prefill_tokens_per_step_max",
                float(self.capacity.get("prefill_tokens_per_gpu", 4096)),
            )
        )
        configured = float(self.capacity.get("prefill_tokens_per_gpu", 4096))
        return max(1, int(min(envelope, configured)))

    def _observation(self, now_s: float, pending: list[RequestState]) -> dict[str, Any]:
        regions = []
        for rid in self.region_order:
            state = self.regions[rid]
            slots = self._region_slots(rid)
            kv_cap = self._region_kv_capacity(rid)
            gpu_states = state.gpus
            decoding = sum(len(gpu.decoding) for gpu in gpu_states)
            prefilling = sum(1 for gpu in gpu_states if gpu.prefill_until_s > now_s + EPS)
            regions.append(
                {
                    "region_id": rid,
                    "display_name": self.region_cfg[rid]["display_name"],
                    "gpus": int(self.capacity["gpus"][rid]),
                    "carbon_intensity_g_per_kwh": round(self.carbon.true_ci(rid, now_s), 6),
                    "carbon_forecast_g_per_kwh": [
                        round(v, 6) for v in self.carbon.forecast(rid, now_s)
                    ],
                    "forecast_interval_s": float(
                        self.config.get("forecast", {}).get("sample_interval_s", 300.0)
                    ),
                    "running_requests": sum(len(gpu.running) for gpu in gpu_states),
                    "decoding_requests": decoding,
                    "prefilling_requests": prefilling,
                    "queued_requests": len(state.queue),
                    "available_slots": max(
                        0,
                        slots - sum(len(gpu.running) for gpu in gpu_states),
                    ),
                    "max_concurrent_requests_per_gpu": int(self.capacity["batch_limit"]),
                    "prefill_tokens_per_gpu": self.prefill_tokens_per_gpu,
                    "kv_used_tokens": state.kv_reserved_tokens,
                    "kv_capacity_tokens": kv_cap,
                    "rtt_ms_to_region": {
                        src: float(self.config["rtt_ms"][src][rid]) for src in self.region_order
                    },
                }
            )
        return {
            "time_s": round(now_s, 6),
            "max_wait_s": self.max_wait_s,
            "regions": regions,
            "requests": [
                {
                    "request_id": req.request_id,
                    "arrived_at_s": req.arrived_at_s,
                    "latest_release_s": req.latest_release_s,
                    "input_tokens": req.input_tokens,
                    "source_region": req.source_region,
                }
                for req in pending
            ],
        }

    def _validate_actions(self, actions: Any, pending: list[RequestState], now_s: float) -> dict[str, tuple[str, float]]:
        if not isinstance(actions, list):
            raise CandidateRejected("decide_actions must return a list of action objects")
        if len(actions) != len(pending):
            raise CandidateRejected(
                f"expected exactly one action per observed request ({len(pending)}), got {len(actions)}"
            )
        expected = {req.request_id: req for req in pending}
        parsed: dict[str, tuple[str, float]] = {}
        for raw in actions:
            if not isinstance(raw, dict):
                raise CandidateRejected("each action must be a JSON object")
            if set(raw) != {"request_id", "region", "release_at_s"}:
                raise CandidateRejected(
                    "each action must contain exactly request_id, region and release_at_s"
                )
            request_id = raw["request_id"]
            region = raw["region"]
            release = raw["release_at_s"]
            if not isinstance(request_id, str) or request_id not in expected:
                raise CandidateRejected(f"unknown request_id in action: {request_id!r}")
            if request_id in parsed:
                raise CandidateRejected(f"duplicate action for request {request_id}")
            if not isinstance(region, str) or region not in self.regions:
                raise CandidateRejected(f"invalid region for request {request_id}: {region!r}")
            if isinstance(release, bool) or not isinstance(release, (int, float)):
                raise CandidateRejected(f"release_at_s must be numeric for request {request_id}")
            release_f = float(release)
            if not math.isfinite(release_f):
                raise CandidateRejected(f"release_at_s must be finite for request {request_id}")
            req = expected[request_id]
            if release_f < req.arrived_at_s - EPS:
                raise CandidateRejected(
                    f"release_at_s {release_f} is before arrival {req.arrived_at_s} for {request_id}"
                )
            if release_f > req.latest_release_s + EPS:
                raise CandidateRejected(
                    f"release_at_s {release_f} exceeds max_wait for {request_id} "
                    f"(latest {req.latest_release_s})"
                )
            if release_f > now_s + self.max_wait_s + EPS:
                raise CandidateRejected(
                    f"release_at_s {release_f} would schedule {request_id} "
                    f"more than {self.max_wait_s:.3f}s beyond the decision time"
                )
            parsed[request_id] = (region, release_f)
        missing = set(expected) - set(parsed)
        if missing:
            raise CandidateRejected(f"missing actions for {len(missing)} observed requests")
        return parsed

    def _apply_actions(self, parsed: dict[str, tuple[str, float]], pending: list[RequestState]) -> None:
        for req in pending:
            region, release = parsed[req.request_id]
            req.assigned = True
            req.region = region
            req.release_at_s = release
            req.phase = "waiting"
            self.assigned_ids.add(req.request_id)
            heapq.heappush(self.regions[region].release_heap, (release, req.sequence, req))
        self.actions_received += len(parsed)

    def _ttft_ms(self, total_tokens: int, batch: int, sum_sq: float) -> float:
        p = self.latency_cfg["ttft"]
        n = max(0, total_tokens)
        b = max(1, batch)
        value = (
            float(p["b0"])
            + float(p["b1"]) * n
            + float(p["b2"]) * max(0.0, n - float(p["k1"]))
            + float(p["b3"]) * max(0.0, n - float(p["k2"]))
            + float(p["b4"]) * b
            + float(p["b5"]) * sum_sq
        )
        return max(1.0, value)

    def _tpot_ms(self, batch: int, total_kv: int) -> float:
        p = self.latency_cfg["tpot"]
        bs = max(1, int(batch))
        kv = max(0, int(total_kv))
        value = (
            float(p["c0"])
            + float(p["c1"]) * bs
            + float(p["c2"]) * kv
            + float(p["c3"]) * bs * bs
            + float(p["c4"]) * (kv / bs)
            + float(p["c5"]) * bs * kv
        )
        return max(1.0, value)

    def _prefill_energy_j(self, total_tokens: float, n_requests: float) -> float:
        cfg = self.energy_cfg
        coeff = cfg["coefficients"]
        if total_tokens <= 0 or n_requests <= 0:
            return 0.0
        value = (
            float(coeff["e0"])
            + float(coeff["e0_p"])
            + float(coeff["e_p"]) * total_tokens
            + float(coeff["e_att"]) * (total_tokens * total_tokens / n_requests)
        )
        if total_tokens < float(cfg["prefill_plateau_tokens"]):
            value += float(coeff["e0_plo"])
        return max(0.0, value)

    def _add_carbon(self, region: str, energy_j: float, now_s: float, *, work: bool) -> None:
        pue = float(self.region_cfg[region]["pue"])
        grid_j = max(0.0, energy_j) * pue
        carbon_g = grid_j / 3.6e6 * self.carbon.true_ci(region, now_s)
        self.regions[region].operational_carbon_g += carbon_g
        if work:
            self.regions[region].work_carbon_g += carbon_g

    def _move_released(self, now_s: float) -> None:
        for region in self.region_order:
            state = self.regions[region]
            while state.release_heap and state.release_heap[0][0] <= now_s + EPS:
                _, _, req = heapq.heappop(state.release_heap)
                if req.phase == "waiting":
                    req.phase = "queued"
                    state.queue.append(req)

    def _admit(self, region: str, now_s: float) -> None:
        state = self.regions[region]
        batch_limit = int(self.capacity["batch_limit"])
        kv_per_gpu = int(self.capacity["kv_tokens_per_gpu"])
        attempts = min(
            len(state.queue),
            max(64, batch_limit * max(1, len(state.gpus))),
        )
        if attempts <= 0:
            return
        requests = state.queue[:attempts]
        del state.queue[:attempts]
        deferred: list[RequestState] = []

        while requests:
            chosen: tuple[GPUState, RequestState] | None = None
            for req in requests:
                best: GPUState | None = None
                for gpu in state.gpus:
                    if len(gpu.running) >= batch_limit:
                        continue
                    needed = req.input_tokens + req.output_tokens
                    if gpu.kv_reserved_tokens + needed > kv_per_gpu:
                        continue
                    if best is None or (
                        len(gpu.running),
                        gpu.kv_reserved_tokens,
                        gpu.gpu_id,
                    ) < (
                        len(best.running),
                        best.kv_reserved_tokens,
                        best.gpu_id,
                    ):
                        best = gpu
                if best is not None:
                    chosen = (best, req)
                    break
            if chosen is None:
                deferred.extend(requests)
                break

            gpu, req = chosen
            requests.remove(req)
            req.gpu_id = gpu.gpu_id
            req.phase = "prefill"
            req.kv_reserved_tokens = req.input_tokens + req.output_tokens
            gpu.kv_reserved_tokens += req.kv_reserved_tokens
            gpu.running[req.request_id] = req
            req.decode_progress = 0.0
            req.generated_tokens = 0

        state.queue[:0] = deferred

    def _start_prefill_batch(self, region: str, gpu: GPUState, now_s: float) -> None:
        if gpu.prefill_until_s > now_s + EPS:
            return
        waiting = [
            req
            for req in gpu.running.values()
            if (
                req.phase == "prefill"
                and req.prefill_completed_at_s is None
            )
        ]
        if not waiting:
            return

        batch: list[RequestState] = []
        total_tokens = 0
        token_budget = self.prefill_tokens_per_gpu
        for req in waiting:
            if batch and total_tokens + req.input_tokens > token_budget:
                break
            batch.append(req)
            total_tokens += req.input_tokens
            if total_tokens >= token_budget:
                break
        if not batch:
            return

        sum_sq = sum(float(req.input_tokens) ** 2 for req in batch)
        prefill_ms = self._ttft_ms(total_tokens, len(batch), sum_sq)
        duration_s = prefill_ms / 1000.0
        energy_j = self._prefill_energy_j(total_tokens, len(batch))
        gpu.prefill_until_s = now_s + duration_s
        gpu.last_phase = "prefill"
        gpu.active_energy_j += energy_j
        gpu.prefill_energy_j += energy_j
        self.regions[region].active_energy_j += energy_j
        self.regions[region].prefill_energy_j += energy_j
        self._add_carbon(region, energy_j, now_s, work=True)

        max_total = float(
            self.latency_cfg["ttft"].get("prefill_tokens_per_step_max", token_budget)
        )
        if total_tokens > max_total + EPS:
            self.extrapolation_warnings.add("prefill_tokens")
        if max(req.input_tokens for req in batch) > float(
            self.latency_cfg["ttft"].get("seq_len_max", float("inf"))
        ):
            self.extrapolation_warnings.add("prefill_sequence_length")

        rtt_s = max(
            float(self.config["rtt_ms"][req.source_region][region]) / 1000.0
            for req in batch
        )
        first_token_s = now_s + duration_s + rtt_s
        for req in batch:
            req.prefill_started_at_s = now_s
            req.first_token_at_s = first_token_s
            req.prefill_completed_at_s = now_s + duration_s
            req.last_step_at_s = first_token_s

    @staticmethod
    def _decode_context_tokens(req: RequestState) -> int:
        """KV tokens represented by a request during an active decode step."""

        return max(0, req.input_tokens + req.generated_tokens)

    @staticmethod
    def _decode_reserved_tokens(req: RequestState) -> int:
        """KV capacity reserved for a request over its full lifetime."""

        return max(0, req.kv_reserved_tokens)

    @staticmethod
    def _ready_decoding(gpu: GPUState, now_s: float) -> list[RequestState]:
        ready = [
            req
            for req in gpu.decoding
            if req.first_token_at_s is not None
            and req.first_token_at_s <= now_s + EPS
            and req.generated_tokens < req.output_tokens
        ]
        return sorted(ready, key=lambda req: req.sequence)

    def _settle_prefills(self, gpu: GPUState, now_s: float) -> None:
        """Move prefills completed by ``now_s`` into first-token/decode state."""

        for req in gpu.running.values():
            if (
                req.phase == "prefill"
                and req.prefill_completed_at_s is not None
                and req.prefill_completed_at_s <= now_s + EPS
            ):
                req.phase = "decode"
                req.generated_tokens = 1
                req.decode_progress = 0.0
                req.decode_started_at_s = req.first_token_at_s
                req.last_step_at_s = req.first_token_at_s

        for req in list(gpu.decoding):
            if (
                req.output_tokens <= 1
                and req.first_token_at_s is not None
                and req.first_token_at_s <= now_s + EPS
            ):
                self._finish_request(req, req.first_token_at_s)

    def _record_decode_interval(
        self,
        region: str,
        gpu: GPUState,
        batch: list[RequestState],
        start_s: float,
        end_s: float,
    ) -> None:
        """Charge one fixed-batch decode interval at its exact step rate."""

        if end_s <= start_s + EPS or not batch:
            return
        total_kv = sum(self._decode_context_tokens(req) for req in batch)
        step_ms = self._tpot_ms(len(batch), total_kv)
        step_s = step_ms / 1000.0
        active_s = end_s - start_s
        steps = active_s / step_s
        for req in batch:
            req.decode_progress += steps
        coeff = self.energy_cfg["coefficients"]
        step_j = (
            float(coeff["e0"])
            + float(coeff["e_d"]) * len(batch)
            + float(coeff["e_kv"]) * total_kv
        )
        decode_j = max(0.0, step_j) * steps

        gpu.active_energy_j += decode_j
        gpu.decode_energy_j += decode_j
        gpu.last_phase = "decode"
        state = self.regions[region]
        state.active_energy_j += decode_j
        state.decode_energy_j += decode_j
        self._add_carbon(region, decode_j, start_s, work=True)
        self._record_busy_interval(gpu, start_s, end_s)

        if len(batch) > int(self.latency_cfg["tpot"].get("bs_max", len(batch))):
            self.extrapolation_warnings.add("decode_batch_size")
        if total_kv > float(self.latency_cfg["tpot"].get("kv_max", total_kv)):
            self.extrapolation_warnings.add("decode_total_kv")

        for req in batch:
            remaining = max(0, req.output_tokens - req.generated_tokens)
            completed_steps = min(remaining, int(math.floor(req.decode_progress + EPS)))
            req.generated_tokens += completed_steps
            req.decode_progress -= completed_steps
            req.last_step_at_s = end_s
            if req.generated_tokens >= req.output_tokens:
                # ``end_s`` is the earliest completion event for this fixed
                # batch, so it is also the exact token completion timestamp.
                self._finish_request(req, end_s)

    def _progress(self, region: str, now_s: float, dt_s: float | None = None) -> None:
        """Advance one interval using non-overlapping GPU service intervals.

        Prefill, decode and RTT/idle periods are processed as event boundaries.
        Decode cannot run while prefill occupies the GPU. A decode batch keeps
        its step rate only until the next request becomes ready, a request
        completes, or the interval ends; at every such boundary batch size and
        active decode KV are recomputed.
        """

        interval_s = self.tick_s if dt_s is None else max(0.0, float(dt_s))
        if interval_s <= EPS:
            return
        tick_end = now_s + interval_s
        state = self.regions[region]
        for gpu in state.gpus:
            cursor = now_s
            while cursor < tick_end - EPS:
                self._settle_prefills(gpu, cursor)
                self._remove_done(gpu)

                # A prefill launched in an earlier tick still occupies the GPU.
                # Record that service interval before considering decode work.
                if gpu.prefill_until_s > cursor + EPS:
                    prefill_end = min(gpu.prefill_until_s, tick_end)
                    self._record_busy_interval(gpu, cursor, prefill_end)
                    cursor = prefill_end
                    continue

                batch = self._ready_decoding(gpu, cursor)
                if batch:
                    step_ms = self._tpot_ms(
                        len(batch),
                        sum(self._decode_context_tokens(req) for req in batch),
                    )
                    step_s = step_ms / 1000.0
                    next_ready = min(
                        (
                            req.first_token_at_s
                            for req in gpu.decoding
                            if req.first_token_at_s is not None
                            and req.first_token_at_s > cursor + EPS
                        ),
                        default=tick_end,
                    )
                    finish_times = [
                        cursor
                        + max(
                            0.0,
                            (
                                req.output_tokens
                                - req.generated_tokens
                                - req.decode_progress
                            )
                            * step_s,
                        )
                        for req in batch
                    ]
                    boundary = min(tick_end, next_ready, min(finish_times))
                    self._record_decode_interval(
                        region, gpu, batch, cursor, boundary
                    )
                    cursor = boundary
                    self._remove_done(gpu)
                    continue

                waiting = [
                    req
                    for req in gpu.running.values()
                    if req.phase == "prefill" and req.prefill_completed_at_s is None
                ]
                if waiting:
                    self._start_prefill_batch(region, gpu, cursor)
                    if gpu.prefill_until_s > cursor + EPS:
                        prefill_end = min(gpu.prefill_until_s, tick_end)
                        self._record_busy_interval(gpu, cursor, prefill_end)
                        cursor = prefill_end
                        continue

                # Prefill can finish before the first token traverses the
                # network. RTT is GPU-idle time, so wake at the earliest token
                # arrival instead of swallowing the rest of the tick.
                first_ready = min(
                    (
                        req.first_token_at_s
                        for req in gpu.running.values()
                        if req.first_token_at_s is not None
                        and req.first_token_at_s > cursor + EPS
                        and req.generated_tokens < req.output_tokens
                    ),
                    default=None,
                )
                if first_ready is not None and first_ready < tick_end - EPS:
                    cursor = first_ready
                    continue

                # If no decode work is ready, leave the remainder idle. New
                # prefill batches are admitted at the next scheduling boundary.
                cursor = tick_end

            # Completion events exactly at the interval boundary are inclusive.
            # Settle those events without starting any new work beyond tick_end.
            self._settle_prefills(gpu, tick_end)
            self._remove_done(gpu)

    @staticmethod
    def _record_busy_interval(gpu: GPUState, start_s: float, end_s: float) -> None:
        if end_s <= start_s + EPS:
            return
        gpu.busy_intervals_this_tick.append((start_s, end_s))
        gpu.busy_s_this_tick += end_s - start_s

    def _remove_done(self, gpu: GPUState) -> None:
        for req in [req for req in gpu.running.values() if req.phase == "done"]:
            gpu.running.pop(req.request_id, None)
            gpu.kv_reserved_tokens -= req.kv_reserved_tokens

    def _finish_request(self, req: RequestState, completed_at_s: float) -> None:
        if req.phase == "done":
            return
        req.phase = "done"
        req.completed_at_s = completed_at_s
        self.completed.append(req)

    def _audit_tick(self, now_s: float, dt_s: float) -> None:
        """Fail closed if a GPU's claimed intervals do not partition the tick."""

        tick_end = now_s + dt_s
        for state in self.regions.values():
            for gpu in state.gpus:
                intervals = sorted(gpu.busy_intervals_this_tick)
                previous_end = now_s
                for start_s, end_s in intervals:
                    if start_s < now_s - EPS or end_s > tick_end + EPS:
                        raise RuntimeError(
                            f"GPU {gpu.gpu_id} has a busy interval outside the tick"
                        )
                    if start_s < previous_end - EPS:
                        raise RuntimeError(
                            f"GPU {gpu.gpu_id} has overlapping busy intervals"
                        )
                    previous_end = max(previous_end, end_s)
                busy_s = self._busy_union_s(gpu, now_s, tick_end)
                if busy_s < -EPS or busy_s > dt_s + EPS:
                    raise RuntimeError(
                        f"GPU {gpu.gpu_id} busy time {busy_s:.9f}s exceeds tick {dt_s:.9f}s"
                    )
                gpu.busy_s_this_tick = busy_s

    def _begin_tick(self) -> None:
        for state in self.regions.values():
            for gpu in state.gpus:
                gpu.busy_s_this_tick = 0.0
                gpu.busy_intervals_this_tick.clear()

    @staticmethod
    def _busy_union_s(
        gpu: GPUState, interval_start_s: float, interval_end_s: float
    ) -> float:
        clipped = sorted(
            (max(interval_start_s, start), min(interval_end_s, end))
            for start, end in gpu.busy_intervals_this_tick
            if end > interval_start_s + EPS and start < interval_end_s - EPS
        )
        total = 0.0
        current_start: float | None = None
        current_end: float | None = None
        for start, end in clipped:
            if end <= start + EPS:
                continue
            if current_start is None:
                current_start, current_end = start, end
            elif start <= current_end + EPS:
                current_end = max(current_end, end)
            else:
                total += current_end - current_start
                current_start, current_end = start, end
        if current_start is not None and current_end is not None:
            total += current_end - current_start
        return min(interval_end_s - interval_start_s, max(0.0, total))

    def _accumulate_idle(self, now_s: float, dt_s: float) -> None:
        for rid in self.region_order:
            state = self.regions[rid]
            for gpu in state.gpus:
                busy_s = self._busy_union_s(gpu, now_s, now_s + dt_s)
                idle_s = max(0.0, dt_s - busy_s)
                if idle_s <= EPS:
                    continue
                idle_j = float(self.energy_cfg["idle_w_per_gpu"]) * idle_s
                gpu.idle_energy_j += idle_j
                gpu.last_phase = "idle"
                state.idle_energy_j += idle_j
                self._add_carbon(rid, idle_j, now_s + dt_s, work=False)

    def run(self, policy: Any) -> EpisodeResult:
        decision_interval = float(
            self.episode_cfg.get("decision_interval_s", self.tick_s)
        )
        next_decision = 0.0
        horizon = self.arrival_window_s + self.drain_s
        now_s = 0.0
        pending: list[RequestState] = []
        arrival_cursor = 0

        # ``horizon`` is the inclusive drain deadline. Every processing
        # interval is clipped to the remaining time, so no work, energy, or
        # completion can be charged beyond that deadline.
        while now_s <= horizon + EPS:
            remaining_s = horizon - now_s
            dt_s = min(self.tick_s, max(0.0, remaining_s))
            if dt_s <= EPS:
                break

            while (
                arrival_cursor < len(self.requests)
                and self.requests[arrival_cursor].arrived_at_s <= now_s + EPS
            ):
                pending.append(self.requests[arrival_cursor])
                arrival_cursor += 1

            self._begin_tick()
            if pending and now_s + EPS < next_decision:
                self._move_released(now_s)
                for rid in self.region_order:
                    self._admit(rid, now_s)
                    self._progress(rid, now_s, dt_s)
                self._audit_tick(now_s, dt_s)
                self._accumulate_idle(now_s, dt_s)
                now_s = round(min(horizon, now_s + dt_s), 6)
                continue

            if pending and now_s + EPS >= next_decision:
                observation = self._observation(now_s, pending)
                self.decision_calls += 1
                actions = policy.decide_actions(observation)
                new_actions = self._validate_actions(actions, pending, now_s)
                self._apply_actions(new_actions, pending)
                pending = []
                next_decision = now_s + decision_interval

            self._move_released(now_s)
            for rid in self.region_order:
                self._admit(rid, now_s)
                self._progress(rid, now_s, dt_s)
            self._audit_tick(now_s, dt_s)
            self._accumulate_idle(now_s, dt_s)

            now_s = round(min(horizon, now_s + dt_s), 6)

        unassigned = sum(1 for r in self.requests if not r.assigned)
        completed = len(self.completed)
        late = [
            r
            for r in self.completed
            if r.completed_at_s is None or r.completed_at_s > horizon + EPS
        ]
        failure = ""
        if unassigned:
            failure = f"{unassigned} requests were never assigned"
        elif completed != len(self.requests):
            failure = f"only {completed}/{len(self.requests)} requests completed by drain deadline"
        elif late:
            failure = (
                f"{len(late)} requests completed after the drain deadline "
                f"({horizon:.6f}s)"
            )

        ttft_samples = [
            (r, (r.first_token_at_s - r.arrived_at_s) * 1000.0)
            for r in self.completed
            if r.first_token_at_s is not None
        ]
        tpot_samples = [
            (
                r,
                (r.completed_at_s - r.first_token_at_s)
                * 1000.0
                / max(1, r.output_tokens - 1),
            )
            for r in self.completed
            if r.completed_at_s is not None
            and r.first_token_at_s is not None
            and r.output_tokens > 1
        ]
        ttft_values = [value for _, value in ttft_samples]
        tpot_values = [value for _, value in tpot_samples]
        ttft_p50 = _percentile(ttft_values, 0.50)
        ttft_p90 = _percentile(ttft_values, 0.90)
        ttft_p99 = _percentile(ttft_values, 0.99)
        tpot_p99 = _percentile(tpot_values, 0.99)

        # Carbon-SLO defines a token-SLO violation at request granularity:
        # a request misses if it exceeds either the TTFT or TPOT budget.
        ttft_violation_ids = {
            request.request_id
            for request, value in ttft_samples
            if value > self.ttft_slo_ms + EPS
        }
        tpot_violation_ids = {
            request.request_id
            for request, value in tpot_samples
            if value > self.tpot_slo_ms + EPS
        }
        either_violation_ids = ttft_violation_ids | tpot_violation_ids
        denominator = max(1, len(self.requests))
        ttft_violations = len(ttft_violation_ids)
        tpot_violations = len(tpot_violation_ids)
        either_slo_violations = len(either_violation_ids)

        max_wait_violations = sum(
            1 for r in self.requests if r.release_at_s is None or r.release_at_s > r.latest_release_s + EPS
        )

        total_grid_j = sum(
            (s.active_energy_j + s.idle_energy_j) * float(self.region_cfg[rid]["pue"])
            for rid, s in self.regions.items()
        )
        total_active_j = sum(s.active_energy_j for s in self.regions.values())
        total_idle_j = sum(s.idle_energy_j for s in self.regions.values())
        operational_carbon = sum(s.operational_carbon_g for s in self.regions.values())
        work_carbon = sum(s.work_carbon_g for s in self.regions.values())
        per_region = {
            rid: {
                "active_energy_kwh": s.active_energy_j / 3.6e6,
                "idle_energy_kwh": s.idle_energy_j / 3.6e6,
                "operational_carbon_g": s.operational_carbon_g,
                "work_attributable_carbon_g": s.work_carbon_g,
                "completed_requests": sum(1 for r in self.completed if r.region == rid),
            }
            for rid, s in self.regions.items()
        }

        return EpisodeResult(
            scenario_id=str(self.scenario["id"]),
            valid=not bool(failure),
            failure_reason=failure,
            requests_total=len(self.requests),
            requests_completed=completed,
            completion_rate=completed / max(1, len(self.requests)),
            operational_carbon_g=operational_carbon,
            work_attributable_carbon_g=work_carbon,
            grid_energy_kwh=total_grid_j / 3.6e6,
            active_energy_kwh=total_active_j / 3.6e6,
            idle_energy_kwh=total_idle_j / 3.6e6,
            ttft_p50_ms=ttft_p50,
            ttft_p90_ms=ttft_p90,
            ttft_p99_ms=ttft_p99,
            tpot_p99_ms=tpot_p99,
            ttft_violations=ttft_violations,
            tpot_violations=tpot_violations,
            either_slo_violations=either_slo_violations,
            ttft_slo_violation_fraction=ttft_violations / denominator,
            tpot_slo_violation_fraction=tpot_violations / denominator,
            either_slo_violation_fraction=either_slo_violations / denominator,
            max_wait_violations=max_wait_violations,
            decision_calls=self.decision_calls,
            actions_received=self.actions_received,
            mean_ttft_ms=statistics.fmean(ttft_values) if ttft_values else 0.0,
            mean_tpot_ms=statistics.fmean(tpot_values) if tpot_values else 0.0,
            per_region=per_region,
        )


def run_episode(
    policy: Any,
    scenario: dict[str, Any],
    *,
    config: dict[str, Any] | None = None,
    fixture: dict[str, Any] | None = None,
) -> EpisodeResult:
    simulator = LLMServingSimulator(config or load_public_config(), scenario, fixture or load_fixture())
    return simulator.run(policy)
