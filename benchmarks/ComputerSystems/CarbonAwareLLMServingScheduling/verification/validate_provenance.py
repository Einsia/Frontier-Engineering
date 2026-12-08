"""Validate benchmark provenance, source hashes, and evaluator conventions."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

TASK_ROOT = Path(__file__).resolve().parents[1]
VERIFICATION_DIR = Path(__file__).resolve().parent
PROVENANCE_PATH = TASK_ROOT / "references" / "provenance.json"
CONFIG_PATH = TASK_ROOT / "references" / "config.json"
FIXTURE_PATH = TASK_ROOT / "references" / "workload_fixtures.json"
CACHE_PATH = VERIFICATION_DIR / "trusted_reference_results.json"

if str(VERIFICATION_DIR) not in sys.path:
    sys.path.insert(0, str(VERIFICATION_DIR))

from benchmark_core import REFERENCE_POLICIES  # noqa: E402

EXPECTED_PAPER_URL = "https://arxiv.org/abs/2610.14571"
EXPECTED_REPOSITORY = "https://github.com/topcuburak/carbon-slo-at-geoscale"
EXPECTED_REVISION = "34428ee4829828ff9c593a7b403f4c337af82a36"
EXPECTED_SCORE_FORMULA = "100 * (C_RR - C_CAND) / C_RR"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def validate() -> list[str]:
    errors: list[str] = []
    try:
        provenance: dict[str, Any] = json.loads(
            PROVENANCE_PATH.read_text(encoding="utf-8")
        )
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"cannot load provenance/config/fixture: {exc}"]

    if provenance.get("schema_version") != 1:
        errors.append("provenance schema_version must be 1")
    if provenance.get("benchmark") != "ComputerSystems/CarbonAwareLLMServingScheduling":
        errors.append("unexpected benchmark id in provenance")

    evidence = provenance.get("evaluator_basis")
    if not isinstance(evidence, list) or len(evidence) < 5:
        errors.append("evaluator_basis must list the upstream-backed components")

    contract = provenance.get("evaluator_contract")
    if not isinstance(contract, dict):
        errors.append("evaluator_contract must be an object")
        contract = {}
    if contract.get("paper_url") != EXPECTED_PAPER_URL:
        errors.append("evaluator_contract paper_url is missing or unexpected")
    if contract.get("repository") != EXPECTED_REPOSITORY:
        errors.append("evaluator_contract repository is missing or unexpected")
    if contract.get("repository_revision") != EXPECTED_REVISION:
        errors.append("evaluator_contract must pin the Carbon-SLO revision")
    if contract.get("reference_policy") != "round_robin":
        errors.append("evaluator_contract reference_policy must be round_robin")
    if contract.get("score_formula") != EXPECTED_SCORE_FORMULA:
        errors.append("evaluator_contract score_formula is unexpected")
    classification = str(contract.get("formula_classification", "")).lower()
    if "adaptation" not in classification:
        errors.append("score formula must be classified as a benchmark adaptation")
    if contract.get("slo_miss_invalidates_scenario") is not False:
        errors.append("SLO misses must not invalidate a scenario")

    budgets = contract.get("slo_budgets_ms", {})
    if not isinstance(budgets, dict):
        errors.append("evaluator_contract slo_budgets_ms must be an object")
        budgets = {}
    if float(budgets.get("ttft", -1)) != 3000.0:
        errors.append("evaluator_contract TTFT budget must be 3000 ms")
    if float(budgets.get("tpot", -1)) != 100.0:
        errors.append("evaluator_contract TPOT budget must be 100 ms")

    carbon = contract.get("carbon_accounting", {})
    if not isinstance(carbon, dict):
        errors.append("evaluator_contract carbon_accounting must be an object")
        carbon = {}
    excludes = " ".join(str(item).lower() for item in carbon.get("excludes", []))
    if "host energy" not in excludes:
        errors.append("carbon_accounting must explicitly exclude host energy")
    if carbon.get("exact_paper_reproduction") is not False:
        errors.append("carbon accounting must not claim exact paper reproduction")
    if "synthetic scenario assumption" not in str(
        contract.get("scenario_inputs", "")
    ).lower():
        errors.append("scenario inputs must retain the synthetic-assumption label")
    if "does not start a gpu" not in str(contract.get("simulator", "")).lower():
        errors.append("evaluator contract must state that the simulator starts no GPU")

    artifacts = provenance.get("upstream_artifacts")
    if not isinstance(artifacts, list) or not artifacts:
        errors.append("upstream_artifacts must be a non-empty list")
    else:
        for item in artifacts:
            relative = item.get("path", "")
            path = TASK_ROOT / relative
            if not path.is_file():
                errors.append(f"missing upstream artifact: {relative}")
                continue
            expected = str(item.get("sha256", "")).lower()
            if _sha256(path) != expected:
                errors.append(f"upstream hash mismatch: {relative}")

    for relative in (
        "references/upstream/carbon_slo/NOTICE.md",
        "references/upstream/burstgpt/NOTICE.md",
        "references/upstream/burstgpt/LICENSE",
        "references/PROVENANCE.md",
    ):
        if not (TASK_ROOT / relative).is_file():
            errors.append(f"missing provenance support file: {relative}")

    episode = config.get("episode", {})
    if float(episode.get("ttft_slo_ms", -1)) != 3000.0:
        errors.append("TTFT budget must match Carbon-SLO's 3000 ms setting")
    if float(episode.get("tpot_slo_ms", -1)) != 100.0:
        errors.append("TPOT budget must match Carbon-SLO's 100 ms setting")

    fixture_provenance = fixture.get("provenance", {})
    if fixture_provenance.get("repository") != "https://github.com/HPMLL/BurstGPT":
        errors.append("fixture repository attribution is missing")
    if fixture_provenance.get("license") != "CC BY 4.0":
        errors.append("fixture license attribution is missing")
    if len(fixture.get("windows", [])) != 20:
        errors.append("expected exactly 20 fixture windows")

    if set(REFERENCE_POLICIES) != {"round_robin"}:
        errors.append("only the upstream-based RoundRobin reference is allowed")

    for relative in (
        "verification/benchmark_core.py",
        "verification/evaluator.py",
        "verification/simulator.py",
    ):
        text = (TASK_ROOT / relative).read_text(encoding="utf-8")
        if "ForecastAnchor" in text or "forecast_anchor" in text:
            errors.append(f"legacy invented anchor remains in {relative}")
        lowered = text.lower()
        if "paper's operational-carbon percentage saving" in lowered:
            errors.append(f"overstrong paper-formula claim remains in {relative}")

    if CACHE_PATH.is_file():
        try:
            cache = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
            for scenario_id, entry in cache.get("scenarios", {}).items():
                if set(entry) != {"round_robin"}:
                    errors.append(
                        f"reference cache for {scenario_id} must contain only round_robin"
                    )
                    break
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"reference cache is unreadable: {exc}")

    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()
    errors = validate()
    if errors:
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        return 1
    if not args.quiet:
        print(f"OK: validated {PROVENANCE_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
