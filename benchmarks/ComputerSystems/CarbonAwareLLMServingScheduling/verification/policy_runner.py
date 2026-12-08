"""Run a candidate policy in a subprocess over the simulation suite.

The worker is a process and protocol boundary, not a general-purpose security
sandbox. Hosted evaluation must impose repository-level container isolation.
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

TASK_ROOT = Path(__file__).resolve().parents[1]
VERIFICATION_DIR = Path(__file__).resolve().parent
if str(VERIFICATION_DIR) not in sys.path:
    sys.path.insert(0, str(VERIFICATION_DIR))

from simulator import CandidateRejected, EpisodeResult, load_public_config  # noqa: E402


class WorkerFailure(RuntimeError):
    pass


class PolicyUnavailable(RuntimeError):
    pass


def _send(stream: Any, message: dict[str, Any], max_bytes: int) -> None:
    payload = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(payload) > max_bytes:
        raise WorkerFailure(f"observation/frame exceeds limit of {max_bytes} bytes")
    stream.write(struct.pack("!I", len(payload)))
    stream.write(payload)
    stream.flush()


def _read_exact(stream: Any, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            raise WorkerFailure("candidate worker exited without a protocol response")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _recv(stream: Any, max_bytes: int) -> dict[str, Any]:
    size = struct.unpack("!I", _read_exact(stream, 4))[0]
    if size > max_bytes:
        raise WorkerFailure(f"response frame exceeds limit of {max_bytes} bytes")
    payload = _read_exact(stream, size)
    message = json.loads(payload.decode("utf-8"))
    if not isinstance(message, dict):
        raise WorkerFailure("candidate response frame must be a JSON object")
    return message


def _authenticated(message: dict[str, Any], token: str) -> bool:
    return secrets.compare_digest(str(message.get("token", "")), token)


def _recv_with_timeout(stream: Any, max_bytes: int, timeout_s: float) -> dict[str, Any]:
    sock = getattr(stream, "_sock", None)
    if sock is None:
        return _recv(stream, max_bytes)
    sock.settimeout(timeout_s)
    try:
        return _recv(stream, max_bytes)
    finally:
        sock.settimeout(None)


class RemotePolicy:
    """Simulator-facing policy backed by a dedicated worker process."""

    def __init__(
        self,
        process: subprocess.Popen[bytes],
        stream: Any,
        conn: socket.socket,
        *,
        token: str,
        decision_timeout_s: float,
        max_observation_bytes: int,
        max_response_bytes: int,
    ) -> None:
        self.process = process
        self.stream = stream
        self.conn = conn
        self.token = token
        self.decision_timeout_s = decision_timeout_s
        self.max_observation_bytes = max_observation_bytes
        self.max_response_bytes = max_response_bytes

    def decide_actions(self, observation: dict[str, Any]) -> list[dict[str, Any]]:
        _send(
            self.stream,
            {"type": "decide", "observation": observation, "token": self.token},
            self.max_observation_bytes,
        )
        if self.process.poll() is not None:
            raise WorkerFailure(
                f"candidate worker exited with code {self.process.returncode}"
            )
        try:
            message = _recv_with_timeout(
                self.stream, self.max_response_bytes, self.decision_timeout_s
            )
        except (TimeoutError, socket.timeout, OSError) as exc:
            if self.process.poll() is not None:
                raise WorkerFailure(
                    f"candidate worker exited with code {self.process.returncode}"
                ) from exc
            raise WorkerFailure(
                f"candidate decision exceeded timeout {self.decision_timeout_s:.3f}s"
            ) from exc
        if not _authenticated(message, self.token):
            raise WorkerFailure("unauthenticated worker response")
        if message.get("type") == "error":
            detail = str(message.get("message", "unknown worker error"))
            raise CandidateRejected(f"candidate error: {detail}")
        if message.get("type") != "actions":
            raise WorkerFailure(f"unexpected worker response: {message.get('type')!r}")
        actions = message.get("actions")
        if not isinstance(actions, list):
            raise CandidateRejected("candidate returned non-list actions")
        return actions

    def close(self) -> None:
        try:
            _send(
                self.stream,
                {"type": "stop", "token": self.token},
                self.max_observation_bytes,
            )
            if self.process.poll() is None:
                message = _recv_with_timeout(
                    self.stream,
                    self.max_response_bytes,
                    min(1.0, self.decision_timeout_s),
                )
                if not _authenticated(message, self.token):
                    raise WorkerFailure("unauthenticated worker shutdown response")
                if message.get("type") != "stopped":
                    raise WorkerFailure(
                        f"unexpected worker shutdown response: {message.get('type')!r}"
                    )
            self.process.wait(timeout=1.0)
        except Exception:
            if self.process.poll() is None:
                self.process.kill()
                self.process.wait(timeout=5.0)
        finally:
            try:
                self.stream.close()
            except Exception:
                pass
            try:
                self.conn.close()
            except Exception:
                pass


def start_worker(
    candidate_path: Path,
    *,
    config: dict[str, Any] | None = None,
    log_path: Path | None = None,
) -> RemotePolicy:
    public = config or load_public_config()
    worker_cfg = public["worker"]
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    handshake_timeout_s = float(worker_cfg.get("handshake_timeout_s", 15.0))
    listener.settimeout(handshake_timeout_s)
    port = int(listener.getsockname()[1])
    token = secrets.token_hex(32)
    env = dict(os.environ)
    env["CARBON_WORKER_HOST"] = "127.0.0.1"
    env["CARBON_WORKER_PORT"] = str(port)
    env["CARBON_WORKER_TOKEN"] = token
    env["CARBON_CANDIDATE"] = str(candidate_path.resolve())
    env.setdefault("PYTHONHASHSEED", "0")
    stdout_target = subprocess.DEVNULL if log_path is None else open(log_path, "wb")
    process: subprocess.Popen[bytes] | None = None
    conn: socket.socket | None = None
    stream = None
    try:
        process = subprocess.Popen(
            [sys.executable, "-B", str(VERIFICATION_DIR / "worker.py")],
            stdin=subprocess.DEVNULL,
            stdout=stdout_target,
            stderr=subprocess.STDOUT,
            cwd=str(TASK_ROOT),
            env=env,
            start_new_session=True,
        )
        conn, _ = listener.accept()
        conn.settimeout(handshake_timeout_s)
        stream = conn.makefile("rwb", buffering=0)
        hello = _recv(stream, int(worker_cfg["max_response_bytes"]))
        if not _authenticated(hello, token):
            raise WorkerFailure("worker failed authenticated handshake")
        if hello.get("type") == "error":
            error_type = str(hello.get("error_type", "WorkerSetupError"))
            detail = str(hello.get("message", "unknown worker setup error"))
            raise WorkerFailure(f"worker setup failed: {error_type}: {detail}")
        if hello.get("type") != "ready":
            raise WorkerFailure("worker failed authenticated handshake")
    except Exception:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=5.0)
        if stream is not None:
            stream.close()
        if conn is not None:
            conn.close()
        raise
    finally:
        listener.close()
        if stdout_target is not subprocess.DEVNULL:
            stdout_target.close()
    assert process is not None and stream is not None and conn is not None
    sock = getattr(stream, "_sock", None)
    if sock is not None:
        sock.settimeout(None)
    return RemotePolicy(
        process,
        stream,
        conn,
        token=token,
        decision_timeout_s=float(worker_cfg["decision_timeout_s"]),
        max_observation_bytes=int(worker_cfg["max_observation_bytes"]),
        max_response_bytes=int(worker_cfg["max_response_bytes"]),
    )


def run_candidate_on_episode(
    candidate_path: Path,
    *,
    scenario_id: str,
    config: dict[str, Any] | None = None,
    log_dir: Path | None = None,
) -> tuple[EpisodeResult, dict[str, Any]]:
    from simulator import load_fixture, load_scenario, run_episode

    public = config or load_public_config()
    scenario = load_scenario(scenario_id, public_config=public)
    log_path = None
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"{scenario_id}.worker.log"
    policy = start_worker(candidate_path, config=public, log_path=log_path)
    started = time.monotonic()
    episode_timeout_s = float(public["worker"].get("episode_timeout_s", 120.0))
    watchdog: threading.Timer | None = None

    def _abort_episode() -> None:
        if policy.process.poll() is None:
            policy.process.kill()

    watchdog = threading.Timer(episode_timeout_s, _abort_episode)
    watchdog.daemon = True
    watchdog.start()
    try:
        result = run_episode(policy, scenario, config=public, fixture=load_fixture())
    except Exception as exc:
        if time.monotonic() - started >= episode_timeout_s and policy.process.poll() is not None:
            raise WorkerFailure(
                f"candidate episode exceeded timeout {episode_timeout_s:.3f}s"
            ) from exc
        raise
    finally:
        if watchdog is not None:
            watchdog.cancel()
        policy.close()
    elapsed = time.monotonic() - started
    return result, {
        "scenario_id": scenario_id,
        "elapsed_s": elapsed,
        "worker_log": str(log_path) if log_path else None,
    }
