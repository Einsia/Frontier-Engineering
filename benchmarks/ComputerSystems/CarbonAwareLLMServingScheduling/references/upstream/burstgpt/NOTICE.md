# Upstream notice: BurstGPT

- Paper: **BurstGPT: A Real-world Workload Dataset to Optimize LLM Serving Systems**
- arXiv: <https://arxiv.org/abs/2401.17644>
- Repository: <https://github.com/HPMLL/BurstGPT>
- Pinned revision: `d895a53bb7b8ec137d0d2fe203b335835a78c10a`
- License: CC BY 4.0 (see `LICENSE` in this directory)

The benchmark does not redistribute the full `BurstGPT_1.csv`. It checks in a
small derived fixture of 20 deterministic four-hour windows. Attribution and
the exact byte-level rebuild procedure are in `references/PROVENANCE.md`, and
the rebuild is implemented by `scripts/prepare_workload_fixture.py`.
