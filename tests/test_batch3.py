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

    def test_watch_unmapped_root_cause_workflow_aggregation_and_timezone_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            cfg = AppConfig(repo_root=REPO_ROOT, state_dir=t / "state", db_path=t / "state/state.sqlite")
            store = StateStore(cfg.db_path)

            # 1) Unmapped root_cause must NEVER turn green
            store.upsert_watch({
                "proposal_id": "FW-UNMAP", "target": "orchestrator", "effective_sha": "aaa",
                "criteria": {"root_cause": "totally_custom_unmapped_cause"}, "required_samples": 2,
                "observations": [], "deadline": "2099-01-01T00:00:00+08:00", "status": "watching",
                "created_at": "2026-12-26T17:00:00+08:00",
            })
            # 2) Same workflow has an earlier regression AND a newer clean run -> MUST turn RED (no masking)
            store.upsert_watch({
                "proposal_id": "FW-MASK", "target": "review-loop", "effective_sha": "bbb",
                "criteria": {"root_cause": "output_bloat_or_heavy_review"}, "required_samples": 1,
                "observations": [], "deadline": "2099-01-01T00:00:00+08:00", "status": "watching",
                "created_at": "2026-12-26T17:00:00+08:00",
            })
            # 3) UTC 'Z' timestamp (10:00Z == 18:00+08:00) AFTER SGT 17:00+08:00 must NOT be dropped
            store.upsert_watch({
                "proposal_id": "FW-TZ", "target": "flow", "effective_sha": "ccc",
                "criteria": {"root_cause": "repeated_user_pushback"}, "required_samples": 1,
                "observations": [], "deadline": "2099-01-01T00:00:00+08:00", "status": "watching",
                "created_at": "2026-12-26T17:00:00+08:00",
            })

            # Clean runs for FW-UNMAP
            for idx, wf in enumerate(["demand:20000001", "demand:20000002"]):
                store.upsert_run({
                    "source": "agy-ui", "source_id": f"unmap-{idx}", "origin": "combat",
                    "workflow_key": wf, "stage": "Implementation",
                    "ended_at": "2026-12-27T10:00:00+08:00", "status": "scanned",
                    "signals": {"core_skills": ["orchestrator"], "flags": []},
                })

            # Earlier regressed run + newer clean run in the SAME workflow demand:20000003
            store.upsert_run({
                "source": "agy-ui", "source_id": "mask-early-bad", "origin": "combat",
                "workflow_key": "demand:20000003", "stage": "Review",
                "ended_at": "2026-12-27T10:00:00+08:00", "status": "scanned",
                "signals": {"core_skills": ["review-loop"], "flags": ["output_bloat_or_heavy_review"]},
            })
            store.upsert_run({
                "source": "agy-ui", "source_id": "mask-late-clean", "origin": "combat",
                "workflow_key": "demand:20000003", "stage": "Review",
                "ended_at": "2026-12-27T12:00:00+08:00", "status": "scanned",
                "signals": {"core_skills": ["review-loop"], "flags": []},
            })

            # UTC Z timestamp 10:00Z == 18:00+08:00 (after 17:00+08:00 watch creation!)
            store.upsert_run({
                "source": "agy-ui", "source_id": "tz-bad", "origin": "combat",
                "workflow_key": "demand:20000004", "stage": "Delivery",
                "ended_at": "2026-12-26T10:00:00Z", "status": "scanned",
                "signals": {"core_skills": ["flow"], "flags": ["repeated_user_pushback"]},
            })

            # First verify dry_run=True computes verdicts without mutating SQLite
            dry_settled = evaluate_watches(cfg, store, dry_run=True)
            self.assertEqual(len(dry_settled), 3)
            self.assertEqual(len(store.list_watches(status="watching")), 3)

            # Now run real evaluation
            settled = evaluate_watches(cfg, store)
            by_id = {s["proposal_id"]: s for s in settled}
            self.assertEqual(by_id["FW-UNMAP"]["status"], "inconclusive")
            self.assertEqual(by_id["FW-UNMAP"]["verdict"]["reason"], "unmapped_root_cause_cannot_verify_clean")
            self.assertEqual(by_id["FW-MASK"]["status"], "red")
            self.assertEqual(by_id["FW-TZ"]["status"], "red")

    def test_watch_excludes_ignored_runs_and_scans_beyond_300_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            cfg = AppConfig(repo_root=REPO_ROOT, state_dir=t / "state", db_path=t / "state/state.sqlite")
            store = StateStore(cfg.db_path)

            # 1) AGENTS.md watch must NOT settle green on status='ignored' runs
            store.upsert_watch({
                "proposal_id": "FW-AGENTS", "target": "AGENTS.md", "effective_sha": "aaa",
                "criteria": {"root_cause": "shared_branch_ci_violation"}, "required_samples": 1,
                "observations": [], "deadline": "2099-01-01T00:00:00+08:00", "status": "watching",
                "created_at": "2026-12-26T00:00:00+08:00",
            })
            store.upsert_run({
                "source": "agy-ui", "source_id": "ign-1", "origin": "combat",
                "workflow_key": "demand:30000001", "stage": "",
                "ended_at": "2026-12-27T10:00:00+08:00", "status": "ignored",
                "signals": {},
            })
            self.assertEqual(evaluate_watches(cfg, store), [])
            self.assertEqual(store.list_watches(status="watching")[0]["proposal_id"], "FW-AGENTS")

            # 2) Older post-deploy regression buried behind >310 newer runs must still turn RED (no 300-row cap)
            store.upsert_watch({
                "proposal_id": "FW-350", "target": "review-loop", "effective_sha": "bbb",
                "criteria": {"root_cause": "review_baseline_pollution"}, "required_samples": 3,
                "observations": [], "deadline": "2099-01-01T00:00:00+08:00", "status": "watching",
                "created_at": "2026-12-26T00:00:00+08:00",
            })
            store.upsert_run({
                "source": "agy-ui", "source_id": "old-regression", "origin": "combat",
                "workflow_key": "demand:40000000", "stage": "Review",
                "ended_at": "2026-12-26T01:00:00+08:00", "status": "scanned",
                "signals": {"core_skills": ["review-loop"], "flags": ["review_baseline_pollution"]},
            })
            for i in range(310):
                store.upsert_run({
                    "source": "agy-ui", "source_id": f"filler-{i}", "origin": "combat",
                    "workflow_key": f"demand:4000{i:04d}", "stage": "Implementation",
                    "ended_at": f"2026-12-28T00:{i // 60:02d}:{i % 60:02d}+08:00", "status": "evaluated",
                    "signals": {"core_skills": ["orchestrator"], "flags": []},
                })

            settled2 = evaluate_watches(cfg, store)
            by_id2 = {s["proposal_id"]: s["status"] for s in settled2}
            self.assertEqual(by_id2.get("FW-350"), "red")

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
