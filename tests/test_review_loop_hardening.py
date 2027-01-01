from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
HELPER_PATH = REPO_ROOT / "skills/workflow/review-loop/scripts/review_helper.py"
TOOLS_DIR = REPO_ROOT / "tools/review-loop"


def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()


def _init_git_repo(base: Path) -> Path:
    repo = base / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "master")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Tester")
    return repo


class TestReviewHelperAndChunkingHardening(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.helper = _load_mod("review_helper_hardening", HELPER_PATH)
        cls.chunking = _load_mod("review_loop_chunking_hardening", TOOLS_DIR / "chunking.py")

    def test_prod_test_package_paths_are_not_skipped(self) -> None:
        prod_paths = [
            "apps/pay/src/main/java/com/example/settlement/expose/rpc/test/PayInfoController.java",
            "modules/core/src/main/java/com/example/test/SmokeTestService.java",
            "services/order/src/main/resources/test/config.yml",
        ]
        for p in prod_paths:
            self.assertFalse(self.chunking.is_test_file(p), f"chunking wrongly skipped prod path: {p}")
            self.assertFalse(self.helper.is_test_file(p), f"helper wrongly skipped prod path: {p}")

        test_paths = [
            "apps/pay/src/test/java/com/example/PayInfoControllerTest.java",
            "tests/test_order.py",
            "test/order_helper.js",
            "web/src/__tests__/App.tsx",
            "pkg/foo/bar_test.go",
        ]
        for p in test_paths:
            self.assertTrue(self.chunking.is_test_file(p), f"chunking missed test path: {p}")
            self.assertTrue(self.helper.is_test_file(p), f"helper missed test path: {p}")

    def test_r100_cross_module_and_resource_renames_are_kept(self) -> None:
        # Cross-module code move -> MUST KEEP
        self.assertFalse(
            self.helper.is_skippable_pure_rename(
                "modules/mod-a/src/main/java/com/x/Foo.java",
                "modules/mod-b/src/main/java/com/x/Foo.java",
            )
        )
        # Same-module production resource / spring.factories rename -> MUST KEEP
        self.assertFalse(
            self.helper.is_skippable_pure_rename(
                "apps/svc/src/main/resources/META-INF/spring.factories",
                "apps/svc/src/main/resources/META-INF/spring/org.springframework.boot.autoconfigure.AutoConfiguration.imports",
            )
        )
        self.assertFalse(
            self.helper.is_skippable_pure_rename(
                "apps/svc/src/main/resources/application.yml",
                "apps/svc/src/main/resources/application-prod.yml",
            )
        )
        # Intra-module pure Java class rename -> skippable
        self.assertTrue(
            self.helper.is_skippable_pure_rename(
                "apps/svc/src/main/java/com/x/OldFoo.java",
                "apps/svc/src/main/java/com/x/NewFoo.java",
            )
        )

    def test_oversized_single_file_hunk_splits_without_truncating_tail(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-hunk-split-") as td:
            repo = _init_git_repo(Path(td))
            big = repo / "apps/svc/src/main/java/BigService.java"
            big.parent.mkdir(parents=True)
            big.write_text("// base\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "base")
            base_sha = _git(repo, "rev-parse", "HEAD")

            # Build >75k char file with distinctive tail marker
            body = ["public class BigService {\n"]
            for i in range(1200):
                body.append(f"    public void method_{i:04d}() {{ String pad = \"{'A' * 55}\"; }}\n")
            body.append("    public void TAIL_SENTINEL_METHOD_9999() { /* MUST BE REVIEWED */ }\n")
            body.append("}\n")
            big.write_text("".join(body), encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "huge single file")

            # 1. chunking.build_diff_chunks
            chunks, _, _ = self.chunking.build_diff_chunks(
                repo, base_sha, "HEAD", max_lines=100, max_chars=40_000
            )
            self.assertGreater(len(chunks), 1, "oversized single file must split into multiple chunks")
            for ch in chunks:
                self.assertFalse(ch.truncated, "must never truncate oversized single file")
                self.assertLessEqual(len(ch.diff_text), self.chunking.MAX_SINGLE_CHUNK_CHARS)
            combined = "\n".join(ch.diff_text for ch in chunks)
            self.assertIn("TAIL_SENTINEL_METHOD_9999", combined)

            # 2. review_helper init CLI
            out_dir = Path(td) / "out"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(HELPER_PATH),
                    "init",
                    "--repo",
                    str(repo),
                    "--base",
                    base_sha,
                    "--committed-only",
                    "--out-dir",
                    str(out_dir),
                ],
                text=True,
                capture_output=True,
                check=True,
            )
            payload = json.loads(proc.stdout)
            self.assertGreater(len(payload["chunks"]), 1)
            helper_combined = ""
            for ch in payload["chunks"]:
                self.assertFalse(ch["truncated"])
                text = Path(ch["diff_file"]).read_text(encoding="utf-8")
                self.assertLessEqual(len(text), self.helper.MAX_SINGLE_CHUNK_CHARS)
                helper_combined += "\n" + text
            self.assertIn("TAIL_SENTINEL_METHOD_9999", helper_combined)

    def test_committed_only_dirty_overlap_detects_rename_old_path_and_untracked_recreate(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-dirty-overlap-") as td:
            repo = _init_git_repo(Path(td))
            f_keep = repo / "src/main/java/Keep.java"
            f_del = repo / "src/main/java/Gone.java"
            f_keep.parent.mkdir(parents=True)
            f_keep.write_text("class Keep { int a = 1; }\n", encoding="utf-8")
            f_del.write_text("class Gone {}\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "base")
            base_sha = _git(repo, "rev-parse", "HEAD")

            # Commit changes to Keep.java and delete Gone.java
            f_keep.write_text("class Keep { int a = 2; }\n", encoding="utf-8")
            f_del.unlink()
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "modify keep and delete gone")

            # Worktree dirty state:
            # (1) staged rename Keep.java -> Moved.java (old path overlaps committed Keep.java!)
            _git(repo, "mv", "src/main/java/Keep.java", "src/main/java/Moved.java")
            # (2) untracked recreate of deleted Gone.java
            f_del.write_text("class Gone { int recreated = 1; }\n", encoding="utf-8")

            proc = subprocess.run(
                [
                    sys.executable,
                    str(HELPER_PATH),
                    "init",
                    "--repo",
                    str(repo),
                    "--base",
                    base_sha,
                    "--committed-only",
                    "--out-dir",
                    str(Path(td) / "out"),
                ],
                text=True,
                capture_output=True,
                check=True,
            )
            payload = json.loads(proc.stdout)
            overlap = set(payload["dirty_overlap_files"])
            self.assertIn("src/main/java/Keep.java", overlap)
            self.assertIn("src/main/java/Gone.java", overlap)

    def test_prod_to_test_rename_not_skipped_and_cross_module_spring_factories_triggers_blast_radius(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-prod2test-") as td:
            repo = _init_git_repo(Path(td))
            app_yml = repo / "apps/svc-a/src/main/resources/application.yml"
            sf = repo / "apps/svc-a/src/main/resources/META-INF/spring.factories"
            app_yml.parent.mkdir(parents=True)
            sf.parent.mkdir(parents=True)
            app_yml.write_text("server:\n  port: 8080\n", encoding="utf-8")
            sf.write_text("org.springframework.boot.autoconfigure.EnableAutoConfiguration=A\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "base")
            base_sha = _git(repo, "rev-parse", "HEAD")

            # Move prod application.yml -> test dir, and move spring.factories across modules
            dest_test = repo / "apps/svc-b/src/test/resources"
            dest_sf = repo / "apps/svc-b/src/main/resources/META-INF"
            dest_test.mkdir(parents=True)
            dest_sf.mkdir(parents=True)
            _git(repo, "mv", "apps/svc-a/src/main/resources/application.yml", "apps/svc-b/src/test/resources/application.yml")
            _git(repo, "mv", "apps/svc-a/src/main/resources/META-INF/spring.factories", "apps/svc-b/src/main/resources/META-INF/spring.factories")
            _git(repo, "commit", "-m", "move prod resource to test and cross-module spring.factories")

            # 1. chunking.stream_diff_chunks_to_dir must NOT skip prod->test rename
            stream_dir = Path(td) / "stream_chunks"
            chunks, _, skipped_tests = self.chunking.stream_diff_chunks_to_dir(
                repo, base_sha, "HEAD", out_dir=stream_dir, include_tests=False
            )
            self.assertEqual(skipped_tests, [])
            self.assertTrue(chunks)
            all_files = {f for ch in chunks for f in ch.files}
            self.assertIn("apps/svc-b/src/test/resources/application.yml", all_files)
            self.assertIn("apps/svc-b/src/main/resources/META-INF/spring.factories", all_files)
            for ch in chunks:
                self.assertEqual(ch.diff_text, "", "streamed chunks must not retain diff_text in RAM")
                self.assertIsNotNone(ch.diff_file)
                self.assertTrue(ch.diff_file.is_file())

            # 2. review_helper init must keep both AND trigger blast-radius cross_module + contract_or_infra
            proc = subprocess.run(
                [
                    sys.executable,
                    str(HELPER_PATH),
                    "init",
                    "--repo",
                    str(repo),
                    "--base",
                    base_sha,
                    "--committed-only",
                    "--out-dir",
                    str(Path(td) / "helper_out"),
                ],
                text=True,
                capture_output=True,
                check=True,
            )
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["skipped_tests"], [])
            self.assertEqual(payload["skipped_renames"], [])
            self.assertTrue(payload["needs_blast_radius"])
            reasons = {t["reason"] for t in payload["blast_radius_triggers"]}
            self.assertIn("cross_module", reasons)
            self.assertIn("contract_or_infra", reasons)

    def test_giant_single_line_hunk_split_preserves_every_character(self) -> None:
        header = "diff --git a/big.txt b/big.txt\n--- a/big.txt\n+++ b/big.txt\n"
        hunk_hdr = "@@ -0,0 +1,1 @@\n"
        # Construct deterministic 4500-char single line where every 10-char block is unique
        body_line = "+" + "".join(f"{i:09d}|" for i in range(450)) + "\n"
        full_diff = header + hunk_hdr + body_line

        for mod_name, fn in (
            ("chunking", self.chunking.split_oversized_file_diff),
            ("review_helper", self.helper.split_oversized_file_diff),
        ):
            parts = fn(full_diff, max_chars=300)
            self.assertGreater(len(parts), 12, f"{mod_name} should produce >10 parts so header length grows")
            reconstructed = []
            for p in parts:
                self.assertLessEqual(len(p), 300, f"{mod_name} part exceeded max_chars")
                self.assertTrue(p.startswith(header))
                rest = p[len(header):]
                first_nl = rest.index("\n")
                self.assertTrue(rest[:first_nl].startswith("@@ "))
                reconstructed.append(rest[first_nl + 1 :])
            self.assertEqual("".join(reconstructed), body_line, f"{mod_name} dropped/corrupted characters")

        # Also verify streaming disk splitter on a real git repo giant single-line hunk
        with tempfile.TemporaryDirectory(prefix="test-stream-split-") as td:
            repo = _init_git_repo(Path(td))
            big_f = repo / "src/GiantLine.txt"
            big_f.parent.mkdir(parents=True)
            big_f.write_text("", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "init")
            base_sha = _git(repo, "rev-parse", "HEAD")

            payload_line = "".join(f"{i:09d}|" for i in range(450)) + "\n"
            big_f.write_text(payload_line, encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "giant line")

            out_dir = Path(td) / "stream_out"
            chunks, _, _ = self.chunking.stream_diff_chunks_to_dir(
                repo,
                base_sha,
                "HEAD",
                out_dir=out_dir,
                max_lines=100,
                max_chars=300,
                max_single_chunk_chars=300,
            )
            self.assertGreater(len(chunks), 12)
            recon = []
            for ch in chunks:
                self.assertEqual(ch.diff_text, "")
                assert ch.diff_file is not None
                txt = ch.diff_file.read_text(encoding="utf-8")
                self.assertLessEqual(len(txt), 300)
                idx_at = txt.index("@@ ")
                nl_after = txt.index("\n", idx_at)
                recon.append(txt[nl_after + 1 :])
            self.assertEqual("".join(recon), "+" + payload_line)


class TestReviewLoopCliGates(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if str(TOOLS_DIR) not in sys.path:
            sys.path.insert(0, str(TOOLS_DIR))
        cls.adapters = _load_mod("adapters", TOOLS_DIR / "adapters.py")
        cls.chunking = _load_mod("chunking", TOOLS_DIR / "chunking.py")
        cls.review_loop = _load_mod("review_loop", TOOLS_DIR / "review_loop.py")

    def _make_two_file_repo(self, base: Path) -> tuple[Path, str]:
        repo = _init_git_repo(base)
        (repo / "a").mkdir()
        (repo / "b").mkdir()
        (repo / "a/One.java").write_text("class One { int x = 1; }\n", encoding="utf-8")
        (repo / "b/Two.java").write_text("class Two { int y = 1; }\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "base")
        base_sha = _git(repo, "rev-parse", "HEAD")

        (repo / "a/One.java").write_text("class One { int x = 2; }\n", encoding="utf-8")
        (repo / "b/Two.java").write_text("class Two { int y = 2; }\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "feature")
        return repo, base_sha

    def _default_args(self, **overrides) -> Namespace:
        base = dict(
            base=None,
            max_rounds=2,
            reviewers="codex,gemini",
            agy_review_model="gemini-4-neon-high",
            agy_model="gemini-4-neon-high",
            codex_model="gpt-6.3-astra",
            codex_effort="medium",
            fixer_mode="accept-edits",
            check_cmd=None,
            check_timeout=None,
            dry_run=False,
            keep_logs=True,
            timeout=30,
            chunk_max_lines=1200,
            chunk_max_chars=40_000,
            chunk_workers=2,
            include_tests=False,
            exclude=[],
            bloat_multiplier=1.8,
            rules=None,
            spec=[],
            committed_only=False,
        )
        base.update(overrides)
        return Namespace(**base)

    def _run_loop(self, repo: Path, base_sha: str, fake_adapters, **arg_overrides) -> tuple[int, Path]:
        git_dir = repo / ".git"
        run_dir = repo.parent / "run_logs"
        run_dir.mkdir(exist_ok=True)
        head_tree = _git(repo, "rev-parse", "HEAD^{tree}")
        args = self._default_args(**arg_overrides)
        rc = self.review_loop._execute_loop(
            args=args,
            adapters=fake_adapters,
            chunking=self.chunking,
            repo_dir=repo,
            git_dir=git_dir,
            run_dir=run_dir,
            reviewers=["codex", "gemini"],
            initial_tree=head_tree,
            round1_target_tree=head_tree,
            diff_base=base_sha,
            base_label=base_sha[:8],
        )
        return rc, run_dir

    def test_zero_coverage_chunk_blocks_even_when_other_chunk_has_findings(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-rl-cov-") as td:
            repo, base_sha = self._make_two_file_repo(Path(td))
            finding = {
                "id": "F1",
                "file": "b/Two.java",
                "line": 1,
                "severity": "P2",
                "category": "maintainability",
                "likelihood": "low",
                "impact": "minor",
                "title": "nit",
                "trigger_path": "x",
                "suggestion": "y",
                "est_fix_lines": 1,
            }

            def fake_codex(_repo, prompt, *_a, **_kw):
                if "a/One.java" in prompt and "第 1/2 片" in prompt:
                    return self.adapters.AgentResult("codex", False, None, "", "err", 0.1, "fail")
                return self.adapters.AgentResult("codex", True, {"summary": "found", "findings": [finding]}, "", "", 0.1)

            def fake_agy(_repo, prompt, _schema, required_keys, *_a, **_kw):
                if "decisions" in required_keys:
                    raise AssertionError("triage must NOT run when any chunk has zero coverage")
                if "a/One.java" in prompt and "第 1/2 片" in prompt:
                    return self.adapters.AgentResult("gemini", False, None, "", "err", 0.1, "fail")
                return self.adapters.AgentResult("gemini", True, {"summary": "LGTM", "findings": []}, "", "", 0.1)

            fake = SimpleNamespace(
                run_codex_review=fake_codex,
                run_agy_structured=fake_agy,
                run_agy_fixer=lambda *a, **kw: None,
                run_subprocess_in_pgrp=self.adapters.run_subprocess_in_pgrp,
            )
            # Force 2 chunks by setting chunk_max_chars tiny
            rc, run_dir = self._run_loop(repo, base_sha, fake, chunk_max_chars=10)
            self.assertEqual(rc, 1)
            report = (run_dir / "report.md").read_text(encoding="utf-8")
            self.assertIn("BLOCKED", report)
            self.assertIn("零覆盖", report)

    def test_ask_human_empty_triage_dry_run_noop_untouched_and_unverified_final_round_block(self) -> None:
        sample_finding = {
            "id": "F1",
            "file": "a/One.java",
            "line": 1,
            "severity": "P1",
            "category": "bug",
            "likelihood": "high",
            "impact": "functional_failure",
            "title": "bug",
            "trigger_path": "x",
            "suggestion": "fix",
            "est_fix_lines": 2,
        }
        fix_decision = {
            "id": "T1-1",
            "finding_ids": ["codex-F1"],
            "sources": ["codex"],
            "file": "a/One.java",
            "line": 1,
            "title": "bug",
            "severity": "P1",
            "verdict": "FIX",
            "reason": "real",
            "fix_instruction": "fix a/One.java",
            "max_allowed_lines": 5,
        }

        def _make_agy_fn(triage_payload):
            def _fn(*args, **kwargs):
                req = kwargs.get("required_keys") if "required_keys" in kwargs else (args[3] if len(args) > 3 else ())
                if "decisions" in req:
                    return self.adapters.AgentResult("gemini-triage", True, triage_payload, "", "", 0.1)
                return self.adapters.AgentResult("gemini", True, {"summary": "LGTM", "findings": []}, "", "", 0.1)
            return _fn

        # 1. ASK_HUMAN alone -> FUSE (exit 1)
        with tempfile.TemporaryDirectory(prefix="test-rl-ask-") as td:
            repo, base_sha = self._make_two_file_repo(Path(td))
            ask_dec = {**fix_decision, "verdict": "ASK_HUMAN", "fix_instruction": "", "max_allowed_lines": 0}
            fake = SimpleNamespace(
                run_codex_review=lambda *a, **kw: self.adapters.AgentResult("codex", True, {"summary": "f", "findings": [sample_finding]}, "", "", 0.1),
                run_agy_structured=_make_agy_fn({"summary": "triage", "decisions": [ask_dec]}),
                run_agy_fixer=lambda *a, **kw: None,
                run_subprocess_in_pgrp=self.adapters.run_subprocess_in_pgrp,
            )
            rc, _ = self._run_loop(repo, base_sha, fake)
            self.assertEqual(rc, 1)

        # 2. Empty Triage decisions when findings > 0 -> BLOCKED (exit 1)
        with tempfile.TemporaryDirectory(prefix="test-rl-emptyt-") as td:
            repo, base_sha = self._make_two_file_repo(Path(td))
            fake = SimpleNamespace(
                run_codex_review=lambda *a, **kw: self.adapters.AgentResult("codex", True, {"summary": "f", "findings": [sample_finding]}, "", "", 0.1),
                run_agy_structured=_make_agy_fn({"summary": "empty", "decisions": []}),
                run_agy_fixer=lambda *a, **kw: None,
                run_subprocess_in_pgrp=self.adapters.run_subprocess_in_pgrp,
            )
            rc, _ = self._run_loop(repo, base_sha, fake)
            self.assertEqual(rc, 1)

        # 3. --dry-run with FIX -> NOT in fixed, goes to pending_fix, exits 1
        with tempfile.TemporaryDirectory(prefix="test-rl-dry-") as td:
            repo, base_sha = self._make_two_file_repo(Path(td))
            fake = SimpleNamespace(
                run_codex_review=lambda *a, **kw: self.adapters.AgentResult("codex", True, {"summary": "f", "findings": [sample_finding]}, "", "", 0.1),
                run_agy_structured=_make_agy_fn({"summary": "t", "decisions": [fix_decision]}),
                run_agy_fixer=lambda *a, **kw: None,
                run_subprocess_in_pgrp=self.adapters.run_subprocess_in_pgrp,
            )
            rc, run_dir = self._run_loop(repo, base_sha, fake, dry_run=True)
            self.assertEqual(rc, 1)
            ledger = json.loads((run_dir / "ledger.json").read_text(encoding="utf-8"))
            self.assertEqual(ledger["fixed"], [])
            self.assertEqual(len(ledger["pending_fix"]), 1)

        # 4. No-op Fixer -> FUSE (exit 1)
        with tempfile.TemporaryDirectory(prefix="test-rl-noop-") as td:
            repo, base_sha = self._make_two_file_repo(Path(td))
            fake = SimpleNamespace(
                run_codex_review=lambda *a, **kw: self.adapters.AgentResult("codex", True, {"summary": "f", "findings": [sample_finding]}, "", "", 0.1),
                run_agy_structured=_make_agy_fn({"summary": "t", "decisions": [fix_decision]}),
                run_agy_fixer=lambda *a, **kw: self.adapters.AgentResult("gemini-fixer", True, {"output": "did nothing"}, "", "", 0.1),
                run_subprocess_in_pgrp=self.adapters.run_subprocess_in_pgrp,
            )
            rc, _ = self._run_loop(repo, base_sha, fake)
            self.assertEqual(rc, 1)

        # 5. Fixer touches WRONG file (target a/One.java untouched) -> FUSE (exit 1) immediately
        with tempfile.TemporaryDirectory(prefix="test-rl-untouched-") as td:
            repo, base_sha = self._make_two_file_repo(Path(td))

            def wrong_file_fixer(repo_dir, **_kw):
                (repo_dir / "b/Two.java").write_text("class Two { int y = 99; }\n", encoding="utf-8")
                return self.adapters.AgentResult("gemini-fixer", True, {"output": "edited wrong"}, "", "", 0.1)

            fake = SimpleNamespace(
                run_codex_review=lambda *a, **kw: self.adapters.AgentResult("codex", True, {"summary": "f", "findings": [sample_finding]}, "", "", 0.1),
                run_agy_structured=_make_agy_fn({"summary": "t", "decisions": [fix_decision]}),
                run_agy_fixer=wrong_file_fixer,
                run_subprocess_in_pgrp=self.adapters.run_subprocess_in_pgrp,
            )
            rc, run_dir = self._run_loop(repo, base_sha, fake, max_rounds=3)
            self.assertEqual(rc, 1)
            ledger = json.loads((run_dir / "ledger.json").read_text(encoding="utf-8"))
            self.assertEqual(len(ledger["unclosed_fixes"]), 1)

        # 6. Final-round edit unverified (max_rounds=1) -> FUSE (exit 1), vs max_rounds=2 with Round 2 LGTM -> PASS (exit 0)
        with tempfile.TemporaryDirectory(prefix="test-rl-final-") as td:
            repo, base_sha = self._make_two_file_repo(Path(td))

            def good_fixer(repo_dir, **_kw):
                (repo_dir / "a/One.java").write_text("class One { int x = 3; }\n", encoding="utf-8")
                return self.adapters.AgentResult("gemini-fixer", True, {"output": "fixed"}, "", "", 0.1)

            round_calls = {"codex": 0}

            def codex_r1_then_lgtm(*_a, **_kw):
                round_calls["codex"] += 1
                if round_calls["codex"] == 1:
                    return self.adapters.AgentResult("codex", True, {"summary": "f", "findings": [sample_finding]}, "", "", 0.1)
                return self.adapters.AgentResult("codex", True, {"summary": "LGTM", "findings": []}, "", "", 0.1)

            fake1 = SimpleNamespace(
                run_codex_review=codex_r1_then_lgtm,
                run_agy_structured=_make_agy_fn({"summary": "t", "decisions": [fix_decision]}),
                run_agy_fixer=good_fixer,
                run_subprocess_in_pgrp=self.adapters.run_subprocess_in_pgrp,
            )
            rc_unverified, _ = self._run_loop(repo, base_sha, fake1, max_rounds=1)
            self.assertEqual(rc_unverified, 1)

            # Reset file and run with max_rounds=2 -> Round 2 verifies LGTM -> exit 0!
            (repo / "a/One.java").write_text("class One { int x = 2; }\n", encoding="utf-8")
            round_calls["codex"] = 0
            rc_verified, _ = self._run_loop(repo, base_sha, fake1, max_rounds=2)
            self.assertEqual(rc_verified, 0)

        # 7. Incomplete triage (2 findings F1, F2; triage only covers F1) -> BLOCKED (exit 1)
        with tempfile.TemporaryDirectory(prefix="test-rl-incomp-") as td:
            repo, base_sha = self._make_two_file_repo(Path(td))
            f2 = {**sample_finding, "id": "F2", "file": "b/Two.java"}
            wont_only_f1 = {**fix_decision, "verdict": "WONT_FIX", "finding_ids": ["codex-F1"]}
            fake = SimpleNamespace(
                run_codex_review=lambda *a, **kw: self.adapters.AgentResult("codex", True, {"summary": "2", "findings": [sample_finding, f2]}, "", "", 0.1),
                run_agy_structured=_make_agy_fn({"summary": "partial", "decisions": [wont_only_f1]}),
                run_agy_fixer=lambda *a, **kw: None,
                run_subprocess_in_pgrp=self.adapters.run_subprocess_in_pgrp,
            )
            rc_inc, run_dir = self._run_loop(repo, base_sha, fake)
            self.assertEqual(rc_inc, 1)
            self.assertIn("codex-F2", (run_dir / "report.md").read_text(encoding="utf-8"))

        # 8. FIX decision with empty file="" -> BLOCKED BEFORE Fixer runs (exit 1)
        with tempfile.TemporaryDirectory(prefix="test-rl-emptyfile-") as td:
            repo, base_sha = self._make_two_file_repo(Path(td))
            empty_file_dec = {**fix_decision, "file": ""}
            fixer_called = {"flag": False}

            def _should_not_run(*_a, **_kw):
                fixer_called["flag"] = True
                return self.adapters.AgentResult("gemini-fixer", True, {"output": "x"}, "", "", 0.1)

            fake = SimpleNamespace(
                run_codex_review=lambda *a, **kw: self.adapters.AgentResult("codex", True, {"summary": "f", "findings": [sample_finding]}, "", "", 0.1),
                run_agy_structured=_make_agy_fn({"summary": "bad", "decisions": [empty_file_dec]}),
                run_agy_fixer=_should_not_run,
                run_subprocess_in_pgrp=self.adapters.run_subprocess_in_pgrp,
            )
            rc_ef, _ = self._run_loop(repo, base_sha, fake)
            self.assertEqual(rc_ef, 1)
            self.assertFalse(fixer_called["flag"], "Fixer must not run when FIX target file is empty")

    def test_cli_rejects_degenerate_empty_diff_and_committed_only_dirty_overlap(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-rl-cli-pre-") as td:
            repo, base_sha = self._make_two_file_repo(Path(td))
            cli = TOOLS_DIR / "review_loop.py"

            # 1. --committed-only with --base HEAD -> degenerate empty diff -> exit 2
            p1 = subprocess.run(
                [sys.executable, str(cli), "--base", "HEAD", "--committed-only"],
                cwd=str(repo),
                text=True,
                capture_output=True,
                timeout=20,
            )
            self.assertEqual(p1.returncode, 2)
            self.assertIn("BLOCKED", p1.stderr)

            # 2. --committed-only without --base in repo with no origin/master -> fallback HEAD -> exit 2
            p2 = subprocess.run(
                [sys.executable, str(cli), "--committed-only"],
                cwd=str(repo),
                text=True,
                capture_output=True,
                timeout=20,
            )
            self.assertEqual(p2.returncode, 2)
            self.assertIn("BLOCKED", p2.stderr)

            # 3. --committed-only with overlapping dirty rename old path -> exit 2
            _git(repo, "mv", "a/One.java", "a/OneMoved.java")
            p3 = subprocess.run(
                [sys.executable, str(cli), "--base", base_sha, "--committed-only"],
                cwd=str(repo),
                text=True,
                capture_output=True,
                timeout=20,
            )
            self.assertEqual(p3.returncode, 2)
            self.assertIn("a/One.java", p3.stderr)

    def test_run_check_command_kills_grandchild_on_timeout(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-rl-chk-") as td:
            pid_file = Path(td) / "gc.pid"
            cmd = (
                f'python3 -c \'import os,signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); '
                f'open("{pid_file}","w").write(str(os.getpid())); time.sleep(60)\' & sleep 60'
            )
            ok, out = self.review_loop.run_check_command(
                Path(td), cmd, timeout_sec=1, adapters_mod=self.adapters
            )
            self.assertFalse(ok)
            self.assertIn("超时", out)
            gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
            with self.assertRaises(ProcessLookupError):
                os.kill(gc_pid, 0)


if __name__ == "__main__":
    unittest.main()
