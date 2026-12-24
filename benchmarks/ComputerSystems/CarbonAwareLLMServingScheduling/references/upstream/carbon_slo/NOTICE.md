# Upstream notice: Carbon-SLO

- Paper: **Dissecting the Carbon-SLO Tension in Geo-Distributed LLM Serving**
- arXiv: <https://arxiv.org/abs/2610.14571>
- Repository: <https://github.com/topcuburak/carbon-slo-at-geoscale>
- Pinned revision: `34428ee4829828ff9c593a7b403f4c337af82a36`
- License: MIT (see `LICENSE` in this directory)

The following files are unmodified copies from that revision:

- `round_robin.py`: sorted-region RoundRobin reference behavior.
- `energy_fit_tp1_llama3_8B.json`: Llama-3.1-8B, TP=1 energy fit.
- `latency_fit_tp1_llama3_8B.json`: Llama-3.1-8B, TP=1 TTFT/TPOT fits.
- `fig4_llama_greedy.json` and `fig4_llama_ilp_rr.json`: published result data
  used as evidence for the engineering problem and baseline comparison.

The benchmark does not copy the complete Carbon-SLO simulator, its production
topology, Electricity Maps input series, or its MILP scheduler. It adapts the
paper's problem statement, SLO definitions, carbon-vs-RoundRobin comparison,
and public analytical fit artifacts into a smaller CPU-only benchmark.
