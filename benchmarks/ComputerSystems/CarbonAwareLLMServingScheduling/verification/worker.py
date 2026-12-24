"""Candidate worker for incremental scheduling decisions.

This process only translates framed JSON observations into calls to the
candidate's ``decide_actions`` function.  The parent evaluator owns scoring,
scenario parameters, request output lengths and the simulator.  Stdout is
redirected by the parent. In the secure path only an authenticated AF_UNIX
connection inside the staged bubblewrap workspace carries protocol messages;
the explicit ``unsafe-local`` development path uses authenticated localhost TCP.
"""

from __future__ import annotations

import importlib.util
import json
import os
import secrets
import socket
import struct
import sys
import traceback
from pathlib import Path
from typing import Any

MAX_FRAME_BYTES = 8 * 1024 * 1024


def _read_exact(stream: Any, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            raise EOFError("evaluator closed the worker pipe")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _recv(stream: Any) -> dict[str, Any]:
    header = _read_exact(stream, 4)
    size = struct.unpack("!I", header)[0]
    if size > MAX_FRAME_BYTES:
        raise ValueError(f"input frame exceeds {MAX_FRAME_BYTES} bytes")
    payload = _read_exact(stream, size)
    message = json.loads(payload.decode("utf-8"))
    if not isinstance(message, dict):
        raise ValueError("worker input frame must be a JSON object")
    return message


def _send(stream: Any, message: dict[str, Any]) -> None:
    payload = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(payload) > MAX_FRAME_BYTES:
        raise ValueError(f"output frame exceeds {MAX_FRAME_BYTES} bytes")
    stream.write(struct.pack("!I", len(payload)))
    stream.write(payload)
    stream.flush()


def _load_module(path: Path) -> Any:
    spec = importlib.util.spec_from_file_location("carbon_candidate", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load candidate module: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> int:
    socket_path = os.environ.get("CARBON_WORKER_SOCKET", "").strip()
    host = os.environ.get("CARBON_WORKER_HOST", "").strip()
    port_text = os.environ.get("CARBON_WORKER_PORT", "").strip()
    token = os.environ.get("CARBON_WORKER_TOKEN", "").strip()
    candidate_text = os.environ.get("CARBON_CANDIDATE", "").strip()
    if not token or not candidate_text or not (socket_path or (host and port_text)):
        raise RuntimeError(
            "CARBON_WORKER_SOCKET or CARBON_WORKER_HOST/CARBON_WORKER_PORT, "
            "plus CARBON_WORKER_TOKEN and CARBON_CANDIDATE, are required"
        )
    candidate_path = Path(candidate_text).resolve()
    if socket_path:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(10.0)
        sock.connect(socket_path)
    else:
        sock = socket.create_connection((host, int(port_text)), timeout=10.0)
    with sock, sock.makefile("rwb", buffering=0) as pipe:
        sock.settimeout(None)
        try:
            module = _load_module(candidate_path)
            decide = getattr(module, "decide_actions", None)
            reset = getattr(module, "reset_policy", None)
            if not callable(decide):
                raise AttributeError("candidate must define callable decide_actions(observation)")
            if reset is not None:
                if not callable(reset):
                    raise AttributeError("reset_policy exists but is not callable")
                reset()
        except Exception as exc:
            _send(
                pipe,
                {
                    "type": "error",
                    "token": token,
                    "error_type": type(exc).__name__,
                    "message": str(exc),
                    "traceback": traceback.format_exc(),
                },
            )
            return 1

        _send(pipe, {"type": "ready", "token": token})
        try:
            while True:
                message = _recv(pipe)
                if not secrets.compare_digest(str(message.get("token", "")), token):
                    raise ValueError("worker request failed token authentication")
                if message.get("type") == "stop":
                    _send(pipe, {"type": "stopped", "token": token})
                    return 0
                if message.get("type") != "decide":
                    raise ValueError(f"unknown worker message type: {message.get('type')!r}")
                observation = message.get("observation")
                if not isinstance(observation, dict):
                    raise ValueError("decide message is missing an observation object")
                actions = decide(observation)
                if not isinstance(actions, list):
                    raise TypeError("decide_actions must return a list of action objects")
                # Encode before framing so non-JSON candidates fail predictably.
                json.dumps(actions, allow_nan=False)
                _send(pipe, {"type": "actions", "actions": actions, "token": token})
        except Exception as exc:
            _send(
                pipe,
                {
                    "type": "error",
                    "token": token,
                    "error_type": type(exc).__name__,
                    "message": str(exc),
                    "traceback": traceback.format_exc(),
                },
            )
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
