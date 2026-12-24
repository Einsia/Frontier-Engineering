# Design Notes: Carbon-Aware LLM Serving Scheduling

This file explains the engineering problem, the simulator design, the data
boundary, and the known limitations of
`ComputerSystems/CarbonAwareLLMServingScheduling`.

## 1. Engineering problem

A geo-distributed LLM service can choose, for every request, both a serving
region and a short release delay. The regions differ in grid carbon intensity,
GPU capacity, current load, KV-cache pressure, and network distance. The
decision is therefore not equivalent to "send every request to the region with
the lowest current carbon intensity."

The realistic tension is:

- Routing traffic to the cleanest region can create a queue and increase TTFT.
- Batching more prefill work on a GPU can improve utilization but can increase
  TTFT and, through KV-cache pressure, decode TPOT.
- Deferring a request for a few seconds can move it into a cleaner interval,
  but deferral spends the interactive latency budget.
- Cross-region routing has an RTT cost and can be unacceptable for tail latency.
- Keeping otherwise idle GPUs powered also creates operational emissions, so a
  policy cannot simply minimize active energy without considering where the
  service is provisioned.

This is a request-level scheduling benchmark. It is not a facility-cooling
controller, battery-storage optimizer, model-training scheduler, or lifecycle
carbon accounting exercise.

## 2. State, action, and episode

At each 0.5-second decision tick, the candidate receives a sanitized
observation containing:

- current simulation time and maximum allowed wait;
- per-region current carbon intensity and a noisy short-term forecast;
- per-region GPU count, batch and KV capacity, running/queued/prefilling and
  decoding counts, available slots, and RTT to each source region;
- pending request IDs, arrival times, latest allowed release times, input token
  counts, and source regions.

The observation deliberately excludes output lengths, true future carbon
intensity, future arrivals, and hidden scenario parameters. The output length
is still reserved by the trusted simulator for KV-cache admission and
completion accounting; this is a simulator detail, not a candidate input.

For every pending request, the candidate returns exactly one action:

```python
{
    "request_id": "req_...",
    "region": "br_south",       # or us_pjm, us_miso, jp_tokyo
    "release_at_s": 12.5,       # finite numeric value
}
```

The action must satisfy:

```text
arrived_at_s <= release_at_s <= latest_release_s
release_at_s <= current_time_s + max_wait_s
```

The simulator owns action validation, admission, queueing, prefill/decode
progress, capacity enforcement, latency calculation, and carbon accounting.
The candidate cannot submit its own score.

Each scenario uses a fixed 30-minute arrival window and a 15-minute drain
window. The simulator advances in 0.5-second ticks and makes a policy decision
every 0.5 seconds. All requests must finish before the drain deadline. TTFT and
TPOT are measured against the Carbon-SLO Llama-3.1-8B budgets of 3000 ms and
100 ms. A request-level miss is reported as a violation fraction; SLO misses
do not by themselves invalidate a scenario.

The four regions are `br_south`, `us_pjm`, `us_miso`, and `jp_tokyo`. There are
12 development scenarios and 8 hidden scenarios. The hidden split reduces
overfitting; it is not a cryptographic secret because this repository is
public and the scenario generator is inspectable.

## 3. Why a carbon-only greedy policy is insufficient

A current-carbon greedy policy observes a tempting signal but not the
consequences of concentrating work. Its failure modes are concrete:

1. A low-carbon region with one GPU fills its queue while other regions have
   unused capacity. New requests then wait behind earlier work.
2. A large prefill batch consumes more GPU work and KV-cache space than a
   smaller, distributed set of requests, which can worsen both TTFT and TPOT.
3. The current-carbon signal can be temporarily low while the short forecast
   shows a cleaner future interval. Immediate placement leaves that option
   unused.
4. Deferring all traffic to `latest_release_s` can be safe in principle but can
   synchronize requests and create a queue burst.

The only trusted reference is Carbon-SLO's RoundRobin policy. It cycles through
lexicographically sorted regions independently of carbon and load, and the
candidate is compared with it on exactly the same episode workload. The evaluator
uses one formula and no hidden score transform.

## 4. Physical model

The model is Llama-3.1-8B-Instruct at tensor parallelism 1 on an
A100-40GB-class GPU class, using vLLM 0.6.3 with eager execution and chunked
prefill disabled. The coefficients are bundled copies of the public Carbon-SLO
analytical fit artifacts:

- `datacenter/perf_models/analytical/fit_data/energy_fit_tp1_llama3_8B.json`
- `datacenter/perf_models/analytical/fit_data/latency_fit_tp1_llama3_8B.json`

The energy artifact reports joules per GPU per engine step, a training MAPE of
approximately 3.84%, a holdout MAPE of approximately 4.46%, and a measured
start-state idle level of 72.25358627535056 W per GPU. The latency fit reports
holdout MAPEs of approximately 0.753% for TTFT and 1.677% for TPOT.
These coefficients and performance fits come from the public Carbon-SLO
repository at commit `34428ee4829828ff9c593a7b403f4c337af82a36`, released
under the MIT License
(Copyright (c) 2026 Burak Topcu, Musa Cim, Zuhal Ozturk, Mahmut Taylan
Kandemir). The original measurement logs are not redistributed here.

The simulator uses:

- active prefill energy as a function of prefill tokens and request count;
- active decode energy per engine step as a function of decode batch size and
  reserved KV tokens;
- measured idle power for GPU time not spent in prefill or decode;
- a PUE multiplier of 1.1 for grid electricity;
- the fitted TTFT and TPOT analytical latency forms, with extrapolation
  warnings when the configured envelope is exceeded.

The model is intentionally analytical and CPU-only. It does not execute a real
GPU, does not model thermal throttling, and does not claim to reproduce a
specific production fleet.

## 5. Workload construction

The checked-in `references/workload_fixtures.json` is a derived representation
of BurstGPT, not the original CSV. It contains 20 deterministic four-hour
windows and 18,007 requests in total (297,004 bytes in the checked-in file).

Creation and simulation use these separate steps:

1. Select 20 deterministic four-hour source windows from BurstGPT.
2. Remove failed source rows.
3. Scale token lengths by 0.5.
4. Quantize timestamps to 0.5-second resolution.
5. Collapse duplicate timestamps to the mean sequence lengths for that
   timestamp.
6. At simulation time, select the densest deterministic 30-minute arrival
   slice inside the four-hour fixture window.

The fixture therefore does **not** already contain only a densest 30-minute
slice. The slice is selected by `verification/simulator.py` when an episode is
constructed. BurstGPT is distributed under CC BY 4.0:

- paper: <https://arxiv.org/abs/2401.17644>
- repository: <https://github.com/HPMLL/BurstGPT>

The fixture is a reduced derivative and should not be described as the
complete BurstGPT trace.

## 6. Synthetic assumptions and provenance boundary

The following are scenario assumptions, not measurements of a named
production datacenter:

- synthetic sinusoidal carbon-intensity tapes, calibrated only to illustrative
  regional mean/p10/p90 values;
- inter-region RTT values;
- GPU counts, batch limits, and KV-token capacity profiles;
- uniform PUE = 1.1;
- source-region weights assigned by deterministic request-position hashing;
- scenario-specific phase, amplitude, noise, load scale, and seeds.

The four region labels are used to make spatial scheduling concrete. They
should not be read as a claim that the stated carbon-intensity series or
capacity values were measured in those named grids. No Electricity Maps raw
data is copied or redistributed. The carbon tapes are generated locally from
the public configuration.

The simulator computes `operational_carbon_g` as:

```text
sum over regions of
  (active_energy_J + idle_energy_J) * PUE / 3.6e6
  * current_carbon_intensity_g_per_kWh
```

This includes active prefill/decode energy, GPU idle energy, and PUE. It
excludes manufacturing, embodied hardware, facility construction, and
end-of-life emissions. It must not be described as a full lifecycle carbon
footprint.

`work_attributable_carbon_g` is also emitted as a diagnostic. It attributes
only active prefill/decode energy, not idle energy. The primary score uses
`operational_carbon_g`; the diagnostic is not a replacement score.

## 7. Scoring

Let `C_RR` and `C_CAND` be operational carbon in grams for RoundRobin and the
candidate on the same scenario. The benchmark score is:

```text
score = 100 * (C_RR - C_CAND) / C_RR
```

This algebraic comparison follows Carbon-SLO's same-load operational-carbon
savings versus RoundRobin, but its use as the benchmark's scalar score is an
adaptation: the paper reports savings and does not define this exact score
verbatim. RoundRobin therefore scores 0, and a 10% saving scores 10.

The combined score is the arithmetic mean of the 20 scenario scores only when
all scenarios are valid; otherwise it is the invalid sentinel `-1e18`. SLO
violation fractions and latency percentiles remain diagnostics. Protocol,
action, worker, unassigned-request, and drain-deadline failures invalidate a
scenario; an SLO miss alone does not.

## 8. Reproduction and integrity

The trusted reference cache is generated by
`verification/generate_reference_cache.py`. The cache fingerprint includes:

- `references/config.json`
- `references/workload_fixtures.json`
- `verification/scenario_config.json`
- `verification/simulator.py`
- `verification/benchmark_core.py`

Key SHA256 values for the current assets:

```text
references/config.json
a089539e520e0ec869b81921fbcd7928cb97d3261637eadb9149541f2e920ff7

references/workload_fixtures.json
5454d6dc011d9f84c586363b12999f338e08fc2f1fb73dd67d8cbb71d0fcc288

verification/scenario_config.json
116c42d22b04ed95224c6efeccb29cd61e2f43d0b15d8d5fa8ffc86bebd41b8d

verification/simulator.py
4d209f2797e1b95c222eb7f414181e69fa2a632cde5f8f05e5a7871cccd1f625

verification/benchmark_core.py
809d394c422e36b7e85fcb6a4870d63631873b0067aae9625f9a93b8090014e9
```

The current trusted reference cache has input fingerprint:

```text
ad43a64b5ba0f1d269549a8da1d5f37d4e270fe6aadb5acf23b42e193488d506
```

From the task directory:

```bash
python verification/evaluator.py scripts/init.py
python -m unittest discover -s tests -v
```

From the repository root:

```bash
python benchmarks/ComputerSystems/CarbonAwareLLMServingScheduling/verification/evaluator.py \
  benchmarks/ComputerSystems/CarbonAwareLLMServingScheduling/scripts/init.py
python -m unittest discover \
  -s benchmarks/ComputerSystems/CarbonAwareLLMServingScheduling/tests -v
```

## 9. Worker and security boundary

The evaluator starts a worker subprocess for each episode. By default, Linux
candidate execution runs behind a `bubblewrap` filesystem, process, and network
namespace. The temporary workspace stages only `worker.py`, the candidate
source, and the runtime files needed to launch them; protected evaluator assets
remain outside the namespace. The worker uses an authenticated `AF_UNIX`
socket, validates response frames, limits message sizes and decision time,
redirects candidate stdout, and disposes of the worker after the episode.

Secure mode fails closed on platforms without Linux and `bubblewrap`. The
development-only `--unsafe-local` path runs the worker on the host filesystem
and localhost TCP; it must not be cited as evidence that candidate isolation
works. Hosted evaluation must still provide its outer container and platform
controls. The isolation regression test probes the three protected files by
absolute, relative, parent-escape, and symlink paths, and also checks subprocess
reads and localhost network access.

## 10. Known limitations

- The simulator is an analytical approximation, not a GPU execution.
- Carbon-intensity tapes and capacity profiles are synthetic and not measured
  production telemetry.
- The bursty trace is reduced and scaled for a CPU-only benchmark; it is not a
  full replay of BurstGPT.
- The fit envelope is respected by the configured scenarios, but some policies
  can create configurations that trigger extrapolation warnings. These are
  diagnostic signals, not proof that the simulator reproduces real hardware
  behavior outside the fit envelope.
- The benchmark score is a normalized adaptation of the paper's carbon-savings
  comparison, not a metric stated verbatim in the paper.
- The carbon boundary is narrower than the paper's: it excludes independent
  host energy and lifecycle emissions.
- Hidden scenarios reduce overfitting but are visible to anyone reading the
  public evaluator and configuration.
- The benchmark does not model manufacturing, embodied, or end-of-life
  emissions; it is an operational-carbon benchmark.
