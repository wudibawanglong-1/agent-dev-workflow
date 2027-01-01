#!/usr/bin/env bash
set -euo pipefail

# Ephemeral Git Worktree Lifecycle Manager (Option 3.B)
# Fixed canonical base /tmp/agent-wt so metadata never drifts across differing TMPDIR values.
# Guarantees:
# - `remove` verifies wt/* branch ownership and repo registration BEFORE removing.
# - `prune` uses `git cherry` (cherry-pick aware) and only deletes landed orphan wt/* branches unless --force is given.
# - `land` acquires an atomic git lock, checks --untracked-files=all, surfaces staged untracked files,
#   guards against unintended multi-commit landings (with optional --squash), supports --expect-head,
#   checks rev-list exit status explicitly, distinguishes real conflicts (exit 3) from errors (exit 4),
#   and never auto-deletes worktree if push fails.

WT_BASE="/tmp/agent-wt"
META_DIR="${WT_BASE}/.meta"
ORIG_ARGS=("$@")

usage() {
  cat <<'EOF'
Usage: worktree.sh <command> [options]

Commands:
  create    --repo <dir> --name <batch> [--base <ref>]
            Create an isolated ephemeral worktree & wt/<batch>-* branch.

  status    --worktree <wt_dir>
            Show branch, commits ahead of base, git status, and diff stat.

  set-base  --worktree <wt_dir> --base <ref>
            Explicitly update recorded batch base_sha metadata after a legitimate rebase.

  land      --repo <dir> --worktree <wt_dir> --message "<commit msg>"
            [--expect-head <sha>] [--squash] [--push] [--allow-main] [--allow-untracked] [--keep-on-success]
            Commit uncommitted worktree changes (if any), serialize via kernel flock,
            re-verify target branch/SHA and batch base ancestry under lock, cherry-pick
            onto main repo's current branch, optionally push, and safely remove the
            ephemeral worktree & branch on clean success (preserving it if dirty/drifted).
            --squash folds all commits in target_branch..HEAD plus working tree changes into a single
            commit using --message (cannot be combined with --expect-head).
            --allow-untracked exempts untracked main-repo files from the clean check
            (cherry-pick still refuses if it would overwrite one, exiting 4).
            Prints "Warning: batch base ... behind ..." when the batch was cut from an
            older ancestor tip than the target branch; refuses if base is not an ancestor.
            Exit codes: 0=ok/noop, 2=usage/guardrail, 3=merge conflict (aborted safely), 4=other git/push error.

  remove    --repo <dir> --worktree <wt_dir> [--force]
            Safely remove an orchestrator-owned wt/* worktree and delete its wt/* branch.
            Refuses when the worktree has uncommitted/untracked changes or unlanded commits
            unless --force is explicitly provided.

  list      --repo <dir>
            List active ephemeral wt/* worktrees for the repo.

  prune     --repo <dir> [--force]
            Prune stale git worktree metadata and already-landed orphan wt/* branches
            (patch-equivalent via `git cherry`, compatible with cherry-pick; unmerged wt/* branches
            are preserved unless --force is passed).
EOF
}

require_arg() {
  if [[ "$2" -lt 2 ]]; then
    echo "Missing value for option: $1" >&2
    exit 2
  fi
}

realpath_py() {
  python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$1"
}

sanitize_name() {
  printf '%s' "$1" | tr -cs 'A-Za-z0-9._-' '-' | sed 's/^-*//; s/-*$//' | cut -c1-48
}

branch_meta_file() {
  local safe_branch
  safe_branch="$(printf '%s' "$1" | tr '/' '__')"
  printf '%s/%s.json' "$META_DIR" "$safe_branch"
}

is_registered_worktree() {
  local repo_root="$1"
  local target_real="$2"
  git -C "$repo_root" worktree list --porcelain | python3 -c '
import os, sys
target = os.path.realpath(sys.argv[1])
found = False
for line in sys.stdin:
    if line.startswith("worktree "):
        p = os.path.realpath(line[len("worktree "):].strip())
        if p == target:
            found = True
            break
sys.exit(0 if found else 1)
' "$target_real"
}

is_branch_landed() {
  local repo_root="$1"
  local br="$2"
  local cherry_out
  if ! cherry_out="$(git -C "$repo_root" cherry HEAD "$br" 2>/dev/null)"; then
    return 1
  fi
  if printf '%s\n' "$cherry_out" | grep -q '^+ '; then
    return 1
  fi
  return 0
}

safe_cleanup_worktree() {
  local repo_root_real="$1"
  local wt_dir_real="$2"
  local wt_branch="$3"
  local expected_wt_head="$4"
  local meta_file="$5"

  local cur_wt_branch cur_wt_head cur_wt_dirty
  cur_wt_branch="$(git -C "$wt_dir_real" symbolic-ref --short HEAD 2>/dev/null || true)"
  cur_wt_head="$(git -C "$wt_dir_real" rev-parse HEAD 2>/dev/null || true)"
  cur_wt_dirty="$(git -C "$wt_dir_real" status --porcelain --untracked-files=all 2>/dev/null || true)"

  if [[ "$cur_wt_branch" != "$wt_branch" || "$cur_wt_head" != "$expected_wt_head" || -n "$cur_wt_dirty" ]]; then
    echo "Warning: worktree drifted after landing (expected ${wt_branch}@${expected_wt_head}, found ${cur_wt_branch:-detached}@${cur_wt_head:-unknown}, dirty=$([[ -n "$cur_wt_dirty" ]] && echo yes || echo no)); preserving worktree: $wt_dir_real" >&2
    return 1
  fi

  if ! git -C "$repo_root_real" worktree remove "$wt_dir_real" >/dev/null 2>&1; then
    echo "Warning: non-force worktree remove failed (possible concurrent writes); preserving worktree: $wt_dir_real" >&2
    return 1
  fi

  if ! git -C "$repo_root_real" update-ref -d "refs/heads/$wt_branch" "$expected_wt_head" 2>/dev/null; then
    echo "Warning: branch $wt_branch moved from $expected_wt_head during cleanup; preserving branch ref." >&2
    return 1
  fi

  rm -f "$meta_file"
  return 0
}

cmd="${1:-}"
if [[ -z "$cmd" || "$cmd" == "-h" || "$cmd" == "--help" ]]; then
  usage
  exit 0
fi
shift

case "$cmd" in
  create)
    repo_dir="$(pwd)"
    batch_name=""
    base_ref="HEAD"
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --repo) require_arg "$1" "$#"; repo_dir="$2"; shift 2 ;;
        --name) require_arg "$1" "$#"; batch_name="$2"; shift 2 ;;
        --base) require_arg "$1" "$#"; base_ref="$2"; shift 2 ;;
        *) echo "Unknown option for create: $1" >&2; exit 2 ;;
      esac
    done
    if [[ -z "$batch_name" ]]; then
      echo "--name is required for create" >&2
      exit 2
    fi

    repo_root="$(git -C "$repo_dir" rev-parse --show-toplevel)"
    repo_name="$(basename "$repo_root")"
    base_sha="$(git -C "$repo_root" rev-parse --verify "${base_ref}^{commit}")"
    safe_batch="$(sanitize_name "$batch_name")"
    stamp="$(date +%Y%m%d%H%M%S)"
    rand_hex="$(python3 -c 'import secrets; print(secrets.token_hex(2))')"

    wt_branch="wt/${safe_batch}-${stamp}-${rand_hex}"
    mkdir -p "$WT_BASE" "$META_DIR"
    wt_dir="${WT_BASE}/${repo_name}-${safe_batch}-${rand_hex}"

    git -C "$repo_root" worktree add -q -b "$wt_branch" "$wt_dir" "$base_sha"
    wt_dir_real="$(realpath_py "$wt_dir")"

    meta_file="$(branch_meta_file "$wt_branch")"
    python3 - "$meta_file" "$repo_root" "$wt_dir_real" "$wt_branch" "$base_sha" <<'PY'
import json, sys, time
from pathlib import Path
data = {
    "repo_root": sys.argv[2],
    "worktree_dir": sys.argv[3],
    "worktree_branch": sys.argv[4],
    "base_sha": sys.argv[5],
    "created_at": int(time.time()),
}
Path(sys.argv[1]).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
PY

    printf 'repo_root=%s\nbase_sha=%s\nworktree_dir=%s\nworktree_branch=%s\n' \
      "$repo_root" "$base_sha" "$wt_dir_real" "$wt_branch"
    ;;

  status)
    wt_dir=""
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --worktree) require_arg "$1" "$#"; wt_dir="$2"; shift 2 ;;
        *) echo "Unknown option for status: $1" >&2; exit 2 ;;
      esac
    done
    if [[ -z "$wt_dir" || ! -d "$wt_dir" ]]; then
      echo "Valid --worktree directory is required" >&2
      exit 2
    fi
    wt_dir_real="$(realpath_py "$wt_dir")"
    wt_branch="$(git -C "$wt_dir_real" symbolic-ref --short HEAD 2>/dev/null || echo detached)"
    meta_file="$(branch_meta_file "$wt_branch")"
    base_sha=""
    if [[ -f "$meta_file" ]]; then
      base_sha="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("base_sha",""))' "$meta_file")"
    fi
    printf 'worktree_dir=%s\nworktree_branch=%s\nbase_sha=%s\nhead_sha=%s\n' \
      "$wt_dir_real" "$wt_branch" "$base_sha" "$(git -C "$wt_dir_real" rev-parse HEAD)"
    if [[ -n "$base_sha" ]]; then
      echo "--- commits ---"
      git -C "$wt_dir_real" log --oneline "${base_sha}..HEAD" || true
    fi
    echo "--- status ---"
    git -C "$wt_dir_real" status --short --untracked-files=all
    echo "--- diff stat ---"
    if [[ -n "$base_sha" ]]; then
      git -C "$wt_dir_real" diff --stat "$base_sha"
    else
      git -C "$wt_dir_real" diff --stat
    fi
    ;;

  set-base)
    wt_dir=""
    new_base_ref=""
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --worktree) require_arg "$1" "$#"; wt_dir="$2"; shift 2 ;;
        --base) require_arg "$1" "$#"; new_base_ref="$2"; shift 2 ;;
        *) echo "Unknown option for set-base: $1" >&2; exit 2 ;;
      esac
    done
    if [[ -z "$wt_dir" || ! -d "$wt_dir" ]]; then
      echo "Valid --worktree directory is required" >&2
      exit 2
    fi
    if [[ -z "$new_base_ref" ]]; then
      echo "--base is required for set-base" >&2
      exit 2
    fi
    wt_dir_real="$(realpath_py "$wt_dir")"
    wt_branch="$(git -C "$wt_dir_real" symbolic-ref --short HEAD 2>/dev/null || true)"
    if [[ -z "$wt_branch" || "$wt_branch" != wt/* ]]; then
      echo "Refusing set-base on non-orchestrator branch (expected wt/*): ${wt_branch:-detached}" >&2
      exit 2
    fi
    new_base_sha="$(git -C "$wt_dir_real" rev-parse --verify "${new_base_ref}^{commit}")"
    if ! git -C "$wt_dir_real" merge-base --is-ancestor "$new_base_sha" HEAD; then
      echo "Refusing set-base: ${new_base_sha:0:10} is not an ancestor of worktree HEAD" >&2
      exit 2
    fi
    mkdir -p "$META_DIR"
    meta_file="$(branch_meta_file "$wt_branch")"
    repo_common="$(git -C "$wt_dir_real" rev-parse --path-format=absolute --git-common-dir)"
    repo_guess="$(dirname "$repo_common")"
    python3 - "$meta_file" "$repo_guess" "$wt_dir_real" "$wt_branch" "$new_base_sha" <<'PY'
import json, sys, time
from pathlib import Path
meta_path = Path(sys.argv[1])
data = {}
if meta_path.is_file():
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        data = {}
data.setdefault("repo_root", sys.argv[2])
data["worktree_dir"] = sys.argv[3]
data["worktree_branch"] = sys.argv[4]
data["base_sha"] = sys.argv[5]
data["base_updated_at"] = int(time.time())
meta_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
PY
    printf 'worktree_branch=%s\nbase_sha=%s\n' "$wt_branch" "$new_base_sha"
    ;;

  land)
    repo_dir="$(pwd)"
    wt_dir=""
    commit_msg=""
    expect_head=""
    do_squash="0"
    do_push="0"
    allow_main="0"
    allow_untracked="0"
    keep_on_success="0"
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --repo) require_arg "$1" "$#"; repo_dir="$2"; shift 2 ;;
        --worktree) require_arg "$1" "$#"; wt_dir="$2"; shift 2 ;;
        --message) require_arg "$1" "$#"; commit_msg="$2"; shift 2 ;;
        --expect-head) require_arg "$1" "$#"; expect_head="$2"; shift 2 ;;
        --squash) do_squash="1"; shift ;;
        --push) do_push="1"; shift ;;
        --allow-main) allow_main="1"; shift ;;
        --allow-untracked) allow_untracked="1"; shift ;;
        --keep-on-success) keep_on_success="1"; shift ;;
        *) echo "Unknown option for land: $1" >&2; exit 2 ;;
      esac
    done

    if [[ -z "$wt_dir" || ! -d "$wt_dir" ]]; then
      echo "Valid --worktree directory is required" >&2
      exit 2
    fi
    if [[ "$do_squash" == "1" && -n "$expect_head" ]]; then
      echo "--squash cannot be combined with --expect-head" >&2
      exit 2
    fi
    if [[ "$do_squash" == "1" && -z "$commit_msg" ]]; then
      echo "--message is required when using --squash" >&2
      exit 2
    fi

    repo_root="$(git -C "$repo_dir" rev-parse --show-toplevel)"
    repo_root_real="$(realpath_py "$repo_root")"
    wt_dir_real="$(realpath_py "$wt_dir")"
    if [[ "$wt_dir_real" == "$repo_root_real" ]]; then
      echo "Refusing to land main repository directory as worktree: $wt_dir_real" >&2
      exit 2
    fi

    # Serialize concurrent `land` calls against the same git common dir using kernel fcntl.flock.
    # Holding an inheritable locked fd across exec releases the lock automatically on any exit/SIGKILL.
    git_common_dir="$(git -C "$repo_root_real" rev-parse --path-format=absolute --git-common-dir)"
    lock_file="${git_common_dir}/orch-land.flock"
    lock_wait_max="${ORCH_LAND_LOCK_WAIT:-120}"
    if [[ "${_WORKTREE_LAND_LOCKED_FILE:-}" != "$lock_file" ]]; then
      exec python3 - "$lock_file" "$lock_wait_max" "${BASH:-bash}" "$0" ${ORIG_ARGS[@]+"${ORIG_ARGS[@]}"} <<'PY'
import fcntl
import os
import sys
import time

lock_file = sys.argv[1]
try:
    wait_max = float(sys.argv[2])
except ValueError:
    wait_max = 120.0
bash_bin = sys.argv[3]
script_path = sys.argv[4]
script_args = sys.argv[5:]

fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o644)
os.set_inheritable(fd, True)
deadline = time.monotonic() + max(0.0, wait_max)
while True:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        break
    except BlockingIOError:
        if time.monotonic() >= deadline:
            try:
                holder = os.pread(fd, 128, 0).decode("utf-8", errors="replace").strip()
            except OSError:
                holder = ""
            sys.stderr.write(
                f"Timed out after {wait_max:g}s waiting for land lock: {lock_file} ({holder or 'holder unknown'})\n"
            )
            sys.exit(4)
        time.sleep(0.1)

try:
    os.ftruncate(fd, 0)
    os.pwrite(fd, f"pid={os.getpid()} stamp={int(time.time())}\n".encode("utf-8"), 0)
except OSError:
    pass

env = os.environ.copy()
env["_WORKTREE_LAND_LOCKED_FILE"] = lock_file
os.execvpe(bash_bin, [bash_bin, script_path, *script_args], env)
PY
    fi

    # Re-verify worktree registration, branch ownership, and main repo target branch AFTER acquiring lock.
    if [[ ! -d "$wt_dir_real" ]] || ! is_registered_worktree "$repo_root_real" "$wt_dir_real"; then
      echo "Directory is not a registered worktree of $repo_root_real: $wt_dir_real" >&2
      exit 2
    fi

    wt_branch="$(git -C "$wt_dir_real" symbolic-ref --short HEAD 2>/dev/null || true)"
    if [[ -z "$wt_branch" || "$wt_branch" != wt/* ]]; then
      echo "Refusing to land non-orchestrator branch (expected wt/*): ${wt_branch:-detached}" >&2
      exit 2
    fi

    target_branch="$(git -C "$repo_root_real" symbolic-ref --short HEAD 2>/dev/null || true)"
    if [[ -z "$target_branch" ]]; then
      echo "Main repo is in detached HEAD state: $repo_root_real" >&2
      exit 2
    fi
    if [[ "$allow_main" != "1" && ( "$target_branch" == "main" || "$target_branch" == "master" ) ]]; then
      echo "Refusing to land directly onto $target_branch (pass --allow-main to override)" >&2
      exit 2
    fi
    orig_target_branch="$target_branch"
    orig_head="$(git -C "$repo_root_real" rev-parse HEAD)"

    # Require main repo to have no in-progress git operation (cherry-pick/merge/rebase/sequencer).
    repo_git_dir="$(git -C "$repo_root_real" rev-parse --path-format=absolute --git-dir)"
    if [[ -e "$repo_git_dir/CHERRY_PICK_HEAD" || -e "$repo_git_dir/MERGE_HEAD" || -e "$repo_git_dir/REBASE_HEAD" || -d "$repo_git_dir/sequencer" || -d "$repo_git_dir/rebase-merge" || -d "$repo_git_dir/rebase-apply" ]]; then
      echo "Main repo has an in-progress Git operation (merge/rebase/cherry-pick). Resolve it first." >&2
      exit 2
    fi

    # Require main repo working tree to be clean. Untracked files are included by default;
    # --allow-untracked exempts them (cherry-pick still refuses if it would overwrite one).
    if [[ "$allow_untracked" == "1" ]]; then
      main_dirty="$(git -C "$repo_root_real" status --porcelain --untracked-files=no)"
    else
      main_dirty="$(git -C "$repo_root_real" status --porcelain --untracked-files=all)"
    fi
    if [[ -n "$main_dirty" ]]; then
      echo "Main repo working tree is not clean (untracked files only? pass --allow-untracked to exempt them). Commit or stash changes first:" >&2
      printf '%s\n' "$main_dirty" | head -n 20 >&2
      exit 2
    fi

    meta_file="$(branch_meta_file "$wt_branch")"
    if [[ ! -f "$meta_file" ]]; then
      echo "Refusing to land: missing recorded base_sha metadata for ${wt_branch} (${meta_file}). Verify branch base and run 'worktree.sh set-base --worktree ${wt_dir_real} --base <ref>' first." >&2
      exit 2
    fi
    base_sha="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("base_sha",""))' "$meta_file" 2>/dev/null || true)"
    if [[ -z "$base_sha" ]]; then
      echo "Refusing to land: empty or unreadable base_sha in ${meta_file}. Run 'worktree.sh set-base --worktree ${wt_dir_real} --base <ref>' first." >&2
      exit 2
    fi

    # Always enforce batch base ancestry so `land` (and `--squash`) cannot drag unrelated commits from another branch.
    if ! git -C "$repo_root_real" cat-file -e "${base_sha}^{commit}" 2>/dev/null; then
      echo "Recorded batch base commit not found in repo: $base_sha" >&2
      exit 4
    fi
    if ! git -C "$repo_root_real" merge-base --is-ancestor "$base_sha" "$orig_head"; then
      echo "Refusing to land: batch base ${base_sha:0:10} is not an ancestor of target branch ${target_branch} (${orig_head:0:10}); landing would drag unrelated commits. Rebase onto ${target_branch} and update base via 'worktree.sh set-base --worktree <wt> --base <ref>' first." >&2
      exit 2
    fi
    if ! git -C "$wt_dir_real" merge-base --is-ancestor "$base_sha" HEAD && ! git -C "$wt_dir_real" merge-base --is-ancestor "$orig_head" HEAD; then
      echo "Refusing to land: worktree HEAD does not descend from batch base ${base_sha:0:10} or target ${target_branch} (${orig_head:0:10})." >&2
      exit 2
    fi

    # Informational only: the batch may have been cut from an older ancestor tip than the target branch
    # now is (another batch landed meanwhile). Surface it before replaying a stale diff.
    if [[ "$base_sha" != "$orig_head" ]]; then
      drift_count="$(git -C "$repo_root_real" rev-list --count "${base_sha}..${orig_head}" 2>/dev/null || echo '?')"
      echo "Warning: batch base ${base_sha:0:10} is behind ${target_branch} ${orig_head:0:10} by ${drift_count} commit(s); replaying onto the newer tip. Do not run parallel batches over the same files." >&2
    fi

    # Stage & commit any remaining working tree changes inside the worktree (or --squash all commits + dirty changes).
    wt_dirty="$(git -C "$wt_dir_real" status --porcelain --untracked-files=all)"
    pre_existing_count="$(git -C "$wt_dir_real" rev-list --count "${orig_head}..HEAD" 2>/dev/null || echo 0)"
    untracked_files="$(git -C "$wt_dir_real" ls-files --others --exclude-standard)"

    if [[ "$do_squash" == "1" ]]; then
      pre_merges="$(git -C "$wt_dir_real" rev-list --merges "${orig_head}..HEAD")"
      if [[ -n "$pre_merges" ]]; then
        echo "Refusing to --squash range containing merge commits: $(printf '%s' "$pre_merges" | paste -sd ',' -)" >&2
        exit 2
      fi
      if (( pre_existing_count > 0 )) || [[ -n "$wt_dirty" ]]; then
        if [[ -n "$untracked_files" ]]; then
          ut_count="$(printf '%s\n' "$untracked_files" | wc -l | tr -d ' ')"
          echo "Info: staging ${ut_count} untracked file(s) from worktree:" >&2
          printf '%s\n' "$untracked_files" | head -n 20 | sed 's/^/  + /' >&2
          if (( ut_count > 20 )); then
            echo "  ... and $((ut_count - 20)) more" >&2
          fi
        fi
        if (( pre_existing_count > 0 )); then
          squash_base="$(git -C "$wt_dir_real" merge-base "$orig_head" HEAD)"
          git -C "$wt_dir_real" reset --soft "$squash_base"
        fi
        git -C "$wt_dir_real" add -A
        if ! git -C "$wt_dir_real" diff --cached --quiet; then
          git -C "$wt_dir_real" commit -q -m "$commit_msg"
        fi
      fi
    elif [[ -n "$wt_dirty" ]]; then
      if [[ -n "$expect_head" ]]; then
        echo "Worktree has uncommitted changes while --expect-head was specified; commit verified state first." >&2
        exit 2
      fi
      if [[ -z "$commit_msg" ]]; then
        echo "--message is required when worktree has uncommitted changes" >&2
        exit 2
      fi
      if [[ -n "$untracked_files" ]]; then
        ut_count="$(printf '%s\n' "$untracked_files" | wc -l | tr -d ' ')"
        echo "Info: staging ${ut_count} untracked file(s) from worktree:" >&2
        printf '%s\n' "$untracked_files" | head -n 20 | sed 's/^/  + /' >&2
        if (( ut_count > 20 )); then
          echo "  ... and $((ut_count - 20)) more" >&2
        fi
      fi
      if (( pre_existing_count > 0 )); then
        echo "Warning: worktree already has ${pre_existing_count} commit(s) plus uncommitted changes; landing will create multiple commits (pass --squash to fold into one)." >&2
      fi
      git -C "$wt_dir_real" add -A
      git -C "$wt_dir_real" commit -q -m "$commit_msg"
    elif (( pre_existing_count > 0 )) && [[ -n "$commit_msg" ]]; then
      echo "Warning: worktree already has ${pre_existing_count} commit(s) and a clean working tree; --message is ignored (pass --squash to rewrite into a single commit)." >&2
    fi

    wt_head="$(git -C "$wt_dir_real" rev-parse HEAD)"
    if [[ -n "$expect_head" ]]; then
      expect_full="$(git -C "$wt_dir_real" rev-parse --verify "${expect_head}^{commit}")"
      if [[ "$wt_head" != "$expect_full" ]]; then
        echo "Worktree HEAD ($wt_head) does not match --expect-head ($expect_full)" >&2
        exit 2
      fi
    fi

    # Capture commit list explicitly against orig_head..wt_head so rebased worktrees
    # (after conflict resolution via `git rebase <target_branch>`) never replay already-landed commits.
    if ! rev_list_out="$(git -C "$wt_dir_real" rev-list --reverse "${orig_head}..${wt_head}")"; then
      echo "Failed to list commits in ${orig_head}..${wt_head} for $wt_dir_real" >&2
      exit 4
    fi
    merge_commits="$(git -C "$wt_dir_real" rev-list --merges "${orig_head}..${wt_head}")"
    if [[ -n "$merge_commits" ]]; then
      echo "Refusing to cherry-pick range containing merge commits: $(printf '%s' "$merge_commits" | paste -sd ',' -)" >&2
      exit 2
    fi

    commits=()
    while IFS= read -r sha; do
      [[ -n "$sha" ]] && commits+=("$sha")
    done <<< "$rev_list_out"

    if (( ${#commits[@]} > 1 )); then
      echo "Warning: landing ${#commits[@]} commits onto ${target_branch}:" >&2
      git -C "$wt_dir_real" log --reverse --oneline "${orig_head}..${wt_head}" | sed 's/^/  - /' >&2
    fi

    if (( ${#commits[@]} == 0 )); then
      cleaned="0"
      if [[ "$keep_on_success" != "1" ]]; then
        if safe_cleanup_worktree "$repo_root_real" "$wt_dir_real" "$wt_branch" "$wt_head" "$meta_file"; then
          cleaned="1"
        fi
      fi
      printf 'landed=noop\ntarget_branch=%s\ncleaned=%s\n' "$target_branch" "$cleaned"
      exit 0
    fi

    # Re-verify main repo branch, HEAD, and cleanliness right before mutating main repo.
    pre_cp_branch="$(git -C "$repo_root_real" symbolic-ref --short HEAD 2>/dev/null || true)"
    pre_cp_head="$(git -C "$repo_root_real" rev-parse HEAD 2>/dev/null || true)"
    if [[ "$pre_cp_branch" != "$orig_target_branch" || "$pre_cp_head" != "$orig_head" ]]; then
      echo "Target repo drifted before cherry-pick (expected ${orig_target_branch}@${orig_head}, found ${pre_cp_branch:-detached}@${pre_cp_head:-unknown}); aborting without mutating repo." >&2
      printf 'landed=error\ntarget_branch=%s\nworktree_dir=%s\nworktree_branch=%s\nerror=target_repo_drifted_before_cherry_pick\n' \
        "$orig_target_branch" "$wt_dir_real" "$wt_branch"
      exit 4
    fi
    if [[ "$allow_untracked" == "1" ]]; then
      pre_cp_dirty="$(git -C "$repo_root_real" status --porcelain --untracked-files=no)"
    else
      pre_cp_dirty="$(git -C "$repo_root_real" status --porcelain --untracked-files=all)"
    fi
    if [[ -n "$pre_cp_dirty" ]]; then
      echo "Main repo became dirty before cherry-pick; aborting without mutating repo." >&2
      printf 'landed=error\ntarget_branch=%s\nworktree_dir=%s\nworktree_branch=%s\nerror=main_repo_became_dirty\n' \
        "$orig_target_branch" "$wt_dir_real" "$wt_branch"
      exit 4
    fi

    cp_err=""
    if ! cp_err="$(git -C "$repo_root_real" cherry-pick "${commits[@]}" 2>&1)"; then
      conflicts="$(git -C "$repo_root_real" diff --name-only --diff-filter=U | paste -sd ',' -)"

      # Check target branch ownership BEFORE aborting or modifying any git state.
      cur_branch_after="$(git -C "$repo_root_real" symbolic-ref --short HEAD 2>/dev/null || true)"
      cur_head_before_abort="$(git -C "$repo_root_real" rev-parse HEAD 2>/dev/null || true)"
      if [[ "$cur_branch_after" != "$orig_target_branch" ]]; then
        echo "Warning: external branch switch detected during cherry-pick failure (expected ${orig_target_branch}, found ${cur_branch_after:-detached}); preserving repo state without abort/reset." >&2
        printf 'landed=error\ntarget_branch=%s\nworktree_dir=%s\nworktree_branch=%s\nerror=external_branch_drift_during_rollback\n' \
          "$orig_target_branch" "$wt_dir_real" "$wt_branch"
        exit 4
      fi

      # Verify any commits added between orig_head and cur_head_before_abort match the exact prefix of
      # our cherry-pick sequence by BOTH commit metadata AND git patch-id equivalence. If an external
      # or amended commit arrived concurrently, refuse abort/reset to avoid losing external work.
      only_our_commits="1"
      if [[ "$cur_head_before_abort" != "$orig_head" ]]; then
        if ! python3 - "$repo_root_real" "$orig_head" "$cur_head_before_abort" "${commits[@]}" <<'PY'
import subprocess, sys
repo, orig_head, cur_head = sys.argv[1], sys.argv[2], sys.argv[3]
src_commits = sys.argv[4:]
def git(*args, input_bytes=None):
    return subprocess.run(["git", "-C", repo, *args], input=input_bytes, capture_output=True)
if git("merge-base", "--is-ancestor", orig_head, cur_head).returncode != 0:
    sys.exit(1)
rev = git("rev-list", "--reverse", f"{orig_head}..{cur_head}")
if rev.returncode != 0:
    sys.exit(1)
advanced = [ln.strip() for ln in rev.stdout.decode("utf-8", errors="replace").splitlines() if ln.strip()]
if len(advanced) > len(src_commits):
    sys.exit(1)
fmt = "%an%x00%ae%x00%at%x00%B"
def patch_id_for(sha):
    diff_res = git("diff-tree", "--root", "-p", "--binary", sha)
    if diff_res.returncode != 0:
        return None
    if not diff_res.stdout:
        return ""
    pid_res = git("patch-id", "--stable", input_bytes=diff_res.stdout)
    if pid_res.returncode != 0:
        return None
    line = pid_res.stdout.decode("utf-8", errors="replace").strip()
    return line.split()[0] if line else ""

for adv, src in zip(advanced, src_commits):
    r_adv = git("show", "-s", f"--format={fmt}", adv)
    r_src = git("show", "-s", f"--format={fmt}", src)
    if r_adv.returncode != 0 or r_src.returncode != 0 or r_adv.stdout != r_src.stdout:
        sys.exit(1)
    pid_adv = patch_id_for(adv)
    pid_src = patch_id_for(src)
    if pid_adv is None or pid_src is None or pid_adv != pid_src:
        sys.exit(1)
sys.exit(0)
PY
        then
          only_our_commits="0"
        fi
      fi

      if [[ "$only_our_commits" != "1" ]]; then
        echo "Warning: external commit/HEAD drift detected during rollback (orig=${orig_head}, current=${cur_head_before_abort}); refusing cherry-pick --abort / reset --hard to preserve external commits." >&2
        printf 'landed=error\ntarget_branch=%s\nworktree_dir=%s\nworktree_branch=%s\nerror=external_head_drift_during_rollback\n' \
          "$orig_target_branch" "$wt_dir_real" "$wt_branch"
        exit 4
      fi

      if [[ -e "$repo_git_dir/CHERRY_PICK_HEAD" || -d "$repo_git_dir/sequencer" ]]; then
        if ! git -C "$repo_root_real" cherry-pick --abort >/dev/null 2>&1; then
          echo "Warning: git cherry-pick --abort failed (possible concurrent local edits); preserving repo state without git reset --hard." >&2
          printf 'landed=error\ntarget_branch=%s\nworktree_dir=%s\nworktree_branch=%s\nerror=cherry_pick_abort_failed_preserving_state\n' \
            "$orig_target_branch" "$wt_dir_real" "$wt_branch"
          exit 4
        fi
      fi

      # Verify post-abort state: never fall back to `git reset --hard` if HEAD didn't return cleanly.
      cur_branch_post="$(git -C "$repo_root_real" symbolic-ref --short HEAD 2>/dev/null || true)"
      cur_head_post="$(git -C "$repo_root_real" rev-parse HEAD 2>/dev/null || true)"
      if [[ "$cur_branch_post" != "$orig_target_branch" ]]; then
        echo "Warning: branch drifted after abort; preserving repo state." >&2
        printf 'landed=error\ntarget_branch=%s\nworktree_dir=%s\nworktree_branch=%s\nerror=external_branch_drift_during_rollback\n' \
          "$orig_target_branch" "$wt_dir_real" "$wt_branch"
        exit 4
      fi
      if [[ "$cur_head_post" != "$orig_head" ]]; then
        echo "Warning: HEAD (${cur_head_post}) did not return to orig_head (${orig_head}) after abort; refusing git reset --hard to preserve state." >&2
        printf 'landed=error\ntarget_branch=%s\nworktree_dir=%s\nworktree_branch=%s\nerror=external_head_drift_during_rollback\n' \
          "$orig_target_branch" "$wt_dir_real" "$wt_branch"
        exit 4
      fi

      if [[ -n "$conflicts" ]]; then
        printf 'landed=conflict\ntarget_branch=%s\nworktree_dir=%s\nworktree_branch=%s\nconflict_files=%s\n' \
          "$orig_target_branch" "$wt_dir_real" "$wt_branch" "$conflicts"
        exit 3
      else
        printf 'landed=error\ntarget_branch=%s\nworktree_dir=%s\nworktree_branch=%s\nerror=%s\n' \
          "$orig_target_branch" "$wt_dir_real" "$wt_branch" "$(printf '%s' "$cp_err" | tr '\n' ' ' | cut -c1-240)"
        exit 4
      fi
    fi

    landed_full_head="$(git -C "$repo_root_real" rev-parse HEAD)"
    landed_head="$(git -C "$repo_root_real" rev-parse --short HEAD)"
    pushed="0"
    if [[ "$do_push" == "1" ]]; then
      post_cp_branch="$(git -C "$repo_root_real" symbolic-ref --short HEAD 2>/dev/null || true)"
      post_cp_head="$(git -C "$repo_root_real" rev-parse HEAD 2>/dev/null || true)"
      if [[ "$post_cp_branch" != "$orig_target_branch" || "$post_cp_head" != "$landed_full_head" ]]; then
        echo "Target repo drifted before push (expected ${orig_target_branch}@${landed_full_head}, found ${post_cp_branch:-detached}@${post_cp_head:-unknown}); skipping push." >&2
        printf 'landed=ok\ntarget_branch=%s\nlanded_head=%s\ncommits_landed=%s\npushed=failed\ncleaned=0\n' \
          "$orig_target_branch" "$landed_head" "${#commits[@]}"
        exit 4
      fi
      if ! git -C "$repo_root_real" push -q origin "$orig_target_branch"; then
        printf 'landed=ok\ntarget_branch=%s\nlanded_head=%s\ncommits_landed=%s\npushed=failed\ncleaned=0\n' \
          "$orig_target_branch" "$landed_head" "${#commits[@]}"
        exit 4
      fi
      pushed="1"
    fi

    cleaned="0"
    if [[ "$keep_on_success" != "1" ]]; then
      if safe_cleanup_worktree "$repo_root_real" "$wt_dir_real" "$wt_branch" "$wt_head" "$meta_file"; then
        cleaned="1"
      fi
    fi

    printf 'landed=ok\ntarget_branch=%s\nlanded_head=%s\ncommits_landed=%s\npushed=%s\ncleaned=%s\n' \
      "$orig_target_branch" "$landed_head" "${#commits[@]}" "$pushed" "$cleaned"
    ;;

  remove)
    repo_dir="$(pwd)"
    wt_dir=""
    force_remove="0"
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --repo) require_arg "$1" "$#"; repo_dir="$2"; shift 2 ;;
        --worktree) require_arg "$1" "$#"; wt_dir="$2"; shift 2 ;;
        --force) force_remove="1"; shift ;;
        *) echo "Unknown option for remove: $1" >&2; exit 2 ;;
      esac
    done
    if [[ -z "$wt_dir" ]]; then
      echo "--worktree is required for remove" >&2
      exit 2
    fi
    repo_root="$(git -C "$repo_dir" rev-parse --show-toplevel)"
    repo_root_real="$(realpath_py "$repo_root")"

    wt_branch=""
    if [[ -d "$wt_dir" ]]; then
      wt_dir_real="$(realpath_py "$wt_dir")"
      if [[ "$wt_dir_real" == "$repo_root_real" ]]; then
        echo "Refusing to remove main repository directory: $wt_dir_real" >&2
        exit 2
      fi
      if ! is_registered_worktree "$repo_root_real" "$wt_dir_real"; then
        echo "Refusing to remove unregistered directory: $wt_dir_real" >&2
        exit 2
      fi
      wt_branch="$(git -C "$wt_dir_real" symbolic-ref --short HEAD 2>/dev/null || true)"
      if [[ -z "$wt_branch" || "$wt_branch" != wt/* ]]; then
        echo "Refusing to remove non-orchestrator worktree (branch=${wt_branch:-detached}): $wt_dir_real" >&2
        exit 2
      fi
      if [[ "$force_remove" == "1" ]]; then
        git -C "$repo_root_real" worktree remove --force "$wt_dir_real"
        git -C "$repo_root_real" branch -D "$wt_branch" >/dev/null 2>&1 || true
        rm -f "$(branch_meta_file "$wt_branch")"
        printf 'removed=%s\nbranch_deleted=%s\n' "$wt_dir_real" "$wt_branch"
      else
        # Capture exact wt_head FIRST to prevent TOCTOU race where a concurrent commit lands
        # between is_branch_landed and update-ref -d.
        wt_head="$(git -C "$wt_dir_real" rev-parse HEAD)"
        wt_dirty="$(git -C "$wt_dir_real" status --porcelain --untracked-files=all)"
        if [[ -n "$wt_dirty" ]]; then
          echo "Refusing to remove dirty worktree (pass --force to discard uncommitted/untracked changes): $wt_dir_real" >&2
          printf '%s\n' "$wt_dirty" | head -n 20 >&2
          exit 2
        fi
        if ! is_branch_landed "$repo_root_real" "$wt_head"; then
          echo "Refusing to remove worktree with unlanded commits on $wt_branch (${wt_head:0:10}) (land first or pass --force to discard): $wt_dir_real" >&2
          exit 2
        fi
        if ! safe_cleanup_worktree "$repo_root_real" "$wt_dir_real" "$wt_branch" "$wt_head" "$(branch_meta_file "$wt_branch")"; then
          echo "Safe non-force remove failed (worktree or branch drifted concurrently); preserving: $wt_dir_real" >&2
          exit 4
        fi
        printf 'removed=%s\nbranch_deleted=%s\n' "$wt_dir_real" "$wt_branch"
      fi
    else
      git -C "$repo_root_real" worktree prune
      printf 'removed=%s\nbranch_deleted=\n' "$wt_dir"
    fi
    ;;

  list)
    repo_dir="$(pwd)"
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --repo) require_arg "$1" "$#"; repo_dir="$2"; shift 2 ;;
        *) echo "Unknown option for list: $1" >&2; exit 2 ;;
      esac
    done
    repo_root="$(git -C "$repo_dir" rev-parse --show-toplevel)"
    # Use python3 -c (NOT heredoc) so piped stdin from `git worktree list` is read cleanly.
    git -C "$repo_root" worktree list --porcelain | python3 -c '
import sys
blocks = sys.stdin.read().strip().split("\n\n")
for b in blocks:
    if not b.strip():
        continue
    lines = dict(line.split(" ", 1) for line in b.splitlines() if " " in line)
    branch = lines.get("branch", "")
    if branch.startswith("refs/heads/wt/"):
        wt = lines.get("worktree", "")
        short_br = branch.replace("refs/heads/", "", 1)
        head = lines.get("HEAD", "")[:10]
        print(f"{wt}  [{short_br}]  {head}")
'
    ;;

  prune)
    repo_dir="$(pwd)"
    force_prune="0"
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --repo) require_arg "$1" "$#"; repo_dir="$2"; shift 2 ;;
        --force) force_prune="1"; shift ;;
        *) echo "Unknown option for prune: $1" >&2; exit 2 ;;
      esac
    done
    repo_root="$(git -C "$repo_dir" rev-parse --show-toplevel)"
    git -C "$repo_root" worktree prune
    active_branches="$(git -C "$repo_root" worktree list --porcelain | awk '/^branch refs\/heads\/wt\//{sub("refs/heads/","",$2); print $2}')"
    while IFS= read -r br; do
      [[ -z "$br" ]] && continue
      if printf '%s\n' "$active_branches" | grep -Fxq "$br"; then
        continue
      fi
      if [[ "$force_prune" == "1" ]] || is_branch_landed "$repo_root" "$br"; then
        git -C "$repo_root" branch -D "$br" >/dev/null 2>&1 || true
        rm -f "$(branch_meta_file "$br")"
        echo "pruned_branch=$br"
      else
        echo "kept_unmerged_branch=$br (use --force to delete)"
      fi
    done < <(git -C "$repo_root" for-each-ref --format='%(refname:short)' refs/heads/wt/)
    ;;

  *)
    echo "Unknown command: $cmd" >&2
    usage >&2
    exit 2
    ;;
esac
