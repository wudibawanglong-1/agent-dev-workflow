"""Unit tests for flow stateless helper scripts (flow_feishu.py & check_relay.py)."""
from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
FLOW_SCRIPTS = REPO_ROOT / "skills/workflow/flow/scripts"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


flow_feishu = _load_module("flow_feishu", FLOW_SCRIPTS / "flow_feishu.py")
flow_metrics = _load_module("flow_metrics", FLOW_SCRIPTS / "flow_metrics.py")
orch_stats = _load_module(
    "orch_stats_for_flow",
    REPO_ROOT / "skills/workflow/orchestrator/scripts/orch_stats.py",
)


class TestFlowFeishuPartialMerge(unittest.TestCase):
    def test_multi_repo_target_upsert_preserves_siblings_and_fields(self) -> None:
        raw = "repo-a@feat/alpha (feature=1111111, verified=1111111, deploy=-)"
        entries = flow_feishu._parse_targets(raw)
        flow_feishu._upsert_target_entry(entries, repo="repo-b", branch="feat/beta", feature_sha="2222222")
        flow_feishu._upsert_target_entry(entries, repo="repo-a", deploy_sha="3333333")
        rendered = flow_feishu._format_targets(entries)
        self.assertEqual(
            rendered,
            "repo-a@feat/alpha (feature=1111111, verified=1111111, deploy=3333333)\n"
            "repo-b@feat/beta (feature=2222222, verified=-, deploy=-)",
        )

        # Explicit empty string resets verified/deploy when new feature commit lands
        entries2 = flow_feishu._parse_targets(rendered)
        flow_feishu._upsert_target_entry(entries2, repo="repo-a", feature_sha="4444444", verified_sha="", deploy_sha="-")
        self.assertIn("repo-a@feat/alpha (feature=4444444, verified=-, deploy=-)", flow_feishu._format_targets(entries2))

    def test_cmd_patch_repo_scoped_blocker_and_target_isolation(self) -> None:
        initial_rec = {
            "record_id": "rec_demo_1",
            "deliverable_id": "req-100",
            "targets": "repo-a@feat/100 (feature=aaa1111, verified=-, deploy=-)",
            "blocker": "[repo-a] [BLOCKED] sit env down\n[repo-b] [FUSE] schema mismatch\n[上线阻塞] Nacos key pending",
            "提测日期": None,
        }
        captured_updates: list[dict] = []

        def fake_run_lark(args: list[str], retry_1254291: bool = True) -> dict:
            if "+record-batch-update" in args:
                payload = json.loads(args[args.index("--json") + 1])
                captured_updates.append(payload["update_records"]["rec_demo_1"])
            return {"ok": True, "data": {}}

        with mock.patch.object(flow_feishu, "_load_config", return_value={"base_token": "b", "table_id": "t"}), \
             mock.patch.object(flow_feishu, "_get_record", return_value=initial_rec), \
             mock.patch.object(flow_feishu, "_run_lark", side_effect=fake_run_lark), \
             mock.patch("sys.stdout"):
            # Repo-a clears its own exec blocker and updates verified_sha without touching repo-b or release blocker
            ns = argparse.Namespace(
                deliverable_id="req-100",
                status=None,
                impl_ref=None,
                targets=None,
                repo="repo-a",
                branch=None,
                feature_sha=None,
                verified_sha="aaa1111",
                deploy_sha=None,
                set_test_date=None,
                set_release_date=None,
                blocker_exec=None,
                clear_exec_blocker=True,
                add_release_blocker=None,
                clear_release_blocker=False,
            )
            rc = flow_feishu.cmd_patch(ns)
            self.assertEqual(rc, 0)

        self.assertEqual(len(captured_updates), 1)
        patch_fields = captured_updates[0]
        self.assertEqual(
            patch_fields["targets"],
            "repo-a@feat/100 (feature=aaa1111, verified=aaa1111, deploy=-)",
        )
        self.assertEqual(
            patch_fields["blocker"],
            "[repo-b] [FUSE] schema mismatch\n[上线阻塞] Nacos key pending",
        )

    def test_single_repo_clears_legacy_unscoped_blocker_and_no_substring_false_positive(self) -> None:
        # 1) Strict prefix check: "[repo-a]" mentioned inside repo-b release blocker text must NOT match repo-a
        self.assertFalse(flow_feishu._has_repo_tag("[上线阻塞][repo-b] waiting on [repo-a] contract", "repo-a"))
        self.assertFalse(flow_feishu._has_repo_tag("[上线阻塞][repo-b] literal [上线阻塞][repo-a] in body", "repo-a"))
        self.assertTrue(flow_feishu._has_repo_tag("[上线阻塞][repo-a] Nacos key pending", "repo-a"))

        # 2) Legacy unscoped execution blocker ("env down" / "[BLOCKED] test-env down") on a single-repo row IS cleared
        legacy_rec = {
            "record_id": "rec_legacy_1",
            "deliverable_id": "req-101",
            "targets": "repo-a@feat/101 (feature=111aaaa, verified=-, deploy=-)",
            "blocker": "env down\n[BLOCKED] test-env gateway 502\n[上线阻塞] SQL pending",
            "提测日期": None,
        }
        captured: list[dict] = []

        def fake_run_lark(args: list[str], retry_1254291: bool = True) -> dict:
            if "+record-batch-update" in args:
                payload = json.loads(args[args.index("--json") + 1])
                captured.append(payload["update_records"]["rec_legacy_1"])
            return {"ok": True, "data": {}}

        with mock.patch.object(flow_feishu, "_load_config", return_value={"base_token": "b", "table_id": "t"}), \
             mock.patch.object(flow_feishu, "_get_record", return_value=legacy_rec), \
             mock.patch.object(flow_feishu, "_run_lark", side_effect=fake_run_lark), \
             mock.patch("sys.stdout"):
            ns = argparse.Namespace(
                deliverable_id="req-101",
                status=None,
                impl_ref=None,
                targets=None,
                repo="repo-a",
                branch=None,
                feature_sha=None,
                verified_sha=None,
                deploy_sha=None,
                set_test_date=None,
                set_release_date=None,
                blocker_exec=None,
                clear_exec_blocker=True,
                add_release_blocker=None,
                clear_release_blocker=False,
            )
            self.assertEqual(flow_feishu.cmd_patch(ns), 0)

        self.assertEqual(captured[0]["blocker"], "[上线阻塞] SQL pending")

    def test_status_reconcile_detects_local_ahead_unverified_and_rev_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_dir = root / "demo-repo"
            repo_dir.mkdir()
            subprocess.run(["git", "-C", str(repo_dir), "init", "-b", "feat/demo"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "T"], check=True)
            (repo_dir / "a.txt").write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo_dir), "add", "a.txt"], check=True)
            subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "c1"], check=True, capture_output=True)
            sha1 = subprocess.run(
                ["git", "-C", str(repo_dir), "rev-parse", "--short=7", "HEAD"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            (repo_dir / "a.txt").write_text("v2 hotfix\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo_dir), "commit", "-am", "fix: qa bug"], check=True, capture_output=True)

            rec = {
                "deliverable_id": "req-200",
                "status": "TESTING",
                "title": "Demo Feature",
                "targets": f"demo-repo@feat/demo (feature={sha1}, verified={sha1}, deploy=-)",
                "impl_ref": "https://example.com/docx/abc @rev:10",
                "blocker": None,
                "提测日期": "2026-12-31 00:00",
            }
            with mock.patch.object(flow_feishu, "_fetch_latest_doc_rev", return_value="12"):
                item = flow_feishu._reconcile_record(rec, [root], check_rev=True)

            self.assertEqual(item["health"], "DRIFT")
            joined = " | ".join(item["signals"])
            self.assertIn("demo-repo:MISSING_DEPLOY_SHA", joined)
            self.assertIn("demo-repo:LOCAL_AHEAD(", joined)
            self.assertIn("IMPL_REV_DRIFT(10->12)", joined)

    def test_cmd_patch_rejects_partial_target_without_repo(self) -> None:
        ns = argparse.Namespace(
            deliverable_id="req-100",
            status=None,
            impl_ref=None,
            targets=None,
            repo=None,
            branch="feat/x",
            feature_sha="abc",
            verified_sha=None,
            deploy_sha=None,
            set_test_date=None,
            set_release_date=None,
            blocker_exec=None,
            clear_exec_blocker=False,
            add_release_blocker=None,
            clear_release_blocker=False,
        )
        with self.assertRaises(ValueError):
            flow_feishu.cmd_patch(ns)


class TestCheckRelayVerifier(unittest.TestCase):
    def test_stale_continue_flagged_on_nonzero_exit_or_relay_mismatch(self) -> None:
        script = FLOW_SCRIPTS / "check_relay.py"
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            meta = t / "meta.json"
            state = t / "STATE.md"
            meta.write_text(json.dumps({"exit": 1, "failure_kind": "quota"}), encoding="utf-8")
            state.write_text(
                "**状态**：`CONTINUE`\n**checkpoint**：`FINAL`\n**relay_id**：`r-1`\n**已合入 SHA**：`abc1234`\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [sys.executable, str(script), "--meta", str(meta), "--state", str(state), "--relay-id", "r-1"],
                capture_output=True,
                text=True,
                check=True,
            )
            res = json.loads(proc.stdout)
            self.assertTrue(res["stale_continue"])
            self.assertFalse(res["safe_to_trust_state"])

            # Clean exit + matching relay_id + FINAL -> trusted
            meta.write_text(json.dumps({"exit": 0, "failure_kind": "ok"}), encoding="utf-8")
            proc_ok = subprocess.run(
                [sys.executable, str(script), "--meta", str(meta), "--state", str(state), "--relay-id", "r-1"],
                capture_output=True,
                text=True,
                check=True,
            )
            res_ok = json.loads(proc_ok.stdout)
            self.assertFalse(res_ok["stale_continue"])
            self.assertTrue(res_ok["safe_to_trust_state"])


class TestFlowMetricsAndAttribution(unittest.TestCase):
    def test_orch_stats_attributes_deliverable_tokens_across_neon_carbon_and_gpt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            db = t / "metrics.sqlite"
            m1 = t / "m1.json"
            m2 = t / "m2.json"
            m3 = t / "m3.json"

            # 1) Neon coder run via env var FLOW_DELIVERABLE_ID
            m1.write_text(json.dumps({
                "exit": 0, "model": "gemini-4-neon-high", "mode": "accept-edits",
                "conversation_id": "conv-neon-1", "duration_seconds": 120.0,
                "usage": {"total_tokens": 50_000},
            }), encoding="utf-8")
            # 2) Carbon High reviewer run
            m2.write_text(json.dumps({
                "exit": 0, "model": "gemini-4-carbon-high", "mode": "plan",
                "conversation_id": "conv-carbon-1", "duration_seconds": 60.0,
                "usage": {"total_tokens": 30_000},
                "deliverable_id": "req-300", "flow_stage": "review_loop",
            }), encoding="utf-8")
            # 3) GPT reviewer resumed twice (cumulative max = 40_000, not 65_000)
            m3.write_text(json.dumps({
                "exit": 0, "model": "gpt-6.3-astra", "effort": "medium",
                "session_id": "gpt-sess-1", "duration_seconds": 30.0,
                "tokens_used": 25_000,
            }), encoding="utf-8")

            with mock.patch.dict("os.environ", {"FLOW_DELIVERABLE_ID": "req-300", "FLOW_STAGE": "code"}, clear=False):
                orch_stats.cmd_record(str(m1), "agy", resumed=False, db_path=db)
                orch_stats.cmd_record(str(m2), "agy", resumed=False, db_path=db)
                orch_stats.cmd_record(str(m3), "gpt", resumed=False, db_path=db)
                m3.write_text(json.dumps({
                    "exit": 0, "model": "gpt-6.3-astra", "effort": "medium",
                    "session_id": "gpt-sess-1", "duration_seconds": 30.0,
                    "tokens_used": 40_000,
                }), encoding="utf-8")
                orch_stats.cmd_record(str(m3), "gpt", resumed=True, db_path=db)

            agg = orch_stats.aggregate_deliverable("req-300", db_path=db)
            self.assertEqual(agg["runs"], 4)
            self.assertEqual(agg["duration_minutes"], 4.0)
            self.assertEqual(agg["agy_tokens"], 80_000)
            self.assertEqual(agg["carbon_tokens"], 30_000)
            self.assertEqual(agg["gpt_tokens"], 40_000)
            self.assertEqual(agg["total_tokens"], 120_000)

    def test_metrics_upsert_preserves_testing_artifacts_and_workflow_sha_on_close(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            ledger = t / "ledger.md"
            ledger.write_text(
                "| ID | 结论 |\n|---|---|\n"
                "| R1-1 | `FIX` |\n"
                "| R1-2 | `SIMPLIFY` |\n"
                "| R1-3 | `WONT_FIX` |\n"
                "| R1-4 | `WONT_FIX` |\n",
                encoding="utf-8",
            )
            fixes, wf = flow_metrics._scan_review_ledgers("nonexistent-id", extra_ledgers=[ledger])
            self.assertEqual(fixes, 2)
            self.assertEqual(wf, 2)

            # Simulate TESTING snapshot already in Feishu, followed days later by CLOSED after /tmp cleanup
            existing = {
                "record_id": "rec_m_1",
                "deliverable_id": "req-300",
                "title": "Metrics Loop",
                "stage": "TESTING",
                "workflow_sha": "abc0001",
                "hotfix_count": 1,
                "prod_verdict": "PENDING",
                "prod_defects": 0,
                "review_fixes": 3,
                "review_fp_rate": 0.25,
                "self_caught_fails": 2,
                "human_pushbacks": 1,
                "env_blocks": 1,
                "exec_minutes": 45.5,
                "total_k_tokens": 320.0,
            }
            empty_post_tmp_collected = {
                "deliverable_id": "req-300",
                "title": "Metrics Loop",
                "workflow_sha": "fff9999",
                "review_fixes": 0,
                "review_wont_fix": 0,
                "review_fp_rate": 0.0,
                "self_caught_fails": 0,
                "human_pushbacks": 1,
                "exec_minutes": 48.0,
                "total_k_tokens": 330.0,
            }
            ns_close = argparse.Namespace(
                stage="CLOSED",
                title=None,
                hotfix_count=None,
                inc_hotfix=False,
                prod_verdict="GREEN",
                prod_defects=0,
                review_fixes=None,
                review_fp_rate=None,
                self_caught_fails=None,
                human_pushbacks=None,
                env_blocks=None,
                date="2026-12-31",
                refresh_workflow_sha=False,
            )
            fields = flow_metrics.build_upsert_fields(empty_post_tmp_collected, existing, ns_close)
            self.assertEqual(fields["stage"], ["CLOSED"])
            self.assertEqual(fields["workflow_sha"], "abc0001")  # Locked to TESTING version for fair A/B
            self.assertEqual(fields["hotfix_count"], 1)
            self.assertEqual(fields["prod_verdict"], ["GREEN"])
            self.assertEqual(fields["review_fixes"], 3)  # Not wiped to 0 when /tmp is gone
            self.assertEqual(fields["review_fp_rate"], 0.25)
            self.assertEqual(fields["total_k_tokens"], 330.0)

            summary = flow_metrics.summarize_records([
                {**existing, "stage": "CLOSED", "hotfix_count": 0, "prod_verdict": "GREEN"},
                {**existing, "stage": "CLOSED", "workflow_sha": "fff9999", "hotfix_count": 1, "prod_verdict": "YELLOW", "prod_defects": 1},
            ])
            self.assertEqual(summary["count"], 2)
            self.assertEqual(summary["first_pass_rate"], 0.5)
            self.assertEqual(summary["prod_defects_total"], 1)
            self.assertEqual(set(summary["by_workflow_sha"].keys()), {"abc0001", "fff9999"})


class TestPostFlowGatedEvaluation(unittest.TestCase):
    def test_clean_flow_exits_at_zero_tokens_and_anomalies_trigger_chain_eval(self) -> None:
        from flywheel import cli as fw_cli
        from flywheel.config import AppConfig
        from flywheel.evaluate import EvalResult
        from flywheel.gitops import SyncResult
        from flywheel.scan import ScanStats
        from flywheel.state import StateStore

        # 1) Pure gate unit check: clean flow -> False; hotfix / high FP / prod escape -> True
        clean_run = {"signals_json": json.dumps({"flags": [], "pushbacks": []})}
        ok_trig, ok_reasons = fw_cli.should_trigger_post_flow_eval(
            [clean_run],
            {"hotfix_count": 0, "prod_verdict": ["GREEN"], "prod_defects": 0, "review_fixes": 5, "review_fp_rate": 0.2},
        )
        self.assertFalse(ok_trig)
        self.assertEqual(ok_reasons, [])

        bad_trig, bad_reasons = fw_cli.should_trigger_post_flow_eval(
            [clean_run],
            {"hotfix_count": 1, "prod_verdict": ["YELLOW"], "review_fixes": 2, "review_wont_fix": 4, "review_fp_rate": 0.6667},
        )
        self.assertTrue(bad_trig)
        self.assertIn("metric:hotfix_rework", bad_reasons)
        self.assertIn("metric:prod_escape_or_warn", bad_reasons)
        self.assertIn("metric:high_review_fp_rate", bad_reasons)

        # 2) End-to-end cmd_post_flow: clean flow marks run evaluated with 0 evaluator invocations
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            cfg = AppConfig(repo_root=REPO_ROOT, state_dir=t / "state", db_path=t / "state/state.sqlite")
            store = StateStore(cfg.db_path)
            store.upsert_run({
                "source": "agy-ui", "source_id": "conv-clean-1", "origin": "combat",
                "workflow_key": "demand:900001", "stage": "Delivery",
                "ended_at": "2026-12-31T10:00:00+08:00", "status": "scanned",
                "cursor": {"max_step": 12},
                "signals": {"core_skills": ["flow", "orchestrator"], "flags": [], "pushbacks": []},
            })

            with mock.patch.object(fw_cli, "load_config", return_value=cfg), \
                 mock.patch.object(fw_cli, "sync_from_origin", return_value=SyncResult(status="up_to_date")), \
                 mock.patch.object(fw_cli, "scan_incremental", return_value=ScanStats(0, 0, 0, 0)), \
                 mock.patch.object(fw_cli, "CodexIsolatedEvaluator") as mock_eval_cls, \
                 mock.patch("sys.stdout"):
                rc_clean = fw_cli.main([
                    "post-flow", "req-900001", "--req-id", "900001", "--stage", "TESTING",
                    "--metrics-json", json.dumps({"hotfix_count": 0, "review_fixes": 4, "review_fp_rate": 0.2}),
                ])
                self.assertEqual(rc_clean, 0)
                mock_eval_cls.assert_not_called()
                self.assertEqual(store.get_run("agy-ui", "conv-clean-1")["status"], "evaluated")

            # 3) When hotfix rework anomaly arrives on TESTING re-verify, evaluator IS called with metrics snapshot
            captured_dossiers: list[str] = []

            def fake_eval(dossier_md: str, **_kw):
                captured_dossiers.append(dossier_md)
                return EvalResult(ok=True, decision="observe", summary="track hotfix pattern")

            mock_inst = mock.MagicMock()
            mock_inst.evaluate.side_effect = fake_eval
            with mock.patch.object(fw_cli, "load_config", return_value=cfg), \
                 mock.patch.object(fw_cli, "sync_from_origin", return_value=SyncResult(status="up_to_date")), \
                 mock.patch.object(fw_cli, "scan_incremental", return_value=ScanStats(0, 0, 0, 0)), \
                 mock.patch.object(fw_cli, "CodexIsolatedEvaluator", return_value=mock_inst), \
                 mock.patch("sys.stdout"):
                rc_anom = fw_cli.main([
                    "post-flow", "req-900001", "--req-id", "900001", "--stage", "TESTING",
                    "--metrics-json", json.dumps({"hotfix_count": 1, "review_fixes": 4, "review_fp_rate": 0.2}),
                ])
                self.assertEqual(rc_anom, 0)
                self.assertEqual(len(captured_dossiers), 1)
                self.assertIn("hotfix_count", captured_dossiers[0])
                self.assertIn("demand:900001", captured_dossiers[0])


class TestFlowFeishuPrdAndDecisions(unittest.TestCase):
    def test_workspace_source_index_is_idempotent(self) -> None:
        doc_state = {"content": ""}

        def fake_lark(args: list[str], retry_1254291: bool = True, input_text: str | None = None) -> dict:
            if "+fetch" in args:
                return {"ok": True, "data": {"document": {"content": doc_state["content"]}}}
            if "+update" in args and "append" in args:
                doc_state["content"] += input_text or ""
                return {"ok": True, "data": {"result": "success"}}
            raise AssertionError(f"Unexpected lark args: {args}")

        with mock.patch.object(flow_feishu, "_run_lark", side_effect=fake_lark):
            r1 = flow_feishu._write_workspace_source_index(
                "https://wiki.example.test/wiki/ws1", "d-1", "1001",
                prd_url="https://wiki.example.test/wiki/prd1",
                meeting_url="https://wiki.example.test/wiki/mtg1",
            )
            r2 = flow_feishu._write_workspace_source_index(
                "https://wiki.example.test/wiki/ws1", "d-1", "1001",
                prd_url="https://wiki.example.test/wiki/prd1",
            )
        self.assertTrue(r1["written"])
        self.assertFalse(r2["written"])
        self.assertEqual(doc_state["content"].count("## 需求来源"), 1)
        self.assertIn("https://wiki.example.test/wiki/prd1", doc_state["content"])
        self.assertIn("https://wiki.example.test/wiki/mtg1", doc_state["content"])

    def test_sync_decisions_append_replace_and_readonly_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dec_file = Path(tmp) / "decisions.md"
            dec_file.write_text("- Q1: keep simple\n- Q2: zero legacy compat\n", encoding="utf-8")

            calls: list[tuple[list[str], str | None]] = []
            mode = {"has_heading": False, "is_last": True, "prd_readonly": False}

            def fake_lark(args: list[str], retry_1254291: bool = True, input_text: str | None = None) -> dict:
                calls.append((args, input_text))
                target = args[args.index("--doc") + 1] if "--doc" in args else ""
                if "+fetch" in args and "outline" in args:
                    if mode["has_heading"] and target.endswith("prd1"):
                        extra = '<h2 id="h_after">附录</h2>' if not mode["is_last"] else ""
                        xml = f'<fragment mode="outline"><outline><h2 id="h_align">需求澄清与对齐记录（d-1）</h2>{extra}</outline></fragment>'
                    else:
                        xml = '<fragment mode="outline"><outline><h2 id="h_bg">背景</h2></outline></fragment>'
                    return {"ok": True, "data": {"document": {"content": xml}}}
                if "+fetch" in args and "section" in args:
                    xml = '<fragment mode="section"><h2 id="h_align">需求澄清与对齐记录（d-1）</h2><p id="p_old">old</p></fragment>'
                    return {"ok": True, "data": {"document": {"content": xml}}}
                if "+update" in args and mode["prd_readonly"] and target.endswith("prd1"):
                    raise RuntimeError("permission denied")
                return {"ok": True, "data": {"result": "success"}}

            ns = argparse.Namespace(
                deliverable_id="d-1",
                doc="https://wiki.example.test/wiki/prd1",
                file=str(dec_file),
                heading=None,
                fallback_doc="https://wiki.example.test/wiki/ws1",
            )
            with mock.patch.object(flow_feishu, "_run_lark", side_effect=fake_lark), mock.patch("sys.stdout") as out:
                # 1) First write appends cleanly to PRD
                flow_feishu.cmd_sync_decisions(ns)
                self.assertTrue(any("append" in c[0] and c[0][c[0].index("--doc") + 1].endswith("prd1") for c in calls))

                # 2) Re-run deletes existing last section and re-appends (replace)
                calls.clear()
                mode["has_heading"] = True
                flow_feishu.cmd_sync_decisions(ns)
                self.assertTrue(any("block_delete" in c[0] and "h_align" in c[0] and "p_old" in c[0] for c in calls))
                self.assertTrue(any("append" in c[0] for c in calls))

                # 3) Read-only PRD falls back to workspace doc
                calls.clear()
                mode["has_heading"] = False
                mode["prd_readonly"] = True
                flow_feishu.cmd_sync_decisions(ns)
                self.assertTrue(any("append" in c[0] and c[0][c[0].index("--doc") + 1].endswith("ws1") for c in calls))

                # 4) Middle heading (not last chapter) refuses to clobber PRD and falls back
                calls.clear()
                mode["has_heading"] = True
                mode["is_last"] = False
                mode["prd_readonly"] = False
                flow_feishu.cmd_sync_decisions(ns)
                self.assertFalse(any("block_delete" in c[0] for c in calls))
                self.assertTrue(any("append" in c[0] and c[0][c[0].index("--doc") + 1].endswith("ws1") for c in calls))


if __name__ == "__main__":
    unittest.main()
