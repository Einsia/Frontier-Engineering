"""Lowest-current-carbon regional routing baseline.

For each observed pending request, route to the region with the lowest
current carbon intensity and release it at its arrival time. This is a
published non-learning sanity baseline; it is not the trusted RoundRobin
scoring reference.
"""

from __future__ import annotations

from typing import Any


def reset_policy() -> None:
    """No episode-local state is needed for this stateless baseline."""


def decide_actions(observation: dict[str, Any]) -> list[dict[str, Any]]:
    regions = observation["regions"]
    if not regions:
        raise ValueError("observation contains no serving regions")
    region = min(
        regions,
        key=lambda item: (
            float(item["carbon_intensity_g_per_kwh"]),
            str(item["region_id"]),
        ),
    )
    region_id = str(region["region_id"])
    return [
        {
            "request_id": str(request["request_id"]),
            "region": region_id,
            "release_at_s": float(request["arrived_at_s"]),
        }
        for request in observation["requests"]
    ]
