"""Batch 1 verification tests: 0-Token incremental scan, anti-self-loop, stitching, and 3-week replay."""
from __future__ import annotations

import json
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
