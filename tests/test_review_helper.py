from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HELPER_PATH = REPO_ROOT / "skills/workflow/review-loop/scripts/review_helper.py"


def _load_helper():
    spec = importlib.util.spec_from_file_location("review_helper", HELPER_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["review_helper"] = mod
    spec.loader.exec_module(mod)
    return mod


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        text=True,
        capture_output=True,
        check=True,
    )
    return res.stdout.strip()


class ReviewHelperBlastRadiusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.helper = _load_helper()

    def _make_fc(self, path: str, *, is_test: bool = False, tier: str | None = None):
        return self.helper.FileChange(
            path=path,
            git_paths=(path,),
            added=10,
            deleted=2,
            is_binary=False,
            is_test=is_test or self.helper.is_test_file(path),
            is_pure_rename=False,
            tier=tier or self.helper.classify_tier(path),
        )

    def test_single_module_business_change_does_not_trigger(self) -> None:
        kept = [
            self._make_fc("apps/order-app/src/main/java/com/example/OrderService.java"),
            self._make_fc("apps/order-app/src/main/java/com/example/dto/OrderDTO.java"),
        ]
        needs, triggers = self.helper.detect_blast_radius(kept)
        self.assertFalse(needs)
        self.assertEqual(triggers, [])

    def test_shared_library_and_build_and_infra_trigger(self) -> None:
        kept = [
            self._make_fc("libraries/common-starter/src/main/java/com/example/CodecUtil.java"),
            self._make_fc("pom.xml"),
            self._make_fc("apps/order-app/src/main/resources/scripts/deduct.lua"),
        ]
        needs, triggers = self.helper.detect_blast_radius(kept)
        self.assertTrue(needs)
        reasons = {t["reason"] for t in triggers}
        self.assertIn("shared_module", reasons)
        self.assertIn("dependency_or_build", reasons)
        self.assertIn("contract_or_infra", reasons)

    def test_cross_module_core_triggers_but_boilerplate_only_does_not(self) -> None:
        cross_core = [
            self._make_fc("apps/svc-a/src/main/java/com/example/AlphaService.java"),
            self._make_fc("modules/mod-b/src/main/java/com/example/BetaService.java"),
        ]
        needs, triggers = self.helper.detect_blast_radius(cross_core)
        self.assertTrue(needs)
        self.assertEqual([t["reason"] for t in triggers], ["cross_module"])
        self.assertEqual(triggers[0]["modules"], ["apps/svc-a", "modules/mod-b"])

        cross_dto_only = [
            self._make_fc("apps/svc-a/src/main/java/com/example/dto/AlphaDTO.java"),
            self._make_fc("modules/mod-b/src/main/java/com/example/dto/BetaDTO.java"),
        ]
        needs_dto, triggers_dto = self.helper.detect_blast_radius(cross_dto_only)
        self.assertFalse(needs_dto)
        self.assertEqual(triggers_dto, [])

    def test_explicit_flags_override_auto_detection(self) -> None:
        shared = [self._make_fc("libraries/common-util/src/main/java/Foo.java")]
        needs_off, triggers_off = self.helper.detect_blast_radius(shared, explicit_flag=False)
        self.assertFalse(needs_off)
        self.assertEqual(triggers_off, [])

        plain = [self._make_fc("apps/svc-a/src/main/java/FooService.java")]
        needs_on, triggers_on = self.helper.detect_blast_radius(plain, explicit_flag=True)
        self.assertTrue(needs_on)
        self.assertEqual([t["reason"] for t in triggers_on], ["explicit_flag"])

    def test_cli_init_emits_blast_radius_fields_and_file_map(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            out_dir = Path(tmp) / "out"
            repo.mkdir()
            _git(repo, "init")
            _git(repo, "config", "user.email", "test@example.com")
            _git(repo, "config", "user.name", "Tester")

            base_file = repo / "libraries/shared-kit/src/main/java/RedisCodec.java"
            base_file.parent.mkdir(parents=True)
            base_file.write_text("class RedisCodec { int v = 1; }\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "init")
            base_sha = _git(repo, "rev-parse", "HEAD")

            base_file.write_text("class RedisCodec { int v = 2; }\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "update codec")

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
            self.assertTrue(payload["needs_blast_radius"])
            reasons = {t["reason"] for t in payload["blast_radius_triggers"]}
            self.assertIn("shared_module", reasons)
            self.assertIn("contract_or_infra", reasons)
            self.assertIsNotNone(payload["file_map_file"])
            fmap_text = Path(payload["file_map_file"]).read_text(encoding="utf-8")
            self.assertIn("Blast-Radius", fmap_text)

            # Verify --no-blast-radius suppresses trigger
            proc_off = subprocess.run(
                [
                    sys.executable,
                    str(HELPER_PATH),
                    "init",
                    "--repo",
                    str(repo),
                    "--base",
                    base_sha,
                    "--committed-only",
                    "--no-blast-radius",
                    "--out-dir",
                    str(out_dir),
                ],
                text=True,
                capture_output=True,
                check=True,
            )
            payload_off = json.loads(proc_off.stdout)
            self.assertFalse(payload_off["needs_blast_radius"])
            self.assertEqual(payload_off["blast_radius_triggers"], [])


if __name__ == "__main__":
    unittest.main()
