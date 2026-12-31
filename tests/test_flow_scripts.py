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
