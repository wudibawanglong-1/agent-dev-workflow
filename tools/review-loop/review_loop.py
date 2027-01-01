#!/usr/bin/env python3
from __future__ import annotations

import argparse
import atexit
import concurrent.futures
import datetime as dt
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

TOOL_DIR = Path(__file__).resolve().parent
SCHEMAS_DIR = TOOL_DIR / "schemas"
PROMPTS_DIR = TOOL_DIR / "prompts"


def log(msg: str) -> None:
    ts = dt.datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def run_git(
    repo_dir: Path, args: list[str], env: dict[str, str] | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        env=merged_env,
        text=True,
        capture_output=True,
        check=check,
    )


def get_repo_paths(cwd: Path) -> tuple[Path, Path]:
    top = run_git(cwd, ["rev-parse", "--show-toplevel"]).stdout.strip()
    git_dir = run_git(cwd, ["rev-parse", "--git-dir"]).stdout.strip()
    repo_dir = Path(top).resolve()
    git_dir_path = Path(git_dir)
    if not git_dir_path.is_absolute():
        git_dir_path = (cwd / git_dir_path).resolve()
    return repo_dir, git_dir_path


def snapshot_worktree_tree(repo_dir: Path, git_dir: Path) -> str:
    """Create a Git tree SHA representing current working tree (incl. untracked)
    without mutating the real Git index or working tree."""
    tmp_fd, tmp_idx = tempfile.mkstemp(prefix="review-loop-idx-")
    os.close(tmp_fd)
    try:
        real_index = git_dir / "index"
        if real_index.exists():
            shutil.copy2(real_index, tmp_idx)
        else:
            os.unlink(tmp_idx)
        env = {"GIT_INDEX_FILE": tmp_idx}
        run_git(repo_dir, ["add", "-A"], env=env)
        tree_sha = run_git(repo_dir, ["write-tree"], env=env).stdout.strip()
        return tree_sha
    finally:
        if os.path.exists(tmp_idx):
            os.unlink(tmp_idx)


def compute_diff_summary(
    repo_dir: Path, from_ref: str, to_ref: str
) -> tuple[set[str], int, int]:
    """Return (all_changed_paths_incl_rename_endpoints, added_lines, deleted_lines)
    without loading full diff contents into memory."""
    numstat = run_git(repo_dir, ["diff", "-M", "--numstat", "-z", from_ref, to_ref]).stdout
    added = 0
    deleted = 0
    paths: set[str] = set()
    tokens = numstat.split("\0")
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if not tok:
            i += 1
            continue
        parts = tok.split("\t", 2)
        if len(parts) < 3:
            i += 1
            continue
        add_s, del_s, path_s = parts
        if path_s == "":
            if i + 2 >= n:
                break
            if tokens[i + 1]:
                paths.add(tokens[i + 1])
            if tokens[i + 2]:
                paths.add(tokens[i + 2])
            i += 3
        else:
            paths.add(path_s)
            i += 1
        if add_s.isdigit():
            added += int(add_s)
        if del_s.isdigit():
            deleted += int(del_s)

    # Also capture pure mode/empty-file changes via --name-status -z
    name_status = run_git(repo_dir, ["diff", "-M", "--name-status", "-z", from_ref, to_ref]).stdout
    ns_tokens = name_status.split("\0")
    j = 0
    m = len(ns_tokens)
    while j < m:
        st = ns_tokens[j]
        if not st:
            j += 1
            continue
        if st[0] in ("R", "C"):
            if j + 2 < m:
                if ns_tokens[j + 1]:
                    paths.add(ns_tokens[j + 1])
                if ns_tokens[j + 2]:
                    paths.add(ns_tokens[j + 2])
            j += 3
        else:
            if j + 1 < m and ns_tokens[j + 1]:
                paths.add(ns_tokens[j + 1])
            j += 2

    return paths, added, deleted


def get_committed_only_dirty_overlap(
    repo_dir: Path,
    head_tree: str,
    initial_tree: str,
    reviewed_paths: set[str],
) -> list[str]:
    """Detect any working-tree divergence from HEAD (staged/unstaged edits, deletions,
    both endpoints of renames, and untracked files) overlapping with reviewed_paths."""
    dirty_paths: set[str] = set()

    # 1. Compare HEAD^{tree} against worktree snapshot (covers edits, deletes, renames, untracked)
    delta_paths, _, _ = compute_diff_summary(repo_dir, head_tree, initial_tree)
    dirty_paths.update(delta_paths)

    # 2. Also inspect git status --porcelain -z (covers staged renames & index-only changes)
    st_out = run_git(repo_dir, ["status", "--porcelain", "-z"]).stdout
    tokens = st_out.split("\0")
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        if not entry:
            i += 1
            continue
        code = entry[:2]
        path = entry[3:]
        if code == "??":
            dirty_paths.add(path)
            i += 1
        elif code[0] in ("R", "C") or code[1] in ("R", "C"):
            dirty_paths.add(path)
            if i + 1 < len(tokens) and tokens[i + 1]:
                dirty_paths.add(tokens[i + 1])
            i += 2
        else:
            dirty_paths.add(path)
            i += 1

    return sorted(reviewed_paths.intersection(dirty_paths))


def render_template(template_path: Path, replacements: dict[str, str]) -> str:
    content = template_path.read_text(encoding="utf-8")
    for key, value in replacements.items():
        content = content.replace(f"{{{{{key}}}}}", value)
    return content


def _trim_check_output(output: str, max_chars: int = 12_000) -> str:
    """Keep full output when short; otherwise prioritize actual error/failure blocks plus tail."""
    if len(output) <= max_chars:
        return output
    lines = output.splitlines()
    error_markers = (
        "[ERROR]",
        "FAILURE",
        "COMPILATION ERROR",
        "Compilation failure",
        "error:",
        "Exception",
        "AssertionError",
    )

    def _is_error_line(line: str) -> bool:
        if any(m in line for m in error_markers):
            return True
        if "Tests run:" in line and ("Failures: 0, Errors: 0" not in line):
            return True
        return False

    hit_indices: set[int] = set()
    for idx, line in enumerate(lines):
        if _is_error_line(line):
            for near in range(max(0, idx - 1), min(len(lines), idx + 3)):
                hit_indices.add(near)
    if not hit_indices:
        return output[-max_chars:]
    extracted = "\n".join(lines[i] for i in sorted(hit_indices))
    if len(extracted) > 8_000:
        extracted = extracted[:8_000] + "\n... [ERROR LINES TRUNCATED] ..."
    tail = output[-3_000:]
    return f"=== 关键报错摘要 ===\n{extracted}\n\n=== 命令末尾输出 ===\n{tail}"


def run_check_command(
    repo_dir: Path, check_cmd: str, timeout_sec: int = 300, adapters_mod: Any = None
) -> tuple[bool, str]:
    log(f"执行校验命令: {check_cmd}")
    if adapters_mod is None:
        sys.path.insert(0, str(TOOL_DIR))
        import adapters as adapters_mod  # noqa: E402
    try:
        proc = adapters_mod.run_subprocess_in_pgrp(
            check_cmd,
            shell=True,
            cwd=repo_dir,
            timeout=timeout_sec,
        )
        output = (proc.stdout + "\n" + proc.stderr).strip()
        return proc.returncode == 0, _trim_check_output(output)
    except subprocess.TimeoutExpired:
        return False, f"校验命令超时（>{timeout_sec}s）"


def build_report(
    run_dir: Path | None,
    base_ref: str,
    rounds_run: int,
    stop_reason: str,
    ledger: dict[str, Any],
    warnings: list[str],
    initial_tree: str,
) -> str:
    log_line = (
        f"- **保留的日志目录**: `{run_dir}`"
        if run_dir is not None
        else "- **临时文件**: 已自动清理（如需保留过程日志可加 `--keep-logs`）"
    )
    lines: list[str] = [
        "# Review-Fix Loop 交付报告",
        "",
        f"- **基准 Ref**: `{base_ref}`",
        f"- **执行轮次**: {rounds_run}",
        f"- **结束原因**: {stop_reason}",
        f"- **初始快照 Tree SHA**: `{initial_tree}`（如需对比整体修复差异：`git diff {initial_tree}`）",
        log_line,
        "",
    ]

    if warnings:
        lines.append("## ⚠️ 告警")
        for w in warnings:
            lines.append(f"- {w}")
        lines.append("")

    fixed = ledger.get("fixed", [])
    lines.append(f"## ✅ 已自动修复 / 轻量兜底（{len(fixed)} 项）")
    if not fixed:
        lines.append("- 无")
    else:
        for item in fixed:
            src = "+".join(item.get("sources", []))
            lines.append(
                f"- **[Round {item['round']}][{item['verdict']}][{item['severity']}]** "
                f"`{item['file']}:{item['line']}` ({src}) — {item['title']}"
            )
            lines.append(f"  - 处理方式：{item['fix_instruction']}")
    lines.append("")

    wont_fix = ledger.get("wont_fix", [])
    lines.append(f"## ⏭️ 已自动拦截 / 忽略（{len(wont_fix)} 项，避免过度防御）")
    if not wont_fix:
        lines.append("- 无")
    else:
        for item in wont_fix:
            src = "+".join(item.get("sources", []))
            lines.append(
                f"- **[Round {item['round']}][{item['severity']}]** "
                f"`{item['file']}:{item['line']}` ({src}) — {item['title']}"
            )
            lines.append(f"  - 拒绝理由：{item['reason']}")
    lines.append("")

    ask_human = ledger.get("ask_human", [])
    lines.append(f"## ❓ 待你拍板的高争议 / 高成本项（{len(ask_human)} 项）")
    if not ask_human:
        lines.append("- 无")
    else:
        for idx, item in enumerate(ask_human, 1):
            src = "+".join(item.get("sources", []))
            lines.append(
                f"{idx}. **[Round {item['round']}][{item['severity']}]** "
                f"`{item['file']}:{item['line']}` ({src}) — {item['title']}"
            )
            lines.append(f"   - 评估说明：{item['reason']}")
    lines.append("")

    pending_fix = ledger.get("pending_fix", [])
    if pending_fix:
        lines.append(f"## 📝 待修复项（Dry-run 未执行，{len(pending_fix)} 项）")
        for item in pending_fix:
            src = "+".join(item.get("sources", []))
            lines.append(
                f"- **[Round {item['round']}][{item['verdict']}][{item['severity']}]** "
                f"`{item['file']}:{item['line']}` ({src}) — {item['title']}"
            )
            lines.append(f"  - 建议处理：{item['fix_instruction']}")
        lines.append("")

    unclosed = ledger.get("unclosed_fixes", [])
    if unclosed:
        lines.append(f"## 🚧 未闭合修复项（{len(unclosed)} 项）")
        for item in unclosed:
            src = "+".join(item.get("sources", []))
            lines.append(
                f"- **[Round {item['round']}][{item.get('verdict', 'FIX')}][{item.get('severity', '?')}]** "
                f"`{item.get('file', '?')}:{item.get('line', 0)}` ({src}) — {item.get('title', '')}"
            )
            if item.get("unclosed_reason"):
                lines.append(f"  - 未闭合原因：{item['unclosed_reason']}")
        lines.append("")

    return "\n".join(lines)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="review-loop",
        description="Codex + Gemini 4 双审 -> ROI 裁决 -> Gemini 4 修复 自动闭环工具",
    )
    parser.add_argument(
        "--base",
        default=None,
        help="Git 基准 ref（默认 origin/master，自动取与 HEAD 的 merge-base 评审当前分支全部提交及未提交改动；传 HEAD 则只审未提交改动）",
    )
    parser.add_argument(
        "-n",
        "--rounds",
        "--max-rounds",
        dest="max_rounds",
        type=int,
        default=3,
        help="最大 review->fix 循环轮次（默认 3）",
    )
    parser.add_argument(
        "--reviewers",
        default="codex,gemini",
        help="启用的 Reviewer，逗号分隔，可选 codex,gemini（默认 codex,gemini）",
    )
    parser.add_argument(
        "--agy-review-model",
        default="gemini-4-neon-high",
        help="agy 只读 Reviewer 使用的 Gemini 模型 ID（默认 gemini-4-neon-high，可按需覆盖）",
    )
    parser.add_argument(
        "--agy-model",
        default="gemini-4-neon-high",
        help="agy Triage / Fixer 使用的 Gemini 模型 ID（默认 gemini-4-neon-high）",
    )
    parser.add_argument(
        "--codex-model",
        default="gpt-6.3-astra",
        help="Codex 使用的模型 ID（默认 gpt-6.3-astra）",
    )
    parser.add_argument(
        "--codex-effort",
        default="medium",
        choices=["low", "medium", "high", "xhigh"],
        help="Codex 推理强度（默认 medium）",
    )
    parser.add_argument(
        "--fixer-mode",
        default="accept-edits",
        choices=["accept-edits", "auto"],
        help="agy 修复阶段权限模式（默认 accept-edits）",
    )
    parser.add_argument(
        "--check-cmd",
        default=None,
        help="可选：每轮修复后执行的编译/单测命令，如 'mvn test-compile'",
    )
    parser.add_argument(
        "--check-timeout",
        type=int,
        default=None,
        help="可选：--check-cmd 超时秒数（默认取 max(300, --timeout)）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅执行第 1 轮双审与 ROI 裁决，不修改任何代码",
    )
    parser.add_argument(
        "--keep-logs",
        action="store_true",
        help="保留每轮原始 JSON/Prompt 日志到 .git/review-loop/<timestamp>/（默认跑完自动删除，不占磁盘）",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=600,
        help="单次 Agent 调用超时秒数（默认 600）",
    )
    parser.add_argument(
        "--chunk-max-lines",
        type=int,
        default=1200,
        help="大 Diff 自动分片阈值：单片目标最大改动行数（默认 1200）",
    )
    parser.add_argument(
        "--chunk-max-chars",
        type=int,
        default=40_000,
        help="大 Diff 自动分片阈值：单片目标最大字符数（默认 40000）",
    )
    parser.add_argument(
        "--chunk-workers",
        type=int,
        default=3,
        help="大 Diff 分片时每个 Reviewer 的最大并发分片数（默认 3）",
    )
    parser.add_argument(
        "--include-tests",
        action="store_true",
        help="默认跳过测试文件（如 src/test/*、*Test.java、*.spec.*）；传入此参数则同时评审测试文件",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        help="额外排除不评审的文件通配符（可重复传入，如 --exclude '*.md'）",
    )
    parser.add_argument(
        "--bloat-multiplier",
        type=float,
        default=1.8,
        help="单轮修复净增行数超过预算倍数时触发膨胀告警（默认 1.8）",
    )
    parser.add_argument(
        "--rules",
        default=None,
        help="可选：额外指定的规范文件路径（会内联进 Prompt；大文档请用 --spec）",
    )
    parser.add_argument(
        "--spec",
        action="append",
        default=[],
        help="可选：实施方案/PRD 文件路径（可重复传入；仅传递路径供按需查阅，不全文内联）",
    )
    parser.add_argument(
        "--committed-only",
        action="store_true",
        help="首轮仅评审已提交的分支改动（merge-base..HEAD），忽略工作区未提交/未跟踪的外部噪音文件",
    )
    return parser.parse_args()


def install_signal_handlers(adapters_mod: Any) -> None:
    """Ensure external SIGTERM/SIGINT cleanly terminates all active child process groups."""
    atexit.register(adapters_mod.terminate_all_active_pgrps, 1.0)

    def _on_signal(signum: int, _frame: Any) -> None:
        try:
            adapters_mod.terminate_all_active_pgrps(grace_sec=2.0)
        finally:
            os._exit(128 + signum)

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _on_signal)
        signal.signal(signal.SIGINT, _on_signal)


def main() -> int:
    # Lazy local import so tool works via symlink from anywhere
    sys.path.insert(0, str(TOOL_DIR))
    import adapters  # noqa: E402
    import chunking  # noqa: E402

    install_signal_handlers(adapters)

    args = parse_args()
    if args.max_rounds < 1:
        print("错误: --rounds / --max-rounds 必须 >= 1", file=sys.stderr)
        return 2
    if args.chunk_workers < 1:
        print("错误: --chunk-workers 必须 >= 1", file=sys.stderr)
        return 2

    reviewers = [r.strip().lower() for r in args.reviewers.split(",") if r.strip()]
    invalid = [r for r in reviewers if r not in ("codex", "gemini")]
    if invalid or not reviewers:
        print(f"错误: 不支持的 reviewers={args.reviewers}，仅支持 codex,gemini", file=sys.stderr)
        return 2

    try:
        repo_dir, git_dir = get_repo_paths(Path.cwd())
    except subprocess.CalledProcessError:
        print("错误: 当前目录不是 Git 仓库。", file=sys.stderr)
        return 2

    # Resolve base ref (default: origin/master -> fallback origin/main -> HEAD)
    base_fell_back_to_head = False
    if args.base is not None:
        base_ref = args.base
        if run_git(repo_dir, ["rev-parse", "--verify", base_ref], check=False).returncode != 0:
            print(f"错误: 无效的 Git --base 引用: {base_ref}", file=sys.stderr)
            return 2
    else:
        base_ref = "HEAD"
        for candidate in ("origin/master", "origin/main", "HEAD"):
            if run_git(repo_dir, ["rev-parse", "--verify", candidate], check=False).returncode == 0:
                base_ref = candidate
                break
        if base_ref == "HEAD":
            base_fell_back_to_head = True
        if base_ref != "origin/master":
            log(f"未找到默认基准 origin/master，自动回退到 {base_ref}")

    head_sha = run_git(repo_dir, ["rev-parse", "HEAD"]).stdout.strip()
    # Use merge-base with HEAD so unrelated commits pushed to origin/master aren't mixed into the diff
    mb_proc = run_git(repo_dir, ["merge-base", base_ref, "HEAD"], check=False)
    diff_base = mb_proc.stdout.strip() if mb_proc.returncode == 0 and mb_proc.stdout.strip() else base_ref
    diff_base_sha = run_git(repo_dir, ["rev-parse", "--verify", f"{diff_base}^{{commit}}"], check=False).stdout.strip()
    base_label = f"{base_ref} (merge-base {diff_base[:8]})" if diff_base != base_ref else base_ref

    if args.committed_only and (base_fell_back_to_head or (diff_base_sha and diff_base_sha == head_sha)):
        print(
            f"错误: BLOCKED — --committed-only 模式下基准 {base_label} 与 HEAD ({head_sha[:8]}) 重合（退化为空范围，可能分支已合入基准或缺少显式 --base），拒绝误报通过。",
            file=sys.stderr,
        )
        return 2

    initial_worktree = snapshot_worktree_tree(repo_dir, git_dir)
    if args.committed_only:
        round1_target_tree = run_git(repo_dir, ["rev-parse", "HEAD^{tree}"]).stdout.strip()
        base_label = f"{base_label} [committed-only]"
    else:
        round1_target_tree = initial_worktree

    # Use lightweight numstat/name-status summary only (never capture full unfiltered diff in RAM).
    raw_numstat = run_git(repo_dir, ["diff", "-M", "--numstat", "-z", diff_base, round1_target_tree]).stdout
    all_init_changes = chunking.parse_numstat_z(raw_numstat)
    changed_paths, added, deleted = compute_diff_summary(repo_dir, diff_base, round1_target_tree)
    if not changed_paths:
        print(
            f"错误: BLOCKED — 相对 {base_label} 没有任何代码变更（空审查范围），拒绝误报通过；请检查 --base 或工作区状态。",
            file=sys.stderr,
        )
        return 2

    if args.committed_only:
        extra_excludes = tuple(args.exclude)
        reviewable_paths = {
            p
            for fc in all_init_changes
            if not (fc.is_binary or all(chunking.should_exclude(ep, False, extra_excludes) for ep in fc.git_paths))
            and (args.include_tests or not fc.is_test)
            for p in (fc.path, *fc.git_paths)
        }
        # Fallback to changed_paths if empty-file/mode changes exist outside numstat
        check_paths = reviewable_paths or changed_paths
        dirty_overlap = get_committed_only_dirty_overlap(
            repo_dir, round1_target_tree, initial_worktree, check_paths
        )
        if dirty_overlap:
            print(
                "错误: BLOCKED — --committed-only 模式下工作区存在与待审提交重叠的未提交/未跟踪/重命名改动，"
                "请先提交或 stash 后再评审:\n  - " + "\n  - ".join(dirty_overlap[:30]),
                file=sys.stderr,
            )
            return 2

    run_id = f"{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{os.getpid()}-{secrets.token_hex(3)}"
    if args.keep_logs:
        logs_root = git_dir / "review-loop"
        logs_root.mkdir(parents=True, exist_ok=True)
        run_dir = Path(tempfile.mkdtemp(prefix=f"{run_id}-", dir=str(logs_root)))
    else:
        run_dir = Path(tempfile.mkdtemp(prefix=f"review-loop-{run_id}-"))

    log(f"仓库: {repo_dir}")
    log(f"初始变更统计（相对 {base_label}）: +{added} / -{deleted} 行")
    log(
        f"本次配置: reviewers={reviewers}, codex={args.codex_model}({args.codex_effort}), "
        f"gemini_review={args.agy_review_model}, gemini_fix={args.agy_model}, "
        f"max_rounds={args.max_rounds}, dry_run={args.dry_run}, "
        f"committed_only={args.committed_only}"
    )
    if args.keep_logs:
        log(f"日志目录: {run_dir}")

    exit_code = 0
    try:
        exit_code = _execute_loop(
            args=args,
            adapters=adapters,
            chunking=chunking,
            repo_dir=repo_dir,
            git_dir=git_dir,
            run_dir=run_dir,
            reviewers=reviewers,
            initial_tree=initial_worktree,
            round1_target_tree=round1_target_tree,
            diff_base=diff_base,
            base_label=base_label,
        )
        return exit_code
    finally:
        if not args.keep_logs and exit_code == 0:
            shutil.rmtree(run_dir, ignore_errors=True)


def _execute_loop(
    *,
    args: argparse.Namespace,
    adapters: Any,
    chunking: Any,
    repo_dir: Path,
    git_dir: Path,
    run_dir: Path,
    reviewers: list[str],
    initial_tree: str,
    round1_target_tree: str,
    diff_base: str,
    base_label: str,
) -> int:

    extra_rules_text = ""
    if args.rules:
        rules_path = Path(args.rules).expanduser().resolve()
        if rules_path.is_file():
            extra_rules_text = f"\n## 额外规范文件（{rules_path}）\n" + rules_path.read_text(encoding="utf-8")
        else:
            log(f"⚠️ 未找到额外规范文件: {rules_path}")

    spec_paths: list[Path] = []
    for raw_spec in args.spec:
        sp = Path(raw_spec).expanduser().resolve()
        if not sp.is_file():
            print(f"错误: 指定的 --spec 文件不存在: {sp}", file=sys.stderr)
            return 2
        spec_paths.append(sp)

    spec_section = ""
    if spec_paths:
        spec_list = "\n".join(f"- `{p}`" for p in spec_paths)
        spec_section = (
            "\n## 实施方案 / 需求文档（按需查阅）\n"
            f"{spec_list}\n"
            "- 仅在核对本分片涉及的业务契约、状态机、错误码或边界约定时按需查阅相关章节，**严禁通读无关章节**。\n"
        )

    ledger: dict[str, Any] = {
        "fixed": [],
        "wont_fix": [],
        "ask_human": [],
        "pending_fix": [],
        "unclosed_fixes": [],
        "rounds": [],
    }
    warnings: list[str] = []

    current_tree = round1_target_tree
    prev_round_tree = diff_base
    rounds_run = 0
    stop_reason = "FUSE: 达到最大轮次上限"
    exit_code = 0
    needs_verification = False
    converged = False

    review_schema = SCHEMAS_DIR / "review.schema.json"
    triage_schema = SCHEMAS_DIR / "triage.schema.json"

    for round_num in range(1, args.max_rounds + 1):
        rounds_run = round_num
        log(f"================ Round {round_num}/{args.max_rounds} ================")

        chunks_dir = run_dir / f"round-{round_num}-chunks"
        chunks, skipped_noise, skipped_tests = chunking.stream_diff_chunks_to_dir(
            repo_dir=repo_dir,
            from_ref=prev_round_tree,
            to_ref=current_tree,
            out_dir=chunks_dir,
            prefix=f"round-{round_num}-chunk",
            max_lines=args.chunk_max_lines,
            max_chars=args.chunk_max_chars,
            extra_excludes=tuple(args.exclude),
            include_tests=args.include_tests,
        )
        if not chunks:
            if needs_verification:
                stop_reason = (
                    f"FUSE: Round {round_num} 上轮修复增量全部被过滤（未产生可复审生产 diff），"
                    "无法确认修复已复验"
                )
                log(stop_reason)
                exit_code = 1
            elif ledger["ask_human"] or ledger["unclosed_fixes"]:
                stop_reason = f"FUSE: Round {round_num} 存在未闭合事项，无法收敛"
                log(stop_reason)
                exit_code = 1
            elif skipped_tests and not args.include_tests:
                stop_reason = (
                    f"Round {round_num} 仅含 {len(skipped_tests)} 个测试文件改动"
                    "（默认已跳过，无生产代码增量；如需评审请加 --include-tests），提前收敛"
                )
                log(stop_reason)
                converged = True
            else:
                stop_reason = (
                    f"BLOCKED: Round {round_num} 过滤后无可评审改动"
                    f"（skipped_noise={len(skipped_noise)}, skipped_tests={len(skipped_tests)}），请核对过滤规则或 --base"
                )
                log(stop_reason)
                exit_code = 1
            break

        total_chunks = len(chunks)
        total_chunk_files = sum(len(c.files) for c in chunks)
        total_chunk_add = sum(c.added for c in chunks)
        total_chunk_del = sum(c.deleted for c in chunks)
        if skipped_tests:
            log(f"默认跳过 {len(skipped_tests)} 个测试文件（如需评审请加 --include-tests）")
        if skipped_noise:
            log(f"自动跳过 {len(skipped_noise)} 个二进制/噪音/排除文件")

        if round_num == 1:
            base_round_rules = (
                "## 本轮聚焦（Round 1 全量初审）\n"
                "- 全面审视本次变更的功能正确性、数据一致性、并发/事务隐患、安全问题及规范遵守情况。\n"
                "- 同样遵守“严禁凑数、给出具体触发路径”的原则。"
            )
        else:
            base_round_rules = (
                f"## 本轮聚焦（Round {round_num} 增量复审 — 严格收敛规则）\n"
                "- 下方 Diff 仅展示上一轮 Fixer 所做的修复改动。\n"
                "- **只检查两件事**：(1) 上一轮 `fixed` 中的问题是否真正修到位；(2) 修复过程是否引入了新的 P0/P1 Bug 或过度复杂代码。\n"
                "- **严格禁止**重提 Ledger 中已列在 `wont_fix` 或 `ask_human` 里的条目。\n"
                "- **严格禁止**在复审阶段发散新的风格类/脑洞类 P2 建议；如果没有新 Bug，请直接返回空 `findings` 和 `LGTM`。"
            )

        global_map_section = ""
        if total_chunks > 1:
            map_lines: list[str] = []
            for c_item in chunks:
                map_lines.append(
                    f"- [分片 {c_item.index}] {c_item.label} (+{c_item.added}/-{c_item.deleted}): "
                    + ", ".join(c_item.files)
                )
            map_text = "\n".join(map_lines)
            if len(map_text) > 6_000:
                map_text = map_text[:6_000] + "\n... [GLOBAL FILE MAP TRUNCATED] ..."
            global_map_section = (
                "\n### 全分支变更文件地图（仅供跨模块核对参考）\n"
                f"{map_text}\n"
            )

        # Spill rendered prompts to disk one chunk at a time directly from streamed diff files.
        chunk_prompt_paths: dict[int, Path] = {}
        for ch in chunks:
            if total_chunks > 1:
                shard_rules = (
                    f"\n## 分片评审边界（第 {ch.index}/{total_chunks} 片：{ch.label}）\n"
                    f"- 本轮共变更 {total_chunk_files} 个文件（+{total_chunk_add}/-{total_chunk_del} 行），已按目录/模块拆分为 {total_chunks} 片并行评审。\n"
                    f"- **你只负责评审下方本分片包含的 {len(ch.files)} 个文件**，其他分片由并发 Reviewer 负责。\n"
                    f"- **严控工具调用范围**：仅在需要核实本分片代码的直接调用方、接口签名或事务/并发约束时按需只读查阅直接依赖（可参考下方文件地图定位），**严禁**漫无目的遍历仓库或其他分片文件。"
                    f"{global_map_section}"
                )
            else:
                shard_rules = ""

            trunc_note = (
                "\n（注意：单文件 Diff 超长已截断，请仅对本分片涉及文件按需只读补充查阅）"
                if ch.truncated
                else ""
            )
            scope_note = f"本片变更统计（{len(ch.files)} 个文件，+{ch.added}/-{ch.deleted} 行）：{trunc_note}\n```\n{ch.stat}\n```"
            diff_content = (
                ch.diff_file.read_text(encoding="utf-8")
                if ch.diff_file is not None and ch.diff_file.exists()
                else ch.diff_text
            )
            prompt_text = render_template(
                PROMPTS_DIR / "reviewer.md",
                {
                    "ROUND": str(round_num),
                    "ROUND_SPECIFIC_RULES": base_round_rules + shard_rules + spec_section + extra_rules_text,
                    "LEDGER_JSON": json.dumps(ledger, ensure_ascii=False, indent=2),
                    "DIFF_SCOPE_NOTE": scope_note,
                    "DIFF_CONTENT": diff_content,
                },
            )
            prompt_file = run_dir / f"round-{round_num}-chunk-{ch.index}-prompt.md"
            prompt_file.write_text(prompt_text, encoding="utf-8")
            chunk_prompt_paths[ch.index] = prompt_file
            ch.diff_text = ""
            if ch.diff_file is not None and not args.keep_logs:
                ch.diff_file.unlink(missing_ok=True)
            del diff_content, prompt_text

        # Step 1: Parallel read-only dual review (with sharding for large diffs)
        if total_chunks > 1:
            log(
                f"Step 1: 大改动自动拆分为 {total_chunks} 个分片并行评审 "
                f"({', '.join(reviewers)}，每模型并发上限 {args.chunk_workers}) ..."
            )
            for ch in chunks:
                log(f"  · 分片 {ch.index}/{total_chunks}: {ch.label} ({len(ch.files)} 文件, +{ch.added}/-{ch.deleted})")
        else:
            log(f"Step 1: 并行启动 Reviewer ({', '.join(reviewers)}) ...")

        semaphores = {rv: threading.Semaphore(args.chunk_workers) for rv in reviewers}
        per_rv_findings: dict[str, list[dict[str, Any]]] = {rv: [] for rv in reviewers}
        per_rv_summaries: dict[str, list[str]] = {rv: [] for rv in reviewers}
        per_rv_success_chunks: dict[str, int] = {rv: 0 for rv in reviewers}
        chunk_covered: dict[int, int] = {ch.index: 0 for ch in chunks}

        def _run_one(rv: str, ch: Any) -> Any:
            with semaphores[rv]:
                prompt_text = chunk_prompt_paths[ch.index].read_text(encoding="utf-8")
                try:
                    if rv == "codex":
                        return adapters.run_codex_review(
                            repo_dir,
                            prompt_text,
                            review_schema,
                            args.codex_model,
                            args.codex_effort,
                            args.timeout,
                        )
                    return adapters.run_agy_structured(
                        repo_dir,
                        prompt_text,
                        review_schema,
                        ("summary", "findings"),
                        args.agy_review_model,
                        "gemini",
                        args.timeout,
                    )
                except getattr(adapters, "CancelledError", RuntimeError) as exc:
                    return adapters.AgentResult(
                        provider=rv,
                        ok=False,
                        data=None,
                        raw_stdout="",
                        raw_stderr="",
                        duration_sec=0.0,
                        error=str(exc),
                    )

        seen_finding_ids: set[str] = set()
        max_pool = max(1, len(reviewers) * min(args.chunk_workers, total_chunks))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_pool) as pool:
            future_map = {
                pool.submit(_run_one, rv, ch): (rv, ch)
                for ch in chunks
                for rv in reviewers
            }

            for fut in concurrent.futures.as_completed(list(future_map)):
                # Pop immediately so completed Future objects (and raw subprocess outputs) are freed right away.
                rv, ch = future_map.pop(fut)
                res = fut.result()
                tag = f"{rv} [{ch.index}/{total_chunks}]" if total_chunks > 1 else rv
                if res.ok and res.data is not None:
                    raw_findings = res.data.get("findings", [])
                    per_rv_success_chunks[rv] += 1
                    chunk_covered[ch.index] += 1
                    per_rv_summaries[rv].append(res.data.get("summary", ""))
                    for idx_f, item in enumerate(raw_findings, 1):
                        enriched = dict(item)
                        base_fid = str(enriched.get("id") or f"F{idx_f}").strip()
                        prefix = f"{rv}-C{ch.index}-" if total_chunks > 1 else f"{rv}-"
                        cand_fid = f"{prefix}{base_fid}"
                        if cand_fid in seen_finding_ids:
                            cand_fid = f"{cand_fid}-{idx_f}"
                        seen_finding_ids.add(cand_fid)
                        enriched["id"] = cand_fid
                        per_rv_findings[rv].append(enriched)
                    log(
                        f"  ✓ {tag} 完成 ({res.duration_sec:.1f}s) — 发现 {len(raw_findings)} 条"
                        + (f": {res.data.get('summary', '')}" if total_chunks == 1 else f" ({ch.label})")
                    )
                    (run_dir / f"round-{round_num}-{rv}-chunk-{ch.index}.json").write_text(
                        json.dumps(res.data, ensure_ascii=False, indent=2), encoding="utf-8"
                    )
                else:
                    warn = (
                        f"Round {round_num} {tag} ({ch.label}) 评审失败 ({res.duration_sec:.1f}s): {res.error}"
                    )
                    log(f"  ✗ {warn}")
                    warnings.append(warn)
                    (run_dir / f"round-{round_num}-{rv}-chunk-{ch.index}-error.txt").write_text(
                        f"ERROR: {res.error}\n\nSTDOUT:\n{res.raw_stdout}\n\nSTDERR:\n{res.raw_stderr}",
                        encoding="utf-8",
                    )
                del res, fut

        reviewer_outputs: dict[str, Any] = {}
        for rv in reviewers:
            if per_rv_success_chunks[rv] > 0:
                summaries = [s for s in per_rv_summaries[rv] if s and s != "LGTM"]
                merged_summary = "；".join(summaries[:5]) if summaries else "LGTM"
                reviewer_outputs[rv] = {
                    "summary": merged_summary,
                    "completed_chunks": f"{per_rv_success_chunks[rv]}/{total_chunks}",
                    "findings": per_rv_findings[rv],
                }
                if total_chunks > 1:
                    log(
                        f"  ▸ {rv} 汇总: 完成 {per_rv_success_chunks[rv]}/{total_chunks} 片，"
                        f"共发现 {len(per_rv_findings[rv])} 条原始意见"
                    )

        if not reviewer_outputs:
            stop_reason = f"BLOCKED: Round {round_num} 所有 Reviewer 均调用失败，终止流程"
            log(stop_reason)
            exit_code = 1
            break

        # Enforce 100% chunk coverage BEFORE triage or LGTM determination.
        uncovered_chunks = [ch for ch in chunks if chunk_covered.get(ch.index, 0) == 0]
        if uncovered_chunks:
            missed = ", ".join(f"[{ch.index}] {ch.label}" for ch in uncovered_chunks)
            stop_reason = f"BLOCKED: Round {round_num} 存在零覆盖分片（{missed}），拒绝继续裁决或宣布通过"
            log(stop_reason)
            exit_code = 1
            break

        total_raw_findings = sum(len(v.get("findings", [])) for v in reviewer_outputs.values())
        if total_raw_findings == 0:
            needs_verification = False
            if ledger["ask_human"] or ledger["unclosed_fixes"]:
                stop_reason = (
                    f"FUSE: Round {round_num} 无新增评审意见，但仍有 "
                    f"{len(ledger['ask_human'])} 项未决 ASK_HUMAN / {len(ledger['unclosed_fixes'])} 项未闭合修复"
                )
                log(stop_reason)
                exit_code = 1
            else:
                stop_reason = f"Round {round_num} 评审全部 LGTM（0 问题），顺利收敛！"
                log(stop_reason)
                converged = True
                exit_code = 0
            break

        # Step 2: Gemini 4 Triage / ROI Gate
        triage_timeout = max(args.timeout, 900) if total_raw_findings >= 20 else args.timeout
        log(f"Step 2: 启动 Gemini 4 ({args.agy_model}) 进行去重核实与 ROI 裁决（共 {total_raw_findings} 条原始意见，timeout={triage_timeout}s）...")
        triage_prompt = render_template(
            PROMPTS_DIR / "triage.md",
            {
                "ROUND": str(round_num),
                "SPEC_SECTION": spec_section,
                "LEDGER_JSON": json.dumps(ledger, ensure_ascii=False, indent=2),
                "REVIEWER_FINDINGS_JSON": json.dumps(reviewer_outputs, ensure_ascii=False, indent=2),
            },
        )
        triage_res = adapters.run_agy_structured(
            repo_dir=repo_dir,
            prompt=triage_prompt,
            schema_path=triage_schema,
            required_keys=("summary", "decisions"),
            model=args.agy_model,
            role_name="gemini-triage",
            timeout_sec=triage_timeout,
        )
        if not triage_res.ok or triage_res.data is None:
            warn = f"Round {round_num} Triage 裁决失败: {triage_res.error}"
            log(f"  ✗ {warn}")
            warnings.append(warn)
            (run_dir / f"round-{round_num}-triage-error.txt").write_text(
                f"ERROR: {triage_res.error}\n\nSTDOUT:\n{triage_res.raw_stdout}\n\nSTDERR:\n{triage_res.raw_stderr}",
                encoding="utf-8",
            )
            stop_reason = f"BLOCKED: {warn}"
            exit_code = 1
            break

        triage_data = triage_res.data
        (run_dir / f"round-{round_num}-triage.json").write_text(
            json.dumps(triage_data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        decisions = triage_data.get("decisions", [])
        if not isinstance(decisions, list) or len(decisions) == 0:
            stop_reason = (
                f"BLOCKED: Round {round_num} 收到 {total_raw_findings} 条原始评审意见，"
                "但 Triage 返回空裁决列表，拒绝静默通过"
            )
            log(stop_reason)
            exit_code = 1
            break

        valid_verdicts = {"FIX", "SIMPLIFY", "WONT_FIX", "ASK_HUMAN"}
        bad_verdicts = [d.get("verdict") for d in decisions if not isinstance(d, dict) or d.get("verdict") not in valid_verdicts]
        if bad_verdicts:
            stop_reason = f"BLOCKED: Round {round_num} Triage 返回非法裁决值: {bad_verdicts[:5]}"
            log(stop_reason)
            exit_code = 1
            break

        # Enforce 100% coverage of every original reviewer finding ID (supports many-to-one dedup).
        expected_finding_ids = {
            str(f["id"]).strip()
            for v in reviewer_outputs.values()
            for f in v.get("findings", [])
            if isinstance(f, dict) and f.get("id")
        }
        covered_finding_ids: set[str] = set()
        for d in decisions:
            fids = d.get("finding_ids")
            if isinstance(fids, list):
                for fid in fids:
                    if isinstance(fid, str) and fid.strip():
                        covered_finding_ids.add(fid.strip())
        missing_finding_ids = sorted(expected_finding_ids - covered_finding_ids)
        if missing_finding_ids:
            stop_reason = (
                f"BLOCKED: Round {round_num} Triage 漏裁以下原始评审条目（finding_ids 未覆盖）: "
                + ", ".join(missing_finding_ids[:20])
            )
            log(stop_reason)
            exit_code = 1
            break

        to_fix = [d for d in decisions if d.get("verdict") in ("FIX", "SIMPLIFY")]
        wont_fix = [d for d in decisions if d.get("verdict") == "WONT_FIX"]
        ask_human = [d for d in decisions if d.get("verdict") == "ASK_HUMAN"]

        log(
            f"  ✓ Triage 完成 ({triage_res.duration_sec:.1f}s): "
            f"FIX/SIMPLIFY={len(to_fix)}, WONT_FIX={len(wont_fix)}, ASK_HUMAN={len(ask_human)}"
        )

        for item in wont_fix:
            ledger["wont_fix"].append({**item, "round": round_num})
        for item in ask_human:
            ledger["ask_human"].append({**item, "round": round_num})

        if not to_fix:
            needs_verification = False
            if ledger["ask_human"] or ledger["unclosed_fixes"]:
                stop_reason = (
                    f"FUSE: Round {round_num} 存在 {len(ledger['ask_human'])} 项未决 ASK_HUMAN 待人工拍板"
                    + (f"及 {len(ledger['unclosed_fixes'])} 项未闭合修复" if ledger["unclosed_fixes"] else "")
                    + "，未闭合"
                )
                log(stop_reason)
                exit_code = 1
            else:
                stop_reason = f"Round {round_num} 经 ROI 裁决后无需要自动修复项，收敛结束！"
                log(stop_reason)
                converged = True
                exit_code = 0
            break

        if args.dry_run:
            for item in to_fix:
                ledger["pending_fix"].append({**item, "round": round_num, "note": "dry-run 未执行修改"})
            stop_reason = (
                f"BLOCKED (dry-run): Round 1 裁决存在 {len(to_fix)} 项待修复"
                + (f"及 {len(ledger['ask_human'])} 项待拍板" if ledger["ask_human"] else "")
                + "（未修改代码，非 PASS）"
            )
            log(stop_reason)
            exit_code = 1
            break

        def _normalize_hook_path(raw: str) -> str:
            p = raw.strip().split("#", 1)[0]
            if ":" in p and not p.startswith("/"):
                p = p.split(":", 1)[0]
            p = p.lstrip("./")
            if p.startswith(("a/", "b/")) and not (repo_dir / p).exists():
                p = p[2:]
            return p

        # Fail closed BEFORE calling Fixer if any FIX/SIMPLIFY decision has an empty target file path.
        empty_file_items = [
            d for d in to_fix if not _normalize_hook_path(str(d.get("file") or ""))
        ]
        if empty_file_items:
            for item in empty_file_items:
                ledger["unclosed_fixes"].append(
                    {
                        **item,
                        "round": round_num,
                        "unclosed_reason": "FIX/SIMPLIFY 决策缺少有效的目标文件路径",
                    }
                )
            ids_str = ", ".join(str(d.get("id", "?")) for d in empty_file_items)
            stop_reason = f"BLOCKED: Round {round_num} 存在缺少目标文件路径的修复决策（{ids_str}），拒绝执行模糊修复"
            log(stop_reason)
            exit_code = 1
            break

        # Step 3: Gemini 4 Fixer (with hot-session resume on check-cmd retries + scoped Java Hook)
        log(f"Step 3: 启动 Gemini 4 ({args.agy_model}) 修复 {len(to_fix)} 条已批准项...")
        pre_fix_tree = snapshot_worktree_tree(repo_dir, git_dir)
        do_not_touch = ledger["wont_fix"] + ledger["ask_human"]

        hook_files_set = {
            norm for d in to_fix if d.get("file") for norm in (_normalize_hook_path(str(d["file"])),) if norm
        }
        extra_feedback = ""
        fixer_conv_id: str | None = None

        fix_succeeded = False
        max_check_attempts = 3 if args.check_cmd else 1
        for attempt in range(1, max_check_attempts + 1):
            if attempt > 1:
                # Expand hook scope to include any companion Java files edited during earlier retry attempts
                mid_tree = snapshot_worktree_tree(repo_dir, git_dir)
                changed_now = run_git(
                    repo_dir, ["diff", "--name-only", pre_fix_tree, mid_tree, "--", "*.java"], check=False
                ).stdout.splitlines()
                hook_files_set.update(p.strip() for p in changed_now if p.strip())
            if attempt > 1 and fixer_conv_id:
                fixer_prompt = (
                    "请继续修复上一轮的改动。不要扩大改动范围，不要触碰 DO_NOT_TOUCH 清单中的条目。\n\n"
                    f"{extra_feedback}\n\n"
                    "修复完成后简要列出修改的文件和改动摘要。"
                )
            else:
                fixer_prompt = render_template(
                    PROMPTS_DIR / "fixer.md",
                    {
                        "ROUND": str(round_num),
                        "APPROVED_FIXES_JSON": json.dumps(to_fix, ensure_ascii=False, indent=2),
                        "DO_NOT_TOUCH_JSON": json.dumps(do_not_touch, ensure_ascii=False, indent=2),
                        "EXTRA_FEEDBACK": extra_feedback,
                    },
                )
            fix_res = adapters.run_agy_fixer(
                repo_dir=repo_dir,
                prompt=fixer_prompt,
                model=args.agy_model,
                mode=args.fixer_mode,
                timeout_sec=args.timeout,
                conversation_id=fixer_conv_id,
                hook_files=sorted(hook_files_set) or None,
            )
            if fix_res.conversation_id:
                fixer_conv_id = fix_res.conversation_id
            (run_dir / f"round-{round_num}-fixer-attempt-{attempt}.txt").write_text(
                fix_res.raw_stdout or fix_res.raw_stderr, encoding="utf-8"
            )
            if not fix_res.ok:
                warn = f"Round {round_num} Fixer 失败: {fix_res.error}"
                log(f"  ✗ {warn}")
                warnings.append(warn)
                break

            resumed_tag = " [热续接]" if attempt > 1 and fixer_conv_id else ""
            log(f"  ✓ Fixer 完成{resumed_tag} ({fix_res.duration_sec:.1f}s)")

            if not args.check_cmd:
                fix_succeeded = True
                break

            check_timeout = args.check_timeout if args.check_timeout is not None else max(300, args.timeout)
            ok_check, check_out = run_check_command(
                repo_dir, args.check_cmd, timeout_sec=check_timeout, adapters_mod=adapters
            )
            (run_dir / f"round-{round_num}-check-attempt-{attempt}.txt").write_text(
                check_out, encoding="utf-8"
            )
            if ok_check:
                log("  ✓ 编译/测试校验通过")
                fix_succeeded = True
                break

            log(f"  ✗ 校验失败 (attempt {attempt}/{max_check_attempts})，将错误反馈给 Fixer 自修...")
            extra_feedback = (
                f"## 编译/校验失败反馈（第 {attempt} 次重试）\n"
                f"执行 `{args.check_cmd}` 失败，请仅修复以下报错（不要扩大改动范围）：\n```\n{check_out}\n```"
            )

        post_fix_tree = snapshot_worktree_tree(repo_dir, git_dir)
        changed_files_set, delta_add, delta_del = compute_diff_summary(
            repo_dir, pre_fix_tree, post_fix_tree
        )
        log(f"  本轮修复实际改动: +{delta_add} / -{delta_del} 行（{len(changed_files_set)} 个文件）")

        # Bloat guard
        budget = sum(max(int(d.get("max_allowed_lines", 0)), 5) for d in to_fix)
        bloat_limit = max(int(budget * args.bloat_multiplier), 40)
        if delta_add > bloat_limit:
            warn = (
                f"Round {round_num} 检测到改动偏大：新增 {delta_add} 行（预算 {budget} 行，警戒线 {bloat_limit} 行），"
                f"建议关注是否存在过度防御代码（本轮前快照: {pre_fix_tree}）。"
            )
            log(f"  ⚠️ {warn}")
            warnings.append(warn)

        has_delta = bool(changed_files_set)
        untouched_items: list[str] = []
        if fix_succeeded and has_delta:
            for item in to_fix:
                norm_target = _normalize_hook_path(str(item.get("file") or ""))
                if not norm_target or norm_target not in changed_files_set:
                    untouched_items.append(f"{item.get('id', '?')}({norm_target or '<empty>'})")
                    ledger["unclosed_fixes"].append(
                        {
                            **item,
                            "round": round_num,
                            "unclosed_reason": f"目标文件 {norm_target or '<empty>'} 未被 Fixer 改动",
                        }
                    )
                else:
                    ledger["fixed"].append({**item, "round": round_num})
            if untouched_items:
                warn = (
                    f"Round {round_num} 以下批准修复项的目标文件未被改动（未记为已修复，熔断停止）: "
                    + ", ".join(untouched_items)
                )
                log(f"  ⚠️ {warn}")
                warnings.append(warn)
        else:
            reason = (
                "Fixer 执行或校验失败"
                if not fix_succeeded
                else "Fixer 未产生任何实际代码改动"
            )
            for item in to_fix:
                ledger["unclosed_fixes"].append(
                    {**item, "round": round_num, "unclosed_reason": reason}
                )

        ledger["rounds"].append(
            {
                "round": round_num,
                "pre_fix_tree": pre_fix_tree,
                "post_fix_tree": post_fix_tree,
                "delta_added": delta_add,
                "delta_deleted": delta_del,
                "fix_succeeded": fix_succeeded,
                "untouched_items": untouched_items,
            }
        )
        (run_dir / "ledger.json").write_text(
            json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        if not fix_succeeded:
            stop_reason = (
                f"FUSE: Round {round_num} 修复或校验未通过，提前停止（日志已自动保留；如需回滚本轮改动："
                f"git diff {pre_fix_tree} / git checkout {pre_fix_tree} -- .）"
            )
            log(stop_reason)
            exit_code = 1
            break

        if not has_delta:
            stop_reason = f"FUSE: Round {round_num} Fixer 未产生实际代码改动，必修项未闭合，熔断停止"
            log(stop_reason)
            exit_code = 1
            break

        if untouched_items:
            stop_reason = (
                f"FUSE: Round {round_num} 存在未触及的目标修复文件（{', '.join(untouched_items)}），"
                "防止增量复审漏审，熔断停止"
            )
            log(stop_reason)
            exit_code = 1
            break

        needs_verification = True
        prev_round_tree = pre_fix_tree
        current_tree = post_fix_tree

        if round_num == args.max_rounds:
            stop_reason = (
                f"FUSE: 已达最大轮次上限 ({args.max_rounds})，"
                f"Round {round_num} 修复改动尚未经下一轮复审验证"
            )
            log(stop_reason)
            exit_code = 1
            break

    # Fail-closed invariant: never exit 0 unless cleanly converged with no unverified or unclosed items.
    if exit_code == 0 and (
        not converged
        or needs_verification
        or ledger["ask_human"]
        or ledger["unclosed_fixes"]
        or ledger["pending_fix"]
    ):
        exit_code = 1

    keep_run_dir = args.keep_logs or exit_code != 0
    report = build_report(
        run_dir=run_dir if keep_run_dir else None,
        base_ref=base_label,
        rounds_run=rounds_run,
        stop_reason=stop_reason,
        ledger=ledger,
        warnings=warnings,
        initial_tree=initial_tree,
    )
    if keep_run_dir:
        (run_dir / "report.md").write_text(report, encoding="utf-8")
        (run_dir / "ledger.json").write_text(
            json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    print("\n" + report)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
