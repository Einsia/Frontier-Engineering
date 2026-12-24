# Carbon-Aware LLM Serving Scheduling

Navigation document for this benchmark.

## Goal

Route each request in a geo-distributed LLM serving deployment to one of four
grid regions and choose an admissible release time. The policy must reduce
**operational carbon** while keeping interactive service quality observable:

- TTFT budget: 3000 ms;
- TPOT budget: 100 ms;
- every request completes by the drain deadline;
- requests may be deferred by at most 5 seconds;
- GPU count, per-GPU batch size, and KV-cache capacity are finite.

The candidate receives a sanitized observation. It does not see output lengths,
true future carbon intensity, future arrivals, or scenario metadata.

## Engineering Problem and Paper Support

The problem is directly studied by **Dissecting the Carbon-SLO Tension in
Geo-Distributed LLM Serving** (<https://arxiv.org/abs/2610.14571>). That work
models queueing and continuous batching in geo-distributed LLM serving, reports
carbon savings relative to RoundRobin under TTFT/TPOT objectives, and uses a
3 s / 100 ms SLO setting for Llama-3.1-8B experiments.

Routing every request to the currently greenest region can overload that
region. Queueing then increases TTFT, while prefill batches and KV-cache
pressure increase TPOT. Conversely, spreading traffic evenly ignores regional
carbon differences. Short deferral can move work into a cleaner interval, but
waiting consumes the latency budget. This benchmark exposes that joint
spatial-routing, deferral, batching, KV-cache, and SLO trade-off as a
request-level scheduling task.

## Evaluator Authenticity

The evaluator is a bounded adaptation, not a new scoring methodology:

- **RoundRobin reference:** reproduces the sorted-region pointer behavior in
  the Carbon-SLO repository.
- **Carbon score:** `100 * (C_RR - C_candidate) / C_RR`, a
  benchmark-normalized adaptation of Carbon-SLO's operational-carbon saving
  against RoundRobin on the same workload. The paper reports the savings
  comparison; it does not define this scalar benchmark score verbatim.
- **Latency diagnostics:** request-level TTFT/TPOT violation fractions and
  TTFT p50/p90/p99 follow the Carbon-SLO evaluation.
- **Energy/latency coefficients:** copied from Carbon-SLO's public
  Llama-3.1-8B, TP=1 analytical fit artifacts.
- **Workload:** derived from BurstGPT `BurstGPT_1.csv` under CC BY 4.0.

The evaluator has exactly one reference policy: `RoundRobinPolicy`. The candidate
is compared with it on the same episode workload.

An additional lowest-current-carbon sanity baseline is published at
`baseline/lowest_carbon_region.py`. It is a non-reference policy for comparison
only: it routes each pending request to the observed region with the minimum
current carbon intensity, uses deterministic region-id tie-breaking, and does
not replace `RoundRobinPolicy` in scoring.

See `references/PROVENANCE.md` and `references/provenance.json` for the source
inventory, pinned revisions, hashes, and fidelity limits.

## Submission Contract

The candidate is `scripts/init.py` and must expose:

```python
def reset_policy() -> None:
    ...

def decide_actions(observation: dict) -> list[dict]:
    ...
```

For every request in `observation["requests"]`, return exactly one object with
exactly these keys:

```python
{
    "request_id": "req_...",
    "region": "br_south",      # or us_pjm, us_miso, jp_tokyo
    "release_at_s": 12.5,      # arrived_at_s <= release_at_s <= latest_release_s
}
```

Missing, duplicate, malformed, unknown-region, or out-of-window actions reject
the scenario.

## Evaluation

The evaluator runs 12 development scenarios and 8 holdout scenarios. Each
scenario has a fixed BurstGPT-derived window, deterministic synthetic carbon
tape, capacity profile, and seed. The request identifier is an episode-local
opaque value of the form `req_<16 lowercase hex>`; it is not a window index and
does not encode scenario, seed, or source-row identity. Holdout naming and opaque
IDs reduce convenience overfitting, but the fixed public holdout is not a
cryptographic secret. This benchmark does not claim generalization to unseen
workload instances unless a genuinely hidden holdout is introduced later.

Let `C_RR` and `C_CAND` be operational carbon in grams for RoundRobin and the
candidate on the same scenario:

```text
score = 100 * (C_RR - C_CAND) / C_RR
```

RoundRobin scores 0; a 10% carbon reduction scores 10. The combined score is
the mean scenario score only when every scenario is valid; otherwise it is the
invalid sentinel `-1e18`.

TTFT/TPOT misses are request-level diagnostics. They do not automatically
invalidate a scenario and are not folded into a custom scalar penalty. A
scenario is invalid for contract failures such as a malformed action,
unassigned request, drain-deadline failure, worker timeout, or protocol error.

## Carbon Scope

`operational_carbon_g` includes active prefill/decode energy, GPU idle energy,
and PUE. It excludes independent host energy, manufacturing, embodied emissions,
and end-of-life impacts. It is not a full lifecycle carbon footprint and is not
a complete reproduction of the broader accounting in Carbon-SLO.

## Data and Provenance

- Carbon-SLO: <https://arxiv.org/abs/2610.14571>,
  <https://github.com/topcuburak/carbon-slo-at-geoscale>, revision
  `34428ee4829828ff9c593a7b403f4c337af82a36`, MIT.
- BurstGPT: <https://arxiv.org/abs/2401.17644>,
  <https://github.com/HPMLL/BurstGPT>, revision
  `d895a53bb7b8ec137d0d2fe203b335835a78c10a`, CC BY 4.0.
- The workload fixture contains 20 deterministic four-hour windows. Failed rows
  are removed, timestamps are quantized to 0.5 s, duplicate timestamps are
  collapsed, and token lengths are scaled by 0.5. The simulator selects one
  deterministic 30-minute arrival slice per episode.
- Carbon-intensity tapes, RTT, PUE, capacity profiles, source-region weights,
  decision cadence, and maximum deferral are synthetic scenario assumptions.

## Environment

> **Secure evaluation prerequisite:** the default evaluator requires Linux with
> a working `bubblewrap` (`bwrap`) installation. It fails closed with exit code
> `2` when Linux or `bubblewrap` is unavailable. `--unsafe-local` is development
> only; it does not provide equivalent isolation and must not be used for
> security or formal baseline evidence.

Check the Linux sandbox prerequisites before running any evaluator command:

```bash
uname -a
command -v bwrap
bwrap --version
```

- Python 3.10 or newer.
- The evaluator uses only the Python standard library; no third-party packages are required.
- No GPU, vLLM, Docker, or BurstGPT CSV download is required for normal evaluation.
- Unified benchmark ID: `ComputerSystems/CarbonAwareLLMServingScheduling`.

For unified runs from the repository root, prepare and activate the shared driver environment:

```bash
bash init.sh
source .venvs/frontier-eval-driver/bin/activate
```

The direct evaluator commands below do not require this driver environment. If the
environment is already active, the activation step can be skipped.

## Local Run

The commands below use the default isolated evaluator. Do not add
`--unsafe-local` when collecting security or baseline evidence. On Linux,
install `bubblewrap` if the checks above report it is missing (Debian/Ubuntu
example: `sudo apt-get update && sudo apt-get install -y bubblewrap`).
The repository's Linux CI workflow runs the same checks and the commands below.

From the task directory:

```bash
python verification/validate_provenance.py
python verification/evaluator.py scripts/init.py
python verification/evaluator.py baseline/lowest_carbon_region.py
python -m unittest discover -s tests -v
```

Rebuild-check the workload fixture from the pinned source CSV:

```bash
python scripts/prepare_workload_fixture.py --source-csv /path/to/BurstGPT_1.csv --check
```

From the repository root:

```bash
python benchmarks/ComputerSystems/CarbonAwareLLMServingScheduling/verification/evaluator.py benchmarks/ComputerSystems/CarbonAwareLLMServingScheduling/scripts/init.py
python -m unittest discover -s benchmarks/ComputerSystems/CarbonAwareLLMServingScheduling/tests -v
```

Run through the unified framework:

```bash
python -m frontier_eval task=unified task.benchmark=ComputerSystems/CarbonAwareLLMServingScheduling algorithm.iterations=0
```

The starter is the RoundRobin reference and must score exactly 0. A useful policy
must remain valid and reduce operational carbon below the same-workload RoundRobin
reference. On the corrected simulator, the non-reference lowest-carbon-region
sanity baseline scores `26.110212335932783` (mean operational carbon
`229.1408997 g` versus RoundRobin `311.6403604 g`) on commit
`3841947f03be2d5e940498bf76f009d470345fd1`. The earlier review value `25.63`
predates the simulator time-accounting and fractional-progress fixes.

## Isolation and Limitations

The default worker path isolates candidate filesystem, process, and network
access on Linux with `bubblewrap`. Only the candidate, worker protocol, and
runtime needed to launch them are staged into a temporary workspace; evaluator
assets remain outside the namespace. The worker communicates with the evaluator
over an authenticated `AF_UNIX` socket, and candidate stdout is redirected.

Secure mode fails closed when Linux or `bubblewrap` is unavailable. The
development-only `--unsafe-local` path runs on the host filesystem and must not
be used as evidence that candidate isolation works. Hosted evaluation must
still provide its outer container and platform controls.

The simulator is CPU-only and analytical. It does not start a GPU or vLLM and
does not reproduce Carbon-SLO's full 16-datacenter topology or real carbon
telemetry. Results must not be described as measured production savings.
