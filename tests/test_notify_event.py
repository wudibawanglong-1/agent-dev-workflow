"""Tests for F-01 (ORCH_METRICS_DB resolution & flow stage) and F-02 (dev-flywheel notify-event CLI)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from flywheel import cli
from flywheel.config import AppConfig, ORCH_METRICS_DB, STAGE_BY_SKILL, resolve_orch_metrics_db
from flywheel.notify import MAX_CARD_BYTES
from flywheel.privacy import scan_text
from flywheel.scan import _detect_stage, query_orch_telemetry

SGT = timezone(timedelta(hours=8))


def _create_metrics_db(path: Path, runner: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE runs ("
        "ts TEXT, runner TEXT, exit_code INTEGER, duration_seconds REAL)"
    )
    conn.execute(
        "INSERT INTO runs (ts, runner, exit_code, duration_seconds) "
        "VALUES (datetime('now'), ?, 0, 42.5)",
        (runner,),
    )
    conn.commit()
    conn.close()


class TestOrchMetricsDbResolution(unittest.TestCase):
    def test_module_constant_is_path(self) -> None:
        self.assertIsInstance(ORCH_METRICS_DB, Path)

    def test_env_var_absolute_priority_no_fallback_and_tilde_expansion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            fake_legacy = root / "legacy-metrics.sqlite"
            fake_legacy.write_text("legacy", encoding="utf-8")

            isolated = root / "isolated" / "eval-metrics.sqlite"
            with mock.patch.dict(os.environ, {"ORCH_METRICS_DB": f"  {isolated}  "}, clear=False):
                resolved = resolve_orch_metrics_db(home=fake_home, legacy_path=fake_legacy)
            self.assertEqual(resolved, isolated)
            self.assertFalse(isolated.exists())
            self.assertFalse(isolated.parent.exists())

            # Tilde expansion must also work without falling back to legacy
            with mock.patch.dict(os.environ, {"ORCH_METRICS_DB": "~/custom-orch/metrics.sqlite", "HOME": str(fake_home)}, clear=False):
                resolved_tilde = resolve_orch_metrics_db(home=fake_home, legacy_path=fake_legacy)
            self.assertEqual(resolved_tilde, fake_home / "custom-orch/metrics.sqlite")
            self.assertFalse(resolved_tilde.parent.exists())

    def test_blank_env_treated_as_unset_and_default_beats_legacy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            default_db = fake_home / ".local/share/agent-orch/metrics.sqlite"
            default_db.parent.mkdir(parents=True)
            default_db.write_text("new", encoding="utf-8")
            fake_legacy = root / "legacy-metrics.sqlite"
            fake_legacy.write_text("legacy", encoding="utf-8")

            with mock.patch.dict(os.environ, {"ORCH_METRICS_DB": "   \t  "}, clear=False):
                resolved = resolve_orch_metrics_db(home=fake_home, legacy_path=fake_legacy)
            self.assertEqual(resolved, default_db)

    def test_fallback_to_legacy_only_when_regular_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            fake_legacy = root / "legacy-metrics.sqlite"
            fake_legacy.write_text("legacy", encoding="utf-8")

            with mock.patch.dict(os.environ, {"ORCH_METRICS_DB": ""}, clear=False):
                resolved = resolve_orch_metrics_db(home=fake_home, legacy_path=fake_legacy)
            self.assertEqual(resolved, fake_legacy)

            # A directory at legacy_path must NOT be treated as a fallback regular file
            fake_legacy_dir = root / "legacy-dir"
            fake_legacy_dir.mkdir()
            with mock.patch.dict(os.environ, {"ORCH_METRICS_DB": ""}, clear=False):
                resolved_dir = resolve_orch_metrics_db(home=fake_home, legacy_path=fake_legacy_dir)
            self.assertEqual(resolved_dir, fake_home / ".local/share/agent-orch/metrics.sqlite")

    def test_neither_exists_returns_new_default_without_write_side_effects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            fake_legacy = root / "missing-legacy.sqlite"

            env_copy = dict(os.environ)
            env_copy.pop("ORCH_METRICS_DB", None)
            with mock.patch.dict(os.environ, env_copy, clear=True):
                resolved = resolve_orch_metrics_db(home=fake_home, legacy_path=fake_legacy)
            expected = fake_home / ".local/share/agent-orch/metrics.sqlite"
            self.assertEqual(resolved, expected)
            self.assertFalse(expected.exists())
            self.assertFalse((fake_home / ".local").exists())

    def test_query_orch_telemetry_dynamic_and_explicit_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_env = root / "env-metrics.sqlite"
            db_explicit = root / "explicit-metrics.sqlite"
            db_missing = root / "missing" / "eval-metrics.sqlite"
            _create_metrics_db(db_env, "codex")
            _create_metrics_db(db_explicit, "agy")

            with mock.patch.dict(os.environ, {"ORCH_METRICS_DB": str(db_env)}, clear=False):
                res_env = query_orch_telemetry(days=7)
            self.assertIn("codex", res_env)
            self.assertEqual(res_env["codex"]["n"], 1)

            # Explicit db_path strictly overrides environment variable
            with mock.patch.dict(os.environ, {"ORCH_METRICS_DB": str(db_env)}, clear=False):
                res_explicit = query_orch_telemetry(days=7, db_path=db_explicit)
            self.assertIn("agy", res_explicit)
            self.assertNotIn("codex", res_explicit)

            # Non-existent env path returns empty dict without fallback
            with mock.patch.dict(os.environ, {"ORCH_METRICS_DB": str(db_missing)}, clear=False):
                res_missing = query_orch_telemetry(days=7)
            self.assertEqual(res_missing, {})

    def test_t04_query_orch_telemetry_special_uri_chars_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            special_db = root / "a#b?c%20metrics.sqlite"
            _create_metrics_db(special_db, "codex-uri")
            before_files = sorted(p.name for p in root.iterdir())

            # Explicit path containing #, ?, %
            res_explicit = query_orch_telemetry(days=7, db_path=special_db)
            self.assertIn("codex-uri", res_explicit)
            self.assertEqual(res_explicit["codex-uri"]["n"], 1)

            # Environment variable path containing #, ?, %
            with mock.patch.dict(os.environ, {"ORCH_METRICS_DB": str(special_db)}, clear=False):
                res_env = query_orch_telemetry(days=7)
            self.assertIn("codex-uri", res_env)
            self.assertEqual(res_env["codex-uri"]["n"], 1)

            # Verify no decoy/truncated files were created in directory
            after_files = sorted(p.name for p in root.iterdir())
            self.assertEqual(before_files, after_files)


class TestStageBySkillAndDetection(unittest.TestCase):
    def test_stage_by_skill_includes_flow_and_preserves_existing(self) -> None:
        self.assertEqual(STAGE_BY_SKILL["flow"], "Delivery")
        self.assertNotIn("req", STAGE_BY_SKILL)
        expected_existing = {
            "prd-to-design": "Design",
            "design-doc-impl": "Design",
            "design-doc-spec": "Design",
            "grilling": "Design",
            "codebase-design": "Design",
            "orchestrator": "Implementation",
            "agy": "Implementation",
            "gpt": "Implementation",
            "integration-test": "Verification",
            "env-verify": "Verification",
            "review-loop": "Review",
            "release-doc": "Release",
            "release-watch": "Release",
        }
        for skill, stage in expected_existing.items():
            self.assertEqual(STAGE_BY_SKILL.get(skill), stage)

    def test_detect_stage_ordering_does_not_mask_downstream(self) -> None:
        self.assertEqual(_detect_stage(["flow"]), "Delivery")
        self.assertEqual(_detect_stage(["flow", "prd-to-design"]), "Design")
        self.assertEqual(_detect_stage(["flow", "orchestrator"]), "Implementation")
        self.assertEqual(_detect_stage(["flow", "integration-test"]), "Verification")
        self.assertEqual(_detect_stage(["flow", "review-loop"]), "Review")
        self.assertEqual(_detect_stage(["flow", "release-doc"]), "Release")
        self.assertEqual(_detect_stage(["unknown-skill"]), "General")
        self.assertEqual(_detect_stage([]), "General")


class TestNotifyEventCli(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_dry_run_all_statuses_and_zero_external_calls(self) -> None:
        status_map = {
            "info": ("blue", "INFO"),
            "ok": ("green", "OK"),
            "warn": ("orange", "WARN"),
            "error": ("red", "ERROR"),
        }
        for st, (color, tag) in status_map.items():
            with self.subTest(status=st):
                with (
                    mock.patch("subprocess.run") as mock_sub,
                    mock.patch.object(cli, "send_personal_card") as mock_send,
                    mock.patch.object(cli, "load_config", side_effect=AssertionError("dry-run must not load config")),
                ):
                    rc, stdout, _ = self._run_cli([
                        "notify-event",
                        "--title", f"事件标题 {st}",
                        "--status", st,
                        "--body", f"**正文** `{st}`",
                        "--deliverable", "e2e-20261227-01",
                        "--dry-run",
                    ])
                self.assertEqual(rc, 0)
                mock_sub.assert_not_called()
                mock_send.assert_not_called()

                card = json.loads(stdout)
                self.assertEqual(card["schema"], "2.0")
                self.assertEqual(card["header"]["template"], color)
                self.assertEqual(card["header"]["title"]["content"], f"事件标题 {st}")
                self.assertEqual(card["header"]["text_tag_list"][0]["text"]["content"], tag)

                elements = card["body"]["elements"]
                col_set = next(el for el in elements if el.get("tag") == "column_set")
                self.assertEqual(len(col_set["columns"]), 2)
                col_texts = [c["elements"][0]["content"] for c in col_set["columns"]]
                self.assertTrue(any(tag in t for t in col_texts))
                self.assertTrue(any("e2e-20261227-01" in t for t in col_texts))

                md_blocks = [el for el in elements if el.get("tag") == "markdown"]
                self.assertTrue(any(f"**正文** `{st}`" in el["content"] for el in md_blocks))
                footer = next(el for el in md_blocks if el.get("text_size") == "notation")
                self.assertIn("dev-flywheel", footer["content"])
                self.assertIn("e2e-20261227-01", footer["content"])

    def test_dry_run_without_deliverable_omits_deliverable_metric(self) -> None:
        with mock.patch("subprocess.run") as mock_sub:
            rc, stdout, _ = self._run_cli([
                "notify-event",
                "--title", "无交付标识通知",
                "--status", "info",
                "--body", "仅状态提醒",
                "--dry-run",
            ])
        self.assertEqual(rc, 0)
        mock_sub.assert_not_called()
        card = json.loads(stdout)
        col_set = next(el for el in card["body"]["elements"] if el.get("tag") == "column_set")
        self.assertEqual(len(col_set["columns"]), 1)

    def test_validation_rejects_blank_title_and_invalid_status(self) -> None:
        for bad_title in ("", "   \t\n "):
            rc, _, stderr = self._run_cli([
                "notify-event",
                "--title", bad_title,
                "--status", "info",
                "--body", "hello",
                "--dry-run",
            ])
            self.assertNotEqual(rc, 0)
            self.assertTrue(stderr.strip())

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as ctx:
                cli.main([
                    "notify-event",
                    "--title", "合法标题",
                    "--status", "invalid_status",
                    "--body", "hello",
                    "--dry-run",
                ])
        self.assertNotEqual(ctx.exception.code, 0)

    def test_dry_run_redacts_sensitive_samples_with_zero_privacy_violations(self) -> None:
        # Dynamically construct sensitive test payloads so this test file stays 0-violation
        webhook = "https://open.feishu.cn/" + "open-apis/bot/" + "v2/hook/" + "abc12345-def67890"
        open_id = "o" + "u_" + "1234abcd" * 4
        chat_id = "o" + "c_" + "5678efab" * 4
        doc_url = "https://demo." + "feishu" + ".cn/" + "wiki/" + "FakeToken12345678"
        gh_pat = "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0K1"
        bearer = "Bea" + "rer " + "SecretTokenValue1234567890"
        local_path = "/" + "Users" + "/alice/" + "workspace/app.py"
        volc_ak = "AK" + "LT" + "1234567890abcdef"

        secrets = [webhook, open_id, chat_id, doc_url, gh_pat, bearer, local_path, volc_ak]
        title = f"告警 {local_path} {volc_ak}"
        body = "\n".join([
            f"hook={webhook}",
            f"user={open_id} chat={chat_id}",
            f"doc={doc_url}",
            f"token={gh_pat} auth={bearer}",
        ])
        deliverable = f"deliv-{open_id}"

        with mock.patch("subprocess.run") as mock_sub:
            rc, stdout, _ = self._run_cli([
                "notify-event",
                "--title", title,
                "--status", "warn",
                "--body", body,
                "--deliverable", deliverable,
                "--dry-run",
            ])

        self.assertEqual(rc, 0)
        mock_sub.assert_not_called()
        card = json.loads(stdout)
        self.assertEqual(card["schema"], "2.0")
        self.assertEqual(card["header"]["template"], "orange")
        self.assertIn("[REDACTED:", stdout)
        for secret in secrets:
            self.assertNotIn(secret, stdout)
        self.assertEqual(scan_text(stdout, path="dry-run.json"), [])

    def test_real_send_calls_send_personal_card_with_expected_idempotency_key(self) -> None:
        fake_uid = "o" + "u_" + "a1b2c3d4" * 4
        fake_cfg = AppConfig(feishu_user_open_id=fake_uid)
        fixed_now = datetime(2026, 12, 27, 10, 35, 12, tzinfo=SGT)

        with (
            mock.patch.object(cli, "load_config", return_value=fake_cfg),
            mock.patch.object(cli, "send_personal_card", return_value=(True, "om_mock_001")) as mock_send,
            mock.patch.object(cli, "_now_sgt", return_value=fixed_now),
        ):
            rc, stdout, _ = self._run_cli([
                "notify-event",
                "--title", "交付完成",
                "--status", "ok",
                "--body", "测试全绿",
                "--deliverable", "e2e-20261227-01",
            ])

        self.assertEqual(rc, 0)
        mock_send.assert_called_once()
        call_args, call_kwargs = mock_send.call_args
        self.assertIs(call_args[0], fake_cfg)
        self.assertEqual(call_args[1]["schema"], "2.0")
        self.assertEqual(call_kwargs.get("dry_run"), False)

        dedup_key = call_args[2]
        self.assertIn("e2e-20261227-01", dedup_key)
        self.assertIn("ok", dedup_key)
        self.assertIn("202612271035", dedup_key)

        # Idempotency key changes with body or minute bucket, stays identical within same minute
        k_same = cli._build_event_dedup_key(
            title="交付完成", status="ok", body="测试全绿", deliverable="e2e-20261227-01", now=fixed_now
        )
        k_diff_body = cli._build_event_dedup_key(
            title="交付完成", status="ok", body="不同内容", deliverable="e2e-20261227-01", now=fixed_now
        )
        k_next_min = cli._build_event_dedup_key(
            title="交付完成", status="ok", body="测试全绿", deliverable="e2e-20261227-01",
            now=fixed_now + timedelta(minutes=1),
        )
        self.assertEqual(dedup_key, k_same)
        self.assertNotEqual(dedup_key, k_diff_body)
        self.assertNotEqual(dedup_key, k_next_min)

        result = json.loads(stdout)
        self.assertEqual(result, {
            "ok": True,
            "detail": "om_mock_001",
            "status": "ok",
            "deliverable": "e2e-20261227-01",
        })

    def test_real_send_failure_returns_exit_code_1(self) -> None:
        # Missing feishu_user_open_id must fail cleanly via send_personal_card with exit code 1
        with (
            mock.patch.object(cli, "load_config", return_value=AppConfig(feishu_user_open_id="")),
            mock.patch("subprocess.run") as mock_sub,
        ):
            rc, stdout, _ = self._run_cli([
                "notify-event",
                "--title", "交付阻塞",
                "--status", "error",
                "--body", "单测失败",
                "--deliverable", "e2e-20261227-01",
            ])

        self.assertEqual(rc, 1)
        mock_sub.assert_not_called()
        result = json.loads(stdout)
        self.assertFalse(result["ok"])
        self.assertEqual(result["detail"], "feishu_user_open_id_not_configured")
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["deliverable"], "e2e-20261227-01")

        # Simulated lark-cli failure via send_personal_card also returns exit code 1
        fake_uid = "o" + "u_" + "a1b2c3d4" * 4
        with (
            mock.patch.object(cli, "load_config", return_value=AppConfig(feishu_user_open_id=fake_uid)),
            mock.patch.object(cli, "send_personal_card", return_value=(False, "lark_cli_rc_1:err")),
        ):
            rc2, stdout2, _ = self._run_cli([
                "notify-event",
                "--title", "交付阻塞",
                "--status", "error",
                "--body", "接口报错",
            ])

        self.assertEqual(rc2, 1)
        result2 = json.loads(stdout2)
        self.assertFalse(result2["ok"])
        self.assertEqual(result2["detail"], "lark_cli_rc_1:err")
        self.assertEqual(result2["status"], "error")
        self.assertEqual(result2["deliverable"], "")

    def test_t01_dry_run_enforces_16kb_hard_limit_under_escape_and_multibyte_inflation(self) -> None:
        secret_tok = "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0K1"
        cases = [
            ("control_char_escape", "\x01" * 120, "\x01" * 120, "\x01" * 2400),
            ("multibyte_and_escape", "汉" * 120, "字" * 120, ("界\x01" * 1500) + secret_tok),
            ("exact_boundary_stress", "\x02" * 120, "\x03" * 120, ("\x04" * 2390) + "tail"),
        ]
        for label, title, deliverable, body in cases:
            with self.subTest(case=label):
                with (
                    mock.patch("subprocess.run") as mock_sub,
                    mock.patch.object(cli, "send_personal_card") as mock_send,
                ):
                    rc, stdout, _ = self._run_cli([
                        "notify-event",
                        "--title", title,
                        "--status", "warn",
                        "--deliverable", deliverable,
                        "--body", body,
                        "--dry-run",
                    ])
                self.assertEqual(rc, 0)
                mock_sub.assert_not_called()
                mock_send.assert_not_called()

                card = json.loads(stdout)
                self.assertEqual(card["schema"], "2.0")
                self.assertLessEqual(len(stdout.encode("utf-8")), MAX_CARD_BYTES)
                compact = json.dumps(card, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                self.assertLessEqual(len(compact), MAX_CARD_BYTES)
                self.assertNotIn(secret_tok, stdout)
                self.assertEqual(scan_text(stdout, path=f"{label}.json"), [])

                non_footer_md = [
                    el for el in card["body"]["elements"]
                    if el.get("tag") == "markdown" and el.get("text_size") != "notation"
                ]
                self.assertEqual(len(non_footer_md), 1)

    def test_t02_empty_and_whitespace_body_preserve_markdown_element(self) -> None:
        for body in ("", "   \t  "):
            with self.subTest(body=repr(body)):
                with mock.patch("subprocess.run") as mock_sub:
                    rc, stdout, _ = self._run_cli([
                        "notify-event",
                        "--title", "空正文测试",
                        "--status", "info",
                        "--body", body,
                        "--dry-run",
                    ])
                self.assertEqual(rc, 0)
                mock_sub.assert_not_called()
                card = json.loads(stdout)
                elements = card["body"]["elements"]
                non_footer_md = [
                    el for el in elements
                    if el.get("tag") == "markdown" and el.get("text_size") != "notation"
                ]
                footer_md = [
                    el for el in elements
                    if el.get("tag") == "markdown" and el.get("text_size") == "notation"
                ]
                self.assertEqual(len(non_footer_md), 1)
                self.assertEqual(len(footer_md), 1)

    def test_t03_idempotency_key_isolates_deliverable_collisions(self) -> None:
        fixed_now = datetime(2026, 12, 27, 10, 35, 0, tzinfo=SGT)

        # 1. Omitted deliverable ("") vs literal "none"
        k_empty = cli._build_event_dedup_key(
            title="同标题", status="info", body="同正文", deliverable="", now=fixed_now
        )
        k_none = cli._build_event_dedup_key(
            title="同标题", status="info", body="同正文", deliverable="none", now=fixed_now
        )
        self.assertNotEqual(k_empty, k_none)

        # 2. Same 120-char prefix, different suffix
        prefix = "d" * 120
        k_suf1 = cli._build_event_dedup_key(
            title="同标题", status="info", body="同正文", deliverable=f"{prefix}-1", now=fixed_now
        )
        k_suf2 = cli._build_event_dedup_key(
            title="同标题", status="info", body="同正文", deliverable=f"{prefix}-2", now=fixed_now
        )
        self.assertNotEqual(k_suf1, k_suf2)

        # 3. Distinct pre-redaction deliverables that redact to the same display string
        uid1 = "o" + "u_" + "1111aaaa" * 4
        uid2 = "o" + "u_" + "2222bbbb" * 4
        k_sec1 = cli._build_event_dedup_key(
            title="同标题", status="info", body="同正文", deliverable=f"deliv-{uid1}", now=fixed_now
        )
        k_sec2 = cli._build_event_dedup_key(
            title="同标题", status="info", body="同正文", deliverable=f"deliv-{uid2}", now=fixed_now
        )
        self.assertNotEqual(k_sec1, k_sec2)
        self.assertNotIn(uid1, k_sec1)
        self.assertNotIn(uid2, k_sec2)

    def test_t05_real_send_subprocess_personal_bot_dm_redaction_and_invalid_open_id(self) -> None:
        self_uid = "o" + "u_" + "9999eeee" * 4
        secret_hook = "https://open.feishu.cn/" + "open-apis/bot/" + "v2/hook/" + "leak-9999-test"
        secret_chat = "o" + "c_" + "7777cccc" * 4

        fake_proc = subprocess.CompletedProcess(
            args=["lark-cli"],
            returncode=0,
            stdout=json.dumps({"ok": True, "data": {"message_id": "om_e2e_bot_dm"}}),
            stderr="",
        )
        with (
            mock.patch.object(cli, "load_config", return_value=AppConfig(feishu_user_open_id=self_uid)),
            mock.patch("subprocess.run", return_value=fake_proc) as mock_sub,
        ):
            rc, stdout, _ = self._run_cli([
                "notify-event",
                "--title", f"通知 {secret_chat}",
                "--status", "ok",
                "--deliverable", "e2e-20261227-01",
                "--body", f"详情 {secret_hook}",
            ])

        self.assertEqual(rc, 0)
        mock_sub.assert_called_once()
        cmd = mock_sub.call_args.args[0]
        self.assertIn("im", cmd)
        self.assertIn("+messages-send", cmd)
        self.assertEqual(cmd[cmd.index("--as") + 1], "bot")
        self.assertEqual(cmd[cmd.index("--user-id") + 1], self_uid)
        self.assertEqual(cmd[cmd.index("--msg-type") + 1], "interactive")
        self.assertEqual(cmd[cmd.index("--content") + 1], "-")
        self.assertNotIn("--dry-run", cmd)
        self.assertNotIn("--chat-id", cmd)

        stdin_payload = mock_sub.call_args.kwargs["input"]
        self.assertLessEqual(len(stdin_payload.encode("utf-8")), MAX_CARD_BYTES)
        self.assertNotIn(secret_hook, stdin_payload)
        self.assertNotIn(secret_chat, stdin_payload)
        self.assertEqual(scan_text(stdin_payload, path="stdin-card.json"), [])
        self.assertEqual(json.loads(stdin_payload)["schema"], "2.0")

        res = json.loads(stdout)
        self.assertTrue(res["ok"])
        self.assertEqual(res["detail"], "om_e2e_bot_dm")

        # Invalid open_id (e.g. group chat ID instead of ou_...) must be rejected with zero subprocess calls
        bad_chat_uid = "o" + "c_" + "8888dddd" * 4
        with (
            mock.patch.object(cli, "load_config", return_value=AppConfig(feishu_user_open_id=bad_chat_uid)),
            mock.patch("subprocess.run") as mock_sub_bad,
        ):
            rc_bad, stdout_bad, _ = self._run_cli([
                "notify-event",
                "--title", "拦截非本人ID",
                "--status", "error",
                "--body", "不应发送",
            ])
        self.assertEqual(rc_bad, 1)
        mock_sub_bad.assert_not_called()
        res_bad = json.loads(stdout_bad)
        self.assertFalse(res_bad["ok"])
        self.assertEqual(res_bad["detail"], "feishu_user_open_id_not_configured")


if __name__ == "__main__":
    unittest.main()
