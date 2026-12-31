"""Feasible incumbent. Replace the decision procedure inside the evolution block."""

import json
from pathlib import Path


# EVOLVE-BLOCK-START
def design(board):
    return board["legacy"]


# EVOLVE-BLOCK-END

if __name__ == "__main__":
    boards = json.loads(Path("boards.json").read_text())
    result = {b["name"]: design(b) for b in boards}
    Path("submission.json").write_text(json.dumps(result, separators=(",", ":")))
