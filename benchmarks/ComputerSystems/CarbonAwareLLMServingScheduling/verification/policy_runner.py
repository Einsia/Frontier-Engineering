"""Run a candidate policy in a subprocess over the simulation suite.

By default the candidate runs behind a bubblewrap filesystem/network
namespace on Linux.  The isolated path stages only the worker and candidate
source, uses an authenticated AF_UNIX socket, and never exposes the task tree
or evaluator environment.  Missing isolation support fails closed.

``unsafe_local=True`` is an explicit development/test escape hatch.  It runs
the worker in the current filesystem and localhost TCP, so it must not be
presented as evidence that candidate filesystem isolation works.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

TASK_ROOT = Path(__file__).resolve().parents[1]
VERIFICATION_DIR = Path(__file__).resolve().parent
SHARED_DIR = TASK_ROOT.parents[1] / "_shared"
if str(VERIFICATION_DIR) not in sys.path:
    sys.path.insert(0, str(VERIFICATION_DIR))

from simulator import CandidateRejected, EpisodeResult, load_public_config  # noqa: E402


class WorkerFailure(RuntimeError):
    pass


class IsolationUnavailable(WorkerFailure):
    """The requested secure worker filesystem/isolation backend is unavailable."""


class PolicyUnavailable(RuntimeError):
    pass


def validate_isolation_backend(*, unsafe_local: bool = False) -> None:
    """Fail closed unless the requested worker isolation mode is usable."""

    if unsafe_local:
        return
    if sys.platform != "linux":
        raise IsolationUnavailable(
            "secure candidate isolation requires Linux with bubblewrap; "
            "use --unsafe-local only for local development and tests"
        )
    if shutil.which("bwrap") is None:
        raise IsolationUnavailable(
            "secure candidate isolation requires bubblewrap (bwrap); "
            "use --unsafe-local only for local development and tests"
        )


def _candidate_sandbox_shared_dir() -> Path:
    """Locate the shared candidate helper in source and staged layouts.

    The unified runner copies one benchmark into a temporary directory before
    executing it. In that layout TASK_ROOT is no longer below the repository
    benchmarks directory, so the evaluator must consult framework-provided
    repository and source locations before failing closed.
    """

    candidates: list[Path] = []

    def add(path: Path) -> None:
        candidates.append(path.expanduser())

    env_root = str(os.environ.get("FRONTIER_ENGINEERING_ROOT", "")).strip()
    if env_root:
        add(Path(env_root).resolve() / "benchmarks" / "_shared")

    source_benchmark = str(
        os.environ.get("FRONTIER_EVAL_UNIFIED_SOURCE_BENCHMARK_DIR", "")
    ).strip()
    if source_benchmark:
        source = Path(source_benchmark).expanduser().resolve()
        if len(source.parents) >= 2:
            add(source.parents[1] / "_shared")

    for base in (TASK_ROOT, Path(__file__).resolve().parent):
        add(base / "benchmarks" / "_shared")
        for parent in base.parents:
            add(parent / "benchmarks" / "_shared")
            if parent.name == "benchmarks":
                add(parent / "_shared")

    add(SHARED_DIR)

    seen: set[Path] = set()
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        if (resolved / "candidate_sandbox.py").is_file():
            return resolved

    raise IsolationUnavailable(
        "cannot locate benchmarks/_shared/candidate_sandbox.py; set "
        "FRONTIER_ENGINEERING_ROOT to the repository root"
    )


def _cleanup_stage(stage: Path | None, socket_path: Path | None) -> None:
    if socket_path is not None:
        try:
            socket_path.unlink()
        except OSError:
            pass
    if stage is not None:
        shutil.rmtree(stage, ignore_errors=True)


def _staged_namespace_command(command: list[str], stage: Path) -> list[str]:
    """Build a bubblewrap command without importing resource on Windows."""

    shared_dir = _candidate_sandbox_shared_dir()
    if str(shared_dir) not in sys.path:
        sys.path.insert(0, str(shared_dir))
    try:
        from candidate_sandbox import namespace_command
    except Exception as exc:
        raise IsolationUnavailable(
            "cannot load the shared candidate sandbox helper"
        ) from exc
    try:
        return namespace_command(command, stage, readonly_paths=())
    except Exception as exc:
        raise IsolationUnavailable(
            "candidate isolation backend is unavailable"
        ) from exc


def _staged_env(stage: Path, socket_path: Path, token: str) -> dict[str, str]:
    """Return only runtime variables needed by the staged worker."""

    env = {
        name: os.environ[name]
        for name in ("PATH", "LANG", "LC_ALL", "LD_LIBRARY_PATH")
        if name in os.environ
    }

    env.update(
        {
            "PYTHONHASHSEED": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
            "HOME": str(stage),
            "XDG_CACHE_HOME": str(stage / ".cache"),
            "TMPDIR": "/tmp",
            "CARBON_WORKER_SOCKET": str(socket_path),
            "CARBON_WORKER_TOKEN": token,
            "CARBON_CANDIDATE": str(stage / "candidate.py"),
        }
    )
    return env


def _terminate_process(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        try:
            process.kill()
        except OSError:
            pass
    try:
        process.wait(timeout=5.0)
    except (subprocess.TimeoutExpired, OSError):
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
        cleanup: Callable[[], None] | None = None,
    ) -> None:
        self.process = process
        self.stream = stream
        self.conn = conn
        self.token = token
        self.decision_timeout_s = decision_timeout_s
        self.max_observation_bytes = max_observation_bytes
        self.max_response_bytes = max_response_bytes
        self._cleanup = cleanup
        self._closed = False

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

    def _cleanup_once(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._cleanup is not None:
            try:
                self._cleanup()
            except Exception:
                pass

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
            try:
                self.process.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                _terminate_process(self.process)
        except Exception:
            _terminate_process(self.process)
        finally:
            try:
                self.stream.close()
            except Exception:
                pass
            try:
                self.conn.close()
            except Exception:
                pass
            self._cleanup_once()


def start_worker(
    candidate_path: Path,
    *,
    config: dict[str, Any] | None = None,
    log_path: Path | None = None,
    unsafe_local: bool = False,
) -> RemotePolicy:
    """Start one candidate worker.

    Secure mode is the default and uses a staged bubblewrap namespace.  The
    development-only localhost/filesystem path must be requested explicitly
    with ``unsafe_local=True``.
    """

    validate_isolation_backend(unsafe_local=unsafe_local)
    candidate = Path(candidate_path)
    if not candidate.is_file():
        raise WorkerFailure(f"candidate does not exist or is not a file: {candidate}")

    public = config or load_public_config()
    worker_cfg = public["worker"]
    token = secrets.token_hex(32)
    handshake_timeout_s = float(worker_cfg.get("handshake_timeout_s", 15.0))
    stage: Path | None = None
    socket_path: Path | None = None
    listener: socket.socket | None = None
    process: subprocess.Popen[bytes] | None = None
    conn: socket.socket | None = None
    stream = None
    stdout_target: Any = subprocess.DEVNULL
    cleanup: Callable[[], None] | None = None

    try:
        if unsafe_local:
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            port = int(listener.getsockname()[1])
            env = dict(os.environ)
            env.update(
                {
                    "CARBON_WORKER_HOST": "127.0.0.1",
                    "CARBON_WORKER_PORT": str(port),
                    "CARBON_WORKER_TOKEN": token,
                    "CARBON_CANDIDATE": str(candidate.resolve()),
                    "PYTHONHASHSEED": "0",
                }
            )
            command = [sys.executable, "-B", str(VERIFICATION_DIR / "worker.py")]
            cwd = TASK_ROOT
        else:
            stage = Path(tempfile.mkdtemp(prefix="carbon_worker_"))
            os.chmod(stage, 0o700)
            shutil.copy2(VERIFICATION_DIR / "worker.py", stage / "worker.py")
            shutil.copy2(candidate, stage / "candidate.py")
            socket_path = stage / "worker.sock"
            if len(os.fsencode(str(socket_path))) >= 100:
                raise IsolationUnavailable(
                    "staged AF_UNIX socket path is too long for the platform"
                )
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(str(socket_path))
            listener.listen(1)
            env = _staged_env(stage, socket_path, token)
            command = _staged_namespace_command(
                [sys.executable, "-B", str(stage / "worker.py")], stage
            )
            cwd = stage
            cleanup = lambda: _cleanup_stage(stage, socket_path)

        listener.settimeout(handshake_timeout_s)
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            stdout_target = open(log_path, "wb")

        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=stdout_target,
            stderr=subprocess.STDOUT,
            cwd=str(cwd),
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
        if process is not None:
            _terminate_process(process)
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        if listener is not None:
            try:
                listener.close()
            except Exception:
                pass
        if stdout_target is not subprocess.DEVNULL:
            try:
                stdout_target.close()
            except Exception:
                pass
        if cleanup is not None:
            cleanup()
        elif stage is not None:
            _cleanup_stage(stage, socket_path)
        raise
    finally:
        if listener is not None:
            try:
                listener.close()
            except Exception:
                pass
        if stdout_target is not subprocess.DEVNULL:
            try:
                stdout_target.close()
            except Exception:
                pass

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
        cleanup=cleanup,
    )


def run_candidate_on_episode(
    candidate_path: Path,
    *,
    scenario_id: str,
    config: dict[str, Any] | None = None,
    log_dir: Path | None = None,
    unsafe_local: bool = False,
) -> tuple[EpisodeResult, dict[str, Any]]:
    from simulator import load_fixture, load_scenario, run_episode

    public = config or load_public_config()
    scenario = load_scenario(scenario_id, public_config=public)
    log_path = None
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"{scenario_id}.worker.log"
    policy = start_worker(
        candidate_path,
        config=public,
        log_path=log_path,
        unsafe_local=unsafe_local,
    )
    started = time.monotonic()
    episode_timeout_s = float(public["worker"].get("episode_timeout_s", 120.0))
    watchdog: threading.Timer | None = None

    def _abort_episode() -> None:
        if policy.process.poll() is None:
            _terminate_process(policy.process)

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
        "worker_isolation": "unsafe-local" if unsafe_local else "bubblewrap-af-unix",
    }
