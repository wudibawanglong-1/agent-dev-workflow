import json
import os
import signal
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
RUN_AGY = REPO_ROOT / "skills/agents/agy/scripts/run_agy.sh"
ADAPTERS_PATH = REPO_ROOT / "tools/review-loop/adapters.py"


def _make_executable(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class TestRunAgyHardening(unittest.TestCase):
    def _base_env(self, mock_bin: Path, db_path: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["PATH"] = f"{mock_bin}:{env.get('PATH', '')}"
        env["ORCH_METRICS_DB"] = str(db_path)
        return env

    def test_missing_terminal_result_forces_nonzero_and_blocks_save_result(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-run-agy-trunc-") as td:
            tmp = Path(td)
            _make_executable(
                tmp / "agy",
                "#!/usr/bin/env bash\n"
                'printf \'%s\\n\' \'{"event":"init","conversation_id":"conv-trunc-1"}\'\n'
                'printf \'%s\\n\' \'{"event":"step_update","step_update":{"conversation_id":"conv-trunc-1","step_index":2,"state":"ACTIVE","step_type":"tool","tool_name":"read_file"}}\'\n'
                'printf \'%s\' \'{"event":"result","result":{"conversation_id":"conv-trunc-1","status":"SUC\'\n'
                "exit 0\n",
            )
            out_dir = tmp / "out"
            saved = tmp / "saved.md"
            proc = subprocess.run(
                [
                    str(RUN_AGY),
                    "--mode",
                    "plan",
                    "--cwd",
                    str(tmp),
                    "--out-dir",
                    str(out_dir),
                    "--save-result",
                    str(saved),
                ],
                input="check truncation",
                text=True,
                capture_output=True,
                env=self._base_env(tmp, tmp / "m.sqlite"),
                timeout=20,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(saved.exists(), "--save-result must not persist truncated stream")
            meta = json.loads((out_dir / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["exit"], 1)
            self.assertEqual(meta["status"], "ERROR")
            self.assertEqual(meta["failure_kind"], "error")
            self.assertEqual(meta["conversation_id"], "conv-trunc-1")
            self.assertEqual((out_dir / "result.txt").read_text(encoding="utf-8"), "")
            self.assertIn("missing terminal result", meta["error"])
            self.assertIn("step 2", meta["error"])

    def test_single_line_init_or_garbled_json_never_succeeds(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-run-agy-garbled-") as td:
            tmp = Path(td)
            _make_executable(
                tmp / "agy",
                "#!/usr/bin/env bash\n"
                'printf \'%s\\n\' \'{"event":"init","conversation_id":"conv-only-init"}\'\n'
                "exit 0\n",
            )
            out_dir = tmp / "out"
            proc = subprocess.run(
                [str(RUN_AGY), "--mode", "plan", "--cwd", str(tmp), "--out-dir", str(out_dir)],
                input="only init",
                text=True,
                capture_output=True,
                env=self._base_env(tmp, tmp / "m.sqlite"),
                timeout=20,
            )
            self.assertEqual(proc.returncode, 1)
            meta = json.loads((out_dir / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["status"], "ERROR")
            self.assertEqual(meta["conversation_id"], "conv-only-init")
            self.assertEqual(meta["result_bytes"], 0)

    def test_duration_go_syntax_and_pre_worktree_validation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-run-agy-dur-") as td:
            tmp = Path(td)
            args_log = tmp / "agy-args.txt"
            _make_executable(
                tmp / "agy",
                "#!/usr/bin/env bash\n"
                f'printf "%s\\n" "$@" > "{args_log}"\n'
                'printf \'%s\\n\' \'{"event":"init","conversation_id":"conv-dur-1"}\'\n'
                'printf \'%s\\n\' \'{"event":"result","result":{"conversation_id":"conv-dur-1","status":"SUCCESS","response":"OK","duration_seconds":0.1,"num_turns":1,"usage":{"input_tokens":10,"output_tokens":2,"total_tokens":12}}}\'\n',
            )
            env = self._base_env(tmp, tmp / "m.sqlite")

            # Compound Go duration and numeric normalization
            for raw_timeout, expected_flag in [("1h30m", "1h30m"), ("250ms", "250ms"), (".5s", ".5s"), ("90", "90s")]:
                out_dir = tmp / f"out-{raw_timeout.replace('.', '_')}"
                proc = subprocess.run(
                    [
                        str(RUN_AGY),
                        "--mode",
                        "plan",
                        "--timeout",
                        raw_timeout,
                        "--cwd",
                        str(tmp),
                        "--out-dir",
                        str(out_dir),
                    ],
                    input="ok",
                    text=True,
                    capture_output=True,
                    env=env,
                    timeout=20,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                recorded = args_log.read_text(encoding="utf-8").splitlines()
                idx = recorded.index("--print-timeout")
                self.assertEqual(recorded[idx + 1], expected_flag)

            # Invalid uppercase unit must fail BEFORE creating out_dir or worktree
            bad_out = tmp / "should-not-exist"
            proc_bad = subprocess.run(
                [
                    str(RUN_AGY),
                    "--mode",
                    "plan",
                    "--timeout",
                    "2M",
                    "--worktree",
                    "should-not-create",
                    "--cwd",
                    str(tmp),
                    "--out-dir",
                    str(bad_out),
                ],
                input="ok",
                text=True,
                capture_output=True,
                env=env,
                timeout=20,
            )
            self.assertEqual(proc_bad.returncode, 2)
            self.assertFalse(bad_out.exists(), "invalid duration must fail before creating out_dir")

    def test_idle_timeout_kills_surviving_grandchild_when_leader_exits(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-run-agy-pgrp-") as td:
            tmp = Path(td)
            pid_file = tmp / "grandchild.pid"
            # Leader spawns a SIGTERM-ignoring grandchild, then exits on SIGTERM while grandchild stays alive.
            _make_executable(
                tmp / "agy",
                "#!/usr/bin/env bash\n"
                'printf \'%s\\n\' \'{"event":"init","conversation_id":"conv-pgrp-1"}\'\n'
                f'python3 -c \'import os,signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); open("{pid_file}","w").write(str(os.getpid())); time.sleep(60)\' &\n'
                "sleep 60\n",
            )
            out_dir = tmp / "out"
            proc = subprocess.run(
                [
                    str(RUN_AGY),
                    "--mode",
                    "plan",
                    "--idle-timeout",
                    "1s",
                    "--cwd",
                    str(tmp),
                    "--out-dir",
                    str(out_dir),
                ],
                input="hang",
                text=True,
                capture_output=True,
                env=self._base_env(tmp, tmp / "m.sqlite"),
                timeout=20,
            )
            self.assertEqual(proc.returncode, 124)
            gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
            # Grandchild must have been SIGKILLed after grace window.
            with self.assertRaises(ProcessLookupError):
                os.kill(gc_pid, 0)

    def test_external_sigterm_cancels_child_process_group(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-run-agy-sigterm-") as td:
            tmp = Path(td)
            pid_file = tmp / "child.pid"
            _make_executable(
                tmp / "agy",
                "#!/usr/bin/env bash\n"
                f'echo $$ > "{pid_file}"\n'
                'printf \'%s\\n\' \'{"event":"init","conversation_id":"conv-sig-1"}\'\n'
                "sleep 60\n",
            )
            out_dir = tmp / "out"
            proc = subprocess.Popen(
                [
                    str(RUN_AGY),
                    "--mode",
                    "plan",
                    "--idle-timeout",
                    "30s",
                    "--cwd",
                    str(tmp),
                    "--out-dir",
                    str(out_dir),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=self._base_env(tmp, tmp / "m.sqlite"),
            )
            assert proc.stdin is not None
            proc.stdin.write("cancel me")
            proc.stdin.close()

            deadline = time.monotonic() + 5.0
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(pid_file.exists(), "mock agy did not start")
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())

            proc.send_signal(signal.SIGTERM)
            proc.communicate(timeout=10)
            self.assertNotEqual(proc.returncode, 0)
            time.sleep(0.2)
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)


class TestReviewLoopAdaptersCavemanEnv(unittest.TestCase):
    def test_empty_gpt_caveman_mode_falls_back_to_off(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location("review_loop_adapters", ADAPTERS_PATH)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        captured_env: dict[str, str] = {}

        def fake_run(*_args, **kwargs):
            captured_env.update(kwargs.get("env") or {})
            return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory(prefix="test-rl-env-") as td:
            schema = Path(td) / "schema.json"
            schema.write_text("{}", encoding="utf-8")
            with mock.patch.dict(os.environ, {"GPT_CAVEMAN_MODE": "   "}, clear=False):
                with mock.patch.object(mod.shutil, "which", return_value="/usr/bin/codex"):
                    with mock.patch.object(mod.subprocess, "run", side_effect=fake_run):
                        mod.run_codex_review(
                            repo_dir=Path(td),
                            prompt="review",
                            schema_path=schema,
                            model="gpt-6.3-astra",
                            reasoning_effort="medium",
                            timeout_sec=10,
                        )
        self.assertEqual(captured_env.get("CAVEMAN_DEFAULT_MODE"), "off")


if __name__ == "__main__":
    unittest.main()
