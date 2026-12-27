#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 1 ]]; then
  echo "Usage: $0 feature/<worktree-name>" >&2
  exit 2
fi

branch=$1
case "$branch" in
  feature/*)
    worktree_name=${branch#feature/}
    ;;
  *)
    echo "Branch must match feature/<worktree-name>: $branch" >&2
    exit 2
    ;;
esac

if [[ -z "$worktree_name" || "$worktree_name" == */* ]]; then
  echo "Text after feature/ must be one non-empty directory name: $worktree_name" >&2
  exit 2
fi

git rev-parse --show-toplevel >/dev/null
git check-ref-format --branch "$branch" >/dev/null
common_dir=$(cd "$(git rev-parse --git-common-dir)" && pwd -P)
project_name=$(basename "$(dirname "$common_dir")")
workspace_root="${HOME}/IdeaProjects"
workspace_path=$workspace_root/$worktree_name
target_path=$workspace_path/$project_name

if [[ ! -d "$workspace_root" ]]; then
  echo "Workspace root does not exist: $workspace_root" >&2
  exit 3
fi

if [[ -e "$workspace_path" && ! -d "$workspace_path" ]]; then
  echo "Workspace path is not a directory: $workspace_path" >&2
  exit 3
fi

if git show-ref --verify --quiet "refs/heads/$branch"; then
  echo "Local branch already exists: $branch" >&2
  exit 3
fi

if [[ -e "$target_path" || -L "$target_path" ]]; then
  echo "Target path already exists: $target_path" >&2
  exit 3
fi

git fetch origin master

if git ls-remote --exit-code --heads origin "$branch" >/dev/null 2>&1; then
  echo "Remote branch already exists: origin/$branch" >&2
  exit 3
fi

mkdir -p "$workspace_path"
git worktree add -b "$branch" "$target_path" origin/master
git -C "$target_path" branch --set-upstream-to=origin/master "$branch" >/dev/null

head_commit=$(git -C "$target_path" rev-parse HEAD)
base_commit=$(git rev-parse origin/master)
if [[ "$head_commit" != "$base_commit" ]]; then
  echo "Verification failed: HEAD $head_commit differs from origin/master $base_commit" >&2
  exit 4
fi

echo "Worktree: $target_path"
echo "Branch: $branch"
echo "Base: origin/master ($base_commit)"
echo "Upstream: $(git -C "$target_path" rev-parse --abbrev-ref '@{upstream}')"
git -C "$target_path" status --short --branch
