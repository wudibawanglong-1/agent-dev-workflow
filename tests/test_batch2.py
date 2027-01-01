"""Batch 2 verification tests: isolated evaluator, worktree PR/bloat/privacy gates, Mode B sync, Feishu card."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Tuple
from unittest import mock

from flywheel import cli as fw_cli
from flywheel.config import AppConfig
from flywheel.evaluate import CodexIsolatedEvaluator, EvalResult, parse_eval_json
from flywheel.gitops import SyncResult, create_proposal_pr, sync_from_origin
from flywheel.notify import build_pr_card, send_personal_card
from flywheel.scan import ScanStats
from flywheel.state import StateStore

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestBatch2EvaluatorAndNotify(unittest.TestCase):
    def test_parse_eval_json_valid_and_rejects_empty_propose(self) -> None:
        raw = """```json
        {"decision":"propose","target":"orchestrator","root_cause":"missing_shared_branch_guard",
         "fix_layer":"L4","confidence":"high","hypothesis":"block personal branch on shared test env",
         "counter_risk":"none","primary_metric":"0 shared branch overwrites","guardrail_metric":"0 false blocks",
         "summary":"加共享测试环境分支红线","edits":[{"path":"skills/workflow/orchestrator/SKILL.md","find":"a","replace":"b"}],"new_files":[]}
        ```"""
        ev = parse_eval_json(raw)
        self.assertTrue(ev.ok)
        self.assertEqual(ev.decision, "propose")
        self.assertEqual(len(ev.edits), 1)

        bad = parse_eval_json('{"decision":"propose","target":"x","edits":[],"new_files":[]}')
        self.assertFalse(bad.ok)
        self.assertEqual(bad.failure_kind, "schema_error")

    def test_isolated_codex_env_redirects_all_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            cfg = AppConfig(repo_root=REPO_ROOT, state_dir=t / "state", db_path=t / "state/state.sqlite")
            ev = CodexIsolatedEvaluator(cfg, StateStore(cfg.db_path))
            env = ev.build_env()
            self.assertIn(str(t / "state/runtime/codex"), env["CODEX_HOME"])
            self.assertIn(str(t / "state/runtime/telemetry"), env["ORCH_METRICS_DB"])
            self.assertIn(str(t / "state/runtime/telemetry"), env["GPT_USAGE_LEDGER"])
            self.assertEqual(env["SKIP_JAVA_QUALITY_HOOK"], "1")

    def test_feishu_card_redacts_and_blocks_missing_open_id(self) -> None:
        fake_chat = "oc_" + "a1b2c3d4" * 4
        card = build_pr_card(
            proposal_id="FW-0001",
            target="orchestrator",
            fix_layer="L4",
            summary=f"泄露测试 {fake_chat}",
            hypothesis="测试",
            counter_risk="无",
            diff_stat="1 file changed, +1/-0",
            pr_url="https://github.com/wudibawanglong-1/agent-dev-workflow/pull/1",
        )
        s = json.dumps(card, ensure_ascii=False)
        self.assertNotIn(fake_chat, s)
        self.assertEqual(card["schema"], "2.0")

        ok, err = send_personal_card(AppConfig(feishu_user_open_id=""), card, "k1", dry_run=True)
        self.assertFalse(ok)
        self.assertEqual(err, "feishu_user_open_id_not_configured")


class TestBatch2GitOpsSafety(unittest.TestCase):
    def _init_temp_repo(self, root: Path) -> Tuple[Path, Path]:
        origin = root / "origin.git"
        local = root / "repo"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
        subprocess.run(["git", "init", "-b", "main", str(local)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(local), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(local), "config", "user.name", "Test"], check=True)
        (local / "tests").mkdir()
        (local / "tests/test_ok.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n")
        (local / "skills/core/demo").mkdir(parents=True)
        (local / "skills/core/demo/SKILL.md").write_text("# Demo\n" + ("x" * 13_000) + "\n")
        (local / "skills/core/small").mkdir(parents=True)
        (local / "skills/core/small/SKILL.md").write_text("# Small\nrule1\n")
        (local / "manifest.json").write_text('{"skills":{},"tools":{},"rules":{}}')
        subprocess.run(["git", "-C", str(local), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(local), "commit", "-m", "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(local), "remote", "add", "origin", str(origin)], check=True)
        subprocess.run(["git", "-C", str(local), "push", "-u", "origin", "main"], check=True, capture_output=True)
        return origin, local

    def test_blocks_skill_budget_bloat_and_protected_privacy_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            _, local = self._init_temp_repo(t)
            cfg = AppConfig(repo_root=local, state_dir=t / "state", db_path=t / "state/state.sqlite")
            # Bloated >12KB skill cannot grow in bytes
            ev_bloat = EvalResult(
                ok=True, decision="propose", target="demo", root_cause="bloat", fix_layer="L4",
                summary="grow", edits=[{"path": "skills/core/demo/SKILL.md", "find": "# Demo", "replace": "# Demo with lots of extra prose"}],
            )
            r1 = create_proposal_pr(cfg, "FW-0001", ev_bloat, dry_run=True)
            self.assertFalse(r1.ok)
            self.assertIn("skill_budget_exceeded", r1.detail)

            # Protected privacy.py cannot be touched
            ev_prot = EvalResult(
                ok=True, decision="propose", target="privacy", root_cause="bypass", fix_layer="L1",
                summary="bypass", edits=[{"path": "flywheel/privacy.py", "find": "a", "replace": "b"}],
            )
            r2 = create_proposal_pr(cfg, "FW-0002", ev_prot, dry_run=True)
            self.assertFalse(r2.ok)
            self.assertEqual(r2.status, "blocked")

            # Clean small skill edit passes dry-run PR gate
            ev_ok = EvalResult(
                ok=True, decision="propose", target="small", root_cause="fix_rule", fix_layer="L4",
                summary="tighten rule1", hypothesis="better", counter_risk="none", primary_metric="m1", guardrail_metric="m2",
                edits=[{"path": "skills/core/small/SKILL.md", "find": "rule1", "replace": "rule1-tight"}],
            )
            r3 = create_proposal_pr(cfg, "FW-0003", ev_ok, dry_run=True)
            self.assertTrue(r3.ok, r3.detail)

    def test_sync_never_overwrites_dirty_mode_b_edit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            origin, local = self._init_temp_repo(t)
            # Push a remote commit via second clone
            clone2 = t / "clone2"
            subprocess.run(["git", "clone", str(origin), str(clone2)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(clone2), "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["git", "-C", str(clone2), "config", "user.name", "Test"], check=True)
            (clone2 / "skills/core/small/SKILL.md").write_text("# Small\nremote_update\n")
            subprocess.run(["git", "-C", str(clone2), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(clone2), "commit", "-m", "remote"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(clone2), "push", "origin", "main"], check=True, capture_output=True)

            # User makes uncommitted Mode B edit locally
            target_file = local / "skills/core/small/SKILL.md"
            target_file.write_text("# Small\nuser_mode_b_edit\n")
            cfg = AppConfig(repo_root=local, state_dir=t / "state", db_path=t / "state/state.sqlite")
            store = StateStore(cfg.db_path)

            res = sync_from_origin(cfg, store)
            self.assertEqual(res.status, "blocked_dirty")
            self.assertEqual(target_file.read_text(), "# Small\nuser_mode_b_edit\n")

    def test_proposal_worktree_pins_origin_main_and_excludes_dev_branch_commits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            _, local = self._init_temp_repo(t)
            origin_main_sha = subprocess.run(
                ["git", "-C", str(local), "rev-parse", "origin/main"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()

            # Checkout a local dev branch ahead of origin/main with unreleased changes
            subprocess.run(["git", "-C", str(local), "checkout", "-b", "feat/unreleased-dev"], check=True, capture_output=True)
            (local / "dev_only_secret.txt").write_text("do not ship\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(local), "add", "dev_only_secret.txt"], check=True)
            subprocess.run(["git", "-C", str(local), "commit", "-m", "wip dev"], check=True, capture_output=True)

            cfg = AppConfig(repo_root=local, state_dir=t / "state", db_path=t / "state/state.sqlite")
            ev = EvalResult(
                ok=True, decision="propose", target="small", root_cause="fix_rule", fix_layer="L4",
                summary="tighten rule1", hypothesis="better", counter_risk="none",
                primary_metric="m1", guardrail_metric="m2",
                edits=[{"path": "skills/core/small/SKILL.md", "find": "rule1", "replace": "rule1-tight"}],
            )
            res = create_proposal_pr(cfg, "FW-0010", ev, dry_run=True)
            self.assertTrue(res.ok, res.detail)
            self.assertEqual(res.base_sha, origin_main_sha)
            self.assertNotIn("dev_only_secret.txt", res.diff_stat)

            # Remove origin/main ref -> create_proposal_pr must abort, never fall back to dev HEAD
            subprocess.run(["git", "-C", str(local), "update-ref", "-d", "refs/remotes/origin/main"], check=True)
            res_missing = create_proposal_pr(cfg, "FW-0011", ev, dry_run=True)
            self.assertFalse(res_missing.ok)
            self.assertIn("origin_main_unverified", res_missing.detail)


class TestBatch2DryRunDivergedAndRetryCaps(unittest.TestCase):
    def test_dry_run_in_tick_and_post_flow_is_strictly_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            cfg = AppConfig(repo_root=REPO_ROOT, state_dir=t / "state", db_path=t / "state/state.sqlite")
            store = StateStore(cfg.db_path)
            store.upsert_run({
                "source": "agy-ui", "source_id": "conv-dry-1", "origin": "combat",
                "workflow_key": "demand:888001", "stage": "Implementation",
                "ended_at": "2025-01-01T10:00:00+08:00", "status": "scanned",
                "cursor": {"max_step": 3},
                "signals": {"core_skills": ["orchestrator"], "flags": ["shared_branch_ci_violation"], "pushbacks": []},
            })
            store.upsert_watch({
                "proposal_id": "FW-DRY1", "target": "orchestrator", "effective_sha": "abc",
                "criteria": {"root_cause": "shared_branch_ci_violation"}, "required_samples": 1,
                "observations": [], "deadline": "2099-01-01T00:00:00+08:00", "status": "watching",
                "created_at": "2024-01-01T00:00:00+08:00",
            })

            with mock.patch.object(fw_cli, "load_config", return_value=cfg), \
                 mock.patch.object(fw_cli, "sync_from_origin") as m_sync, \
                 mock.patch.object(fw_cli, "scan_incremental", return_value=ScanStats(0, 0, 0, 0)) as m_scan, \
                 mock.patch.object(fw_cli, "CodexIsolatedEvaluator") as m_eval, \
                 mock.patch.object(fw_cli, "create_proposal_pr") as m_pr, \
                 mock.patch.object(fw_cli, "send_personal_card") as m_card, \
                 mock.patch("sys.stdout"):
                rc_tick = fw_cli.main(["tick", "--mode", "daily", "--dry-run", "--deliver"])
                self.assertEqual(rc_tick, 0)
                rc_pf = fw_cli.main([
                    "post-flow", "req-888001", "--req-id", "888001", "--stage", "TESTING",
                    "--metrics-json", json.dumps({"hotfix_count": 1}),
                    "--dry-run", "--deliver",
                ])
                self.assertEqual(rc_pf, 0)

            m_sync.assert_not_called()
            m_eval.assert_not_called()
            m_pr.assert_not_called()
            m_card.assert_not_called()
            self.assertTrue(all(call.kwargs.get("dry_run") is True for call in m_scan.call_args_list))
            # SQLite state remains completely untouched
            self.assertEqual(store.get_run("agy-ui", "conv-dry-1")["status"], "scanned")
            self.assertEqual(store.list_watches(status="watching")[0]["proposal_id"], "FW-DRY1")
            self.assertEqual(store.get_daily_eval_count(), 0)

    def test_blocked_diverged_aborts_tick_and_post_flow_evaluation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            cfg = AppConfig(repo_root=REPO_ROOT, state_dir=t / "state", db_path=t / "state/state.sqlite")
            store = StateStore(cfg.db_path)
            store.upsert_run({
                "source": "agy-ui", "source_id": "conv-div-1", "origin": "combat",
                "workflow_key": "demand:888002", "stage": "Implementation",
                "ended_at": "2025-01-01T10:00:00+08:00", "status": "scanned",
                "cursor": {"max_step": 3},
                "signals": {"core_skills": ["orchestrator"], "flags": ["shared_branch_ci_violation"], "pushbacks": []},
            })

            with mock.patch.object(fw_cli, "load_config", return_value=cfg), \
                 mock.patch.object(fw_cli, "sync_from_origin", return_value=SyncResult(status="blocked_diverged", synced_sha="deadbeef")), \
                 mock.patch.object(fw_cli, "scan_incremental", return_value=ScanStats(0, 0, 0, 0)), \
                 mock.patch.object(fw_cli, "CodexIsolatedEvaluator") as m_eval, \
                 mock.patch("sys.stdout"):
                self.assertEqual(fw_cli.main(["tick", "--mode", "daily"]), 0)
                self.assertEqual(fw_cli.main([
                    "post-flow", "req-888002", "--req-id", "888002", "--stage", "TESTING",
                    "--metrics-json", json.dumps({"hotfix_count": 1}),
                ]), 0)
                m_eval.assert_not_called()

    def test_failed_event_eval_enforces_cooldown_attempt_cap_and_shared_daily_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            cfg = AppConfig(
                repo_root=REPO_ROOT,
                state_dir=t / "state",
                db_path=t / "state/state.sqlite",
                max_daily_roots=2,
            )
            store = StateStore(cfg.db_path)
            eval_calls = {"n": 0}

            def failing_eval(_dossier: str, **_kw) -> EvalResult:
                eval_calls["n"] += 1
                return EvalResult(ok=False, failure_kind="schema_error", raw_error="bad json")

            mock_inst = mock.MagicMock()
            mock_inst.evaluate.side_effect = failing_eval

            with mock.patch.object(fw_cli, "load_config", return_value=cfg), \
                 mock.patch.object(fw_cli, "sync_from_origin", return_value=SyncResult(status="up_to_date")), \
                 mock.patch.object(fw_cli, "scan_incremental", return_value=ScanStats(0, 0, 0, 0)), \
                 mock.patch.object(fw_cli, "CodexIsolatedEvaluator", return_value=mock_inst), \
                 mock.patch("sys.stdout"):
                # Attempt 1 fails with schema_error and enters cooldown
                rc1 = fw_cli.main([
                    "post-flow", "req-fail-1", "--stage", "TESTING",
                    "--metrics-json", json.dumps({"hotfix_count": 1}),
                ])
                self.assertEqual(rc1, 1)
                self.assertEqual(eval_calls["n"], 1)

                # Immediate repeated calls 2..5 MUST NOT invoke evaluator due to cooldown
                for _ in range(4):
                    rc_cd = fw_cli.main([
                        "post-flow", "req-fail-1", "--stage", "TESTING",
                        "--metrics-json", json.dumps({"hotfix_count": 1}),
                    ])
                    self.assertEqual(rc_cd, 0)
                self.assertEqual(eval_calls["n"], 1)

                # Simulate cooldown expiration -> Attempt 2 fails -> exhausted (cap=2 for schema_error)
                import hashlib
                dedup_hash = hashlib.sha256("req-fail-1:TESTING:metric:hotfix_rework".encode()).hexdigest()[:16]
                rec = store.get_eval_failure("post_flow", dedup_hash)
                rec["cooldown_until"] = "2020-01-01T00:00:00+08:00"
                store.set_kv(f"eval_fail:post_flow:{dedup_hash}", json.dumps(rec))

                rc2 = fw_cli.main([
                    "post-flow", "req-fail-1", "--stage", "TESTING",
                    "--metrics-json", json.dumps({"hotfix_count": 1}),
                ])
                self.assertEqual(rc2, 1)
                self.assertEqual(eval_calls["n"], 2)
                self.assertTrue(store.get_eval_failure("post_flow", dedup_hash)["exhausted"])

                # Even after advancing past cooldown, exhausted event is permanently blocked
                rec2 = store.get_eval_failure("post_flow", dedup_hash)
                rec2["cooldown_until"] = "2020-01-01T00:00:00+08:00"
                store.set_kv(f"eval_fail:post_flow:{dedup_hash}", json.dumps(rec2))
                rc3 = fw_cli.main([
                    "post-flow", "req-fail-1", "--stage", "TESTING",
                    "--metrics-json", json.dumps({"hotfix_count": 1}),
                ])
                self.assertEqual(rc3, 0)
                self.assertEqual(eval_calls["n"], 2)

                # Shared daily budget (max_daily_roots=2) is now exhausted -> a brand-new event is also skipped!
                rc4 = fw_cli.main([
                    "post-flow", "req-brand-new", "--stage", "TESTING",
                    "--metrics-json", json.dumps({"hotfix_count": 1}),
                ])
                self.assertEqual(rc4, 0)
                self.assertEqual(eval_calls["n"], 2)


if __name__ == "__main__":
    unittest.main()
