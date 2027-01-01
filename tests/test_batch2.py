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
from flywheel.gitops import SyncResult, create_proposal_pr, create_revert_pr, sync_from_origin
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

        non_obj = parse_eval_json('["not", "an", "object"]')
        self.assertFalse(non_obj.ok)
        self.assertEqual(non_obj.failure_kind, "schema_error")

        # Array of objects MUST NOT be sliced into its inner object and bypass dict check!
        arr_of_obj = parse_eval_json(
            '[{"decision":"propose","target":"x","edits":[{"path":"a","find":"b","replace":"c"}],"new_files":[]}]'
        )
        self.assertFalse(arr_of_obj.ok)
        self.assertEqual(arr_of_obj.failure_kind, "schema_error")

        # Valid raw JSON proposal whose edits[].replace embeds fenced bash and fenced {} blocks MUST parse outer proposal
        embedded_fence_payload = json.dumps({
            "decision": "propose",
            "target": "flow",
            "root_cause": "doc_fence_example",
            "fix_layer": "L4",
            "confidence": "high",
            "hypothesis": "preserve fenced examples in SKILL.md",
            "counter_risk": "none",
            "primary_metric": "m1",
            "guardrail_metric": "m2",
            "summary": "update SKILL.md with fenced bash and json blocks",
            "edits": [{
                "path": "skills/workflow/flow/SKILL.md",
                "find": "old",
                "replace": "```bash\necho ok\n```\n\n```json\n{}\n```",
            }],
            "new_files": [],
        }, ensure_ascii=False)
        ev_emb = parse_eval_json(embedded_fence_payload)
        self.assertTrue(ev_emb.ok, ev_emb.raw_error)
        self.assertEqual(ev_emb.decision, "propose")
        self.assertEqual(ev_emb.target, "flow")
        self.assertIn("```json\n{}\n```", ev_emb.edits[0]["replace"])

        ev_emb_fenced = parse_eval_json(f"```json\n{embedded_fence_payload}\n```")
        self.assertTrue(ev_emb_fenced.ok, ev_emb_fenced.raw_error)
        self.assertEqual(ev_emb_fenced.decision, "propose")
        self.assertEqual(ev_emb_fenced.target, "flow")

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

    def test_revert_and_proposal_dry_run_never_clobber_or_delete_existing_local_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            _, local = self._init_temp_repo(t)
            # Make a second commit on main & push to origin/main so revert has a commit to revert
            (local / "skills/core/small/SKILL.md").write_text("# Small\nrule1\nrule2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(local), "commit", "-am", "add rule2"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(local), "push", "origin", "main"], check=True, capture_output=True)
            merged_sha = subprocess.run(
                ["git", "-C", str(local), "rev-parse", "HEAD"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()

            # Pre-create local revert branch pointing to a distinct commit
            subprocess.run(["git", "-C", str(local), "checkout", "-b", "flywheel/revert-fw-0099"], check=True, capture_output=True)
            (local / "user_keep.txt").write_text("keep me\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(local), "add", "user_keep.txt"], check=True)
            subprocess.run(["git", "-C", str(local), "commit", "-m", "local work"], check=True, capture_output=True)
            keep_sha = subprocess.run(
                ["git", "-C", str(local), "rev-parse", "flywheel/revert-fw-0099"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            subprocess.run(["git", "-C", str(local), "checkout", "main"], check=True, capture_output=True)

            cfg = AppConfig(repo_root=local, state_dir=t / "state", db_path=t / "state/state.sqlite")
            store = StateStore(cfg.db_path)
            store.upsert_proposal({
                "id": "FW-0099", "fingerprint": "fp99", "target": "small",
                "root_cause": "test", "hypothesis": "h", "merged_sha": merged_sha, "status": "merged",
            })

            # Pre-create dirty files inside deterministic worktree paths to ensure dry_run NEVER wipes them
            det_prop_wt = cfg.state_dir / "worktrees" / "FW-0099"
            det_rev_wt = cfg.state_dir / "worktrees" / "revert-FW-0099"
            det_prop_wt.mkdir(parents=True)
            det_rev_wt.mkdir(parents=True)
            (det_prop_wt / "uncommitted.txt").write_text("prop dirty\n", encoding="utf-8")
            (det_rev_wt / "uncommitted.txt").write_text("rev dirty\n", encoding="utf-8")

            res = create_revert_pr(cfg, store, "FW-0099", dry_run=True)
            self.assertTrue(res.ok, res.detail)
            after_sha = subprocess.run(
                ["git", "-C", str(local), "rev-parse", "flywheel/revert-fw-0099"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            self.assertEqual(after_sha, keep_sha)
            self.assertEqual((det_rev_wt / "uncommitted.txt").read_text(encoding="utf-8"), "rev dirty\n")

            ev_p = EvalResult(
                ok=True, decision="propose", target="small", root_cause="fix_rule", fix_layer="L4",
                summary="tighten rule1", hypothesis="better", counter_risk="none",
                primary_metric="m1", guardrail_metric="m2",
                edits=[{"path": "skills/core/small/SKILL.md", "find": "rule1", "replace": "rule1-tight"}],
            )
            res_p = create_proposal_pr(cfg, "FW-0099", ev_p, dry_run=True)
            self.assertTrue(res_p.ok, res_p.detail)
            self.assertEqual((det_prop_wt / "uncommitted.txt").read_text(encoding="utf-8"), "prop dirty\n")


class TestBatch2DryRunDivergedAndRetryCaps(unittest.TestCase):
    def test_dry_run_in_tick_and_post_flow_is_strictly_read_only_and_sees_fresh_scan(self) -> None:
        import io

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            cfg = AppConfig(repo_root=REPO_ROOT, state_dir=t / "state", db_path=t / "state/state.sqlite")
            store = StateStore(cfg.db_path)
            store.upsert_watch({
                "proposal_id": "FW-DRY1", "target": "orchestrator", "effective_sha": "abc",
                "criteria": {"root_cause": "shared_branch_ci_violation"}, "required_samples": 1,
                "observations": [], "deadline": "2099-01-01T00:00:00+08:00", "status": "watching",
                "created_at": "2024-01-01T00:00:00+08:00",
            })

            # Simulate a fresh transcript returned in-memory by scan_incremental(dry_run=True, out_records=...)
            fresh_row = {
                "source": "agy-ui", "source_id": "conv-fresh-dry-1", "origin": "combat",
                "workflow_key": "demand:888001", "stage": "Implementation",
                "skills_json": "[]", "cursor_json": json.dumps({"max_step": 3}),
                "ended_at": "2025-01-01T10:00:00+08:00", "status": "scanned", "evaluated_cursor": 0, "retry_at": "",
                "signals_json": json.dumps({"core_skills": ["orchestrator"], "flags": ["shared_branch_ci_violation"], "pushbacks": []}),
            }

            def fake_dry_scan(_store, _cfg, *, max_age_days=30, dry_run=False, out_records=None, **_kw):
                self.assertTrue(dry_run)
                if out_records is not None:
                    out_records.append(dict(fresh_row))
                return ScanStats(1, 1, 1, 1)

            tick_buf = io.StringIO()
            pf_buf = io.StringIO()
            with mock.patch.object(fw_cli, "load_config", return_value=cfg), \
                 mock.patch.object(fw_cli, "sync_from_origin") as m_sync, \
                 mock.patch.object(fw_cli, "scan_incremental", side_effect=fake_dry_scan), \
                 mock.patch.object(fw_cli, "CodexIsolatedEvaluator") as m_eval, \
                 mock.patch.object(fw_cli, "create_proposal_pr") as m_pr, \
                 mock.patch.object(fw_cli, "send_personal_card") as m_card:
                with mock.patch("sys.stdout", tick_buf):
                    rc_tick = fw_cli.main(["tick", "--mode", "daily", "--dry-run", "--deliver"])
                with mock.patch("sys.stdout", pf_buf):
                    rc_pf = fw_cli.main([
                        "post-flow", "req-888001", "--req-id", "888001", "--stage", "TESTING",
                        "--dry-run", "--deliver",
                    ])
                self.assertEqual(rc_tick, 0)
                self.assertEqual(rc_pf, 0)

            tick_out = json.loads(tick_buf.getvalue())
            pf_out = json.loads(pf_buf.getvalue())
            # Dry-run MUST see the fresh in-memory scanned run (candidate + watch red + post-flow trigger)
            self.assertEqual(tick_out["candidates"], 1)
            self.assertEqual(tick_out["planned_evaluations"][0]["planned_action"], "would_evaluate")
            self.assertEqual(tick_out["watches_settled"][0]["status"], "red")
            self.assertTrue(pf_out["triggered"])
            self.assertEqual(pf_out["planned_action"], "would_evaluate_and_maybe_propose")

            m_sync.assert_not_called()
            m_eval.assert_not_called()
            m_pr.assert_not_called()
            m_card.assert_not_called()
            # SQLite remains completely untouched (fresh run NOT persisted, watch still watching)
            self.assertIsNone(store.get_run("agy-ui", "conv-fresh-dry-1"))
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

    def test_daily_retry_exhaustion_is_scoped_to_session_cursor_and_does_not_block_siblings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            cfg = AppConfig(repo_root=REPO_ROOT, state_dir=t / "state", db_path=t / "state/state.sqlite", max_daily_roots=5)
            store = StateStore(cfg.db_path)
            # Two UNRELATED sessions with identical (stage, core_skills, flags)
            for cid in ("sess-bad-a", "sess-good-b"):
                store.upsert_run({
                    "source": "agy-ui", "source_id": cid, "origin": "combat",
                    "workflow_key": f"demand:{cid}", "stage": "Implementation",
                    "ended_at": "2025-01-01T10:00:00+08:00", "status": "scanned",
                    "cursor": {"max_step": 1},
                    "signals": {"core_skills": ["orchestrator"], "flags": ["shared_branch_ci_violation"], "pushbacks": []},
                })
            # Exhaust sess-bad-a at cursor 1 (2 schema errors)
            store.record_eval_failure("daily", "agy-ui:sess-bad-a:1", failure_kind="schema_error")
            store.record_eval_failure("daily", "agy-ui:sess-bad-a:1", failure_kind="schema_error")

            mock_inst = mock.MagicMock()
            mock_inst.evaluate.return_value = EvalResult(ok=True, decision="observe", summary="ok")

            with mock.patch.object(fw_cli, "load_config", return_value=cfg), \
                 mock.patch.object(fw_cli, "sync_from_origin", return_value=SyncResult(status="up_to_date")), \
                 mock.patch.object(fw_cli, "scan_incremental", return_value=ScanStats(0, 0, 0, 0)), \
                 mock.patch.object(fw_cli, "CodexIsolatedEvaluator", return_value=mock_inst), \
                 mock.patch("sys.stdout"):
                self.assertEqual(fw_cli.main(["tick", "--mode", "daily"]), 0)

            self.assertEqual(store.get_run("agy-ui", "sess-bad-a")["status"], "failed_exhausted")
            # Unrelated sibling session MUST still be evaluated (NOT collapsed into sess-bad-a's exhaustion!)
            self.assertEqual(mock_inst.evaluate.call_count, 1)
            self.assertEqual(store.get_run("agy-ui", "sess-good-b")["status"], "evaluated")

    def test_failed_event_eval_enforces_cooldown_attempt_cap_exception_capture_and_force_budget(self) -> None:
        import hashlib
        import io

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            cfg = AppConfig(
                repo_root=REPO_ROOT,
                state_dir=t / "state",
                db_path=t / "state/state.sqlite",
                max_daily_roots=3,
            )
            store = StateStore(cfg.db_path)
            eval_calls = {"n": 0}

            def failing_eval(_dossier: str, **_kw) -> EvalResult:
                eval_calls["n"] += 1
                if eval_calls["n"] == 3:
                    raise RuntimeError("unexpected crash inside evaluator")
                return EvalResult(ok=False, failure_kind="schema_error", raw_error="bad json")

            mock_inst = mock.MagicMock()
            mock_inst.evaluate.side_effect = failing_eval

            def run_pf(args_list: list[str]) -> tuple[int, dict]:
                buf = io.StringIO()
                with mock.patch("sys.stdout", buf):
                    rc = fw_cli.main(args_list)
                return rc, json.loads(buf.getvalue())

            with mock.patch.object(fw_cli, "load_config", return_value=cfg), \
                 mock.patch.object(fw_cli, "sync_from_origin", return_value=SyncResult(status="up_to_date")), \
                 mock.patch.object(fw_cli, "scan_incremental", return_value=ScanStats(0, 0, 0, 0)), \
                 mock.patch.object(fw_cli, "CodexIsolatedEvaluator", return_value=mock_inst):
                # Attempt 1 fails with schema_error (budget 1/3) and enters cooldown
                rc1, out1 = run_pf(["post-flow", "req-fail-1", "--stage", "TESTING", "--metrics-json", json.dumps({"hotfix_count": 1})])
                self.assertEqual(rc1, 1)
                self.assertEqual(out1["attempts"], 1)
                self.assertEqual(eval_calls["n"], 1)

                # Immediate repeat hits cooldown (0 model calls)
                rc_cd, out_cd = run_pf(["post-flow", "req-fail-1", "--stage", "TESTING", "--metrics-json", json.dumps({"hotfix_count": 1})])
                self.assertEqual(rc_cd, 0)
                self.assertEqual(out_cd["skipped_eval"], "eval_failure_cooldown")
                self.assertEqual(eval_calls["n"], 1)

                # Expire cooldown -> Attempt 2 fails (budget 2/3) -> exhausted (cap=2 for schema_error)
                dedup_hash = hashlib.sha256("req-fail-1:TESTING:metric:hotfix_rework".encode()).hexdigest()[:16]
                rec = store.get_eval_failure("post_flow", dedup_hash)
                rec["cooldown_until"] = "2020-01-01T00:00:00+08:00"
                store.set_kv(f"eval_fail:post_flow:{dedup_hash}", json.dumps(rec))

                rc2, out2 = run_pf(["post-flow", "req-fail-1", "--stage", "TESTING", "--metrics-json", json.dumps({"hotfix_count": 1})])
                self.assertEqual(rc2, 1)
                self.assertTrue(out2["exhausted"])
                self.assertEqual(eval_calls["n"], 2)

                # Budget is 2/3 (NOT exhausted), expire cooldown -> MUST skip strictly due to eval_retry_exhausted!
                rec2 = store.get_eval_failure("post_flow", dedup_hash)
                rec2["cooldown_until"] = "2020-01-01T00:00:00+08:00"
                store.set_kv(f"eval_fail:post_flow:{dedup_hash}", json.dumps(rec2))
                rc3, out3 = run_pf(["post-flow", "req-fail-1", "--stage", "TESTING", "--metrics-json", json.dumps({"hotfix_count": 1})])
                self.assertEqual(rc3, 0)
                self.assertEqual(out3["skipped_eval"], "eval_retry_exhausted")
                self.assertEqual(eval_calls["n"], 2)

                # Unexpected evaluator exception on a new event (budget 3/3) MUST be caught & recorded into cooldown!
                rc4, out4 = run_pf(["post-flow", "req-crash-1", "--stage", "TESTING", "--metrics-json", json.dumps({"hotfix_count": 1})])
                self.assertEqual(rc4, 1)
                self.assertEqual(out4["failure_kind"], "evaluator_exception")
                self.assertEqual(out4["attempts"], 1)
                self.assertEqual(eval_calls["n"], 3)

                # Daily budget (3/3) is now exhausted -> even --force MUST NOT bypass global daily spend cap!
                rc5, out5 = run_pf(["post-flow", "req-brand-new", "--stage", "TESTING", "--force", "--metrics-json", json.dumps({"hotfix_count": 1})])
                self.assertEqual(rc5, 0)
                self.assertEqual(out5["skipped_eval"], "daily_eval_budget_exhausted")
                self.assertEqual(eval_calls["n"], 3)


if __name__ == "__main__":
    unittest.main()
