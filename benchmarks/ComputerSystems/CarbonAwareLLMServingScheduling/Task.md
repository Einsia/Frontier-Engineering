# Carbon-Aware LLM Serving Scheduling Task

## Background

A geo-distributed LLM service can route requests among regions with different
grid carbon intensity, available GPU capacity, and network latency. The current
carbon intensity alone is not a sufficient routing signal: concentrating
traffic in the greenest region creates queueing, prefill contention, and KV-cache
pressure that can increase TTFT and TPOT.

This engineering problem is directly studied by **Dissecting the Carbon-SLO
Tension in Geo-Distributed LLM Serving** (`arXiv:2610.14571`). The benchmark
adapts that problem into a deterministic, CPU-only analytical simulator using
the paper's public Llama-3.1-8B TP=1 energy/latency fit artifacts and BurstGPT
request traces.

## Engineering Value

Better scheduling can reduce electricity-related operational carbon without
abandoning interactive service quality. The decision is not only where to run a
request, but also when to release it within a short waiting window.

## Objective

For each decision tick, assign every newly arrived pending request to exactly
one region and choose its release time. Reduce operational carbon while all
requests complete and the evaluator can report TTFT/TPOT quality.

- TTFT budget: 3000 ms;
- TPOT budget: 100 ms;
- maximum deferral: 5 seconds;
- all requests complete before the drain deadline;
- regional GPU, batch, and KV-cache capacity is enforced by the simulator.

TTFT/TPOT misses are request-level diagnostics based on the Carbon-SLO
evaluation. They do not automatically invalidate a scenario and are not added
to the scalar score.

## Submission Contract

The evolved file is `scripts/init.py`. It must expose:

```python
def reset_policy() -> None:
    ...

def decide_actions(observation: dict) -> list[dict]:
    ...
```

Return one action per request in `observation["requests"]`, and no extras:

```python
{
    "request_id": str,
    "region": str,
    "release_at_s": float,
}
```

The object must have exactly these three keys. `region` must be one of
`br_south`, `us_pjm`, `us_miso`, or `jp_tokyo`. `release_at_s` must be finite
and satisfy `arrived_at_s <= release_at_s <= latest_release_s`. The evaluator
rejects missing, duplicate, malformed, unknown-region, or out-of-window
actions. The policy must not access trusted reference files, infer scenario
identities, or retain state across episodes.

## Observation

The observation includes current time, maximum wait, current and forecast
carbon intensity, per-region capacity/load/KV usage/RTT, and pending request
ids, arrival times, latest release times, input lengths, and source regions.
It excludes output lengths, true future carbon intensity, future arrivals, and
scenario parameters.

## Evaluation Procedure

The evaluator loads 20 fixed scenarios (12 dev, 8 holdout), runs the candidate
in a worker subprocess, validates actions, and simulates each episode. The only
reference is the Carbon-SLO-style sorted-region `RoundRobinPolicy`. Request IDs
are episode-local opaque values of the form `req_<16 lowercase hex>` and do not
encode window, scenario, seed, or source-row identity. The public fixed holdout
is not a cryptographic secret; the benchmark does not claim generalization to
unseen instances unless a genuinely hidden holdout is introduced later.

`baseline/lowest_carbon_region.py` is an additional non-reference sanity
baseline. It routes each pending request to the observed region with the
minimum current carbon intensity, resolves ties by region id, and releases
immediately; it does not participate in scoring.

By default on Linux, candidate execution is isolated with `bubblewrap`: only
the worker and candidate runtime files are staged into a temporary workspace,
and the worker communicates over an authenticated `AF_UNIX` socket. Protected
evaluation assets are outside that namespace, so the candidate cannot read
`verification/scenario_config.json`, `references/workload_fixtures.json`, or
`verification/trusted_reference_results.json`. Secure mode fails closed when
Linux or `bubblewrap` is unavailable. `--unsafe-local` is a development-only
escape hatch and must not be used as evidence that candidate isolation works.

Let `C_RR` and `C_CAND` be operational carbon in grams on the same episode:

```text
score = 100 * (C_RR - C_CAND) / C_RR
```

RoundRobin scores 0; a 10% saving scores 10. The combined score is the mean
scenario score only when all 20 scenarios are valid; otherwise it is `-1e18`.
The evaluator uses one reference policy and applies no hidden score transform.
TTFT/TPOT are diagnostics only: they do not invalidate scenarios or enter the
scalar score.

## Operational Carbon Scope

The metric includes active prefill/decode energy, GPU idle energy, and PUE. It
excludes independent host energy, manufacturing, embodied emissions, and
end-of-life impacts. It is not a full lifecycle carbon footprint.

## Failure Cases

A scenario is invalid if:

- the candidate imports or executes incorrectly;
- a decision times out;
- the action list is malformed or incomplete;
- a release time is outside the allowed window;
- any request is unassigned or does not complete by the drain deadline;
- the worker protocol fails.

## Source Fidelity

The workload fixture is derived from BurstGPT (`arXiv:2401.17644`, CC BY 4.0).
Energy and latency coefficients are copied from Carbon-SLO's public analytical
fit artifacts for Llama-3.1-8B TP=1. Carbon-intensity tapes, RTT, capacity,
PUE, source weights, and the 5-second deferral bound are explicit synthetic
scenario assumptions. See `references/PROVENANCE.md` for the full evidence map
and limitations.

## Required Local Tests

Secure evaluation requires Linux with a working `bubblewrap` (`bwrap`) backend.
The default evaluator fails closed with exit code `2` when either is unavailable.
`--unsafe-local` is development-only and is not acceptable evidence for isolated
security or formal baseline runs. Check the prerequisites first:

```bash
uname -a
command -v bwrap
bwrap --version
```

From the task directory:

```bash
python verification/validate_provenance.py
python verification/evaluator.py scripts/init.py
python verification/evaluator.py baseline/lowest_carbon_region.py
python -m unittest discover -s tests -v
```

From the repository root:

```bash
python -m unittest discover -s benchmarks/ComputerSystems/CarbonAwareLLMServingScheduling/tests -v
python -m frontier_eval task=unified task.benchmark=ComputerSystems/CarbonAwareLLMServingScheduling algorithm.iterations=0
```

The starter is the RoundRobin reference and must score 0. On
`3841947f03be2d5e940498bf76f009d470345fd1`, the non-reference
lowest-carbon-region baseline scores `26.110212335932783` (mean carbon
`229.1408997 g` versus RoundRobin `311.6403604 g`), versus the pre-fix review
value `25.63`.
