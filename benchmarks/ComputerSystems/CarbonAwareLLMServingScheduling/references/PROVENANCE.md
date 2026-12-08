# Provenance and Evaluator Fidelity

This document separates three things that must not be conflated:

1. what the cited papers and public repositories directly support;
2. what was copied or adapted from upstream code and fitted model artifacts;
3. what this benchmark adds as an explicit scenario assumption.

The machine-readable companion is `references/provenance.json`, checked by
`verification/validate_provenance.py`.

## 1. Engineering problem: direct paper support

### Carbon-SLO

- **Paper:** Dissecting the Carbon-SLO Tension in Geo-Distributed LLM Serving
- **Paper URL:** <https://arxiv.org/abs/2610.14571>
- **Code:** <https://github.com/topcuburak/carbon-slo-at-geoscale>
- **Pinned revision:** `34428ee4829828ff9c593a7b403f4c337af82a36` (MIT)

The paper directly studies the engineering problem implemented here:

- geo-distributed request routing across grids with different carbon intensity;
- queueing and continuous batching in modern LLM serving;
- finite inference capacity, prefill work, decode work, and KV admission;
- TTFT/TPOT service objectives;
- operational-carbon savings measured against RoundRobin on identical work.

Its abstract reports up to 60% carbon reduction relative to RoundRobin with an
average SLO violation of about 3%. Its evaluation defines total operational
carbon, request-level SLO violation under TTFT/TPOT, carbon savings relative to
RoundRobin, and TTFT p50/p90/p99. It also reports a 3 s TTFT and 100 ms TPOT
budget for the Llama-3.1-8B experiments, matching `references/config.json`.

This benchmark does **not** claim to reproduce the entire Carbon-SLO system.
It takes the paper's problem definition, comparison baseline, SLO budgets, and
public analytical fit artifacts, then exposes them as a smaller deterministic
optimization task.

### BurstGPT

- **Paper:** BurstGPT: A Real-world Workload Dataset to Optimize LLM Serving Systems
- **Paper URL:** <https://arxiv.org/abs/2401.17644>
- **Code:** <https://github.com/HPMLL/BurstGPT>
- **Pinned revision:** `d895a53bb7b8ec137d0d2fe203b335835a78c10a` (CC BY 4.0)

BurstGPT supplies real LLM-serving request traces. This benchmark checks in a
small derived fixture, not the complete dataset. The fixture contains 20 fixed
four-hour windows from `BurstGPT_1.csv`; each episode later selects one fixed
30-minute arrival slice. Exact reconstruction is implemented in
`scripts/prepare_workload_fixture.py`:

1. select `[start, start + 14400)` from the pinned CSV;
2. remove rows whose `Response tokens` is zero;
3. quantize timestamps to 0.5 s with Python round-half-even;
4. collapse equal timestamps using mean request/response lengths;
5. scale both token lengths by 0.5;
6. round to integers, with minimum input 8 and output 4;
7. subtract `source_start_s` to obtain relative arrival times.

The resulting fixture SHA256 is
`5454d6dc011d9f84c586363b12999f338e08fc2f1fb73dd67d8cbb71d0fcc288`.
The source CSV SHA256 is
`46fc9480ef0b748ecb2b51d512ff08c196b031782cbe6f78e28044d768e86d5a`.

## 2. Evaluator: what is grounded in upstream work

| Evaluator component | Upstream basis | Fidelity |
|---|---|---|
| RoundRobin reference | Carbon-SLO `round_robin.py` | Reproduces sorted-region pointer behavior. |
| Carbon comparison | Carbon-SLO same-load operational-carbon savings versus RoundRobin | Algebraic form `100 * (C_RR - C_candidate) / C_RR`: 0 points at RoundRobin, 10 points for 10% savings. This is a benchmark-normalized adaptation; the paper does not define the scalar benchmark score verbatim. |
| TTFT/TPOT budgets | Carbon-SLO Llama-3.1-8B configuration | 3000 ms TTFT, 100 ms TPOT. |
| TTFT/TPOT diagnostics | Carbon-SLO evaluation metrics | Request-level violation fractions and TTFT p50/p90/p99; SLO misses are not converted into an invented scalar penalty. |
| Energy model | Carbon-SLO public Llama-3.1-8B TP=1 fit | Per-GPU engine-step active energy; measured idle start level. |
| Latency model | Carbon-SLO public Llama-3.1-8B TP=1 fit | Analytical TTFT and TPOT fits inside their declared envelopes. |
| Workload arrival pattern | BurstGPT `BurstGPT_1.csv` | Reduced, deterministic fixture; not the original multi-month trace. |

The copied upstream files and their hashes are listed in
`references/provenance.json` and summarized in the two `NOTICE.md` files under
`references/upstream/`.

The machine-readable contract is `evaluator_contract` in
`references/provenance.json`. It records the fixed paper/repository revision,
RoundRobin reference, score formula and its adaptation classification, SLO
budgets and diagnostics, and carbon-accounting boundary. Evaluator artifacts
echo this contract as `evaluation_provenance`, so consumers do not need to
scrape prose to identify what the score does and does not reproduce.

### What makes a scenario invalid

SLO misses remain observable diagnostics because the paper analyzes the
carbon-versus-SLO trade-off rather than making SLO attainment disappear inside
a custom score. A scenario is invalid only for benchmark-contract failures:

- candidate import/runtime/protocol failure;
- missing, duplicate, malformed, unknown-region, or out-of-window action;
- an unassigned request or failure to finish by the drain deadline;
- worker timeout or failure.

This distinction documents why no p99-threshold invalidation rule is applied:
the source paper analyzes SLO quality as an observable outcome rather than using
it as an automatic scenario-validity condition.

## 3. Benchmark adaptations and synthetic assumptions

The following are intentionally **not** presented as measurements:

- four-region topology (`br_south`, `us_pjm`, `us_miso`, `jp_tokyo`);
- sinusoidal carbon-intensity tapes and forecast noise;
- inter-region RTT matrix;
- GPU counts, batch limits, and KV-cache capacities;
- source-region traffic weights;
- uniform PUE 1.1;
- 0.5 s decision cadence and 5 s maximum deferral;
- twenty scenario seeds and dev/holdout naming.

These are scenario inputs chosen to make the paper's trade-off testable on a CPU. Each such input is a synthetic scenario assumption, not a measurement of a named production cluster. No Electricity Maps raw data is redistributed.

The simulator is CPU-only and analytical: this benchmark does not start a GPU, vLLM, or a distributed serving cluster.

### Carbon accounting boundary

The implemented metric is:

```text
sum over regions:
  (active_energy_J + GPU_idle_energy_J) * PUE / 3.6e6
  * current_carbon_intensity_g_per_kWh
```

It includes active prefill/decode energy, GPU idle energy, and PUE. It excludes independent host energy, manufacturing, embodied hardware, facility construction, and end-of-life emissions. Carbon-SLO reports operational carbon
including idle and host energy; this benchmark's narrower accounting must not
be described as a full reproduction of that result.

This reduced-boundary benchmark-normalized adaptation is intentional. The
score is not the paper's exact percentage metric, and the reported grams are
not a complete reproduction of the paper's total operational carbon.

## 4. Reproducibility checks

From the benchmark directory:

```bash
python verification/validate_provenance.py
python scripts/prepare_workload_fixture.py --source-csv /path/to/BurstGPT_1.csv --check
python verification/generate_reference_cache.py
python verification/evaluator.py scripts/init.py
python -m unittest discover -s tests -v
```

`generate_reference_cache.py` creates only the RoundRobin reference. The
evaluator recomputes candidate episodes, uses the cached reference only after
an input fingerprint check, and reports `reference_cache_hit`.
