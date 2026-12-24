# EVOLVE-BLOCK-START
"""Starter policy for carbon-aware LLM serving scheduling."""

from __future__ import annotations

from typing import Any

_cursor = 0


def reset_policy() -> None:
    """Reset episode-local state before every scenario."""
    global _cursor
    _cursor = 0


def decide_actions(observation: dict[str, Any]) -> list[dict[str, Any]]:
    """Sorted-region round-robin while releasing requests immediately.

    This mirrors the upstream Carbon-SLO round_robin.py behavior used by the
    trusted reference.
    """
    global _cursor
    regions = sorted(str(region["region_id"]) for region in observation["regions"])
    if not regions:
        raise ValueError("observation contains no serving regions")
    actions: list[dict[str, Any]] = []
    for request in observation["requests"]:
        region = regions[_cursor % len(regions)]
        _cursor += 1
        actions.append(
            {
                "request_id": str(request["request_id"]),
                "region": region,
                "release_at_s": float(request["arrived_at_s"]),
            }
        )
    return actions
# EVOLVE-BLOCK-END
