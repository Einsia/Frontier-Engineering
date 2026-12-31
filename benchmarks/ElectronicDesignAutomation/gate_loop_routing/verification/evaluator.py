"""Stage four board revisions and recompute their score from the returned paths."""

import argparse
import json
import math
import os
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
TASK = HERE.parent
if "FRONTIER_ENGINEERING_ROOT" in os.environ:
    ROOT = Path(os.environ["FRONTIER_ENGINEERING_ROOT"])
else:
    ROOT = next(
        p
        for p in HERE.parents
        if (p / "benchmarks/_shared").is_dir() and (p / "frontier_eval").is_dir()
    )
sys.path.insert(0, str(ROOT / "benchmarks/_shared"))
sys.path.insert(0, str(HERE))
from candidate_sandbox import run_candidate_isolated
from geometry import require, score_case


def decode(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "duplicate field")
    return obj


def grade(boards, raw):
    ans = json.loads(raw.decode("utf8"), object_pairs_hook=decode)
    require(
        type(ans) is dict and set(ans) == {b["name"] for b in boards},
        "one layout per board required",
    )
    rows = [score_case(b, ans[b["name"]]) for b in boards]
    return dict(
        valid=1,
        combined_score=math.fsum(row["combined_score"] for row in rows) / len(rows),
        worst_link=max(row["worst"] for row in rows),
        boards=len(rows),
    ), rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("entry", type=Path)
    args = parser.parse_args()
    files = sorted((TASK / "instances").glob("*.json"))
    boards = [json.loads(p.read_text()) for p in files]
    require(len(boards) == 4, "incomplete set of boards")
    try:
        run = run_candidate_isolated(
            args.entry.resolve(),
            inputs={"boards.json": json.dumps(boards, separators=(",", ":")).encode()},
            expected_outputs=("submission.json",),
            timeout_s=90,
            readonly_paths=(),
            env_allowlist=(
                "LANG",
                "PATH",
                "LD_LIBRARY_PATH",
                "OMP_NUM_THREADS",
                "OPENBLAS_NUM_THREADS",
                "MKL_NUM_THREADS",
            ),
            rlimits={"CPU": 85, "FSIZE": 2097152, "AS": 3221225472, "NOFILE": 128},
        )
        require(run.ok, "unsuccessful process or timeout")
        metrics, details = grade(boards, run.read_output_bytes("submission.json"))
    except (ValueError, RecursionError) as exc:
        metrics, details = (
            dict(valid=0, combined_score=0.0),
            dict(reason=str(exc)[:300]),
        )
    (TASK / "measurements.json").write_text(
        json.dumps(details, indent=2, allow_nan=False) + "\n"
    )
    text = json.dumps(metrics, allow_nan=False)
    (TASK / "metrics.json").write_text(text + "\n")
    print(text, flush=True)


if __name__ == "__main__":
    main()
