"""Batch 1 verification tests: 0-Token incremental scan, anti-self-loop, stitching, and 3-week replay."""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from flywheel.config import AGY_UI_BRAIN, AppConfig
from flywheel.scan import render_dossier, scan_incremental
from flywheel.state import StateStore

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestBatch1Scanner(unittest.TestCase):
    def test_incremental_idempotency_and_anti_self_loop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            cfg = AppConfig(repo_root=REPO_ROOT, state_dir=t / "state", db_path=t / "state/state.sqlite")
            store = StateStore(cfg.db_path)

            fake_brain = t / "brain"
            # 1. Combat session with orchestrator + shared branch pushback
            c1 = fake_brain / "11111111-1111-1111-1111-111111111111/.system_generated/logs"
            c1.mkdir(parents=True)
            (c1 / "transcript.jsonl").write_text(
                "\n".join([
                    json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>/orchestrator 需求ID：7227591931</USER_REQUEST>", "created_at": "2026-12-26T10:00:00Z"}),
                    json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 120000, "cache_read_tokens": 0, "tool_calls": [{"name": "read_file", "args": {"Path": "/x/skills/orchestrator/SKILL.md"}}]}),
                    json.dumps({"step_index": 2, "type": "USER_INPUT", "content": "<USER_REQUEST>你怎么构建这个分支 不构建test呢</USER_REQUEST>", "created_at": "2026-12-26T10:05:00Z"}),
                    "{partial trailing line not finished",
                ]) + "\n",
                encoding="utf-8",
            )
            # 2. Flywheel evaluation session inside runtime dir (MUST be ignored!)
            c2 = fake_brain / "22222222-2222-2222-2222-222222222222/.system_generated/logs"
            c2.mkdir(parents=True)
            (c2 / "transcript.jsonl").write_text(
                json.dumps({"step_index": 0, "type": "USER_INPUT", "content": f"cwd={cfg.state_dir}/runtime/codex /orchestrator"}) + "\n",
                encoding="utf-8",
            )

            s1 = scan_incremental(store, cfg, agy_ui_root=fake_brain, agy_cli_root=t / "empty", max_age_days=30)
            self.assertEqual(s1.parsed_files, 2)
            self.assertEqual(s1.combat_runs, 1)
            self.assertEqual(s1.high_signal_runs, 1)

            # Second scan on unchanged files must parse 0 files
            s2 = scan_incremental(store, cfg, agy_ui_root=fake_brain, agy_cli_root=t / "empty", max_age_days=30)
            self.assertEqual(s2.parsed_files, 0)
            self.assertEqual(s2.combat_runs, 0)

            # Anti-self-loop check: c2 marked evaluation + ignored
            r2 = store.get_run("agy-ui", "22222222-2222-2222-2222-222222222222")
            self.assertEqual(r2["origin"], "evaluation")
            self.assertEqual(r2["status"], "ignored")

            # Dossier check
            runs = store.list_runs(status="scanned")
            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0]["workflow_key"], "demand:7227591931")
            dossier = render_dossier(runs, redact=True)
            self.assertIn("shared_branch_ci_violation", dossier)
            self.assertNotIn("11111111-1111-1111-1111-111111111111", dossier)

    def test_synthetic_benchmark_signal_detection_and_reentry_on_new_steps(self) -> None:
        """Deterministic PR-gate benchmark covering all 5 high-signal detectors and evaluated_cursor re-entry."""
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            cfg = AppConfig(repo_root=REPO_ROOT, state_dir=t / "state", db_path=t / "state/state.sqlite")
            store = StateStore(cfg.db_path)
            fake_brain = t / "brain"

            fixtures = [
                ("bench-branch", [
                    {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>/orchestrator 需求ID：71000001</USER_REQUEST>", "created_at": "2026-12-26T10:00:00Z"},
                    {"step_index": 1, "type": "USER_INPUT", "content": "<USER_REQUEST>怎么构建这个分支 不构建test呢</USER_REQUEST>", "created_at": "2026-12-26T10:05:00Z"},
                ], "shared_branch_ci_violation"),
                ("bench-baseline", [
                    {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>/review-loop 需求ID：71000002</USER_REQUEST>", "created_at": "2026-12-26T10:00:00Z"},
                    {"step_index": 1, "type": "USER_INPUT", "content": "<USER_REQUEST>为什么会扫描到没改到的文件，为什么这么多p0</USER_REQUEST>", "created_at": "2026-12-26T10:05:00Z"},
                ], "review_baseline_pollution"),
                ("bench-pushback", [
                    {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>/orchestrator 需求ID：71000003</USER_REQUEST>", "created_at": "2026-12-26T10:00:00Z"},
                    {"step_index": 1, "type": "USER_INPUT", "content": "<USER_REQUEST>这个方案偏重，错了</USER_REQUEST>", "created_at": "2026-12-26T10:05:00Z"},
                    {"step_index": 2, "type": "USER_INPUT", "content": "<USER_REQUEST>漏了校验，为什么不改</USER_REQUEST>", "created_at": "2026-12-26T10:06:00Z"},
                ], "repeated_user_pushback"),
                ("bench-bloat", [
                    {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>/prd-to-design 需求ID：71000004</USER_REQUEST>", "created_at": "2026-12-26T10:00:00Z"},
                    {"step_index": 1, "type": "USER_INPUT", "content": "<USER_REQUEST>方案偏重，做一下减法</USER_REQUEST>", "created_at": "2026-12-26T10:05:00Z"},
                ], "output_bloat_or_heavy_review"),
                ("bench-sandbox", [
                    {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>/gpt 需求ID：71000005</USER_REQUEST>", "created_at": "2026-12-26T10:00:00Z"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "codex --sandbox read-only"}}]},
                    {"step_index": 2, "type": "TOOL_RESULT", "content": "Error: Read-only file system"},
                ], "sandbox_write_conflict"),
            ]

            for cid, lines, _ in fixtures:
                log_dir = fake_brain / f"{cid}/.system_generated/logs"
                log_dir.mkdir(parents=True)
                (log_dir / "transcript.jsonl").write_text(
                    "\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n",
                    encoding="utf-8",
                )

            stats = scan_incremental(store, cfg, agy_ui_root=fake_brain, agy_cli_root=t / "empty", max_age_days=30)
            self.assertEqual(stats.combat_runs, 5)
            self.assertEqual(stats.high_signal_runs, 5)

            for cid, _, expected_flag in fixtures:
                row = store.get_run("agy-ui", cid)
                self.assertIsNotNone(row)
                flags = set(json.loads(row["signals_json"]).get("flags", []))
                self.assertIn(expected_flag, flags, f"Missing {expected_flag} on {cid}")

            # Verify evaluated session re-enters scanned queue when new steps arrive (evaluated_cursor fix)
            target_tx = fake_brain / "bench-branch/.system_generated/logs/transcript.jsonl"
            store.mark_run_status("agy-ui", "bench-branch", "evaluated", evaluated_cursor=1)
            self.assertEqual(store.get_run("agy-ui", "bench-branch")["status"], "evaluated")

            # Append step 2 with new friction -> must transition back to 'scanned'
            with target_tx.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "step_index": 2,
                    "type": "USER_INPUT",
                    "content": "<USER_REQUEST>为什么又漏了回归测试</USER_REQUEST>",
                    "created_at": "2026-12-26T10:10:00Z",
                }, ensure_ascii=False) + "\n")

            s2 = scan_incremental(store, cfg, agy_ui_root=fake_brain, agy_cli_root=t / "empty", max_age_days=30)
            self.assertEqual(s2.parsed_files, 1)
            refreshed = store.get_run("agy-ui", "bench-branch")
            self.assertEqual(refreshed["status"], "scanned")
            self.assertEqual(refreshed["evaluated_cursor"], 1)
            self.assertEqual(json.loads(refreshed["cursor_json"])["max_step"], 2)

            # Re-evaluating at max_step=2 and touching mtime without new steps stays 'evaluated'
            store.mark_run_status("agy-ui", "bench-branch", "evaluated", evaluated_cursor=2)
            st = target_tx.stat()
            os.utime(target_tx, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
            scan_incremental(store, cfg, agy_ui_root=fake_brain, agy_cli_root=t / "empty", max_age_days=30)
            self.assertEqual(store.get_run("agy-ui", "bench-branch")["status"], "evaluated")

            # Concurrent scan race guard: mark_run_status with older evaluated_cursor=2 must NOT overwrite max_step=3
            with target_tx.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "step_index": 3,
                    "type": "USER_INPUT",
                    "content": "<USER_REQUEST>为什么又漏了边界条件</USER_REQUEST>",
                    "created_at": "2026-12-26T10:15:00Z",
                }, ensure_ascii=False) + "\n")
            scan_incremental(store, cfg, agy_ui_root=fake_brain, agy_cli_root=t / "empty", max_age_days=30)
            store.mark_run_status("agy-ui", "bench-branch", "evaluated", evaluated_cursor=2)
            after_race = store.get_run("agy-ui", "bench-branch")
            self.assertEqual(after_race["status"], "scanned")
            self.assertEqual(after_race["evaluated_cursor"], 2)

            # Concurrent scan race guard also applies to 'retry' cooldown transitions
            store.mark_run_status(
                "agy-ui", "bench-branch", "retry", retry_at="2099-01-01T00:00:00+08:00", snapshot_cursor=2
            )
            after_retry_race = store.get_run("agy-ui", "bench-branch")
            self.assertEqual(after_retry_race["status"], "scanned")
            self.assertEqual(after_retry_race["retry_at"], "")

            # Mixed unindexed + indexed step_index=1 must monotonically advance max_step from 1 to 2
            mixed_dir = fake_brain / "bench-mixed/.system_generated/logs"
            mixed_dir.mkdir(parents=True)
            mixed_tx = mixed_dir / "transcript.jsonl"
            mixed_tx.write_text(
                json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>/orchestrator 需求ID：71000099</USER_REQUEST>"}) + "\n",
                encoding="utf-8",
            )
            scan_incremental(store, cfg, agy_ui_root=fake_brain, agy_cli_root=t / "empty", max_age_days=30)
            m1 = store.get_run("agy-ui", "bench-mixed")
            self.assertEqual(json.loads(m1["cursor_json"])["max_step"], 1)
            store.mark_run_status("agy-ui", "bench-mixed", "evaluated", evaluated_cursor=1)

            with mixed_tx.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "step_index": 1,
                    "type": "USER_INPUT",
                    "content": "<USER_REQUEST>怎么构建这个分支 不构建test呢</USER_REQUEST>",
                }, ensure_ascii=False) + "\n")
            scan_incremental(store, cfg, agy_ui_root=fake_brain, agy_cli_root=t / "empty", max_age_days=30)
            m2 = store.get_run("agy-ui", "bench-mixed")
            self.assertEqual(json.loads(m2["cursor_json"])["max_step"], 2)
            self.assertEqual(m2["status"], "scanned")

    @unittest.skipUnless(
        os.environ.get("FLYWHEEL_RUN_LIVE_REPLAY") == "1",
        "Opt-in live 30-day transcript replay benchmark (set FLYWHEEL_RUN_LIVE_REPLAY=1 to run)",
    )
    def test_real_3week_replay_5_benchmark_cases(self) -> None:
        """Batch 1 Hard Gate: Replay 5 known real-world benchmark incidents from the past 3 weeks."""
        if not AGY_UI_BRAIN.is_dir():
            self.skipTest("AGY_UI_BRAIN not present")
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            cfg = AppConfig(repo_root=REPO_ROOT, state_dir=t / "state", db_path=t / "state/state.sqlite")
            store = StateStore(cfg.db_path)

            t0 = time.monotonic()
            s1 = scan_incremental(store, cfg, agy_ui_root=AGY_UI_BRAIN, agy_cli_root=t / "empty", max_age_days=30)
            self.assertGreater(s1.combat_runs, 20)

            # Hot-path re-scan MUST be <1s and skip all unchanged files (allow <=5 concurrently active AGY chats)
            t1 = time.monotonic()
            s2 = scan_incremental(store, cfg, agy_ui_root=AGY_UI_BRAIN, agy_cli_root=t / "empty", max_age_days=30)
            hot_sec = time.monotonic() - t1
            self.assertLessEqual(s2.parsed_files, 5)
            self.assertLess(hot_sec, 1.0, f"Hot-path scan took {hot_sec:.3f}s (>1.0s)")

            def flags_for(prefix: str):
                for r in store.list_runs(limit=500):
                    if r["source_id"].startswith(prefix):
                        return set(json.loads(r["signals_json"]).get("flags", []))
                return None

            benchmarks = [
                ("80ffcadd", "shared_branch_ci_violation"),
                ("5f272d56", "shared_branch_ci_violation"),
                ("a0a23e82", "review_baseline_pollution"),
                ("5941fe4d", "repeated_user_pushback"),
                ("a21192b1", "output_bloat_or_heavy_review"),
                ("1ba1cbe3", "sandbox_write_conflict"),
            ]
            for prefix, expected_flag in benchmarks:
                found = flags_for(prefix)
                if found is not None:
                    self.assertIn(expected_flag, found, f"Missing {expected_flag} on {prefix}")


if __name__ == "__main__":
    unittest.main()
