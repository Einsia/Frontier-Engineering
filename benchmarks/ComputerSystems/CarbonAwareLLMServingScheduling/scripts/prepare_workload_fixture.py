"""Rebuild the checked-in BurstGPT-derived workload fixture.

Usage:
    python scripts/prepare_workload_fixture.py \
        --source-csv /path/to/BurstGPT_1.csv --check

The source is BurstGPT_1.csv from:
https://github.com/HPMLL/BurstGPT
commit d895a53bb7b8ec137d0d2fe203b335835a78c10a
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from collections import defaultdict
from pathlib import Path

TASK_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = TASK_ROOT / "references" / "workload_fixtures.json"
WINDOW_STARTS_S = [
    30600,
    52200,
    115200,
    136800,
    210600,
    460800,
    482400,
    543600,
    565200,
    648000,
    671400,
    718200,
    745200,
    766800,
    910800,
    932400,
    990000,
    1072800,
    1094400,
    1125000,
]
WINDOW_LENGTH_S = 14400
EXPECTED_SOURCE_SHA256 = (
    "46fc9480ef0b748ecb2b51d512ff08c196b031782cbe6f78e28044d768e86d5a"
)
EXPECTED_FIXTURE_SHA256 = (
    "5454d6dc011d9f84c586363b12999f338e08fc2f1fb73dd67d8cbb71d0fcc288"
)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def rebuild(source_csv: Path) -> dict:
    if sha256(source_csv) != EXPECTED_SOURCE_SHA256:
        raise ValueError(
            "source CSV SHA256 does not match the pinned BurstGPT_1.csv revision"
        )

    raw: dict[int, list[tuple[float, int, int]]] = {
        start: [] for start in WINDOW_STARTS_S
    }
    with source_csv.open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            timestamp = float(row["Timestamp"])
            for start in WINDOW_STARTS_S:
                if start <= timestamp < start + WINDOW_LENGTH_S:
                    response_tokens = int(float(row["Response tokens"]))
                    if response_tokens == 0:
                        break
                    raw[start].append(
                        (
                            timestamp,
                            int(float(row["Request tokens"])),
                            response_tokens,
                        )
                    )
                    break

    windows = []
    for start in WINDOW_STARTS_S:
        grouped: dict[float, list[tuple[int, int]]] = defaultdict(list)
        for timestamp, request_tokens, response_tokens in raw[start]:
            # Match Python's round-half-even semantics used by the checked-in
            # fixture, then collapse rows sharing the same 0.5 s timestamp.
            quantized = round(timestamp / 0.5) * 0.5
            grouped[quantized].append((request_tokens, response_tokens))

        requests = []
        for quantized in sorted(grouped):
            rows = grouped[quantized]
            mean_request = sum(row[0] for row in rows) / len(rows)
            mean_response = sum(row[1] for row in rows) / len(rows)
            request_tokens = max(8, round(0.5 * mean_request))
            response_tokens = max(4, round(0.5 * mean_response))
            requests.append(
                [
                    round(quantized - start, 1),
                    request_tokens,
                    response_tokens,
                ]
            )

        windows.append(
            {
                "source_start_s": start,
                "source_rows": len(raw[start]),
                "requests": requests,
            }
        )

    return {
        "provenance": {
            "dataset": "BurstGPT_1.csv",
            "paper": "https://arxiv.org/abs/2401.17644",
            "repository": "https://github.com/HPMLL/BurstGPT",
            "license": "CC BY 4.0",
            "selection": (
                "20 deterministic four-hour windows, failures removed, token "
                "lengths scaled by 0.5, duplicate timestamps collapsed to mean "
                "sequence lengths"
            ),
            "warning": "Derived fixture, not the original trace.",
        },
        "windows": windows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-csv", required=True, type=Path)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()

    fixture = rebuild(args.source_csv)
    encoded = json.dumps(
        fixture, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    actual = hashlib.sha256(encoded).hexdigest()
    if actual != EXPECTED_FIXTURE_SHA256:
        raise ValueError(
            f"rebuilt fixture SHA256 mismatch: expected {EXPECTED_FIXTURE_SHA256}, "
            f"got {actual}"
        )
    if args.check:
        checked_in = args.output.read_bytes()
        if checked_in != encoded:
            raise ValueError(f"checked-in fixture differs from rebuilt bytes: {args.output}")
        print(f"verified {args.output} ({actual})")
    else:
        args.output.write_bytes(encoded)
        print(f"wrote {args.output} ({actual})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
