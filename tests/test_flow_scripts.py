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


if __name__ == "__main__":
    unittest.main()
