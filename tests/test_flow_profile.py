"""Unit tests for skills/workflow/flow/scripts/flow_profile.py."""
from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "skills/workflow/flow/scripts/flow_profile.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("flow_profile", SCRIPT_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["flow_profile"] = mod
    spec.loader.exec_module(mod)
    return mod


flow_profile = _load_module()


class TestFlowProfileResolution(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.repo = self.tmp / "demo-service"
        self.repo.mkdir()
        self.cfg_path = self.tmp / "feishu.json"
        # Isolate from host ~/.config/agent-flow/feishu.json unless explicitly tested
        self._env_patch = mock.patch.dict(
            os.environ, {"FLOW_CONFIG": str(self.tmp / "absent-feishu.json")}, clear=False
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def _write_json(self, path: Path, payload: object) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def test_global_only_backward_compat_fallback(self) -> None:
        global_adapters = {
            "test_dir_root": "~/.local/state/agent-flow/test",
            "review_loop_skill": "review-loop",
            "deploy_test_cmd": "/usr/local/bin/deploy-test",
            "preflight_cmd": "/usr/local/bin/preflight",
            "qa_cases_skill": "$gen-test-case",
            "l1_skill": "$l1-integration",
            "l2_skill": "$l2-verify",
        }
        self._write_json(self.cfg_path, {"schema_version": 1, "adapters": global_adapters})

        result = flow_profile.resolve_profile(repo=self.repo, config_path=str(self.cfg_path))
        self.assertEqual(result["repo"], str(self.repo.resolve()))
        self.assertEqual(result["repo_name"], "demo-service")
        self.assertEqual(result["stack"], "default")
        self.assertIsNone(result["profile_doc"])
        self.assertEqual(result["worktree_strategy"], "ephemeral")
        self.assertIsNone(result["build_check"])
        self.assertEqual(result["test_paths"], [])
        self.assertEqual(result["human_gates"], [])
        self.assertEqual(result["delivery_exit"], "TESTING")
        self.assertEqual(result["adapters"], global_adapters)
        self.assertEqual(result["disabled_capabilities"], [])
        self.assertEqual(result["human_gate_capabilities"], [])
        self.assertEqual(
            result["sources"],
            [{"layer": "global_adapters", "path": str(self.cfg_path)}],
        )

    def test_repo_profiles_override_and_explicit_repo_name(self) -> None:
        self._write_json(
            self.cfg_path,
            {
                "adapters": {
                    "deploy_test_cmd": "/usr/local/bin/deploy-test",
                    "l1_skill": "$java-l1",
                    "l2_skill": "$java-l2",
                    "qa_cases_skill": "$gen-test-case",
                },
                "repo_profiles": {
                    "custom-game-srv": {
                        "stack": "go-game-server",
                        "profile_doc": "game-server.md",
                        "worktree_strategy": "shared-build-cache",
                        "build_check": "go test -race ./...",
                        "test_paths": ["**/*_test.go"],
                        "delivery_exit": "VERIFIED",
                        "adapters": {
                            "l1_skill": "$go-bot-load",
                            "deploy_test_cmd": "none",
                        },
                    }
                },
            },
        )

        result = flow_profile.resolve_profile(
            repo=self.repo,
            repo_name="custom-game-srv",
            config_path=str(self.cfg_path),
        )
        self.assertEqual(result["repo_name"], "custom-game-srv")
        self.assertEqual(result["stack"], "go-game-server")
        self.assertEqual(result["profile_doc"], "game-server.md")
        self.assertEqual(result["worktree_strategy"], "shared-build-cache")
        self.assertEqual(result["build_check"], "go test -race ./...")
        self.assertEqual(result["test_paths"], ["**/*_test.go"])
        self.assertEqual(result["delivery_exit"], "VERIFIED")
        self.assertEqual(result["adapters"]["l1_skill"], "$go-bot-load")
        # Non-Java stack must NOT silently inherit Java-specific l2_skill from global adapters
        self.assertNotIn("l2_skill", result["adapters"])
        self.assertEqual(result["adapters"]["qa_cases_skill"], "$gen-test-case")
        self.assertIsNone(result["adapters"]["deploy_test_cmd"])
        self.assertEqual(result["disabled_capabilities"], ["deploy_test_cmd"])
        self.assertEqual(
            [s["layer"] for s in result["sources"]],
            ["global_adapters", "repo_profile"],
        )

    def test_legacy_java_repo_auto_detects_profile_and_non_java_blocks_leakage(self) -> None:
        global_java_adapters = {
            "test_dir_root": "/tmp/test-root",
            "review_loop_skill": "review-loop",
            "qa_cases_skill": "$gen-test-case",
            "preflight_cmd": "/bin/java-preflight",
            "context_pack_cmd": "/bin/java-context-pack",
            "matrix_report_cmd": "/bin/java-matrix-report",
            "deploy_test_cmd": "/bin/java-deploy-test",
            "l1_skill": "$java-l1",
            "l2_skill": "$java-l2",
            "release_watch_skill": "java-watch",
        }
        self._write_json(self.cfg_path, {"schema_version": 1, "adapters": global_java_adapters})

        # 1) Legacy zero-config Java repo (pom.xml) -> deterministic java-microservice profile + full adapters
        java_repo = self.tmp / "legacy-java-svc"
        java_repo.mkdir()
        (java_repo / "pom.xml").write_text("<project/>", encoding="utf-8")
        java_res = flow_profile.resolve_profile(repo=java_repo, config_path=str(self.cfg_path))
        self.assertEqual(java_res["stack"], "java-microservice")
        self.assertEqual(java_res["profile_doc"], "java-microservice.md")
        self.assertEqual(java_res["test_paths"], ["src/test/**"])
        self.assertEqual(java_res["adapters"], global_java_adapters)

        # 2) Web repo over Java global feishu.json -> inherits ONLY cross-stack keys, zero Java leakage
        web_repo = self.tmp / "web-h5"
        web_repo.mkdir()
        self._write_json(
            web_repo / ".agent-flow.json",
            {
                "stack": "web",
                "profile_doc": "client-and-fullstack.md",
                "build_check": "pnpm build",
                "adapters": {
                    "l1_skill": "pnpm test --run",
                    "deploy_test_cmd": "./scripts/deploy-preview.sh",
                    "l2_skill": "pnpm exec playwright test",
                },
            },
        )
        web_res = flow_profile.resolve_profile(repo=web_repo, config_path=str(self.cfg_path))
        self.assertEqual(web_res["adapters"]["test_dir_root"], "/tmp/test-root")
        self.assertEqual(web_res["adapters"]["review_loop_skill"], "review-loop")
        self.assertEqual(web_res["adapters"]["qa_cases_skill"], "$gen-test-case")
        self.assertEqual(web_res["adapters"]["l1_skill"], "pnpm test --run")
        for leaked_key in ("preflight_cmd", "context_pack_cmd", "matrix_report_cmd", "release_watch_skill"):
            self.assertNotIn(leaked_key, web_res["adapters"])

        # 3) Explicit opt-in inherit_global_adapters=true preserves all global adapters
        opt_repo = self.tmp / "opt-in-svc"
        opt_repo.mkdir()
        self._write_json(
            opt_repo / ".agent-flow.json",
            {"stack": "go-game-server", "inherit_global_adapters": True},
        )
        opt_res = flow_profile.resolve_profile(repo=opt_repo, config_path=str(self.cfg_path))
        self.assertEqual(opt_res["adapters"]["preflight_cmd"], "/bin/java-preflight")

    def test_repo_agent_flow_json_highest_priority_and_reenable(self) -> None:
        self._write_json(
            self.cfg_path,
            {
                "adapters": {
                    "deploy_test_cmd": "/bin/global-deploy",
                    "l1_skill": "$global-l1",
                    "l2_skill": "$global-l2",
                },
                "repo_profiles": {
                    "demo-service": {
                        "stack": "cpp-game-server",
                        "worktree_strategy": "shared-build-cache",
                        "build_check": "cmake --build build",
                        "adapters": {
                            "l1_skill": "NONE",
                            "l2_skill": "$profile-l2",
                        },
                    }
                },
            },
        )
        repo_cfg = self.repo / ".agent-flow.json"
        self._write_json(
            repo_cfg,
            {
                "worktree_strategy": "serial",
                "profile_doc": "game-server.md",
                "test_paths": ["tests/**/*.cpp"],
                "adapters": {
                    "l1_skill": "$cpp-asan-ctest",
                    "deploy_test_cmd": None,
                },
            },
        )

        result = flow_profile.resolve_profile(repo=self.repo, config_path=str(self.cfg_path))
        self.assertEqual(result["stack"], "cpp-game-server")
        self.assertEqual(result["profile_doc"], "game-server.md")
        self.assertEqual(result["worktree_strategy"], "serial")
        self.assertEqual(result["build_check"], "cmake --build build")
        self.assertEqual(result["test_paths"], ["tests/**/*.cpp"])
        # Re-enabled in tier (a) over tier (b) "NONE"
        self.assertEqual(result["adapters"]["l1_skill"], "$cpp-asan-ctest")
        # Inherited from tier (b)
        self.assertEqual(result["adapters"]["l2_skill"], "$profile-l2")
        # Disabled via null in tier (a) over tier (c)
        self.assertIsNone(result["adapters"]["deploy_test_cmd"])
        self.assertEqual(result["disabled_capabilities"], ["deploy_test_cmd"])
        self.assertEqual(
            [s["layer"] for s in result["sources"]],
            ["global_adapters", "repo_profile", "repo_file"],
        )

    def test_none_disables_inherited_adapters_case_insensitive(self) -> None:
        self._write_json(
            self.cfg_path,
            {
                "adapters": {
                    "deploy_test_cmd": "/bin/deploy",
                    "preflight_cmd": "/bin/preflight",
                    "l1_skill": "$l1",
                    "l2_skill": "$l2",
                }
            },
        )
        self._write_json(
            self.repo / ".agent-flow.json",
            {
                "delivery_exit": "VERIFIED",
                "adapters": {
                    "deploy_test_cmd": "None",
                    "preflight_cmd": "  NONE  ",
                    "l2_skill": None,
                },
            },
        )

        result = flow_profile.resolve_profile(repo=self.repo, config_path=str(self.cfg_path))
        self.assertEqual(result["delivery_exit"], "VERIFIED")
        self.assertIsNone(result["adapters"]["deploy_test_cmd"])
        self.assertIsNone(result["adapters"]["preflight_cmd"])
        self.assertIsNone(result["adapters"]["l2_skill"])
        self.assertEqual(result["adapters"]["l1_skill"], "$l1")
        self.assertEqual(
            result["disabled_capabilities"],
            ["deploy_test_cmd", "l2_skill", "preflight_cmd"],
        )

    def test_human_gate_string_and_object_modes(self) -> None:
        self._write_json(
            self.cfg_path,
            {"adapters": {"l2_skill": "$global-l2", "deploy_test_cmd": "/bin/deploy"}},
        )
        self._write_json(
            self.repo / ".agent-flow.json",
            {
                "stack": "mobile-client",
                "profile_doc": "client-and-fullstack.md",
                "human_gates": ["device_qa", "release_signoff"],
                "adapters": {
                    "l2_skill": "Human_Gate",
                    "deploy_test_cmd": {
                        "mode": "HUMAN_GATE",
                        "gate": "device_qa",
                        "checklist": ["60fps", "no-crash"],
                    },
                },
            },
        )

        result = flow_profile.resolve_profile(repo=self.repo, config_path=str(self.cfg_path))
        self.assertEqual(result["human_gates"], ["device_qa", "release_signoff"])
        self.assertEqual(result["adapters"]["l2_skill"], {"mode": "human_gate"})
        self.assertEqual(
            result["adapters"]["deploy_test_cmd"],
            {"mode": "human_gate", "gate": "device_qa", "checklist": ["60fps", "no-crash"]},
        )
        self.assertEqual(result["human_gate_capabilities"], ["deploy_test_cmd", "l2_skill"])
        self.assertEqual(result["disabled_capabilities"], [])

        # Higher tier overriding human_gate back to a concrete skill removes it from human_gate_capabilities
        self._write_json(
            self.cfg_path,
            {"repo_profiles": {"demo-service": {"adapters": {"l2_skill": "human_gate"}}}},
        )
        self._write_json(self.repo / ".agent-flow.json", {"adapters": {"l2_skill": "$automated-l2"}})
        res_override = flow_profile.resolve_profile(repo=self.repo, config_path=str(self.cfg_path))
        self.assertEqual(res_override["adapters"]["l2_skill"], "$automated-l2")
        self.assertEqual(res_override["human_gate_capabilities"], [])

    def test_no_config_anywhere_returns_pure_defaults(self) -> None:
        result = flow_profile.resolve_profile(repo=self.repo)
        self.assertEqual(result["stack"], "default")
        self.assertIsNone(result["profile_doc"])
        self.assertEqual(result["worktree_strategy"], "ephemeral")
        self.assertEqual(result["delivery_exit"], "TESTING")
        self.assertEqual(result["adapters"], {})
        self.assertEqual(result["disabled_capabilities"], [])
        self.assertEqual(result["human_gate_capabilities"], [])
        self.assertEqual(result["sources"], [])

    def test_worktree_strategy_validation(self) -> None:
        for strategy in ("ephemeral", "shared-build-cache", "serial"):
            self._write_json(self.repo / ".agent-flow.json", {"worktree_strategy": strategy})
            res = flow_profile.resolve_profile(repo=self.repo, config_path=None)
            self.assertEqual(res["worktree_strategy"], strategy)

        self._write_json(self.repo / ".agent-flow.json", {"worktree_strategy": "unsupported-mode"})
        with self.assertRaises(flow_profile.ProfileError):
            flow_profile.resolve_profile(repo=self.repo, config_path=None)

    def test_env_flow_config_and_fallback_paths(self) -> None:
        self._write_json(self.cfg_path, {"adapters": {"qa_cases_skill": "$env-qa"}})
        with mock.patch.dict(os.environ, {"FLOW_CONFIG": str(self.cfg_path)}, clear=False):
            res = flow_profile.resolve_profile(repo=self.repo)
        self.assertEqual(res["adapters"], {"qa_cases_skill": "$env-qa"})

        # Legacy fallback ~/.config/agent-req/feishu.json when ~/.config/agent-flow/feishu.json absent
        fake_home = self.tmp / "fake-home"
        legacy_cfg = fake_home / ".config/agent-req/feishu.json"
        self._write_json(legacy_cfg, {"adapters": {"qa_cases_skill": "$legacy-qa"}})
        with mock.patch.dict(os.environ, {"FLOW_CONFIG": ""}, clear=False), \
             mock.patch.object(Path, "home", return_value=fake_home):
            res_legacy = flow_profile.resolve_profile(repo=self.repo)
        self.assertEqual(res_legacy["adapters"], {"qa_cases_skill": "$legacy-qa"})
        self.assertEqual(
            res_legacy["sources"],
            [{"layer": "global_adapters", "path": str(legacy_cfg)}],
        )

    def test_invalid_json_and_schema_errors_fail_closed(self) -> None:
        # 1) Invalid JSON in .agent-flow.json
        (self.repo / ".agent-flow.json").write_text("{broken json", encoding="utf-8")
        with self.assertRaises(flow_profile.ProfileError):
            flow_profile.resolve_profile(repo=self.repo)

        # 2) Invalid JSON in feishu.json
        (self.repo / ".agent-flow.json").unlink()
        self.cfg_path.write_text("[1, 2, 3]", encoding="utf-8")
        with self.assertRaises(flow_profile.ProfileError):
            flow_profile.resolve_profile(repo=self.repo, config_path=str(self.cfg_path))

        # 3) Missing explicit --config
        with self.assertRaises(flow_profile.ProfileError):
            flow_profile.resolve_profile(repo=self.repo, config_path=str(self.tmp / "missing.json"))

        # 4) Invalid delivery_exit / path traversal profile_doc / bad adapters type
        self._write_json(self.repo / ".agent-flow.json", {"delivery_exit": "PROD"})
        with self.assertRaises(flow_profile.ProfileError):
            flow_profile.resolve_profile(repo=self.repo)

        self._write_json(self.repo / ".agent-flow.json", {"profile_doc": "../secret.md"})
        with self.assertRaises(flow_profile.ProfileError):
            flow_profile.resolve_profile(repo=self.repo)

        self._write_json(self.repo / ".agent-flow.json", {"adapters": ["not-a-dict"]})
        with self.assertRaises(flow_profile.ProfileError):
            flow_profile.resolve_profile(repo=self.repo)

        # 5) Nonexistent repo directory -> fail-closed
        with self.assertRaises(flow_profile.ProfileError):
            flow_profile.resolve_profile(repo=self.tmp / "does-not-exist-repo")

        # 6) Unknown top-level typo key (e.g. 'adapter' instead of 'adapters') -> fail-closed
        self._write_json(self.repo / ".agent-flow.json", {"adapter": {"deploy_test_cmd": "none"}})
        with self.assertRaises(flow_profile.ProfileError):
            flow_profile.resolve_profile(repo=self.repo)

        # 7) Nonexistent profile_doc file -> fail-closed
        self._write_json(self.repo / ".agent-flow.json", {"profile_doc": "no-such-stack.md"})
        with self.assertRaises(flow_profile.ProfileError):
            flow_profile.resolve_profile(repo=self.repo)


class TestFlowProfileCLI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.repo = self.tmp / "web-client"
        self.repo.mkdir()
        self.cfg_path = self.tmp / "feishu.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_script_is_executable_and_runs_directly(self) -> None:
        mode = SCRIPT_PATH.stat().st_mode
        self.assertTrue(bool(mode & stat.S_IXUSR), "flow_profile.py must be executable")
        proc = subprocess.run(
            [str(SCRIPT_PATH), "resolve", "--repo", str(self.repo), "--json"],
            capture_output=True,
            text=True,
            env={**os.environ, "FLOW_CONFIG": str(self.tmp / "nonexistent.json")},
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["repo_name"], "web-client")
        self.assertEqual(data["worktree_strategy"], "ephemeral")

    def test_cli_json_and_human_output(self) -> None:
        self.cfg_path.write_text(
            json.dumps({"adapters": {"l1_skill": "$l1", "deploy_test_cmd": "/bin/deploy"}}),
            encoding="utf-8",
        )
        (self.repo / ".agent-flow.json").write_text(
            json.dumps({
                "stack": "web-h5",
                "profile_doc": "client-and-fullstack.md",
                "build_check": "npm run build",
                "adapters": {"deploy_test_cmd": "none", "l2_skill": "human_gate"},
            }),
            encoding="utf-8",
        )

        # --json mode
        proc_json = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "resolve", "--repo", str(self.repo), "--config", str(self.cfg_path), "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_json.returncode, 0, msg=proc_json.stderr)
        data = json.loads(proc_json.stdout)
        self.assertEqual(data["stack"], "web-h5")
        self.assertEqual(data["disabled_capabilities"], ["deploy_test_cmd"])
        self.assertEqual(data["human_gate_capabilities"], ["l2_skill"])
        self.assertEqual(data["adapters"]["l2_skill"], {"mode": "human_gate"})

        # human-readable mode (key=value + json summary)
        proc_human = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "resolve", "--repo", str(self.repo), "--config", str(self.cfg_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_human.returncode, 0, msg=proc_human.stderr)
        self.assertIn("stack=web-h5", proc_human.stdout)
        self.assertIn("disabled_capabilities=deploy_test_cmd", proc_human.stdout)
        self.assertIn("human_gate_capabilities=l2_skill", proc_human.stdout)
        json_line = [ln for ln in proc_human.stdout.splitlines() if ln.startswith("json=")]
        self.assertEqual(len(json_line), 1)
        self.assertEqual(json.loads(json_line[0][5:]), data)

    def test_cli_invalid_json_exits_nonzero(self) -> None:
        (self.repo / ".agent-flow.json").write_text("{not valid json", encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "resolve", "--repo", str(self.repo), "--json"],
            capture_output=True,
            text=True,
            env={**os.environ, "FLOW_CONFIG": str(self.tmp / "nonexistent.json")},
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("error:", proc.stderr)
        self.assertEqual(proc.stdout.strip(), "")


if __name__ == "__main__":
    unittest.main()
