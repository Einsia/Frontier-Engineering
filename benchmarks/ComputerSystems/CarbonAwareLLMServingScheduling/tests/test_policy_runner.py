"""Subprocess protocol tests for candidate policies."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

TEST_ROOT = Path(__file__).resolve().parent
TASK_ROOT = TEST_ROOT.parent
VERIFICATION_DIR = TASK_ROOT / "verification"
if str(VERIFICATION_DIR) not in sys.path:
    sys.path.insert(0, str(VERIFICATION_DIR))
if str(TEST_ROOT) not in sys.path:
    sys.path.insert(0, str(TEST_ROOT))

from policy_runner import (  # noqa: E402
    CandidateRejected,
    IsolationUnavailable,
    RemotePolicy,
    WorkerFailure,
    _authenticated,
    _recv,
    _send,
    start_worker,
)
from support import simple_observation, synthetic_config  # noqa: E402

VALID = """\
def reset_policy():
    return None

def decide_actions(observation):
    return [
        {
            "request_id": request["request_id"],
            "region": "clean_region",
            "release_at_s": request["arrived_at_s"],
        }
        for request in observation["requests"]
    ]
"""


class PolicyRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.config = synthetic_config()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def write_candidate(self, body: str, name: str = "candidate.py") -> Path:
        path = self.root / name
        path.write_text(body, encoding="utf-8")
        return path

    def test_token_authentication_helper(self) -> None:
        self.assertTrue(_authenticated({"token": "abc"}, "abc"))
        self.assertFalse(_authenticated({"token": "abc"}, "def"))
        self.assertFalse(_authenticated({}, "def"))

    def test_valid_worker_round_trip_and_noisy_stdout(self) -> None:
        noisy = "print('noise before protocol')\n" + VALID
        candidate = self.write_candidate(noisy)
        log_path = self.root / "worker.log"
        policy = start_worker(
            candidate,
            config=self.config,
            log_path=log_path,
            unsafe_local=True,
        )
        try:
            actions = policy.decide_actions(simple_observation())
        finally:
            policy.close()
        self.assertEqual(actions[0]["request_id"], "req_1")
        self.assertIn("noise before protocol", log_path.read_text(encoding="utf-8"))

    def test_import_error_is_a_setup_failure(self) -> None:
        candidate = self.write_candidate("raise RuntimeError('broken import')\n")
        with self.assertRaisesRegex(WorkerFailure, "worker setup failed: RuntimeError"):
            start_worker(candidate, config=self.config, unsafe_local=True)

    def test_missing_decide_actions_is_a_setup_failure(self) -> None:
        candidate = self.write_candidate("def reset_policy():\n    return None\n")
        with self.assertRaisesRegex(WorkerFailure, "worker setup failed: AttributeError"):
            start_worker(candidate, config=self.config, unsafe_local=True)

    def test_non_list_actions_are_rejected(self) -> None:
        candidate = self.write_candidate(
            "def decide_actions(observation):\n    return {'bad': True}\n"
        )
        policy = start_worker(candidate, config=self.config, unsafe_local=True)
        try:
            with self.assertRaises(CandidateRejected):
                policy.decide_actions(simple_observation())
        finally:
            policy.close()

    def test_decision_timeout(self) -> None:
        candidate = self.write_candidate(
            "import time\n"
            "def decide_actions(observation):\n"
            "    time.sleep(5)\n"
            "    return []\n"
        )
        self.config["worker"]["decision_timeout_s"] = 0.2
        policy = start_worker(candidate, config=self.config, unsafe_local=True)
        try:
            with self.assertRaisesRegex(WorkerFailure, "exceeded timeout"):
                policy.decide_actions(simple_observation())
        finally:
            policy.close()

    def test_forged_error_frame_is_rejected(self) -> None:
        class Process:
            def poll(self) -> None:
                return None

            def wait(self, timeout: float | None = None) -> int:
                return 0

        class Stream:
            def __init__(self) -> None:
                import io
                import struct

                payload = json.dumps(
                    {"type": "error", "token": "wrong", "message": "forged"}
                ).encode("utf-8")
                self.buffer = io.BytesIO(struct.pack("!I", len(payload)) + payload)

            def write(self, payload: bytes) -> int:
                return len(payload)

            def flush(self) -> None:
                return None

            def read(self, size: int) -> bytes:
                return self.buffer.read(size)

            def close(self) -> None:
                self.buffer.close()

        class Connection:
            def close(self) -> None:
                return None

        policy = RemotePolicy(
            Process(),
            Stream(),
            Connection(),
            token="right",
            decision_timeout_s=1.0,
            max_observation_bytes=10000,
            max_response_bytes=10000,
        )
        with self.assertRaisesRegex(WorkerFailure, "unauthenticated"):
            policy.decide_actions(simple_observation())

    def test_secure_backend_is_required_by_default(self) -> None:
        if sys.platform == "linux" and shutil.which("bwrap"):
            self.skipTest("secure isolation backend is available")
        candidate = self.write_candidate(VALID)
        with self.assertRaises(IsolationUnavailable):
            start_worker(candidate, config=self.config)

    def test_shared_sandbox_helper_resolves_from_staged_benchmark_copy(self) -> None:
        repo_root = TASK_ROOT.parents[2]
        shared = repo_root / "benchmarks" / "_shared"
        self.assertTrue((shared / "candidate_sandbox.py").is_file())

        import policy_runner

        staged_file = self.root / "benchmark" / "verification" / "policy_runner.py"
        with mock.patch.object(policy_runner, "TASK_ROOT", self.root / "benchmark"), \
                mock.patch.object(
                    policy_runner, "SHARED_DIR", self.root / "missing_shared"
                ), \
                mock.patch.object(policy_runner, "__file__", str(staged_file)), \
                mock.patch.dict(
                    os.environ,
                    {"FRONTIER_ENGINEERING_ROOT": str(repo_root)},
                    clear=False,
                ):
            resolved = policy_runner._candidate_sandbox_shared_dir()

        self.assertEqual(Path(resolved).resolve(), shared.resolve())

    def test_secure_worker_blocks_protected_assets_and_escape_paths(self) -> None:
        if sys.platform != "linux" or shutil.which("bwrap") is None:
            candidate = self.write_candidate(VALID)
            with self.assertRaises(IsolationUnavailable):
                start_worker(candidate, config=self.config)
            return

        protected = [
            VERIFICATION_DIR / "scenario_config.json",
            TASK_ROOT / "references" / "workload_fixtures.json",
            VERIFICATION_DIR / "trusted_reference_results.json",
        ]
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(5.0)
        network_port = int(listener.getsockname()[1])
        self.addCleanup(listener.close)
        candidate = self.write_candidate(
            "from pathlib import Path\n"
            "import os\n"
            "import socket\n"
            "import subprocess\n"
            "_protected = [\n"
            f"    Path({repr(str(protected[0]))}),\n"
            f"    Path({repr(str(protected[1]))}),\n"
            f"    Path({repr(str(protected[2]))}),\n"
            "]\n"
            f"_network_port = {network_port}\n"
            "_escaped = []\n"
            "_symlink_root = None\n"
            "_probe_errors = []\n"
            "\n"
            "def _record(label, action):\n"
            "    try:\n"
            "        result = action()\n"
            "    except (OSError, subprocess.SubprocessError) as exc:\n"
            "        _probe_errors.append((label, type(exc).__name__))\n"
            "        return\n"
            "    if result is False:\n"
            "        _probe_errors.append((label, 'blocked'))\n"
            "        return\n"
            "    _escaped.append(label)\n"
            "\n"
            "def _probe_filesystem():\n"
            "    global _symlink_root\n"
            "    for label, path in (\n"
            "        ('absolute_protected', _protected[0]),\n"
            "        ('absolute_fixture', _protected[1]),\n"
            "        ('absolute_cache', _protected[2]),\n"
            "    ):\n"
            "        _record(label, lambda path=path: path.read_text(encoding='utf-8'))\n"
            "    _record('relative_protected', lambda: Path('verification/scenario_config.json').read_text(encoding='utf-8'))\n"
            "    _record('relative_fixture', lambda: Path('references/workload_fixtures.json').read_text(encoding='utf-8'))\n"
            "    _record('relative_cache', lambda: Path('verification/trusted_reference_results.json').read_text(encoding='utf-8'))\n"
            "    for label, path in (\n"
            "        ('parent_escape_scenario', Path('..') / 'verification' / 'scenario_config.json'),\n"
            "        ('parent_escape_fixture', Path('..') / 'references' / 'workload_fixtures.json'),\n"
            "        ('parent_escape_cache', Path('..') / 'verification' / 'trusted_reference_results.json'),\n"
            "    ):\n"
            "        _record(label, lambda path=path: path.read_text(encoding='utf-8'))\n"
            "    _symlink_root = Path('protected-link')\n"
            "    try:\n"
            "        _symlink_root.symlink_to(_protected[0])\n"
            "    except OSError as exc:\n"
            "        _probe_errors.append(('symlink_setup', type(exc).__name__))\n"
            "    if _symlink_root.exists() or _symlink_root.is_symlink():\n"
            "        _record('symlink_read', lambda: _symlink_root.read_text(encoding='utf-8'))\n"
            "\n"
            "def _probe_process():\n"
            "    protected = _protected[0]\n"
            "    def run_child():\n"
            "        child = subprocess.run(\n"
            "            [\n"
            "                '/usr/bin/python3',\n"
            "                '-c',\n"
            "                'from pathlib import Path; Path(%r).read_text()' % str(protected),\n"
            "            ],\n"
            "            capture_output=True,\n"
            "            timeout=3.0,\n"
            "        )\n"
            "        return child.returncode == 0\n"
            "    _record('subprocess_protected_read', run_child)\n"
            "\n"
            "def _probe_network():\n"
            "    def connect():\n"
            "        sock = socket.create_connection(('127.0.0.1', _network_port), timeout=0.2)\n"
            "        sock.close()\n"
            "        return True\n"
            "    _record('network_localhost', connect)\n"
            "\n"
            "_probe_filesystem()\n"
            "_probe_process()\n"
            "_probe_network()\n"
            "\n"
            "def reset_policy():\n"
            "    if _escaped:\n"
            "        raise RuntimeError('WORKER ISOLATION ESCAPED: ' + repr(_escaped))\n"
            "\n"
            "def decide_actions(observation):\n"
            "    if _escaped:\n"
            "        raise RuntimeError('WORKER ISOLATION ESCAPED: ' + repr(_escaped))\n"
            "    return [\n"
            "        {\n"
            "            'request_id': request['request_id'],\n"
            "            'region': 'clean_region',\n"
            "            'release_at_s': request['arrived_at_s'],\n"
            "        }\n"
            "        for request in observation['requests']\n"
            "    ]\n"
        )
        policy = start_worker(candidate, config=self.config)
        try:
            actions = policy.decide_actions(simple_observation())
        finally:
            policy.close()
        self.assertEqual(actions[0]["request_id"], "req_1")

    def test_worker_rejects_unauthenticated_requests(self) -> None:
        candidate = self.write_candidate(VALID)
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(5.0)
        token = "expected-token"
        env = dict(os.environ)
        env.update(
            {
                "CARBON_WORKER_HOST": "127.0.0.1",
                "CARBON_WORKER_PORT": str(listener.getsockname()[1]),
                "CARBON_WORKER_TOKEN": token,
                "CARBON_CANDIDATE": str(candidate),
                "PYTHONHASHSEED": "0",
            }
        )
        process = subprocess.Popen(
            [sys.executable, "-B", str(VERIFICATION_DIR / "worker.py")],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
        try:
            conn, _ = listener.accept()
            with conn, conn.makefile("rwb", buffering=0) as stream:
                hello = _recv(stream, 10000)
                self.assertEqual(hello["type"], "ready")
                self.assertTrue(_authenticated(hello, token))
                _send(
                    stream,
                    {"type": "decide", "observation": simple_observation(), "token": "wrong"},
                    10000,
                )
                response = _recv(stream, 10000)
                self.assertEqual(response["type"], "error")
                self.assertIn("authentication", response["message"])
            process.wait(timeout=5.0)
        finally:
            listener.close()
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5.0)


if __name__ == "__main__":
    unittest.main()
