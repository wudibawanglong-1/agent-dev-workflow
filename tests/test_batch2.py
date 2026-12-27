"""Batch 2 verification tests: isolated evaluator, worktree PR/bloat/privacy gates, Mode B sync, Feishu card."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from flywheel.config import AppConfig
from flywheel.evaluate import CodexIsolatedEvaluator, EvalResult, parse_eval_json
from flywheel.gitops import create_proposal_pr, sync_from_origin
from flywheel.notify import build_pr_card, send_personal_card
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


if __name__ == "__main__":
    unittest.main()
