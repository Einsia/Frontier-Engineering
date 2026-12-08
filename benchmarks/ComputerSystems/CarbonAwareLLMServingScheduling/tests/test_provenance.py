"""Tests for evaluator authenticity and source provenance."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

TEST_ROOT = Path(__file__).resolve().parent
TASK_ROOT = TEST_ROOT.parent
VERIFICATION_DIR = TASK_ROOT / "verification"
if str(VERIFICATION_DIR) not in sys.path:
    sys.path.insert(0, str(VERIFICATION_DIR))

import validate_provenance  # noqa: E402
from benchmark_core import REFERENCE_POLICIES, evaluation_provenance  # noqa: E402
from simulator import load_public_config  # noqa: E402


class ProvenanceTests(unittest.TestCase):
    def test_provenance_validation_passes(self) -> None:
        self.assertEqual(validate_provenance.validate(), [])

    def test_only_round_robin_reference_is_registered(self) -> None:
        self.assertEqual(set(REFERENCE_POLICIES), {"round_robin"})

    def test_provenance_names_papers_and_pinned_revisions(self) -> None:
        data = json.loads(
            (TASK_ROOT / "references" / "provenance.json").read_text(
                encoding="utf-8"
            )
        )
        text = json.dumps(data)
        self.assertIn("Dissecting the Carbon-SLO Tension", text)
        self.assertIn("BurstGPT", text)
        self.assertIn("34428ee4829828ff9c593a7b403f4c337af82a36", text)
        self.assertIn("d895a53bb7b8ec137d0d2fe203b335835a78c10a", text)

    def test_evaluator_contract_exposes_machine_readable_sources(self) -> None:
        contract = evaluation_provenance(load_public_config())
        self.assertEqual(contract["paper_url"], "https://arxiv.org/abs/2610.14571")
        self.assertEqual(
            contract["repository"],
            "https://github.com/topcuburak/carbon-slo-at-geoscale",
        )
        self.assertEqual(
            contract["repository_revision"],
            "34428ee4829828ff9c593a7b403f4c337af82a36",
        )
        self.assertEqual(contract["reference_policy"], "round_robin")

    def test_score_contract_is_an_adaptation_not_a_paper_verbatim_formula(self) -> None:
        contract = evaluation_provenance(load_public_config())
        self.assertEqual(contract["score_formula"], "100 * (C_RR - C_CAND) / C_RR")
        self.assertIn("adaptation", contract["formula_classification"].lower())
        self.assertFalse(contract["slo_miss_invalidates_scenario"])
        self.assertEqual(contract["slo_budgets_ms"], {"ttft": 3000.0, "tpot": 100.0})

    def test_carbon_scope_rejects_exact_paper_reproduction_claim(self) -> None:
        contract = evaluation_provenance(load_public_config())
        carbon = contract["carbon_accounting"]
        self.assertIn("independent host energy", carbon["excludes"])
        self.assertFalse(carbon["exact_paper_reproduction"])
        self.assertIn("synthetic scenario assumption", contract["scenario_inputs"])
        self.assertIn("does not start a GPU", contract["simulator"])

    def test_synthetic_inputs_are_labelled(self) -> None:
        text = (
            TASK_ROOT / "references" / "PROVENANCE.md"
        ).read_text(encoding="utf-8")
        self.assertIn("synthetic scenario assumption", text)
        self.assertIn("does not start a GPU", text)
        self.assertIn("excludes independent host energy", text)

    def test_docs_do_not_claim_the_score_is_the_papers_exact_formula(self) -> None:
        for relative in (
            "references/PROVENANCE.md",
            "references/provenance.json",
            "README.md",
            "README_zh-CN.md",
            "Task_zh-CN.md",
        ):
            text = (TASK_ROOT / relative).read_text(encoding="utf-8").lower()
            self.assertNotIn("paper's operational-carbon percentage saving", text)


if __name__ == "__main__":
    unittest.main()
