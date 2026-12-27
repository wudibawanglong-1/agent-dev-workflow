---
name: gen-workspace
description: Create a local feature branch and project Git worktree inside a named workspace folder under ~/IdeaProjects from the latest origin/master. Use when the user invokes /gen-workspace or $gen-workspace with a feature/<name> branch.
---

# gen-workspace

Run `scripts/gen_workspace.sh <branch>` from the user's current Git repository.

The script applies these rules:

- Require exactly one branch argument in the form `feature/<name>`.
- Require the text after `feature/` to be one non-empty directory name; use it as the workspace folder name.
- Create the worktree at `~/IdeaProjects/<name>/<project-name>`. Derive `project-name` from the original repository directory containing the shared Git directory, including when invoked from an existing worktree.
- Create the workspace folder if missing; allow an existing workspace folder so multiple projects can share it. For example, `feature/kaihei-recommend` produces `kaihei-recommend/buge-ec-xxx` and `kaihei-recommend/buge-ec-xxx2` when run from those respective repositories.
- Fetch `origin/master`, then create the local branch and worktree at that commit.
- Track `origin/master`. Do not push the new branch.
- Stop if the local branch, remote branch, or target project path already exists. Never overwrite, delete, or reuse them.
- Do not merge `test` or `origin/test`.

After execution, report the absolute worktree path, branch, base commit, upstream, and clean/dirty status.
