"""Batch 3 verification tests: Watch green/red/inconclusive verdicts and weekly digest idempotency."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from flywheel.config import AppConfig
from flywheel.state import StateStore
from flywheel.watch import build_weekly_digest, evaluate_watches

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestBatch3WatchAndWeekly(unittest.TestCase):
    def test_watch_verdicts_green_and_red(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            cfg = AppConfig(repo_root=REPO_ROOT, state_dir=t / "state", db_path=t / "state/state.sqlite")
            store = StateStore(cfg.db_path)

            # Register two watches: one will pass green, one will hit red
            store.upsert_watch({
                "proposal_id": "FW-0001", "target": "orchestrator", "effective_sha": "abc",
                "criteria": {"root_cause": "missing_build_branch_guard"}, "required_samples": 2,
                "observations": [], "deadline": "2099-01-01T00:00:00+08:00", "status": "watching",
                "created_at": "2026-12-26T00:00:00+08:00",
            })
            store.upsert_watch({
                "proposal_id": "FW-0002", "target": "review-loop", "effective_sha": "def",
                "criteria": {"root_cause": "review_baseline_pollution"}, "required_samples": 3,
                "observations": [], "deadline": "2099-01-01T00:00:00+08:00", "status": "watching",
                "created_at": "2026-12-26T00:00:00+08:00",
            })

            # 2 clean orchestrator workflows -> FW-0001 green
            for idx, wf in enumerate(["demand:10000001", "demand:10000002"]):
                store.upsert_run({
                    "source": "agy-ui", "source_id": f"clean-{idx}", "origin": "combat",
                    "workflow_key": wf, "stage": "Implementation",
                    "ended_at": "2026-12-27T10:00:00+08:00", "status": "scanned",
                    "signals": {"core_skills": ["orchestrator"], "flags": []},
                })
            # 1 regressed review-loop run -> FW-0002 red immediately
            store.upsert_run({
                "source": "agy-ui", "source_id": "bad-0", "origin": "combat",
                "workflow_key": "demand:10000003", "stage": "Review",
                "ended_at": "2026-12-27T11:00:00+08:00", "status": "scanned",
                "signals": {"core_skills": ["review-loop"], "flags": ["review_baseline_pollution"]},
            })

            settled = evaluate_watches(cfg, store)
            by_id = {s["proposal_id"]: s["status"] for s in settled}
            self.assertEqual(by_id.get("FW-0001"), "green")
            self.assertEqual(by_id.get("FW-0002"), "red")

            # Re-evaluating settled watches yields 0 duplicate transitions
            self.assertEqual(evaluate_watches(cfg, store), [])

    def test_weekly_digest_renders_valid_card_from_sqlite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            cfg = AppConfig(repo_root=REPO_ROOT, state_dir=t / "state", db_path=t / "state/state.sqlite")
            store = StateStore(cfg.db_path)
            iso_week, card = build_weekly_digest(cfg, store)
            self.assertRegex(iso_week, r"^\d{4}-W\d{2}$")
            self.assertEqual(card["schema"], "2.0")
            self.assertIn("开发工具流周报", card["header"]["title"]["content"])


if __name__ == "__main__":
    unittest.main()
