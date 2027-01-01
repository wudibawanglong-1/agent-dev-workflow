from __future__ import annotations

import concurrent.futures
import fcntl
import os
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKTREE_SH = REPO_ROOT / "skills/workflow/orchestrator/scripts/worktree.sh"


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        text=True,
        capture_output=True,
        check=check,
    )


def _wt(*args: str, env: dict[str, str] | None = None, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    merged = os.environ.copy()
    if env:
        merged.update(env)
    return subprocess.run(
        ["bash", str(WORKTREE_SH), *args],
        text=True,
        capture_output=True,
        env=merged,
        timeout=timeout,
    )


def _parse_kv(output: str) -> dict[str, str]:
    res: dict[str, str] = {}
    for ln in output.splitlines():
        if "=" in ln:
            k, v = ln.split("=", 1)
            res[k.strip()] = v.strip()
    return res


def _init_repo(base: Path) -> Path:
    repo = base / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "master")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Tester")
    (repo / "app.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")
    _git(repo, "checkout", "-b", "feat/work")
    return repo


class TestWorktreeHardening(unittest.TestCase):
    def _cleanup_wt(self, repo: Path, wt_dir: str) -> None:
        if wt_dir and Path(wt_dir).exists():
            _wt("remove", "--repo", str(repo), "--worktree", wt_dir, "--force")

    def test_remove_refuses_dirty_or_unlanded_without_force_and_allows_clean_landed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-wt-rm-") as td:
            repo = _init_repo(Path(td))
            c = _wt("create", "--repo", str(repo), "--name", "rmcheck")
            self.assertEqual(c.returncode, 0, c.stderr)
            kv = _parse_kv(c.stdout)
            wt_dir = kv["worktree_dir"]
            wt_branch = kv["worktree_branch"]
            try:
                # 1. Dirty untracked file -> non-force remove must refuse
                (Path(wt_dir) / "unsaved.txt").write_text("important\n", encoding="utf-8")
                r_dirty = _wt("remove", "--repo", str(repo), "--worktree", wt_dir)
                self.assertEqual(r_dirty.returncode, 2)
                self.assertTrue(Path(wt_dir).exists())
                self.assertTrue((Path(wt_dir) / "unsaved.txt").exists())

                # 2. Committed but unlanded -> non-force remove must refuse
                _git(Path(wt_dir), "add", "-A")
                _git(Path(wt_dir), "commit", "-m", "unlanded work")
                r_unlanded = _wt("remove", "--repo", str(repo), "--worktree", wt_dir)
                self.assertEqual(r_unlanded.returncode, 2)
                self.assertTrue(Path(wt_dir).exists())

                # 3. Land with --keep-on-success -> clean & landed -> non-force remove succeeds
                land = _wt("land", "--repo", str(repo), "--worktree", wt_dir, "--keep-on-success")
                self.assertEqual(land.returncode, 0, land.stderr + land.stdout)
                r_ok = _wt("remove", "--repo", str(repo), "--worktree", wt_dir)
                self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
                self.assertFalse(Path(wt_dir).exists())
                br_check = _git(repo, "rev-parse", "--verify", f"refs/heads/{wt_branch}", check=False)
                self.assertNotEqual(br_check.returncode, 0)

                # 4. --force removes dirty/unlanded worktree explicitly
                c2 = _wt("create", "--repo", str(repo), "--name", "rmforce")
                wt2 = _parse_kv(c2.stdout)["worktree_dir"]
                (Path(wt2) / "scratch.txt").write_text("discard me\n", encoding="utf-8")
                r_force = _wt("remove", "--repo", str(repo), "--worktree", wt2, "--force")
                self.assertEqual(r_force.returncode, 0, r_force.stderr)
                self.assertFalse(Path(wt2).exists())
            finally:
                self._cleanup_wt(repo, wt_dir)

    def test_land_preserves_worktree_when_drifted_after_capture(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-wt-drift-") as td:
            repo = _init_repo(Path(td))
            c = _wt("create", "--repo", str(repo), "--name", "drift")
            self.assertEqual(c.returncode, 0, c.stderr)
            wt_dir = _parse_kv(c.stdout)["worktree_dir"]
            try:
                (Path(wt_dir) / "batch.txt").write_text("v1\n", encoding="utf-8")
                _git(Path(wt_dir), "add", "-A")
                _git(Path(wt_dir), "commit", "-m", "batch commit")

                # Simulate a lingering executor writing to wt_dir during cherry-pick via repo-local post-commit hook
                _git(repo, "config", "core.hooksPath", str(repo / ".git/hooks"))
                hook_path = repo / ".git/hooks/post-commit"
                hook_path.write_text(
                    "#!/usr/bin/env bash\n"
                    f'echo "late write" > "{wt_dir}/late_writer.txt"\n',
                    encoding="utf-8",
                )
                hook_path.chmod(hook_path.stat().st_mode | stat.S_IXUSR)

                land = _wt("land", "--repo", str(repo), "--worktree", wt_dir)
                self.assertEqual(land.returncode, 0, land.stderr + land.stdout)
                lkv = _parse_kv(land.stdout)
                self.assertEqual(lkv.get("landed"), "ok")
                self.assertEqual(lkv.get("cleaned"), "0")
                self.assertTrue(Path(wt_dir).exists(), "drifted worktree must be preserved")
                self.assertTrue((Path(wt_dir) / "late_writer.txt").exists())
            finally:
                self._cleanup_wt(repo, wt_dir)

    def test_land_revalidates_target_branch_after_acquiring_flock(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-wt-lock-branch-") as td:
            repo = _init_repo(Path(td))
            c = _wt("create", "--repo", str(repo), "--name", "lockbr")
            self.assertEqual(c.returncode, 0, c.stderr)
            wt_dir = _parse_kv(c.stdout)["worktree_dir"]
            try:
                (Path(wt_dir) / "x.txt").write_text("change\n", encoding="utf-8")
                _git(Path(wt_dir), "add", "-A")
                _git(Path(wt_dir), "commit", "-m", "x change")

                lock_file = repo / ".git/orch-land.flock"
                lk_fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o644)
                fcntl.flock(lk_fd, fcntl.LOCK_EX)
                try:
                    # Start land while repo is on feat/work, but lock is held
                    proc = subprocess.Popen(
                        ["bash", str(WORKTREE_SH), "land", "--repo", str(repo), "--worktree", wt_dir],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        env={**os.environ, "ORCH_LAND_LOCK_WAIT": "10"},
                    )
                    time.sleep(0.4)
                    # Switch main repo to protected master while land waits on lock
                    _git(repo, "checkout", "master")
                finally:
                    fcntl.flock(lk_fd, fcntl.LOCK_UN)
                    os.close(lk_fd)

                out, err = proc.communicate(timeout=15)
                self.assertEqual(proc.returncode, 2, f"must refuse landing onto master after lock: {out}\n{err}")
                self.assertIn("master", err)
                # Ensure master was NOT modified
                self.assertFalse((repo / "x.txt").exists())
            finally:
                self._cleanup_wt(repo, wt_dir)

    def test_flock_prevents_stealing_live_lock_and_serializes_concurrent_lands(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-wt-flock-") as td:
            repo = _init_repo(Path(td))
            c1 = _wt("create", "--repo", str(repo), "--name", "par1")
            c2 = _wt("create", "--repo", str(repo), "--name", "par2")
            wt1 = _parse_kv(c1.stdout)["worktree_dir"]
            wt2 = _parse_kv(c2.stdout)["worktree_dir"]
            try:
                (Path(wt1) / "f1.txt").write_text("one\n", encoding="utf-8")
                _git(Path(wt1), "add", "-A")
                _git(Path(wt1), "commit", "-m", "add f1")

                (Path(wt2) / "f2.txt").write_text("two\n", encoding="utf-8")
                _git(Path(wt2), "add", "-A")
                _git(Path(wt2), "commit", "-m", "add f2")

                # Verify live flock cannot be stolen and times out with exit 4
                lock_file = repo / ".git/orch-land.flock"
                lk_fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o644)
                fcntl.flock(lk_fd, fcntl.LOCK_EX)
                try:
                    t_res = _wt(
                        "land",
                        "--repo",
                        str(repo),
                        "--worktree",
                        wt1,
                        env={"ORCH_LAND_LOCK_WAIT": "1"},
                    )
                    self.assertEqual(t_res.returncode, 4)
                    self.assertIn("Timed out", t_res.stderr)
                finally:
                    fcntl.flock(lk_fd, fcntl.LOCK_UN)
                    os.close(lk_fd)

                # Now launch both lands concurrently; both must serialize and succeed
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                    f1 = pool.submit(_wt, "land", "--repo", str(repo), "--worktree", wt1)
                    f2 = pool.submit(_wt, "land", "--repo", str(repo), "--worktree", wt2)
                    r1, r2 = f1.result(), f2.result()

                self.assertEqual(r1.returncode, 0, r1.stderr + r1.stdout)
                self.assertEqual(r2.returncode, 0, r2.stderr + r2.stdout)
                self.assertTrue((repo / "f1.txt").exists())
                self.assertTrue((repo / "f2.txt").exists())
            finally:
                self._cleanup_wt(repo, wt1)
                self._cleanup_wt(repo, wt2)

    def test_land_refuses_non_ancestor_base_sha_and_allows_after_rebase_and_set_base(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-wt-ancestry-") as td:
            repo = _init_repo(Path(td))
            # Create an unrelated branch with a commit NOT in feat/work
            _git(repo, "checkout", "-b", "other-branch")
            (repo / "unrelated.txt").write_text("do not drag\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "unrelated commit")
            other_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

            _git(repo, "checkout", "feat/work")
            c = _wt("create", "--repo", str(repo), "--name", "badbase", "--base", other_sha)
            self.assertEqual(c.returncode, 0, c.stderr)
            wt_dir = _parse_kv(c.stdout)["worktree_dir"]
            try:
                (Path(wt_dir) / "mine.txt").write_text("my change\n", encoding="utf-8")
                _git(Path(wt_dir), "add", "-A")
                _git(Path(wt_dir), "commit", "-m", "my batch commit")

                # Normal land must refuse
                r_bad = _wt("land", "--repo", str(repo), "--worktree", wt_dir)
                self.assertEqual(r_bad.returncode, 2)
                self.assertIn("not an ancestor", r_bad.stderr)
                self.assertFalse((repo / "unrelated.txt").exists())

                # --squash must ALSO refuse
                r_sq = _wt("land", "--repo", str(repo), "--worktree", wt_dir, "--squash", "--message", "sq")
                self.assertEqual(r_sq.returncode, 2)
                self.assertIn("not an ancestor", r_sq.stderr)
                self.assertFalse((repo / "unrelated.txt").exists())

                # Rebase ONLY our commit onto feat/work, update base via set-base, then land succeeds cleanly
                _git(Path(wt_dir), "rebase", "--onto", "feat/work", other_sha)
                sb = _wt("set-base", "--worktree", wt_dir, "--base", "feat/work")
                self.assertEqual(sb.returncode, 0, sb.stderr)
                r_ok = _wt("land", "--repo", str(repo), "--worktree", wt_dir)
                self.assertEqual(r_ok.returncode, 0, r_ok.stderr + r_ok.stdout)
                self.assertTrue((repo / "mine.txt").exists())
                self.assertFalse((repo / "unrelated.txt").exists())
            finally:
                self._cleanup_wt(repo, wt_dir)

    def test_land_refuses_missing_meta_base_until_set_base(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-wt-nometa-") as td:
            repo = _init_repo(Path(td))
            c = _wt("create", "--repo", str(repo), "--name", "nometa")
            self.assertEqual(c.returncode, 0, c.stderr)
            kv = _parse_kv(c.stdout)
            wt_dir = kv["worktree_dir"]
            wt_branch = kv["worktree_branch"]
            meta_file = Path("/tmp/agent-wt/.meta") / (wt_branch.replace("/", "_") + ".json")
            try:
                (Path(wt_dir) / "m.txt").write_text("hello\n", encoding="utf-8")
                _git(Path(wt_dir), "add", "-A")
                _git(Path(wt_dir), "commit", "-m", "m change")

                # Remove batch metadata -> land and --squash must BOTH refuse
                meta_file.unlink()
                r_no = _wt("land", "--repo", str(repo), "--worktree", wt_dir)
                self.assertEqual(r_no.returncode, 2)
                self.assertIn("missing recorded base_sha", r_no.stderr)

                r_sq = _wt("land", "--repo", str(repo), "--worktree", wt_dir, "--squash", "--message", "sq")
                self.assertEqual(r_sq.returncode, 2)
                self.assertIn("missing recorded base_sha", r_sq.stderr)

                # Explicit set-base restores metadata -> land succeeds
                sb = _wt("set-base", "--worktree", wt_dir, "--base", "feat/work")
                self.assertEqual(sb.returncode, 0, sb.stderr)
                r_ok = _wt("land", "--repo", str(repo), "--worktree", wt_dir)
                self.assertEqual(r_ok.returncode, 0, r_ok.stderr + r_ok.stdout)
                self.assertTrue((repo / "m.txt").exists())
            finally:
                self._cleanup_wt(repo, wt_dir)

    def test_failed_land_rollback_preserves_external_commit_on_target_branch(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-wt-extcommit-") as td:
            repo = _init_repo(Path(td))
            c = _wt("create", "--repo", str(repo), "--name", "extrb")
            self.assertEqual(c.returncode, 0, c.stderr)
            wt_dir = _parse_kv(c.stdout)["worktree_dir"]
            try:
                # Commit 1 succeeds cleanly, Commit 2 will conflict on app.txt
                (Path(wt_dir) / "ok1.txt").write_text("c1\n", encoding="utf-8")
                _git(Path(wt_dir), "add", "-A")
                _git(Path(wt_dir), "commit", "-m", "batch c1")

                (Path(wt_dir) / "app.txt").write_text("wt-side\n", encoding="utf-8")
                _git(Path(wt_dir), "add", "-A")
                _git(Path(wt_dir), "commit", "-m", "batch c2 conflict")

                # Advance main repo app.txt so batch c2 conflicts
                (repo / "app.txt").write_text("main-side\n", encoding="utf-8")
                _git(repo, "add", "-A")
                _git(repo, "commit", "-m", "main diverge")

                # Inject an external commit during cherry-pick via repo-local post-commit hook
                # (runs after c1 is picked, right before c2 conflicts!)
                _git(repo, "config", "core.hooksPath", str(repo / ".git/hooks"))
                sentinel = repo / ".ext_hook_ran"
                hook_path = repo / ".git/hooks/post-commit"
                hook_path.write_text(
                    "#!/usr/bin/env bash\n"
                    f'if [ ! -f "{sentinel}" ]; then\n'
                    f'  touch "{sentinel}"\n'
                    f'  echo "external" > "{repo}/external_work.txt"\n'
                    f'  git -C "{repo}" add external_work.txt\n'
                    f'  git -C "{repo}" commit --no-verify -m "external concurrent commit"\n'
                    "fi\n",
                    encoding="utf-8",
                )
                hook_path.chmod(hook_path.stat().st_mode | stat.S_IXUSR)

                res = _wt("land", "--repo", str(repo), "--worktree", wt_dir)
                self.assertEqual(res.returncode, 4, res.stdout + res.stderr)
                self.assertIn("external_head_drift_during_rollback", res.stdout)
                # External commit must NOT have been wiped by git reset --hard!
                log_subjects = _git(repo, "log", "-n", "5", "--format=%s").stdout
                self.assertIn("external concurrent commit", log_subjects)
                # Clean up conflict state before teardown
                _git(repo, "cherry-pick", "--abort", check=False)
            finally:
                self._cleanup_wt(repo, wt_dir)

    def test_failed_land_rollback_patch_id_rejects_amended_commit_and_clean_conflict_aborts_to_orig_head(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-wt-patchid-") as td:
            repo = _init_repo(Path(td))
            c = _wt("create", "--repo", str(repo), "--name", "patchid")
            self.assertEqual(c.returncode, 0, c.stderr)
            wt_dir = _parse_kv(c.stdout)["worktree_dir"]
            try:
                (Path(wt_dir) / "ok1.txt").write_text("c1\n", encoding="utf-8")
                _git(Path(wt_dir), "add", "-A")
                _git(Path(wt_dir), "commit", "-m", "batch c1")

                (Path(wt_dir) / "app.txt").write_text("wt-side\n", encoding="utf-8")
                _git(Path(wt_dir), "add", "-A")
                _git(Path(wt_dir), "commit", "-m", "batch c2 conflict")

                (repo / "app.txt").write_text("main-side\n", encoding="utf-8")
                _git(repo, "add", "-A")
                _git(repo, "commit", "-m", "main diverge")
                orig_head = _git(repo, "rev-parse", "HEAD").stdout.strip()

                # 1. Clean multi-commit conflict (no external interference) -> exit 3 and HEAD restored to orig_head
                res_clean = _wt("land", "--repo", str(repo), "--worktree", wt_dir)
                self.assertEqual(res_clean.returncode, 3, res_clean.stdout + res_clean.stderr)
                self.assertEqual(_git(repo, "rev-parse", "HEAD").stdout.strip(), orig_head)

                # 2. Hook replaces c1 with an amended commit having IDENTICAL author/timestamp/message
                #    but a DIFFERENT tree/patch -> patch-id mismatch MUST refuse rollback and preserve state!
                _git(repo, "config", "core.hooksPath", str(repo / ".git/hooks"))
                sentinel = repo / ".amend_ran"
                hook_path = repo / ".git/hooks/post-commit"
                hook_path.write_text(
                    "#!/usr/bin/env bash\n"
                    "set -e\n"
                    f'if [ ! -f "{sentinel}" ]; then\n'
                    f'  touch "{sentinel}"\n'
                    f'  echo "extra_amended_data" >> "{repo}/ok1.txt"\n'
                    f'  git -C "{repo}" add ok1.txt\n'
                    f'  new_tree="$(git -C "{repo}" write-tree)"\n'
                    f'  parent_sha="$(git -C "{repo}" rev-parse HEAD^)"\n'
                    f'  msg="$(git -C "{repo}" show -s --format=%B HEAD)"\n'
                    f'  export GIT_AUTHOR_NAME="$(git -C "{repo}" show -s --format=%an HEAD)"\n'
                    f'  export GIT_AUTHOR_EMAIL="$(git -C "{repo}" show -s --format=%ae HEAD)"\n'
                    f'  export GIT_AUTHOR_DATE="$(git -C "{repo}" show -s --format=@%at HEAD)"\n'
                    f'  amended="$(printf "%s" "$msg" | git -C "{repo}" commit-tree "$new_tree" -p "$parent_sha")"\n'
                    f'  git -C "{repo}" update-ref refs/heads/feat/work "$amended"\n'
                    "fi\n",
                    encoding="utf-8",
                )
                hook_path.chmod(hook_path.stat().st_mode | stat.S_IXUSR)

                res_amend = _wt("land", "--repo", str(repo), "--worktree", wt_dir)
                self.assertEqual(res_amend.returncode, 4, res_amend.stdout + res_amend.stderr)
                self.assertIn("external_head_drift_during_rollback", res_amend.stdout)
                self.assertIn("extra_amended_data", (repo / "ok1.txt").read_text(encoding="utf-8"))
                _git(repo, "cherry-pick", "--abort", check=False)
            finally:
                self._cleanup_wt(repo, wt_dir)


if __name__ == "__main__":
    unittest.main()
