import concurrent.futures
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
RUN_AGY = REPO_ROOT / "skills/agents/agy/scripts/run_agy.sh"
RUN_GPT = REPO_ROOT / "skills/agents/gpt/scripts/run_gpt.sh"
ADAPTERS_PATH = REPO_ROOT / "tools/review-loop/adapters.py"
SCHEMAS_DIR = REPO_ROOT / "tools/review-loop/schemas"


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

    def test_failed_status_or_empty_result_with_rc0_forces_nonzero_and_keeps_logs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-run-agy-status-") as td:
            tmp = Path(td)
            env = self._base_env(tmp, tmp / "m.sqlite")

            # Case 1: status=FAILED with partial response and rc=0
            _make_executable(
                tmp / "agy",
                "#!/usr/bin/env bash\n"
                'printf \'%s\\n\' \'{"event":"init","conversation_id":"conv-fail-1"}\'\n'
                'printf \'%s\\n\' \'{"event":"result","result":{"conversation_id":"conv-fail-1","status":"FAILED","response":"partial output","error":"tool crash"}}\'\n'
                "exit 0\n",
            )
            out1 = tmp / "out1"
            out1.mkdir()
            (out1 / "result.txt").write_text("STALE PASS", encoding="utf-8")
            saved1 = tmp / "saved1.md"
            p1 = subprocess.run(
                [str(RUN_AGY), "--mode", "plan", "--cwd", str(tmp), "--out-dir", str(out1), "--save-result", str(saved1)],
                input="hi",
                text=True,
                capture_output=True,
                env=env,
                timeout=20,
            )
            self.assertNotEqual(p1.returncode, 0)
            self.assertFalse(saved1.exists())
            self.assertEqual((out1 / "result.txt").read_text(encoding="utf-8"), "")
            self.assertTrue((out1 / "raw.json").exists(), "diagnostic logs must be kept on failure")
            meta1 = json.loads((out1 / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta1["exit"], 1)
            self.assertEqual(meta1["failure_kind"], "error")

            # Case 2: empty result:{} with rc=0
            _make_executable(
                tmp / "agy",
                "#!/usr/bin/env bash\n"
                'printf \'%s\\n\' \'{"event":"init","conversation_id":"conv-empty-1"}\'\n'
                'printf \'%s\\n\' \'{"event":"result","result":{}}\'\n'
                "exit 0\n",
            )
            out2 = tmp / "out2"
            saved2 = tmp / "saved2.md"
            p2 = subprocess.run(
                [str(RUN_AGY), "--mode", "plan", "--cwd", str(tmp), "--out-dir", str(out2), "--save-result", str(saved2)],
                input="hi",
                text=True,
                capture_output=True,
                env=env,
                timeout=20,
            )
            self.assertEqual(p2.returncode, 1)
            self.assertFalse(saved2.exists())
            meta2 = json.loads((out2 / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta2["exit"], 1)
            self.assertEqual(meta2["failure_kind"], "error")

    def test_default_wall_timeout_overridable_and_disableable(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-run-agy-defto-") as td:
            tmp = Path(td)
            args_log = tmp / "agy-args.txt"
            _make_executable(
                tmp / "agy",
                "#!/usr/bin/env bash\n"
                f'printf "%s\\n" "$@" > "{args_log}"\n'
                'printf \'%s\\n\' \'{"event":"result","result":{"conversation_id":"c1","status":"SUCCESS","response":"OK"}}\'\n',
            )
            env = self._base_env(tmp, tmp / "m.sqlite")
            env.pop("AGY_DEFAULT_TIMEOUT", None)

            p_def = subprocess.run(
                [str(RUN_AGY), "--mode", "plan", "--cwd", str(tmp), "--out-dir", str(tmp / "o1")],
                input="ok",
                text=True,
                capture_output=True,
                env=env,
                timeout=20,
            )
            self.assertEqual(p_def.returncode, 0, p_def.stderr)
            rec = args_log.read_text(encoding="utf-8").splitlines()
            self.assertIn("--print-timeout", rec)
            self.assertEqual(rec[rec.index("--print-timeout") + 1], "3h")

            # Passing --timeout none disables --print-timeout
            p_none = subprocess.run(
                [str(RUN_AGY), "--mode", "plan", "--timeout", "none", "--cwd", str(tmp), "--out-dir", str(tmp / "o2")],
                input="ok",
                text=True,
                capture_output=True,
                env=env,
                timeout=20,
            )
            self.assertEqual(p_none.returncode, 0, p_none.stderr)
            rec2 = args_log.read_text(encoding="utf-8").splitlines()
            self.assertNotIn("--print-timeout", rec2)

    def test_repo_hook_flags_match_legacy_java_hook_flags(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-run-agy-hook-") as td:
            tmp = Path(td)
            env_dump = tmp / "env.json"
            _make_executable(
                tmp / "agy",
                "#!/usr/bin/env python3\n"
                "import json, os\n"
                f"open({str(env_dump)!r}, 'w', encoding='utf-8').write(json.dumps({{\n"
                "    'repo': os.environ.get('SKIP_REPO_QUALITY_HOOK'),\n"
                "    'java': os.environ.get('SKIP_JAVA_QUALITY_HOOK'),\n"
                "}))\n"
                "print(json.dumps({'event': 'result', 'result': {'conversation_id': 'c-hook', 'status': 'SUCCESS', 'response': 'OK'}}))\n",
            )
            # Pre-seed both env vars to verify clean unsetting when hook stays enabled.
            env = self._base_env(tmp, tmp / "m.sqlite")
            env["SKIP_REPO_QUALITY_HOOK"] = "1"
            env["SKIP_JAVA_QUALITY_HOOK"] = "1"

            cases = [
                ("accept-default", ["--mode", "accept-edits"], False),
                ("accept-skip-repo", ["--mode", "accept-edits", "--skip-repo-hook"], True),
                ("accept-skip-java", ["--mode", "accept-edits", "--skip-java-hook"], True),
                ("plan-default", ["--mode", "plan"], True),
                ("plan-enable-repo", ["--mode", "plan", "--enable-repo-hook"], False),
                ("plan-enable-java", ["--mode", "plan", "--enable-java-hook"], False),
            ]
            for name, flags, expect_skip in cases:
                out_dir = tmp / f"out-{name}"
                proc = subprocess.run(
                    [str(RUN_AGY), *flags, "--cwd", str(tmp), "--out-dir", str(out_dir)],
                    input="hook check",
                    text=True,
                    capture_output=True,
                    env=env,
                    timeout=20,
                )
                self.assertEqual(proc.returncode, 0, f"{name}: {proc.stderr}")
                captured = json.loads(env_dump.read_text(encoding="utf-8"))
                expected_val = "1" if expect_skip else None
                self.assertEqual(captured, {"repo": expected_val, "java": expected_val}, name)
                meta = json.loads((out_dir / "meta.json").read_text(encoding="utf-8"))
                self.assertEqual(meta["skip_java_hook"], expect_skip, name)

    def test_conversation_resume_inherits_previous_model_and_mode(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-run-agy-resume-model-") as td:
            tmp = Path(td)
            args_dump = tmp / "agy-args.txt"
            _make_executable(
                tmp / "agy",
                "#!/usr/bin/env bash\n"
                f"printf '%s\\n' \"$@\" > {str(args_dump)!r}\n"
                'printf \'%s\\n\' \'{"event":"init","conversation_id":"conv-carbon-1"}\'\n'
                'printf \'%s\\n\' \'{"event":"result","result":{"conversation_id":"conv-carbon-1","status":"SUCCESS","response":"ok"}}\'\n'
                "exit 0\n",
            )
            db_path = tmp / "metrics.sqlite"
            env = self._base_env(tmp, db_path)

            # 1) Initial orchestrator run with carbon model + accept-edits
            p1 = subprocess.run(
                [
                    str(RUN_AGY),
                    "--model", "gemini-4-carbon-high",
                    "--mode", "accept-edits",
                    "--cwd", str(tmp),
                    "--out-dir", str(tmp / "out-1"),
                ],
                input="initial run",
                text=True,
                capture_output=True,
                env=env,
                timeout=20,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)

            # 2) Hot resume without --model or --mode must inherit gemini-4-carbon-high + accept-edits
            p2 = subprocess.run(
                [
                    str(RUN_AGY),
                    "--conversation", "conv-carbon-1",
                    "--cwd", str(tmp),
                    "--out-dir", str(tmp / "out-2"),
                ],
                input="resume without explicit model",
                text=True,
                capture_output=True,
                env=env,
                timeout=20,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            resumed_args = args_dump.read_text(encoding="utf-8").splitlines()
            self.assertEqual(resumed_args[resumed_args.index("--model") + 1], "gemini-4-carbon-high")
            self.assertEqual(resumed_args[resumed_args.index("--mode") + 1], "accept-edits")

            # 3) Explicit --model overrides inherited model
            p3 = subprocess.run(
                [
                    str(RUN_AGY),
                    "--conversation", "conv-carbon-1",
                    "--model", "gemini-4-neon-high",
                    "--cwd", str(tmp),
                    "--out-dir", str(tmp / "out-3"),
                ],
                input="resume with explicit override",
                text=True,
                capture_output=True,
                env=env,
                timeout=20,
            )
            self.assertEqual(p3.returncode, 0, p3.stderr)
            override_args = args_dump.read_text(encoding="utf-8").splitlines()
            self.assertEqual(override_args[override_args.index("--model") + 1], "gemini-4-neon-high")


class TestRunGptHardening(unittest.TestCase):
    def _base_env(self, mock_bin: Path, db_path: Path, ledger_path: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["PATH"] = f"{mock_bin}:{env.get('PATH', '')}"
        env["ORCH_METRICS_DB"] = str(db_path)
        env["GPT_USAGE_LEDGER"] = str(ledger_path)
        return env

    def test_reused_out_dir_never_publishes_stale_result_txt(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-run-gpt-stale-") as td:
            tmp = Path(td)
            # Mock codex exits 0 WITHOUT writing --output-last-message
            _make_executable(
                tmp / "codex",
                "#!/usr/bin/env bash\n"
                'echo "session id: 11111111-2222-3333-4444-555555555555" >&2\n'
                "exit 0\n",
            )
            out_dir = tmp / "shared-out"
            out_dir.mkdir()
            (out_dir / "result.txt").write_text("OLD STALE PASS", encoding="utf-8")
            saved = tmp / "saved.md"

            proc = subprocess.run(
                [
                    str(RUN_GPT),
                    "--sandbox",
                    "read-only",
                    "--cwd",
                    str(tmp),
                    "--out-dir",
                    str(out_dir),
                    "--save-result",
                    str(saved),
                ],
                input="run task",
                text=True,
                capture_output=True,
                env=self._base_env(tmp, tmp / "m.sqlite", tmp / "ledger.tsv"),
                timeout=20,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertFalse(saved.exists(), "stale result.txt must never be saved as PASS")
            self.assertEqual((out_dir / "result.txt").read_text(encoding="utf-8"), "")
            meta = json.loads((out_dir / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["exit"], 1)
            self.assertEqual(meta["failure_kind"], "error")
            self.assertEqual(meta["result_bytes"], 0)
            self.assertTrue((out_dir / "stderr.log").exists())

    def test_streaming_parse_extracts_session_tokens_and_publishes_result(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-run-gpt-ok-") as td:
            tmp = Path(td)
            _make_executable(
                tmp / "codex",
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "args = sys.argv[1:]\n"
                "out_p = args[args.index('--output-last-message') + 1]\n"
                "sys.stderr.write('session id: aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee\\n')\n"
                "for i in range(500):\n"
                "    sys.stderr.write('noise line ' + ('x' * 200) + '\\n')\n"
                "sys.stderr.write('tokens used\\n  12,345\\n')\n"
                "open(out_p, 'w', encoding='utf-8').write('FRESH RESULT\\n')\n",
            )
            out_dir = tmp / "out"
            saved = tmp / "saved.md"
            proc = subprocess.run(
                [
                    str(RUN_GPT),
                    "--sandbox",
                    "read-only",
                    "--cwd",
                    str(tmp),
                    "--out-dir",
                    str(out_dir),
                    "--save-result",
                    str(saved),
                ],
                input="code review",
                text=True,
                capture_output=True,
                env=self._base_env(tmp, tmp / "m.sqlite", tmp / "ledger.tsv"),
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(saved.read_text(encoding="utf-8").strip(), "FRESH RESULT")
            meta = json.loads((out_dir / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["session_id"], "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
            self.assertEqual(meta["tokens_used"], 12345)
            self.assertEqual(meta["tag"], "review")
            self.assertFalse((out_dir / "stderr.log").exists())

    def test_wall_timeout_stops_continuous_output_and_kills_grandchild(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-run-gpt-wall-") as td:
            tmp = Path(td)
            pid_file = tmp / "gc.pid"
            # Mock codex spawns SIGTERM-ignoring grandchild and continuously writes output (bypassing idle timeout)
            _make_executable(
                tmp / "codex",
                "#!/usr/bin/env bash\n"
                f'python3 -c \'import os,signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); open("{pid_file}","w").write(str(os.getpid())); time.sleep(60)\' &\n'
                "while true; do echo tick >&2; sleep 0.2; done\n",
            )
            env = self._base_env(tmp, tmp / "m.sqlite", tmp / "ledger.tsv")
            env["GPT_DEFAULT_TIMEOUT"] = "1s"
            proc = subprocess.run(
                [
                    str(RUN_GPT),
                    "--sandbox",
                    "read-only",
                    "--idle-timeout",
                    "30s",
                    "--cwd",
                    str(tmp),
                    "--out-dir",
                    str(tmp / "out"),
                ],
                input="loop",
                text=True,
                capture_output=True,
                env=env,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 124)
            gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
            with self.assertRaises(ProcessLookupError):
                os.kill(gc_pid, 0)

    def test_external_sigterm_cancels_codex_process_group(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-run-gpt-sig-") as td:
            tmp = Path(td)
            pid_file = tmp / "child.pid"
            _make_executable(
                tmp / "codex",
                "#!/usr/bin/env bash\n"
                f'echo $$ > "{pid_file}"\n'
                "sleep 60\n",
            )
            proc = subprocess.Popen(
                [
                    str(RUN_GPT),
                    "--sandbox",
                    "read-only",
                    "--timeout",
                    "none",
                    "--idle-timeout",
                    "none",
                    "--cwd",
                    str(tmp),
                    "--out-dir",
                    str(tmp / "out"),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=self._base_env(tmp, tmp / "m.sqlite", tmp / "ledger.tsv"),
            )
            assert proc.stdin is not None
            proc.stdin.write("cancel")
            proc.stdin.close()
            deadline = time.monotonic() + 5.0
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(pid_file.exists())
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())
            proc.send_signal(signal.SIGTERM)
            proc.communicate(timeout=10)
            self.assertNotEqual(proc.returncode, 0)
            time.sleep(0.2)
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)

    def test_concurrent_shared_out_dir_never_clobbers_exit_or_save_result(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-run-gpt-conc-") as td:
            tmp = Path(td)
            # Slow PASS run vs fast FAIL run sharing the exact same --out-dir
            _make_executable(
                tmp / "codex",
                "#!/usr/bin/env python3\n"
                "import sys, time\n"
                "args = sys.argv[1:]\n"
                "out_p = args[args.index('--output-last-message') + 1]\n"
                "prompt = sys.stdin.read()\n"
                "if 'SLOW_PASS' in prompt:\n"
                "    time.sleep(0.6)\n"
                "    open(out_p, 'w', encoding='utf-8').write('PASS_PAYLOAD\\n')\n"
                "    sys.exit(0)\n"
                "time.sleep(0.1)\n"
                "sys.stderr.write('fast failure\\n')\n"
                "sys.exit(1)\n",
            )
            shared_out = tmp / "shared"
            saved_ok = tmp / "saved_ok.md"
            saved_fail = tmp / "saved_fail.md"
            env = self._base_env(tmp, tmp / "m.sqlite", tmp / "ledger.tsv")

            def _run(prompt_txt: str, save_p: Path):
                return subprocess.run(
                    [
                        str(RUN_GPT),
                        "--sandbox",
                        "read-only",
                        "--cwd",
                        str(tmp),
                        "--out-dir",
                        str(shared_out),
                        "--save-result",
                        str(save_p),
                    ],
                    input=prompt_txt,
                    text=True,
                    capture_output=True,
                    env=env,
                    timeout=20,
                )

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                f_ok = pool.submit(_run, "SLOW_PASS", saved_ok)
                f_fail = pool.submit(_run, "FAST_FAIL", saved_fail)
                r_ok, r_fail = f_ok.result(), f_fail.result()

            self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
            self.assertEqual(r_fail.returncode, 1)
            self.assertTrue(saved_ok.exists())
            self.assertEqual(saved_ok.read_text(encoding="utf-8").strip(), "PASS_PAYLOAD")
            self.assertFalse(saved_fail.exists())

            # Verify immutable per-run result_file= paths are distinct and preserved
            kv_ok = dict(ln.split("=", 1) for ln in r_ok.stdout.splitlines() if "=" in ln)
            kv_fail = dict(ln.split("=", 1) for ln in r_fail.stdout.splitlines() if "=" in ln)
            self.assertNotEqual(kv_ok.get("result_file"), kv_fail.get("result_file"))
            self.assertEqual(Path(kv_ok["result_file"]).read_text(encoding="utf-8").strip(), "PASS_PAYLOAD")
            self.assertEqual(Path(kv_fail["result_file"]).read_text(encoding="utf-8"), "")

    def test_repo_hook_flags_match_legacy_java_hook_flags(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-run-gpt-hook-") as td:
            tmp = Path(td)
            repo_dir = tmp / "repo"
            repo_dir.mkdir()
            subprocess.run(["git", "init", "-q", str(repo_dir)], check=True)
            env_dump = tmp / "env.json"
            _make_executable(
                tmp / "codex",
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "args = sys.argv[1:]\n"
                "out_p = args[args.index('--output-last-message') + 1]\n"
                f"open({str(env_dump)!r}, 'w', encoding='utf-8').write(json.dumps({{\n"
                "    'repo': os.environ.get('SKIP_REPO_QUALITY_HOOK'),\n"
                "    'java': os.environ.get('SKIP_JAVA_QUALITY_HOOK'),\n"
                "}))\n"
                "open(out_p, 'w', encoding='utf-8').write('OK\\n')\n",
            )
            # Pre-seed both env vars to verify clean unsetting when hook stays enabled.
            env = self._base_env(tmp, tmp / "m.sqlite", tmp / "ledger.tsv")
            env["SKIP_REPO_QUALITY_HOOK"] = "1"
            env["SKIP_JAVA_QUALITY_HOOK"] = "1"

            cases = [
                ("write-default", ["--sandbox", "danger-full-access"], False),
                ("write-skip-repo", ["--sandbox", "danger-full-access", "--skip-repo-hook"], True),
                ("write-skip-java", ["--sandbox", "danger-full-access", "--skip-java-hook"], True),
                ("ro-default", ["--sandbox", "read-only"], True),
                ("ro-enable-repo", ["--sandbox", "read-only", "--enable-repo-hook"], False),
                ("ro-enable-java", ["--sandbox", "read-only", "--enable-java-hook"], False),
            ]
            for name, flags, expect_skip in cases:
                out_dir = tmp / f"out-{name}"
                proc = subprocess.run(
                    [str(RUN_GPT), *flags, "--cwd", str(repo_dir), "--out-dir", str(out_dir)],
                    input="hook check",
                    text=True,
                    capture_output=True,
                    env=env,
                    timeout=20,
                )
                self.assertEqual(proc.returncode, 0, f"{name}: {proc.stderr}")
                captured = json.loads(env_dump.read_text(encoding="utf-8"))
                expected_val = "1" if expect_skip else None
                self.assertEqual(captured, {"repo": expected_val, "java": expected_val}, name)
                meta = json.loads((out_dir / "meta.json").read_text(encoding="utf-8"))
                self.assertEqual(meta["skip_java_hook"], expect_skip, name)


class TestReviewLoopAdaptersHardening(unittest.TestCase):
    def _load_adapters(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("review_loop_adapters", ADAPTERS_PATH)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_empty_gpt_caveman_mode_falls_back_to_off(self) -> None:
        mod = self._load_adapters()
        captured_env: dict[str, str] = {}

        def fake_run(*_args, **kwargs):
            captured_env.update(kwargs.get("env") or {})
            return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory(prefix="test-rl-env-") as td:
            with mock.patch.dict(os.environ, {"GPT_CAVEMAN_MODE": "   "}, clear=False):
                with mock.patch.object(mod.shutil, "which", return_value="/usr/bin/codex"):
                    with mock.patch.object(mod, "run_subprocess_in_pgrp", side_effect=fake_run):
                        mod.run_codex_review(
                            repo_dir=Path(td),
                            prompt="review",
                            schema_path=SCHEMAS_DIR / "review.schema.json",
                            model="gpt-6.3-astra",
                            reasoning_effort="medium",
                            timeout_sec=10,
                        )
        self.assertEqual(captured_env.get("CAVEMAN_DEFAULT_MODE"), "off")

    def test_nonzero_exit_and_error_envelope_and_bad_schema_rejected(self) -> None:
        mod = self._load_adapters()
        review_schema = SCHEMAS_DIR / "review.schema.json"

        with tempfile.TemporaryDirectory(prefix="test-rl-adp-") as td:
            # 1. Codex rc=1 with valid LGTM JSON -> MUST be ok=False
            def codex_rc1(*_args, **_kwargs):
                return subprocess.CompletedProcess(
                    args=[],
                    returncode=1,
                    stdout=json.dumps({"summary": "LGTM", "findings": []}),
                    stderr="boom",
                )

            with mock.patch.object(mod.shutil, "which", return_value="/usr/bin/codex"):
                with mock.patch.object(mod, "run_subprocess_in_pgrp", side_effect=codex_rc1):
                    r1 = mod.run_codex_review(Path(td), "p", review_schema)
            self.assertFalse(r1.ok)

            # 1b. Codex rc=0 WITHOUT writing -o file (LGTM only in stdout) -> MUST be ok=False
            def codex_no_o_file(*_args, **_kwargs):
                return subprocess.CompletedProcess(
                    args=[],
                    returncode=0,
                    stdout=json.dumps({"summary": "LGTM", "findings": []}),
                    stderr="",
                )

            with mock.patch.object(mod.shutil, "which", return_value="/usr/bin/codex"):
                with mock.patch.object(mod, "run_subprocess_in_pgrp", side_effect=codex_no_o_file):
                    r1b = mod.run_codex_review(Path(td), "p", review_schema)
            self.assertFalse(r1b.ok)

            # 2. AGY rc=0 with outer status=ERROR containing empty findings -> MUST be ok=False
            def agy_err_env(*_args, **_kwargs):
                return subprocess.CompletedProcess(
                    args=[],
                    returncode=0,
                    stdout="WARNING: transient note\n" + json.dumps(
                        {
                            "status": "ERROR",
                            "error": "quota exceeded",
                            "response": json.dumps({"summary": "LGTM", "findings": []}),
                        },
                        indent=2,
                    ),
                    stderr="",
                )

            with mock.patch.object(mod.shutil, "which", return_value="/usr/bin/agy"):
                with mock.patch.object(mod, "run_subprocess_in_pgrp", side_effect=agy_err_env):
                    r2 = mod.run_agy_structured(Path(td), "p", review_schema, ("summary", "findings"))
            self.assertFalse(r2.ok)

            # 2b. AGY stream-json with only step_update carrying LGTM (no result event) -> MUST be ok=False
            def agy_step_only(*_args, **_kwargs):
                return subprocess.CompletedProcess(
                    args=[],
                    returncode=0,
                    stdout=(
                        '{"event":"init","conversation_id":"c1"}\n'
                        '{"event":"step_update","step_update":{"text":"{\\"summary\\":\\"LGTM\\",\\"findings\\":[]}"}}\n'
                    ),
                    stderr="",
                )

            with mock.patch.object(mod.shutil, "which", return_value="/usr/bin/agy"):
                with mock.patch.object(mod, "run_subprocess_in_pgrp", side_effect=agy_step_only):
                    r2b = mod.run_agy_structured(Path(td), "p", review_schema, ("summary", "findings"))
            self.assertFalse(r2b.ok)

            # 2c. AGY missing status field -> MUST be ok=False
            def agy_no_status(*_args, **_kwargs):
                return subprocess.CompletedProcess(
                    args=[],
                    returncode=0,
                    stdout=json.dumps({"response": json.dumps({"summary": "LGTM", "findings": []})}),
                    stderr="",
                )

            with mock.patch.object(mod.shutil, "which", return_value="/usr/bin/agy"):
                with mock.patch.object(mod, "run_subprocess_in_pgrp", side_effect=agy_no_status):
                    r2c = mod.run_agy_structured(Path(td), "p", review_schema, ("summary", "findings"))
            self.assertFalse(r2c.ok)

            # 2d. AGY Fixer returning {} -> MUST be ok=False
            def agy_fixer_empty(*_args, **_kwargs):
                return subprocess.CompletedProcess(args=[], returncode=0, stdout="{}", stderr="")

            with mock.patch.object(mod.shutil, "which", return_value="/usr/bin/agy"):
                with mock.patch.object(mod, "run_subprocess_in_pgrp", side_effect=agy_fixer_empty):
                    r2d = mod.run_agy_fixer(Path(td), "fix it")
            self.assertFalse(r2d.ok)

            # 3. AGY rc=0, status=SUCCESS, but invalid finding schema -> MUST be ok=False
            def agy_bad_schema(*_args, **_kwargs):
                return subprocess.CompletedProcess(
                    args=[],
                    returncode=0,
                    stdout=json.dumps(
                        {
                            "status": "SUCCESS",
                            "response": json.dumps({"summary": "bad", "findings": [{"id": "F1"}]}),
                        }
                    ),
                    stderr="",
                )

            with mock.patch.object(mod.shutil, "which", return_value="/usr/bin/agy"):
                with mock.patch.object(mod, "run_subprocess_in_pgrp", side_effect=agy_bad_schema):
                    r3 = mod.run_agy_structured(Path(td), "p", review_schema, ("summary", "findings"))
            self.assertFalse(r3.ok)
            self.assertIn("Schema", r3.error or "")

            # 4. Missing or empty schema file MUST fail closed
            empty_schema = Path(td) / "empty.json"
            empty_schema.write_text("{}", encoding="utf-8")
            self.assertIsNotNone(mod.validate_against_schema({"summary": "LGTM", "findings": []}, empty_schema))
            self.assertIsNotNone(mod.validate_against_schema({"summary": "LGTM", "findings": []}, Path(td) / "missing.json"))

            # 5. AGY status=SUCCESS returning a JSON array [p0_obj, lgtm_obj] MUST be rejected (no array unwrapping!)
            def agy_array_payload(*_args, **_kwargs):
                arr = [
                    {"summary": "P0 found", "findings": []},
                    {"summary": "LGTM", "findings": []},
                ]
                return subprocess.CompletedProcess(
                    args=[],
                    returncode=0,
                    stdout=json.dumps({"status": "SUCCESS", "response": json.dumps(arr)}),
                    stderr="",
                )

            with mock.patch.object(mod.shutil, "which", return_value="/usr/bin/agy"):
                with mock.patch.object(mod, "run_subprocess_in_pgrp", side_effect=agy_array_payload):
                    r5 = mod.run_agy_structured(Path(td), "p", review_schema, ("summary", "findings"))
            self.assertFalse(r5.ok)

            # 6. Cancellation flag blocks any queued subprocess spawn race
            mod.terminate_all_active_pgrps(grace_sec=0.1, cancel=True)
            try:
                with self.assertRaises(mod.CancelledError):
                    mod.run_subprocess_in_pgrp([sys.executable, "-c", "print(1)"], cwd=td, timeout=5)
            finally:
                mod.reset_cancellation()

    def test_run_subprocess_in_pgrp_kills_grandchild_on_timeout(self) -> None:
        mod = self._load_adapters()
        with tempfile.TemporaryDirectory(prefix="test-rl-pgrp-") as td:
            pid_file = Path(td) / "gc.pid"
            cmd = (
                f'python3 -c \'import os,signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); '
                f'open("{pid_file}","w").write(str(os.getpid())); time.sleep(60)\' & sleep 60'
            )
            with self.assertRaises(subprocess.TimeoutExpired):
                mod.run_subprocess_in_pgrp(cmd, cwd=td, timeout=1.0, shell=True, grace_sec=0.5)
            gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
            with self.assertRaises(ProcessLookupError):
                os.kill(gc_pid, 0)

    def test_external_sigterm_terminates_registered_adapter_pgrps(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-rl-sigterm-") as td:
            tmp = Path(td)
            pid_file = tmp / "gc.pid"
            gc_script = tmp / "gc.py"
            gc_script.write_text(
                "import os, signal, sys, time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
                "time.sleep(60)\n",
                encoding="utf-8",
            )
            harness = tmp / "harness.py"
            tools_dir = REPO_ROOT / "tools/review-loop"
            harness.write_text(
                f"import sys\n"
                f"sys.path.insert(0, {str(tools_dir)!r})\n"
                "import adapters, review_loop\n"
                "review_loop.install_signal_handlers(adapters)\n"
                f"cmd = f'{{sys.executable}} {str(gc_script)} {str(pid_file)} & sleep 60'\n"
                f"adapters.run_subprocess_in_pgrp(cmd, cwd={str(tmp)!r}, shell=True, timeout=30)\n",
                encoding="utf-8",
            )
            parent = subprocess.Popen(
                [sys.executable, str(harness)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            deadline = time.monotonic() + 5.0
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(pid_file.exists(), "grandchild did not start")
            gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
            parent.send_signal(signal.SIGTERM)
            parent.communicate(timeout=10)
            self.assertNotEqual(parent.returncode, 0)
            time.sleep(0.2)
            with self.assertRaises(ProcessLookupError):
                os.kill(gc_pid, 0)


if __name__ == "__main__":
    unittest.main()
