"""Action contract tests for the carbon-aware scheduler."""

from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path

TEST_ROOT = Path(__file__).resolve().parent
TASK_ROOT = TEST_ROOT.parent
VERIFICATION_DIR = TASK_ROOT / "verification"
if str(VERIFICATION_DIR) not in sys.path:
    sys.path.insert(0, str(VERIFICATION_DIR))
if str(TEST_ROOT) not in sys.path:
    sys.path.insert(0, str(TEST_ROOT))

from simulator import CandidateRejected, LLMServingSimulator  # noqa: E402
from support import synthetic_config, synthetic_fixture, synthetic_scenario  # noqa: E402


class ActionValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = synthetic_config()
        self.scenario = synthetic_scenario()
        self.sim = LLMServingSimulator(
            self.config,
            self.scenario,
            synthetic_fixture(),
        )
        self.pending = self.sim.requests

    def action(self, **overrides: object) -> dict[str, object]:
        raw = {
            "request_id": self.pending[0].request_id,
            "region": "clean_region",
            "release_at_s": 0.0,
        }
        raw.update(overrides)
        return raw

    def assert_rejected(self, actions: object) -> None:
        with self.assertRaises(CandidateRejected):
            self.sim._validate_actions(actions, self.pending, 0.0)

    def test_valid_actions_are_parsed(self) -> None:
        actions = [
            {
                "request_id": req.request_id,
                "region": "clean_region",
                "release_at_s": req.arrived_at_s,
            }
            for req in self.pending
        ]
        parsed = self.sim._validate_actions(actions, self.pending, 0.0)
        self.assertEqual(set(parsed), {req.request_id for req in self.pending})

    def test_non_list_is_rejected(self) -> None:
        self.assert_rejected({"request_id": self.pending[0].request_id})

    def test_missing_action_is_rejected(self) -> None:
        self.assert_rejected([self.action()])

    def test_duplicate_action_is_rejected(self) -> None:
        self.assert_rejected([self.action(), self.action()])

    def test_extra_action_is_rejected(self) -> None:
        extra = {
            "request_id": "not_observed",
            "region": "clean_region",
            "release_at_s": 0.0,
        }
        self.assert_rejected([self.action(), extra])

    def test_extra_field_is_rejected(self) -> None:
        actions = [
            self.action(),
            {
                "request_id": self.pending[1].request_id,
                "region": "clean_region",
                "release_at_s": 0.5,
                "estimated_tokens": 99,
            },
        ]
        self.assert_rejected(actions)

    def test_malformed_request_id_is_rejected(self) -> None:
        self.assert_rejected([self.action(request_id=17), self.action()])

    def test_invalid_region_is_rejected(self) -> None:
        actions = [
            self.action(region="unknown_region"),
            {
                "request_id": self.pending[1].request_id,
                "region": "clean_region",
                "release_at_s": 0.5,
            },
        ]
        self.assert_rejected(actions)

    def test_boolean_release_is_rejected(self) -> None:
        actions = [
            self.action(release_at_s=True),
            {
                "request_id": self.pending[1].request_id,
                "region": "clean_region",
                "release_at_s": 0.5,
            },
        ]
        self.assert_rejected(actions)

    def test_non_finite_release_is_rejected(self) -> None:
        actions = [self.action(release_at_s=math.inf), self.action()]
        self.assert_rejected(actions)

    def test_release_before_arrival_is_rejected(self) -> None:
        actions = [
            self.action(release_at_s=-0.1),
            {
                "request_id": self.pending[1].request_id,
                "region": "clean_region",
                "release_at_s": 0.5,
            },
        ]
        self.assert_rejected(actions)

    def test_release_beyond_request_latest_release_is_rejected(self) -> None:
        actions = [
            self.action(release_at_s=1.01),
            {
                "request_id": self.pending[1].request_id,
                "region": "clean_region",
                "release_at_s": 0.5,
            },
        ]
        self.assert_rejected(actions)

    def test_release_beyond_decision_window_is_rejected(self) -> None:
        self.pending[0].latest_release_s = 99.0
        actions = [
            self.action(release_at_s=2.0),
            {
                "request_id": self.pending[1].request_id,
                "region": "clean_region",
                "release_at_s": 0.5,
            },
        ]
        self.assert_rejected(actions)


if __name__ == "__main__":
    unittest.main()
