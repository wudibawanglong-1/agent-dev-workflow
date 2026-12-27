"""Batch 0 verification tests: privacy gate, manifest integrity, and safe Mode-B-preserving installer."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from flywheel.privacy import redact_text, scan_text
import install


REPO_ROOT = Path(__file__).resolve().parent.parent


class TestPrivacyGate(unittest.TestCase):
    def test_blocks_all_sensitive_patterns(self) -> None:
        samples = [
            ("webhook", "https://open.feishu.cn/open-apis/bot/v2/hook/abc12345-def67890"),
            ("chat_id", "chat_id = 'oc_22eed58afdfc5b6babefd470c97e67b8'"),
            ("user_id", "open_id = 'ou_dcc51e01c97ad078baf3106474b5eed4'"),
            ("app_id", "app_id = 'cli_aa5362be93f81c06'"),
            ("wiki_url", "https://example.feishu.cn/wiki/KozswUIMXiVlQmkp6qyce2p7npg"),
            ("volc_ak", "AKLT1234567890abcdef"),
            ("local_path", "/Users/alice/IdeaProjects/demo"),
        ]
        for label, sample in samples:
            with self.subTest(label=label):
                findings = scan_text(sample, path="sample.md")
                self.assertTrue(findings, f"Expected violation for {label}")

    def test_commit_msg_blocks_raw_uuid_and_conversation_uri(self) -> None:
        bad1 = scan_text("fix: test [src: conversation://38e771d3-188a-44aa-b9c6-e37c9fba4d09]", check_commit_rules=True)
        bad2 = scan_text("fix: see 38e771d3-188a-44aa-b9c6-e37c9fba4d09", check_commit_rules=True)
        ok = scan_text("fix: guard shared test branch\n\nFlywheel-Proposal: FW-0001\n", check_commit_rules=True)
        self.assertTrue(bad1)
        self.assertTrue(bad2)
        self.assertEqual(ok, [])

    def test_redact_text_masks_secrets(self) -> None:
        raw = "hook https://open.feishu.cn/open-apis/bot/v2/hook/secret-123 and oc_22eed58afdfc5b6babefd470c97e67b8"
        redacted = redact_text(raw)
        self.assertNotIn("secret-123", redacted)
        self.assertNotIn("oc_22eed58afdfc5b6babefd470c97e67b8", redacted)


class TestInstallerSafety(unittest.TestCase):
    def test_manifest_sources_exist_and_exclude_kaihei_auto_triage(self) -> None:
        manifest = install.load_manifest(REPO_ROOT)
        self.assertNotIn("kaihei-bug-auto-triage", manifest["skills"])
        for name, cfg in manifest["skills"].items():
            src = REPO_ROOT / cfg["source"]
            self.assertTrue((src / "SKILL.md").is_file(), f"Missing SKILL.md for {name}")

    def test_install_apply_and_refuse_clobber_hand_edited_agents_md(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            fake_state = fake_home / ".local/state/dev-flywheel/install_state.json"
            fake_home.mkdir(parents=True)

            rc, _ = install.run_install(apply=True, force_replace=True, repo_root=REPO_ROOT, home=fake_home, state_file=fake_state)
            self.assertEqual(rc, 0)
            gemini_agents = fake_home / ".gemini/AGENTS.md"
            self.assertTrue(gemini_agents.is_file())

            # Simulate Mode B hand edit by user
            gemini_agents.write_text(gemini_agents.read_text(encoding="utf-8") + "\n# manual tweak\n", encoding="utf-8")
            rc2, lines2 = install.run_install(apply=True, force_replace=False, repo_root=REPO_ROOT, home=fake_home, state_file=fake_state)
            self.assertEqual(rc2, 1)
            self.assertTrue(any("blocked_hand_edited" in line for line in lines2))
            self.assertIn("# manual tweak", gemini_agents.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
