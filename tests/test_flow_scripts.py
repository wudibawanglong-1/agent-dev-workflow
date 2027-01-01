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
handoff_window = _load_module("handoff_window", FLOW_SCRIPTS / "handoff_window.py")
orch_stats = _load_module(
    "orch_stats_for_flow",
    REPO_ROOT / "skills/workflow/orchestrator/scripts/orch_stats.py",
)


def _apply_fake_patch(store_rec: dict, fields: dict) -> None:
    for k, v in fields.items():
        if k == "status" and isinstance(v, list):
            store_rec[k] = v[0] if v else None
        else:
            store_rec[k] = v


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
        state_rec = {
            "record_id": "rec_demo_1",
            "deliverable_id": "req-100",
            "status": "DELIVERING",
            "targets": "repo-a@feat/100 (feature=aaa1111, verified=-, deploy=-)",
            "blocker": "[repo-a] [BLOCKED] sit env down\n[repo-b] [FUSE] schema mismatch\n[上线阻塞] Nacos key pending",
            "提测日期": None,
        }
        captured_updates: list[dict] = []

        def fake_run_lark(args: list[str], retry_1254291: bool = True) -> dict:
            if "+record-batch-update" in args:
                payload = json.loads(args[args.index("--json") + 1])
                patch = payload["update_records"]["rec_demo_1"]
                captured_updates.append(patch)
                _apply_fake_patch(state_rec, patch)
            return {"ok": True, "data": {}}

        with mock.patch.object(flow_feishu, "_load_config", return_value={"base_token": "b", "table_id": "t"}), \
             mock.patch.object(flow_feishu, "_get_record", side_effect=lambda _c, _d: dict(state_rec)), \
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
            "status": "DELIVERING",
            "targets": "repo-a@feat/101 (feature=111aaaa, verified=-, deploy=-)",
            "blocker": "env down\n[BLOCKED] test-env gateway 502\n[上线阻塞] SQL pending",
            "提测日期": None,
        }
        captured: list[dict] = []

        def fake_run_lark(args: list[str], retry_1254291: bool = True) -> dict:
            if "+record-batch-update" in args:
                payload = json.loads(args[args.index("--json") + 1])
                patch = payload["update_records"]["rec_legacy_1"]
                captured.append(patch)
                _apply_fake_patch(legacy_rec, patch)
            return {"ok": True, "data": {}}

        with mock.patch.object(flow_feishu, "_load_config", return_value={"base_token": "b", "table_id": "t"}), \
             mock.patch.object(flow_feishu, "_get_record", side_effect=lambda _c, _d: dict(legacy_rec)), \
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

    def test_cmd_patch_concurrent_multi_repo_and_1254291_refresh_on_retry(self) -> None:
        """Concurrent multi-repo updates and 1254291 conflicts must re-read & merge without losing sibling SHA/blocker."""
        import threading

        state_rec = {
            "record_id": "rec_conc_1",
            "deliverable_id": "req-conc-1",
            "status": "DELIVERING",
            "targets": "repo-a@feat/c (feature=aaaa111, verified=-, deploy=-)\nrepo-b@feat/c (feature=bbbb111, verified=-, deploy=-)",
            "blocker": None,
            "提测日期": None,
        }
        calls = {"a_conflict_once": True}

        def make_ns(repo: str, **overrides) -> argparse.Namespace:
            base = dict(
                deliverable_id="req-conc-1",
                status=None, impl_ref=None, targets=None, repo=repo,
                branch=None, feature_sha=None, verified_sha=None, deploy_sha=None,
                set_test_date=None, set_release_date=None,
                blocker_exec=None, clear_exec_blocker=False,
                add_release_blocker=None, clear_release_blocker=False,
                allow_reopen=False,
            )
            base.update(overrides)
            return argparse.Namespace(**base)

        def fake_run_lark(args: list[str], retry_1254291: bool = True) -> dict:
            if "+record-batch-update" in args:
                payload = json.loads(args[args.index("--json") + 1])
                patch = payload["update_records"]["rec_conc_1"]
                # Simulate transient 1254291 on first write while remote repo-b landed concurrently
                if calls["a_conflict_once"] and "aaaa222" in (patch.get("targets") or ""):
                    calls["a_conflict_once"] = False
                    state_rec["targets"] = (
                        "repo-a@feat/c (feature=aaaa111, verified=-, deploy=-)\n"
                        "repo-b@feat/c (feature=bbbb222, verified=-, deploy=-)"
                    )
                    state_rec["blocker"] = "[上线阻塞][repo-b] SQL migration pending"
                    raise RuntimeError("lark-cli error: {\"code\": 1254291}")
                _apply_fake_patch(state_rec, patch)
            return {"ok": True, "data": {}}

        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict("os.environ", {"FLOW_LOCK_DIR": tmp}, clear=False), \
             mock.patch.object(flow_feishu, "_load_config", return_value={"base_token": "b", "table_id": "t"}), \
             mock.patch.object(flow_feishu, "_get_record", side_effect=lambda _c, _d: dict(state_rec)), \
             mock.patch.object(flow_feishu, "_run_lark", side_effect=fake_run_lark), \
             mock.patch("sys.stdout"):
            # 1) Conflict on 1254291 re-reads fresh remote row containing repo-b's new SHA & release blocker
            rc = flow_feishu.cmd_patch(make_ns("repo-a", feature_sha="aaaa222"))
            self.assertEqual(rc, 0)
            self.assertIn("feature=aaaa222", state_rec["targets"])
            self.assertIn("feature=bbbb222", state_rec["targets"])
            self.assertIn("[上线阻塞][repo-b] SQL migration pending", state_rec["blocker"])

            # 2) Two concurrent local threads patching repo-a and repo-b serialize via flock
            errors: list[Exception] = []

            def worker(ns: argparse.Namespace) -> None:
                try:
                    flow_feishu.cmd_patch(ns)
                except Exception as exc:
                    errors.append(exc)

            t1 = threading.Thread(target=worker, args=(make_ns("repo-a", verified_sha="aaaa222"),))
            t2 = threading.Thread(target=worker, args=(make_ns("repo-b", verified_sha="bbbb222", add_release_blocker="Nacos key"),))
            t1.start()
            t2.start()
            t1.join(timeout=10)
            t2.join(timeout=10)
            self.assertEqual(errors, [])
            self.assertIn("repo-a@feat/c (feature=aaaa222, verified=aaaa222, deploy=-)", state_rec["targets"])
            self.assertIn("repo-b@feat/c (feature=bbbb222, verified=bbbb222, deploy=-)", state_rec["targets"])
            self.assertIn("[上线阻塞][repo-b] Nacos key", state_rec["blocker"])

    def test_cmd_patch_forbids_terminal_status_downgrade_unless_allow_reopen(self) -> None:
        for term_status in ("CLOSED", "CANCELLED", "RELEASED"):
            with self.subTest(terminal=term_status):
                state_rec = {
                    "record_id": "rec_term",
                    "deliverable_id": "req-term",
                    "status": term_status,
                    "targets": None,
                    "blocker": None,
                    "提测日期": None,
                }
                writes: list[dict] = []

                def fake_lark(args: list[str], retry_1254291: bool = True) -> dict:
                    if "+record-batch-update" in args:
                        payload = json.loads(args[args.index("--json") + 1])
                        patch = payload["update_records"]["rec_term"]
                        writes.append(patch)
                        _apply_fake_patch(state_rec, patch)
                    return {"ok": True, "data": {}}

                ns = argparse.Namespace(
                    deliverable_id="req-term", status="DELIVERING", impl_ref=None, targets=None,
                    repo=None, branch=None, feature_sha=None, verified_sha=None, deploy_sha=None,
                    set_test_date=None, set_release_date=None,
                    blocker_exec=None, clear_exec_blocker=False,
                    add_release_blocker=None, clear_release_blocker=False,
                    allow_reopen=False,
                )
                with mock.patch.object(flow_feishu, "_load_config", return_value={"base_token": "b", "table_id": "t"}), \
                     mock.patch.object(flow_feishu, "_get_record", side_effect=lambda _c, _d: dict(state_rec)), \
                     mock.patch.object(flow_feishu, "_run_lark", side_effect=fake_lark), \
                     mock.patch("sys.stdout"):
                    with self.assertRaisesRegex(RuntimeError, "Refusing to downgrade"):
                        flow_feishu.cmd_patch(ns)
                    self.assertEqual(writes, [])

                    # Explicit --allow-reopen succeeds
                    ns.allow_reopen = True
                    self.assertEqual(flow_feishu.cmd_patch(ns), 0)
                    self.assertEqual(state_rec["status"], "DELIVERING")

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

            # Revision check timeout/failure must NOT report health=OK
            clean_rec = {
                "deliverable_id": "req-201",
                "status": "DELIVERING",
                "title": "Clean Feature",
                "targets": None,
                "impl_ref": "https://example.com/docx/abc @rev:10",
                "blocker": None,
                "提测日期": None,
            }
            with mock.patch.object(flow_feishu, "_fetch_latest_doc_rev", side_effect=flow_feishu.LarkTimeoutError("timeout")):
                item_to = flow_feishu._reconcile_record(clean_rec, [root], check_rev=True)
            self.assertEqual(item_to["health"], "DRIFT")
            self.assertIn("IMPL_REV_CHECK_TIMEOUT(locked=10)", item_to["signals"])

            with mock.patch.object(flow_feishu, "_fetch_latest_doc_rev", side_effect=RuntimeError("api down")):
                item_err = flow_feishu._reconcile_record(clean_rec, [root], check_rev=True)
            self.assertEqual(item_err["health"], "DRIFT")
            self.assertIn("IMPL_REV_CHECK_FAILED(locked=10)", item_err["signals"])

    def test_cmd_patch_release_date_timeout_fails_closed_without_false_success_or_overlapping_retry(self) -> None:
        state_rec = {
            "record_id": "rec_date_1",
            "deliverable_id": "req-date-1",
            "status": "CLOSED",
            "targets": None,
            "blocker": None,
            "提测日期": "2026-12-20 00:00",
            "上线日期": "2026-12-30 00:00",
        }
        write_calls = {"n": 0}

        def timeout_on_write(args: list[str], retry_1254291: bool = True) -> dict:
            if "+record-batch-update" in args:
                write_calls["n"] += 1
                raise flow_feishu.LarkTimeoutError("lark-cli timed out after 1.0s: base +record-batch-update")
            return {"ok": True, "data": {}}

        ns = argparse.Namespace(
            deliverable_id="req-date-1", status=None, impl_ref=None, targets=None,
            repo=None, branch=None, feature_sha=None, verified_sha=None, deploy_sha=None,
            set_test_date=None, set_release_date="2026-12-31",
            blocker_exec=None, clear_exec_blocker=False,
            add_release_blocker=None, clear_release_blocker=False,
            allow_reopen=False,
        )
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict("os.environ", {"FLOW_LOCK_DIR": tmp}, clear=False), \
             mock.patch.object(flow_feishu, "_load_config", return_value={"base_token": "b", "table_id": "t"}), \
             mock.patch.object(flow_feishu, "_get_record", side_effect=lambda _c, _d: dict(state_rec)), \
             mock.patch.object(flow_feishu, "_run_lark", side_effect=timeout_on_write), \
             mock.patch("sys.stdout"):
            # Old 上线日期 (2026-12-30) != expected (2026-12-31): MUST fail closed with 1 write call (no overlapping retry)
            with self.assertRaises(flow_feishu.LarkTimeoutError):
                flow_feishu.cmd_patch(ns)
        self.assertEqual(write_calls["n"], 1)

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

    def test_check_relay_normalizes_shas_rejects_git_failure_and_lagging_merged_sha(self) -> None:
        script = FLOW_SCRIPTS / "check_relay.py"
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            repo = t / "repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            (repo / "f.txt").write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "f.txt"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "c1"], check=True, capture_output=True)
            sha1_full = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
            sha1_short = sha1_full[:7]

            meta = t / "meta.json"
            state = t / "STATE.md"
            meta.write_text(json.dumps({"exit": 0, "failure_kind": "ok"}), encoding="utf-8")
            state.write_text(
                f"**状态**：`CONTINUE`\n**checkpoint**：`FINAL`\n**relay_id**：`r-1`\n**已合入 SHA**：`{sha1_short}`\n",
                encoding="utf-8",
            )

            # 1) Same commit passed as short --prev-head -> head_advanced=False & requires verification (untrusted by default)
            proc_same = subprocess.run(
                [sys.executable, str(script), "--meta", str(meta), "--state", str(state),
                 "--relay-id", "r-1", "--repo", str(repo), "--prev-head", sha1_short],
                capture_output=True, text=True, check=True,
            )
            res_same = json.loads(proc_same.stdout)
            self.assertFalse(res_same["head_advanced"])
            self.assertTrue(res_same["merged_sha_matches_head"])
            self.assertTrue(res_same["requires_non_code_progress_check"])
            self.assertFalse(res_same["safe_to_trust_state"])
            self.assertIn("no_code_progress_requires_verification", res_same["trust_blockers"])

            # DONE with unchanged HEAD also flags requires_non_code_progress_check & blocks auto-trust
            state.write_text(
                f"**状态**：`DONE`\n**checkpoint**：`FINAL`\n**relay_id**：`r-1`\n**已合入 SHA**：`{sha1_short}`\n",
                encoding="utf-8",
            )
            proc_done_same = subprocess.run(
                [sys.executable, str(script), "--meta", str(meta), "--state", str(state),
                 "--relay-id", "r-1", "--repo", str(repo), "--prev-head", sha1_short],
                capture_output=True, text=True, check=True,
            )
            res_done_same = json.loads(proc_done_same.stdout)
            self.assertTrue(res_done_same["requires_non_code_progress_check"])
            self.assertFalse(res_done_same["safe_to_trust_state"])

            # Explicit --allow-no-code-progress trusts after external non-code progress verification
            proc_done_allow = subprocess.run(
                [sys.executable, str(script), "--meta", str(meta), "--state", str(state),
                 "--relay-id", "r-1", "--repo", str(repo), "--prev-head", sha1_short, "--allow-no-code-progress"],
                capture_output=True, text=True, check=True,
            )
            self.assertTrue(json.loads(proc_done_allow.stdout)["safe_to_trust_state"])

            # Symbolic ref "HEAD" as merged_sha MUST be rejected
            state.write_text(
                "**状态**：`DONE`\n**checkpoint**：`FINAL`\n**relay_id**：`r-1`\n**已合入 SHA**：`HEAD`\n",
                encoding="utf-8",
            )
            proc_sym = subprocess.run(
                [sys.executable, str(script), "--meta", str(meta), "--state", str(state),
                 "--relay-id", "r-1", "--repo", str(repo), "--prev-head", sha1_short, "--allow-no-code-progress"],
                capture_output=True, text=True, check=True,
            )
            res_sym = json.loads(proc_sym.stdout)
            self.assertFalse(res_sym["safe_to_trust_state"])
            self.assertIn("merged_sha_not_hex_sha", res_sym["trust_blockers"])

            # 2) New commit advances HEAD while STATE.md merged_sha still lags at sha1_short -> untrusted!
            state.write_text(
                f"**状态**：`CONTINUE`\n**checkpoint**：`FINAL`\n**relay_id**：`r-1`\n**已合入 SHA**：`{sha1_short}`\n",
                encoding="utf-8",
            )
            (repo / "f.txt").write_text("v2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "commit", "-am", "c2"], check=True, capture_output=True)
            sha2_short = subprocess.run(["git", "-C", str(repo), "rev-parse", "--short=7", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
            proc_lag = subprocess.run(
                [sys.executable, str(script), "--meta", str(meta), "--state", str(state),
                 "--relay-id", "r-1", "--repo", str(repo), "--prev-head", sha1_short],
                capture_output=True, text=True, check=True,
            )
            res_lag = json.loads(proc_lag.stdout)
            self.assertTrue(res_lag["head_advanced"])
            self.assertFalse(res_lag["merged_sha_matches_head"])
            self.assertFalse(res_lag["safe_to_trust_state"])
            self.assertTrue(res_lag["stale_continue"])
            self.assertIn("merged_sha_lags_head", res_lag["trust_blockers"])

            # Matching updated hex merged_sha with forward commit -> trusted!
            state.write_text(
                f"**状态**：`CONTINUE`\n**checkpoint**：`FINAL`\n**relay_id**：`r-1`\n**已合入 SHA**：`{sha2_short}`\n",
                encoding="utf-8",
            )
            proc_good = subprocess.run(
                [sys.executable, str(script), "--meta", str(meta), "--state", str(state),
                 "--relay-id", "r-1", "--repo", str(repo), "--prev-head", sha1_short],
                capture_output=True, text=True, check=True,
            )
            res_good = json.loads(proc_good.stdout)
            self.assertTrue(res_good["head_advanced"])
            self.assertTrue(res_good["merged_sha_matches_head"])
            self.assertTrue(res_good["safe_to_trust_state"])

            # CONTINUE with missing merged_sha ("-") while head_advanced=True -> untrusted!
            state.write_text(
                "**状态**：`CONTINUE`\n**checkpoint**：`FINAL`\n**relay_id**：`r-1`\n**已合入 SHA**：`-`\n",
                encoding="utf-8",
            )
            proc_cont_missing = subprocess.run(
                [sys.executable, str(script), "--meta", str(meta), "--state", str(state),
                 "--relay-id", "r-1", "--repo", str(repo), "--prev-head", sha1_short],
                capture_output=True, text=True, check=True,
            )
            res_cont_missing = json.loads(proc_cont_missing.stdout)
            self.assertTrue(res_cont_missing["head_advanced"])
            self.assertFalse(res_cont_missing["safe_to_trust_state"])
            self.assertTrue(res_cont_missing["stale_continue"])
            self.assertIn("continue_missing_merged_sha_after_head_advance", res_cont_missing["trust_blockers"])

            # 3) Non-git directory -> dirty_files_count must be None (NEVER 0) and safe_to_trust_state=False
            bad_dir = t / "not-a-repo"
            bad_dir.mkdir()
            proc_bad = subprocess.run(
                [sys.executable, str(script), "--meta", str(meta), "--state", str(state),
                 "--relay-id", "r-1", "--repo", str(bad_dir)],
                capture_output=True, text=True, check=True,
            )
            res_bad = json.loads(proc_bad.stdout)
            self.assertFalse(res_bad["git_ok"])
            self.assertIsNone(res_bad["dirty_files_count"])
            self.assertFalse(res_bad["safe_to_trust_state"])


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
            mode = {"has_heading": False, "is_last": True, "prd_readonly": False, "appended_new": False}

            def fake_lark(args: list[str], retry_1254291: bool = True, input_text: str | None = None) -> dict:
                calls.append((args, input_text))
                target = args[args.index("--doc") + 1] if "--doc" in args else ""
                if "+fetch" in args and "outline" in args:
                    if mode["has_heading"] and target.endswith("prd1"):
                        extra = '<h2 id="h_after">附录</h2>' if not mode["is_last"] else ""
                        new_h = '<h2 id="h_align_new">需求澄清与对齐记录（d-1）</h2>' if mode["appended_new"] else ""
                        xml = f'<fragment mode="outline"><outline><h2 id="h_align">需求澄清与对齐记录（d-1）</h2>{extra}{new_h}</outline></fragment>'
                    else:
                        xml = '<fragment mode="outline"><outline><h2 id="h_bg">背景</h2></outline></fragment>'
                    return {"ok": True, "data": {"document": {"content": xml}}}
                if "+fetch" in args and "section" in args:
                    xml = '<fragment mode="section"><h2 id="h_align">需求澄清与对齐记录（d-1）</h2><p id="p_old">old</p></fragment>'
                    return {"ok": True, "data": {"document": {"content": xml}}}
                if "+update" in args and mode["prd_readonly"] and target.endswith("prd1"):
                    raise RuntimeError("permission denied")
                if "+update" in args and "append" in args and target.endswith("prd1"):
                    mode["appended_new"] = True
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

                # 2) Re-run appends new section, verifies readback, then deletes old last section
                calls.clear()
                mode["has_heading"] = True
                mode["appended_new"] = False
                flow_feishu.cmd_sync_decisions(ns)
                self.assertTrue(any("block_delete" in c[0] and "h_align" in c[0] and "p_old" in c[0] for c in calls))
                self.assertTrue(any("append" in c[0] for c in calls))

                # 3) Read-only PRD falls back to workspace doc
                calls.clear()
                mode["has_heading"] = False
                mode["appended_new"] = False
                mode["prd_readonly"] = True
                flow_feishu.cmd_sync_decisions(ns)
                self.assertTrue(any("append" in c[0] and c[0][c[0].index("--doc") + 1].endswith("ws1") for c in calls))

                # 4) Middle heading (not last chapter) refuses to clobber PRD and falls back
                calls.clear()
                mode["has_heading"] = True
                mode["appended_new"] = False
                mode["is_last"] = False
                mode["prd_readonly"] = False
                flow_feishu.cmd_sync_decisions(ns)
                self.assertFalse(any("block_delete" in c[0] for c in calls))
                self.assertTrue(any("append" in c[0] and c[0][c[0].index("--doc") + 1].endswith("ws1") for c in calls))

    def test_sync_decisions_append_before_delete_and_partial_write_never_returns_ok(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dec_file = Path(tmp) / "decisions.md"
            dec_file.write_text("- Q1: keep safe\n", encoding="utf-8")
            ns = argparse.Namespace(
                deliverable_id="d-2",
                doc="https://wiki.example.test/wiki/prd2",
                file=str(dec_file),
                heading=None,
                fallback_doc="https://wiki.example.test/wiki/ws2",
            )

            # Case 1: Permission-denied append on existing PRD section -> block_delete NOT called on PRD; fallback succeeds
            ops: list[str] = []
            ws_appended = {"done": False}

            def fake_append_fails(args: list[str], retry_1254291: bool = True, input_text: str | None = None) -> dict:
                target = args[args.index("--doc") + 1] if "--doc" in args else ""
                if "+fetch" in args and "outline" in args:
                    extra = '<h2 id="h_align_new">需求澄清与对齐记录（d-2）</h2>' if (target.endswith("ws2") and ws_appended["done"]) else ""
                    return {"ok": True, "data": {"document": {"content": f'<outline><h2 id="h_align">需求澄清与对齐记录（d-2）</h2>{extra}</outline>'}}}
                if "+fetch" in args and "section" in args:
                    return {"ok": True, "data": {"document": {"content": '<section><h2 id="h_align">h</h2><p id="p_old">old</p></section>'}}}
                if "+update" in args and "append" in args:
                    ops.append(f"append:{target}")
                    if target.endswith("prd2"):
                        raise RuntimeError("permission denied")
                    ws_appended["done"] = True
                if "+update" in args and "block_delete" in args:
                    ops.append(f"block_delete:{target}")
                return {"ok": True, "data": {}}

            with mock.patch.object(flow_feishu, "_run_lark", side_effect=fake_append_fails), mock.patch("sys.stdout"):
                flow_feishu.cmd_sync_decisions(ns)
            self.assertNotIn("block_delete:https://wiki.example.test/wiki/prd2", ops)

            # Case 2: Generic non-permission append failure (500, even with "403" in request_id) -> MUST NOT fall back
            def fake_generic_fail(args: list[str], retry_1254291: bool = True, input_text: str | None = None) -> dict:
                if "+fetch" in args and "outline" in args:
                    return {"ok": True, "data": {"document": {"content": '<outline><h2 id="h_bg">背景</h2></outline>'}}}
                if "+update" in args and "append" in args:
                    raise RuntimeError("internal server error 500 request_id=req_403912")
                return {"ok": True, "data": {}}

            with mock.patch.object(flow_feishu, "_run_lark", side_effect=fake_generic_fail), mock.patch("sys.stdout"):
                with self.assertRaisesRegex(RuntimeError, "500"):
                    flow_feishu.cmd_sync_decisions(ns)

            # Case 2b: Duplicate existing alignment headings -> PartialWriteError (NEVER silent fallback ok=True)
            def fake_dup_headings(args: list[str], retry_1254291: bool = True, input_text: str | None = None) -> dict:
                if "+fetch" in args and "outline" in args:
                    xml = (
                        '<outline>'
                        '<h2 id="h_align_1">需求澄清与对齐记录（d-2）</h2>'
                        '<h2 id="h_align_2">需求澄清与对齐记录（d-2）</h2>'
                        '</outline>'
                    )
                    return {"ok": True, "data": {"document": {"content": xml}}}
                raise AssertionError(f"Should not mutate when duplicate headings exist: {args}")

            with mock.patch.object(flow_feishu, "_run_lark", side_effect=fake_dup_headings), mock.patch("sys.stdout"):
                with self.assertRaises(flow_feishu.PartialWriteError):
                    flow_feishu.cmd_sync_decisions(ns)

            # Case 3: Malformed section XML -> _section_top_block_range fails closed (None), refusing orphan delete
            def fake_bad_xml(args: list[str], retry_1254291: bool = True, input_text: str | None = None) -> dict:
                if "+fetch" in args and "outline" in args:
                    return {"ok": True, "data": {"document": {"content": '<outline><h2 id="h_align">需求澄清与对齐记录（d-2）</h2></outline>'}}}
                if "+fetch" in args and "section" in args:
                    return {"ok": True, "data": {"document": {"content": '<broken xml><h2 id="h_align">'}}}
                return {"ok": True, "data": {}}

            with mock.patch.object(flow_feishu, "_run_lark", side_effect=fake_bad_xml):
                self.assertIsNone(flow_feishu._section_top_block_range("https://wiki.example.test/wiki/prd2", "h_align"))

            # Case 4: Append returns ok but outline readback does NOT show new heading -> PartialWriteError, NO block_delete
            del_called = {"n": 0}

            def fake_readback_missing(args: list[str], retry_1254291: bool = True, input_text: str | None = None) -> dict:
                if "+fetch" in args and "outline" in args:
                    return {"ok": True, "data": {"document": {"content": '<outline><h2 id="h_align">需求澄清与对齐记录（d-2）</h2></outline>'}}}
                if "+fetch" in args and "section" in args:
                    return {"ok": True, "data": {"document": {"content": '<section><h2 id="h_align">h</h2><p id="p_old">old</p></section>'}}}
                if "+update" in args and "block_delete" in args:
                    del_called["n"] += 1
                return {"ok": True, "data": {}}

            with mock.patch.object(flow_feishu, "_run_lark", side_effect=fake_readback_missing), mock.patch("sys.stdout"):
                with self.assertRaises(flow_feishu.PartialWriteError):
                    flow_feishu.cmd_sync_decisions(ns)
            self.assertEqual(del_called["n"], 0)

            # Case 5: Append succeeds & verified, then block_delete fails -> PartialWriteError (NEVER fallback ok=True)
            appended_flag = {"done": False}

            def fake_delete_fails(args: list[str], retry_1254291: bool = True, input_text: str | None = None) -> dict:
                if "+fetch" in args and "outline" in args:
                    extra = '<h2 id="h_align_2">需求澄清与对齐记录（d-2）</h2>' if appended_flag["done"] else ""
                    return {"ok": True, "data": {"document": {"content": f'<outline><h2 id="h_align">需求澄清与对齐记录（d-2）</h2>{extra}</outline>'}}}
                if "+fetch" in args and "section" in args:
                    return {"ok": True, "data": {"document": {"content": '<section><h2 id="h_align">h</h2><p id="p_old">old</p></section>'}}}
                if "+update" in args and "append" in args:
                    appended_flag["done"] = True
                    return {"ok": True, "data": {}}
                if "+update" in args and "block_delete" in args:
                    raise RuntimeError("transient network failure on delete")
                return {"ok": True, "data": {}}

            with mock.patch.object(flow_feishu, "_run_lark", side_effect=fake_delete_fails), mock.patch("sys.stdout"):
                with self.assertRaises(flow_feishu.PartialWriteError):
                    flow_feishu.cmd_sync_decisions(ns)

            # Case 6: Ambiguous write timeout during append -> LarkTimeoutError (NEVER fallback ok=True)
            def fake_append_timeout(args: list[str], retry_1254291: bool = True, input_text: str | None = None) -> dict:
                if "+fetch" in args and "outline" in args:
                    return {"ok": True, "data": {"document": {"content": '<outline><h2 id="h_bg">背景</h2></outline>'}}}
                if "+update" in args and "append" in args:
                    raise flow_feishu.LarkTimeoutError("lark-cli timed out")
                return {"ok": True, "data": {}}

            with mock.patch.object(flow_feishu, "_run_lark", side_effect=fake_append_timeout), mock.patch("sys.stdout"):
                with self.assertRaises(flow_feishu.LarkTimeoutError):
                    flow_feishu.cmd_sync_decisions(ns)

    def test_lark_timeout_redacts_tokens_fails_nonzero_rc_and_metrics_dry_run_is_readonly(self) -> None:
        # 1) _run_lark converts subprocess.TimeoutExpired to LarkTimeoutError WITHOUT leaking --base-token value
        with mock.patch.object(
            flow_feishu.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(cmd=["lark-cli"], timeout=0.1),
        ):
            with self.assertRaises(flow_feishu.LarkTimeoutError) as ctx:
                flow_feishu._run_lark(["base", "+record-list", "--base-token", "SECRET_BASE_TOKEN_XYZ"], timeout=0.1)
            self.assertNotIn("SECRET_BASE_TOKEN_XYZ", str(ctx.exception))
            self.assertNotIn("--base-token", str(ctx.exception))

        # 2) _run_lark fails on non-zero returncode even if stdout contains {"ok": true}
        fake_proc = subprocess.CompletedProcess(
            args=["lark-cli"], returncode=2, stdout='{"ok": true, "data": {}}', stderr="auth warning"
        )
        with mock.patch.object(flow_feishu.subprocess, "run", return_value=fake_proc):
            with self.assertRaisesRegex(RuntimeError, "rc=2"):
                flow_feishu._run_lark(["base", "+record-list"])

        # 3) flow_metrics.py sync --dry-run MUST NOT call +table-create, mutate feishu.json, or migrate/write orch-metrics SQLite
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "feishu.json"
            orig_cfg = json.dumps({"base_token": "b", "table_id": "t"})
            cfg_path.write_text(orig_cfg, encoding="utf-8")
            missing_orch_db = Path(tmp) / "does-not-exist-orch.sqlite"
            seen_cmds: list[list[str]] = []

            def fake_metrics_lark(args: list[str], retry_1254291: bool = True) -> dict:
                seen_cmds.append(args)
                if "+table-list" in args:
                    return {"ok": True, "data": {"tables": []}}
                if "+record-list" in args:
                    return {"ok": True, "data": {"fields": [], "data": [], "record_id_list": []}}
                raise AssertionError(f"Unexpected mutating call during --dry-run: {args}")

            with mock.patch.dict(
                "os.environ",
                {"FLOW_CONFIG": str(cfg_path), "ORCH_METRICS_DB": str(missing_orch_db)},
                clear=False,
            ), \
                 mock.patch.object(flow_feishu, "_run_lark", side_effect=fake_metrics_lark), \
                 mock.patch.object(sys, "argv", ["flow_metrics.py", "sync", "req-dry-m", "--stage", "TESTING", "--dry-run"]):
                import io
                buf = io.StringIO()
                with mock.patch("sys.stdout", buf):
                    rc = flow_metrics.main()
                self.assertEqual(rc, 0)
                self.assertFalse(any("+table-create" in c for c in seen_cmds))
                self.assertEqual(cfg_path.read_text(encoding="utf-8"), orig_cfg)
                self.assertFalse(missing_orch_db.exists())
                payload = json.loads(buf.getvalue())
                self.assertTrue(payload["dry_run"])
                self.assertFalse(payload["table_found"])

        # 4) flow_metrics.py sync --best-effort exits 0 cleanly on timeout without hanging
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "feishu.json"
            cfg_path.write_text(json.dumps({"base_token": "b", "table_id": "t"}), encoding="utf-8")
            with mock.patch.dict("os.environ", {"FLOW_CONFIG": str(cfg_path), "FLOW_METRICS_LARK_TIMEOUT_SEC": "0.1"}, clear=False), \
                 mock.patch.object(
                     flow_feishu.subprocess,
                     "run",
                     side_effect=subprocess.TimeoutExpired(cmd=["lark-cli"], timeout=0.1),
                 ), \
                 mock.patch.object(sys, "argv", ["flow_metrics.py", "sync", "req-timeout", "--stage", "TESTING", "--best-effort"]):
                import io
                buf = io.StringIO()
                with mock.patch("sys.stdout", buf):
                    rc = flow_metrics.main()
                self.assertEqual(rc, 0)
                payload = json.loads(buf.getvalue())
                self.assertFalse(payload["ok"])
                self.assertTrue(payload["best_effort"])
                self.assertIn("timed out", payload["warning"])


class TestHandoffWindowIdentityAndLocking(unittest.TestCase):
    def test_strict_project_and_deliverable_tag_matching_and_pagination(self) -> None:
        # Build 25 conversations across 2 pages:
        # - item 0 has the SAME title "flow-订单优化" but DIFFERENT deliverable_id tag -> MUST NOT match
        # - item 1 has matching tags but DIFFERENT projectId -> MUST NOT match
        # - item 24 (on page 2) has matching tags + projectId -> MUST match!
        page1 = [
            {
                "id": "conv-wrong-did",
                "projectId": "proj-1",
                "annotations": {"title": "flow-订单优化", "tags": ["flow-deliver", "req-other"]},
            },
            {
                "id": "conv-wrong-proj",
                "projectId": "proj-2",
                "annotations": {"title": "flow-订单优化", "tags": ["flow-deliver", "req-target"]},
            },
        ] + [
            {"id": f"conv-filler-{i}", "projectId": "proj-1", "annotations": {"title": f"other-{i}", "tags": []}}
            for i in range(18)
        ]
        page2 = [
            {"id": f"conv-p2-{i}", "projectId": "proj-1", "annotations": {"title": f"p2-{i}", "tags": []}}
            for i in range(4)
        ] + [
            {
                "id": "conv-true-match",
                "projectId": "proj-1",
                "annotations": {"title": "flow-legacy-title", "tags": ["flow-deliver", "req-target"]},
            },
        ]

        def fake_call(_addr: str, _token: str, method: str, payload: dict) -> dict:
            self.assertEqual(method, "ListConversations")
            tok = payload.get("pageToken", "")
            if not tok:
                return {"conversations": page1, "nextPageToken": "p2"}
            if tok == "p2":
                return {"conversations": page2, "nextPageToken": ""}
            raise AssertionError(f"Unexpected pageToken: {tok}")

        with mock.patch.object(handoff_window, "_call", side_effect=fake_call):
            found = handoff_window._find_existing_conversation(
                "127.0.0.1:9999",
                "tok",
                want_tags={"flow-deliver", "req-target"},
                project_id="proj-1",
                page_size=20,
                max_pages=5,
            )
        self.assertIsNotNone(found)
        self.assertEqual(found["id"], "conv-true-match")

    def test_incomplete_pagination_refuses_to_create_window(self) -> None:
        create_called = {"count": 0}

        def fake_call(_addr: str, _token: str, method: str, payload: dict) -> dict:
            if method == "ListConversations":
                idx = int(payload.get("pageToken") or "0") + 1
                return {"conversations": [], "nextPageToken": str(idx)}
            if method == "CreateConversation":
                create_called["count"] += 1
                return {"conversation": {"id": "should-not-create"}}
            raise AssertionError(method)

        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict("os.environ", {
                 "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:9999",
                 "ANTIGRAVITY_CSRF_TOKEN": "tok",
                 "ANTIGRAVITY_PROJECT_ID": "proj-1",
                 "FLOW_HANDOFF_LOCK_DIR": tmp,
                 "FLOW_HANDOFF_MAX_PAGES": "2",
             }, clear=False), \
             mock.patch.object(handoff_window, "_call", side_effect=fake_call), \
             mock.patch.object(sys, "argv", ["handoff_window.py", "req-pag-1"]):
            import io
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                rc = handoff_window.main()
            self.assertEqual(rc, 1)
            self.assertEqual(create_called["count"], 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(out["reason"], "pagination_incomplete")

    def test_per_deliverable_lock_serializes_concurrent_window_creation(self) -> None:
        import threading
        import time

        created_convs: list[dict] = []
        created_count = {"n": 0}

        def fake_call(_addr: str, _token: str, method: str, payload: dict) -> dict:
            if method == "ListConversations":
                time.sleep(0.05)
                return {"conversations": list(created_convs), "nextPageToken": ""}
            if method == "CreateConversation":
                created_count["n"] += 1
                conv = {
                    "id": f"conv-new-{created_count['n']}",
                    "projectId": payload.get("projectId", ""),
                    "annotations": {"title": payload["title"], "tags": payload["tags"]},
                }
                created_convs.append(conv)
                return {"conversation": conv}
            raise AssertionError(method)

        with tempfile.TemporaryDirectory() as tmp:
            results: list[str] = []

            def run_once() -> None:
                with handoff_window._handoff_lock("proj-1", "req-race"):
                    m = handoff_window._find_existing_conversation(
                        "127.0.0.1:9999", "tok",
                        want_tags={"flow-deliver", "req-race"},
                        project_id="proj-1",
                    )
                    if m is not None:
                        results.append(f"reused:{m['id']}")
                    else:
                        c = handoff_window._call("127.0.0.1:9999", "tok", "CreateConversation", {
                            "title": "flow-race",
                            "tags": ["flow-deliver", "req-race"],
                            "projectId": "proj-1",
                        })["conversation"]
                        results.append(f"created:{c['id']}")

            with mock.patch.dict("os.environ", {"FLOW_HANDOFF_LOCK_DIR": tmp}, clear=False), \
                 mock.patch.object(handoff_window, "_call", side_effect=fake_call):
                t1 = threading.Thread(target=run_once)
                t2 = threading.Thread(target=run_once)
                t1.start()
                t2.start()
                t1.join(timeout=10)
                t2.join(timeout=10)

        self.assertEqual(created_count["n"], 1)
        self.assertEqual(sorted(results), ["created:conv-new-1", "reused:conv-new-1"])

    def test_missing_or_ambiguous_project_identity_refuses_reuse_and_creation(self) -> None:
        # 1) Missing ANTIGRAVITY_PROJECT_ID exits 3 without calling ConversationService
        with mock.patch.dict("os.environ", {
            "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:9999",
            "ANTIGRAVITY_CSRF_TOKEN": "tok",
            "ANTIGRAVITY_PROJECT_ID": "",
        }, clear=False), \
             mock.patch.object(handoff_window, "_call") as mock_call, \
             mock.patch.object(sys, "argv", ["handoff_window.py", "req-no-proj"]):
            import io
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                rc = handoff_window.main()
            self.assertEqual(rc, 3)
            mock_call.assert_not_called()
            self.assertEqual(json.loads(buf.getvalue())["reason"], "project_id_missing")

        # 2) Conversation matching tags but missing projectId raises ambiguous_project_identity (no reuse, no create)
        create_called = {"n": 0}

        def fake_ambig(_addr: str, _token: str, method: str, _payload: dict) -> dict:
            if method == "ListConversations":
                return {
                    "conversations": [{
                        "id": "conv-missing-proj",
                        "annotations": {"title": "flow-ambig", "tags": ["flow-deliver", "req-ambig"]},
                    }],
                    "nextPageToken": "",
                }
            create_called["n"] += 1
            return {"conversation": {"id": "bad"}}

        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict("os.environ", {
                 "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:9999",
                 "ANTIGRAVITY_CSRF_TOKEN": "tok",
                 "ANTIGRAVITY_PROJECT_ID": "proj-1",
                 "FLOW_HANDOFF_LOCK_DIR": tmp,
             }, clear=False), \
             mock.patch.object(handoff_window, "_call", side_effect=fake_ambig), \
             mock.patch.object(sys, "argv", ["handoff_window.py", "req-ambig"]):
            import io
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                rc = handoff_window.main()
            self.assertEqual(rc, 1)
            self.assertEqual(create_called["n"], 0)
            self.assertEqual(json.loads(buf.getvalue())["reason"], "ambiguous_project_identity")


if __name__ == "__main__":
    unittest.main()
