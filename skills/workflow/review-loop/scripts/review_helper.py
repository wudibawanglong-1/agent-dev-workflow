#!/usr/bin/env python3
"""Minimal deterministic git helper for the main-controller review-loop skill.

Provides three subcommands (all emit compact JSON to stdout):
  - init:     resolve base/merge-base, snapshot worktree without mutating index,
              check dirty overlap under --committed-only, filter noise/tests/
              pure R100 renames, stratify large diffs into tier1 (core) and
              tier2 (boilerplate), detect high-risk blast-radius triggers,
              and emit diff file(s) + grouped file map.
  - snapshot: capture current working tree (incl. untracked) as a Git tree SHA.
  - delta:    compute exact diff between --pre and --post (or current worktree),
              write delta diff file, and verify all --expected-files were touched.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

MAX_SINGLE_CHUNK_CHARS = 60_000
LARGE_DIFF_LINES_THRESHOLD = 2500

DEFAULT_NOISE_PATTERNS = (
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "poetry.lock",
    "Cargo.lock",
    "go.sum",
    "composer.lock",
    "Gemfile.lock",
    "*.min.js",
    "*.min.css",
    "*.map",
    "*.svg",
    "*.png",
    "*.jpg",
    "*.jpeg",
    "*.gif",
    "*.webp",
    "*.ico",
    "*.pdf",
    "*.jar",
    "*.class",
    "*.zip",
    "*.gz",
    "*.woff",
    "*.woff2",
    "*.ttf",
)

# Conservative boilerplate suffixes/dirs: only pure data models & mappers go to tier2.
# Core logic, services, controllers, consumers, configs, SQL/XML always stay in tier1.
BOILERPLATE_SUFFIXES = (
    "DTO.java",
    "Dto.java",
    "VO.java",
    "Vo.java",
    "PO.java",
    "DO.java",
    "Entity.java",
    "Req.java",
    "Request.java",
    "Resp.java",
    "Response.java",
    "Param.java",
    "Params.java",
    "Query.java",
    "Cmd.java",
    "Command.java",
    "Enum.java",
    "Enums.java",
    "Constant.java",
    "Constants.java",
    "Converter.java",
    "Assembler.java",
    "Event.java",
    "Msg.java",
    "Message.java",
)

BOILERPLATE_DIR_SEGMENTS = (
    "/dto/",
    "/vo/",
    "/model/",
    "/entity/",
    "/enums/",
    "/constant/",
    "/constants/",
    "/converter/",
    "/assembler/",
    "/req/",
    "/resp/",
    "/request/",
    "/response/",
    "/types/",
)

CORE_FORCE_KEYWORDS = (
    "Service",
    "Controller",
    "Consumer",
    "Producer",
    "Listener",
    "Handler",
    "Manager",
    "Facade",
    "Client",
    "Feign",
    "Dubbo",
    "Rpc",
    "Repository",
    "Dao",
    "DAO",
    "Mapper",
    "Config",
    "Configuration",
    "Aspect",
    "Interceptor",
    "Filter",
    "Guard",
    "Lock",
    "Job",
    "Task",
    "Scheduler",
    "StateMachine",
)

BLAST_RADIUS_SHARED_SEGMENTS = (
    "/libraries/",
    "/library/",
    "/commons/",
    "/common/",
    "/shared/",
    "/starter/",
    "/starters/",
    "/sdk/",
    "/core/",
    "/api/",
    "/spi/",
    "/proto/",
    "/schema/",
)

BLAST_RADIUS_BUILD_FILES = (
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "settings.gradle",
    "settings.gradle.kts",
    "package.json",
    "go.mod",
    "Cargo.toml",
    "pyproject.toml",
    "requirements.txt",
)

BLAST_RADIUS_INFRA_EXTENSIONS = (".sql", ".lua", ".proto", ".avsc", ".graphql", ".thrift")

BLAST_RADIUS_INFRA_KEYWORDS = (
    "Serializer",
    "Deserializer",
    "Codec",
    "Feign",
    "Dubbo",
    "Rpc",
    "Client",
    "Configuration",
    "Properties",
    "Listener",
    "Consumer",
    "Producer",
    "Publisher",
    "Aspect",
    "Interceptor",
    "Filter",
    "Lock",
    "ThreadPool",
    "Scheduler",
    "Redis",
    "Redisson",
    "Rabbit",
    "Kafka",
    "Mongo",
    "Transaction",
)

MODULE_CONTAINER_ROOTS = ("apps", "modules", "services", "packages", "libraries")

NON_SKIPPABLE_RENAME_DIR_SEGMENTS = (
    "/resources/",
    "/meta-inf/",
    "/web-inf/",
    "/config/",
    "/configs/",
    "/migrations/",
    "/db/migration/",
    "/scripts/",
    "/manifests/",
    "/helm/",
    "/k8s/",
    "/deploy/",
    "/.github/",
    "/spi/",
)

NON_SKIPPABLE_RENAME_EXTENSIONS = (
    ".properties",
    ".yml",
    ".yaml",
    ".xml",
    ".json",
    ".toml",
    ".sql",
    ".lua",
    ".proto",
    ".avsc",
    ".graphql",
    ".thrift",
    ".factories",
    ".imports",
    ".sh",
    ".conf",
    ".ini",
    ".cfg",
    ".gradle",
    ".kts",
)

NON_SKIPPABLE_RENAME_FILENAMES = (
    "spring.factories",
    "autoconfiguration.imports",
    "dockerfile",
    "makefile",
    *BLAST_RADIUS_BUILD_FILES,
)


@dataclass(frozen=True)
class FileChange:
    path: str
    git_paths: tuple[str, ...]
    added: int
    deleted: int
    is_binary: bool
    is_test: bool
    is_pure_rename: bool
    tier: str  # "core" | "boilerplate"

    @property
    def total_lines(self) -> int:
        return self.added + self.deleted


def run_git(
    repo_dir: Path,
    args: list[str],
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    merged = os.environ.copy()
    if env:
        merged.update(env)
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        env=merged,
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
    """Create a Git tree SHA for current worktree (incl. untracked) without touching index."""
    fd, tmp_idx = tempfile.mkstemp(prefix="review-loop-idx-")
    os.close(fd)
    try:
        real_index = git_dir / "index"
        if real_index.exists():
            shutil.copy2(real_index, tmp_idx)
        else:
            os.unlink(tmp_idx)
        env = {"GIT_INDEX_FILE": tmp_idx}
        run_git(repo_dir, ["add", "-A"], env=env)
        return run_git(repo_dir, ["write-tree"], env=env).stdout.strip()
    finally:
        if os.path.exists(tmp_idx):
            os.unlink(tmp_idx)


def is_test_file(path: str) -> bool:
    norm = f"/{path.lstrip('/')}"
    norm_lower = norm.lower()
    # Production source trees take precedence over filename/package heuristics
    # (e.g. src/main/java/.../rpc/test/PayInfoController.java is production code).
    if "/src/main/" in norm_lower:
        return False
    name = Path(path).name
    if any(seg in norm_lower for seg in ("/src/test/", "/src/testfixtures/", "/src/it/", "/tests/", "/__tests__/")):
        return True
    if norm_lower.startswith("/test/"):
        return True
    if name.endswith(("Test.java", "Tests.java", "IT.java", "Test.kt", "_test.py", "_test.go")):
        return True
    if name.startswith("test_") and name.endswith(".py"):
        return True
    return ".test." in name or ".spec." in name


def _rename_module_scope(path: str) -> str:
    bucket = module_bucket(path)
    if bucket:
        return bucket
    norm = path.lstrip("/")
    if "/src/" in norm:
        return norm.split("/src/", 1)[0]
    parts = Path(norm).parts
    return parts[0] if len(parts) > 1 else ""


def _is_resource_or_assembly_path(path: str) -> bool:
    norm_lower = f"/{path.lstrip('/').lower()}"
    name_lower = Path(path).name.lower()
    ext_lower = Path(path).suffix.lower()
    if any(seg in norm_lower for seg in NON_SKIPPABLE_RENAME_DIR_SEGMENTS):
        return True
    if ext_lower in NON_SKIPPABLE_RENAME_EXTENSIONS:
        return True
    if name_lower in NON_SKIPPABLE_RENAME_FILENAMES or name_lower.endswith(".imports"):
        return True
    return False


def is_skippable_pure_rename(old_path: str, new_path: str) -> bool:
    """Only allow 0-token skipping for intra-module pure code renames.
    Cross-module moves, production resources/assembly/config files, and test<->prod moves
    must always remain in review scope."""
    if _rename_module_scope(old_path) != _rename_module_scope(new_path):
        return False
    if is_test_file(old_path) != is_test_file(new_path):
        return False
    if _is_resource_or_assembly_path(old_path) or _is_resource_or_assembly_path(new_path):
        return False
    return True


def classify_tier(path: str) -> str:
    """Return 'boilerplate' only for conservative pure data/mapper files; else 'core'."""
    name = Path(path).name
    stem = Path(path).stem
    norm = f"/{path.lstrip('/').lower()}"
    ext = Path(path).suffix.lower()

    if ext in (".sql", ".lua", ".xml", ".yml", ".yaml", ".properties", ".toml", ".sh"):
        return "core"
    if any(kw in stem for kw in CORE_FORCE_KEYWORDS):
        return "core"
    if name.endswith(BOILERPLATE_SUFFIXES):
        return "boilerplate"
    if ext in (".java", ".kt", ".ts", ".d.ts", ".go", ".py") and any(
        seg in norm for seg in BOILERPLATE_DIR_SEGMENTS
    ):
        return "boilerplate"
    return "core"


def should_exclude(path: str, is_binary: bool, extra_excludes: tuple[str, ...]) -> bool:
    if is_binary:
        return True
    name = Path(path).name
    for pat in DEFAULT_NOISE_PATTERNS + extra_excludes:
        if fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(path, pat):
            return True
    return False


def module_bucket(path: str) -> str | None:
    parts = Path(path).parts
    if len(parts) >= 2 and parts[0] in MODULE_CONTAINER_ROOTS:
        return f"{parts[0]}/{parts[1]}"
    return None


def detect_blast_radius(
    kept: list[FileChange],
    explicit_flag: bool | None = None,
) -> tuple[bool, list[dict[str, object]]]:
    """Deterministically flag changes likely to affect callers/consumers outside the diff.
    Evaluates BOTH rename endpoints (fc.git_paths) so cross-module moves and prod->test moves
    never escape blast-radius analysis."""
    if explicit_flag is False:
        return False, []

    prod_files = [fc for fc in kept if not fc.is_test]
    shared_files: list[str] = []
    build_files: list[str] = []
    infra_files: list[str] = []
    module_files: dict[str, list[str]] = {}

    for fc in prod_files:
        endpoints = fc.git_paths or (fc.path,)
        for ep in endpoints:
            norm = f"/{ep.lstrip('/').lower()}"
            name = Path(ep).name
            stem = Path(ep).stem
            ext = Path(ep).suffix.lower()

            if any(seg in norm for seg in BLAST_RADIUS_SHARED_SEGMENTS):
                shared_files.append(ep)
            if name in BLAST_RADIUS_BUILD_FILES:
                build_files.append(ep)
            if (
                ext in BLAST_RADIUS_INFRA_EXTENSIONS
                or _is_resource_or_assembly_path(ep)
                or (fc.tier == "core" and any(kw in stem for kw in BLAST_RADIUS_INFRA_KEYWORDS))
            ):
                infra_files.append(ep)

            bucket = module_bucket(ep)
            if bucket and fc.tier == "core":
                module_files.setdefault(bucket, []).append(ep)

    triggers: list[dict[str, object]] = []
    if explicit_flag is True:
        triggers.append({"reason": "explicit_flag", "files": []})
    if shared_files:
        triggers.append({"reason": "shared_module", "files": sorted(set(shared_files))})
    if build_files:
        triggers.append({"reason": "dependency_or_build", "files": sorted(set(build_files))})
    if infra_files:
        triggers.append({"reason": "contract_or_infra", "files": sorted(set(infra_files))})
    if len(module_files) >= 2:
        sample = [files[0] for _, files in sorted(module_files.items())]
        triggers.append(
            {
                "reason": "cross_module",
                "modules": sorted(module_files),
                "files": sample,
            }
        )

    return bool(triggers), triggers


def parse_numstat_z(raw: str) -> list[FileChange]:
    tokens = raw.split("\0")
    changes: list[FileChange] = []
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
        is_rename = False
        if path_s == "":
            if i + 2 >= n:
                break
            old_path, new_path = tokens[i + 1], tokens[i + 2]
            i += 3
            path = new_path
            is_rename = old_path != new_path
            git_paths = (old_path, new_path) if is_rename else (new_path,)
        else:
            path = path_s
            git_paths = (path_s,)
            i += 1
        is_binary = add_s == "-" or del_s == "-"
        added = int(add_s) if add_s.isdigit() else 0
        deleted = int(del_s) if del_s.isdigit() else 0
        is_pure_rename = (
            is_rename
            and not is_binary
            and added == 0
            and deleted == 0
            and is_skippable_pure_rename(git_paths[0], git_paths[-1])
        )
        # Classify renames using BOTH endpoints: test-only ONLY when all endpoints are test paths,
        # and keep 'core' tier if ANY endpoint classifies as core.
        all_endpoints_test = all(is_test_file(p) for p in git_paths)
        merged_tier = "core" if any(classify_tier(p) == "core" for p in git_paths) else "boilerplate"
        changes.append(
            FileChange(
                path=path,
                git_paths=git_paths,
                added=added,
                deleted=deleted,
                is_binary=is_binary,
                is_test=all_endpoints_test,
                is_pure_rename=is_pure_rename,
                tier=merged_tier,
            )
        )
    return changes


def _git_diff_char_len(repo_dir: Path, from_ref: str, to_ref: str, git_paths: list[str]) -> int:
    """Measure diff byte length by streaming git diff stdout in 64 KiB chunks (O(1) RAM)."""
    dedup = list(dict.fromkeys(git_paths))
    proc = subprocess.Popen(
        ["git", "diff", "-M", from_ref, to_ref, "--", *dedup],
        cwd=str(repo_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    total = 0
    assert proc.stdout is not None
    while True:
        buf = proc.stdout.read(65536)
        if not buf:
            break
        total += len(buf)
    _, err = proc.communicate()
    if proc.returncode != 0:
        raise subprocess.CalledProcessError(
            proc.returncode,
            proc.args,
            stderr=err.decode("utf-8", errors="replace"),
        )
    return total


def _stream_git_diff_to_file(
    repo_dir: Path, from_ref: str, to_ref: str, git_paths: list[str], out_path: Path
) -> bool:
    """Stream git diff directly to out_path without holding full diff in RAM. Returns True if non-empty."""
    dedup = list(dict.fromkeys(git_paths))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    has_non_ws = False
    proc = subprocess.Popen(
        ["git", "diff", "-M", from_ref, to_ref, "--", *dedup],
        cwd=str(repo_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None
    with out_path.open("wb") as fh:
        while True:
            buf = proc.stdout.read(65536)
            if not buf:
                break
            if not has_non_ws and buf.strip():
                has_non_ws = True
            fh.write(buf)
    _, err = proc.communicate()
    if proc.returncode != 0:
        raise subprocess.CalledProcessError(
            proc.returncode,
            proc.args,
            stderr=err.decode("utf-8", errors="replace"),
        )
    return has_non_ws


def git_diff_for_paths(repo_dir: Path, from_ref: str, to_ref: str, git_paths: list[str]) -> str:
    dedup = list(dict.fromkeys(git_paths))
    return run_git(repo_dir, ["diff", "-M", from_ref, to_ref, "--", *dedup]).stdout


def chunk_label(files: list[FileChange], tier: str) -> str:
    if not files:
        return "empty"
    if len(files) == 1:
        label = files[0].path
    else:
        parents = [str(Path(f.path).parent) for f in files]
        try:
            common = os.path.commonpath(parents)
        except ValueError:
            common = ""
        label = common if (common and common != ".") else f"{Path(files[0].path).parent} 等"
    if len(label) > 60:
        label = "..." + label[-57:]
    if all(f.is_test for f in files):
        return f"[test] {label}"
    if tier == "boilerplate":
        return f"[tier2-boilerplate] {label}"
    return label


def split_oversized_file_diff(
    diff_text: str, max_chars: int = MAX_SINGLE_CHUNK_CHARS
) -> list[str]:
    """Split an oversized single-file unified diff by hunks (and lines for giant hunks)
    so every line of the change is covered without dropping tail content."""
    if len(diff_text) <= max_chars:
        return [diff_text]

    lines = diff_text.splitlines(keepends=True)
    header_lines: list[str] = []
    hunks: list[list[str]] = []
    for ln in lines:
        if ln.startswith("@@ "):
            hunks.append([ln])
        elif hunks:
            hunks[-1].append(ln)
        else:
            header_lines.append(ln)

    header = "".join(header_lines)
    if len(header) > max_chars // 2:
        header = header[: max_chars // 2]
        if header and not header.endswith("\n"):
            header += "\n"

    budget = max(64, max_chars - len(header))
    parts: list[str] = []

    if not hunks:
        cur_buf: list[str] = []
        cur_len = 0
        for ln in lines:
            if len(ln) > max_chars:
                if cur_buf:
                    parts.append("".join(cur_buf))
                    cur_buf, cur_len = [], 0
                for start in range(0, len(ln), max_chars):
                    parts.append(ln[start : start + max_chars])
                continue
            if cur_buf and cur_len + len(ln) > max_chars:
                parts.append("".join(cur_buf))
                cur_buf, cur_len = [], 0
            cur_buf.append(ln)
            cur_len += len(ln)
        if cur_buf:
            parts.append("".join(cur_buf))
        return parts or [diff_text]

    cur_hunks: list[str] = []
    cur_len = 0

    def _flush_cur() -> None:
        nonlocal cur_hunks, cur_len
        if cur_hunks:
            parts.append(header + "".join(cur_hunks))
            cur_hunks = []
            cur_len = 0

    for hunk_lines in hunks:
        hunk_text = "".join(hunk_lines)
        if len(hunk_text) <= budget:
            if cur_hunks and cur_len + len(hunk_text) > budget:
                _flush_cur()
            cur_hunks.append(hunk_text)
            cur_len += len(hunk_text)
            continue

        _flush_cur()
        hunk_hdr = hunk_lines[0]
        body_lines = hunk_lines[1:]
        sub_idx = 0
        sub_buf: list[str] = []
        sub_len = 0

        def _cont_hdr(idx: int) -> str:
            if idx == 0:
                return hunk_hdr
            base = hunk_hdr.rstrip("\r\n")
            return f"{base} [continued part {idx + 1}]\n"

        active_hdr = _cont_hdr(0)
        line_budget = max(128, budget - len(active_hdr))

        for bl in body_lines:
            if len(bl) > line_budget:
                if sub_buf:
                    parts.append(header + active_hdr + "".join(sub_buf))
                    sub_idx += 1
                    active_hdr = _cont_hdr(sub_idx)
                    line_budget = max(128, budget - len(active_hdr))
                    sub_buf, sub_len = [], 0
                pos = 0
                while pos < len(bl):
                    seg = bl[pos : pos + line_budget]
                    parts.append(header + active_hdr + seg)
                    pos += len(seg)
                    sub_idx += 1
                    active_hdr = _cont_hdr(sub_idx)
                    line_budget = max(128, budget - len(active_hdr))
                continue
            if sub_buf and sub_len + len(bl) > line_budget:
                parts.append(header + active_hdr + "".join(sub_buf))
                sub_idx += 1
                active_hdr = _cont_hdr(sub_idx)
                line_budget = max(128, budget - len(active_hdr))
                sub_buf, sub_len = [], 0
            sub_buf.append(bl)
            sub_len += len(bl)

        if sub_buf:
            parts.append(header + active_hdr + "".join(sub_buf))
        elif sub_idx == 0:
            parts.append(header + active_hdr)

    _flush_cur()
    return parts or [diff_text]


def _plan_chunk_file_lists(
    repo_dir: Path,
    from_ref: str,
    to_ref: str,
    kept: list[FileChange],
    max_lines: int,
    max_chars: int,
    max_files: int,
    max_single_chunk_chars: int = MAX_SINGLE_CHUNK_CHARS,
) -> list[list[FileChange]]:
    """Plan file groupings using only diff char lengths without retaining diff text in memory."""
    if not kept:
        return []
    total_lines = sum(f.total_lines for f in kept)
    if total_lines <= max_lines and len(kept) <= max_files:
        full_len = _git_diff_char_len(repo_dir, from_ref, to_ref, [p for f in kept for p in f.git_paths])
        if full_len <= min(max_chars, max_single_chunk_chars):
            return [kept]

    ordered = sorted(kept, key=lambda f: (f.is_test, str(Path(f.path).parent), f.path))
    dir_groups: list[list[FileChange]] = []
    for fc in ordered:
        key = (fc.is_test, str(Path(fc.path).parent))
        if dir_groups and (dir_groups[-1][0].is_test, str(Path(dir_groups[-1][0].path).parent)) == key:
            dir_groups[-1].append(fc)
        else:
            dir_groups.append([fc])

    units: list[tuple[list[FileChange], int, int]] = []
    for grp in dir_groups:
        grp_lines = sum(f.total_lines for f in grp)
        if len(grp) <= max_files and grp_lines <= max_lines:
            grp_len = _git_diff_char_len(repo_dir, from_ref, to_ref, [p for f in grp for p in f.git_paths])
            if grp_len <= max_chars or len(grp) == 1:
                units.append((grp, grp_lines, grp_len))
                continue
        for fc in grp:
            f_len = _git_diff_char_len(repo_dir, from_ref, to_ref, list(fc.git_paths))
            units.append(([fc], fc.total_lines, f_len))

    packed: list[list[FileChange]] = []
    cur_files: list[FileChange] = []
    cur_lines = 0
    cur_chars = 0
    cur_is_test: bool | None = None

    for u_files, u_lines, u_chars in units:
        u_is_test = u_files[0].is_test
        exceed = cur_files and (
            cur_is_test != u_is_test
            or len(cur_files) + len(u_files) > max_files
            or cur_lines + u_lines > max_lines
            or cur_chars + u_chars > max_chars
        )
        if exceed:
            packed.append(cur_files)
            cur_files, cur_lines, cur_chars, cur_is_test = [], 0, 0, None
        cur_files.extend(u_files)
        cur_lines += u_lines
        cur_chars += u_chars
        cur_is_test = u_is_test
    if cur_files:
        packed.append(cur_files)
    return packed


def _iter_chunk_payloads(
    repo_dir: Path,
    from_ref: str,
    to_ref: str,
    kept: list[FileChange],
    max_lines: int,
    max_chars: int,
    max_files: int,
    max_single_chunk_chars: int = MAX_SINGLE_CHUNK_CHARS,
):
    """Yield (files, diff_text, truncated, part_suffix) lazily one chunk at a time."""
    packed = _plan_chunk_file_lists(
        repo_dir,
        from_ref,
        to_ref,
        kept,
        max_lines,
        max_chars,
        max_files,
        max_single_chunk_chars=max_single_chunk_chars,
    )
    for files in packed:
        diff_text = git_diff_for_paths(repo_dir, from_ref, to_ref, [p for f in files for p in f.git_paths])
        if len(diff_text) <= max_single_chunk_chars:
            yield files, diff_text, False, ""
            continue
        if len(files) > 1:
            del diff_text
            for fc in files:
                f_diff = git_diff_for_paths(repo_dir, from_ref, to_ref, list(fc.git_paths))
                parts = split_oversized_file_diff(f_diff, max_chars=max_single_chunk_chars)
                del f_diff
                for p_idx, part_diff in enumerate(parts, 1):
                    suffix = f" [part {p_idx}/{len(parts)}]" if len(parts) > 1 else ""
                    yield [fc], part_diff, False, suffix
        else:
            parts = split_oversized_file_diff(diff_text, max_chars=max_single_chunk_chars)
            del diff_text
            for p_idx, part_diff in enumerate(parts, 1):
                suffix = f" [part {p_idx}/{len(parts)}]" if len(parts) > 1 else ""
                yield files, part_diff, False, suffix


def _stream_file_diff_parts_to_dir(
    repo_dir: Path,
    from_ref: str,
    to_ref: str,
    git_paths: list[str],
    next_path_fn,
    max_chars: int = MAX_SINGLE_CHUNK_CHARS,
) -> list[Path]:
    """Stream git diff line-by-line for an oversized file and flush each completed <= max_chars
    part directly to disk, keeping peak RAM O(max_chars) even for multi-MB single-file diffs."""
    dedup = list(dict.fromkeys(git_paths))
    proc = subprocess.Popen(
        ["git", "diff", "-M", from_ref, to_ref, "--", *dedup],
        cwd=str(repo_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
    )
    written: list[Path] = []

    def _flush_text(content: str) -> None:
        out_p = next_path_fn()
        out_p.write_text(content, encoding="utf-8")
        written.append(out_p)

    header_lines: list[str] = []
    header = ""
    budget = max_chars
    saw_hunk = False
    cur_hunk_hdr = ""
    hunk_cont_idx = 0
    cur_buf: list[str] = []
    cur_len = 0

    def _cont_hdr(idx: int) -> str:
        if idx == 0:
            return cur_hunk_hdr
        base = cur_hunk_hdr.rstrip("\r\n")
        return f"{base} [continued part {idx + 1}]\n"

    assert proc.stdout is not None
    try:
        for line in proc.stdout:
            if not saw_hunk:
                if line.startswith("@@ "):
                    saw_hunk = True
                    header = "".join(header_lines)
                    header_lines.clear()
                    if len(header) > max_chars // 2:
                        header = header[: max_chars // 2]
                        if header and not header.endswith("\n"):
                            header += "\n"
                    budget = max(64, max_chars - len(header))
                    cur_hunk_hdr = line
                    hunk_cont_idx = 0
                    cur_buf = [line]
                    cur_len = len(line)
                else:
                    header_lines.append(line)
                continue

            if line.startswith("@@ "):
                if cur_buf and cur_len + len(line) > budget:
                    _flush_text(header + "".join(cur_buf))
                    cur_buf = []
                    cur_len = 0
                cur_hunk_hdr = line
                hunk_cont_idx = 0
                cur_buf.append(line)
                cur_len += len(line)
                continue

            if cur_len + len(line) <= budget:
                cur_buf.append(line)
                cur_len += len(line)
                continue

            has_body = len(cur_buf) > 1 or (len(cur_buf) == 1 and not cur_buf[0].startswith("@@ "))
            if has_body:
                _flush_text(header + "".join(cur_buf))
                cur_buf = []
                cur_len = 0
                hunk_cont_idx += 1
                active_hdr = _cont_hdr(hunk_cont_idx)
                cur_buf = [active_hdr]
                cur_len = len(active_hdr)

            if cur_len + len(line) <= budget:
                cur_buf.append(line)
                cur_len += len(line)
                continue

            active_hdr = cur_buf[0] if cur_buf else _cont_hdr(hunk_cont_idx)
            cur_buf = []
            cur_len = 0
            pos = 0
            while pos < len(line):
                line_budget = max(1, budget - len(active_hdr))
                seg = line[pos : pos + line_budget]
                _flush_text(header + active_hdr + seg)
                pos += len(seg)
                hunk_cont_idx += 1
                active_hdr = _cont_hdr(hunk_cont_idx)

        if saw_hunk:
            if cur_buf:
                _flush_text(header + "".join(cur_buf))
        elif header_lines:
            raw_hdr = "".join(header_lines)
            pos = 0
            while pos < len(raw_hdr):
                seg = raw_hdr[pos : pos + max_chars]
                _flush_text(seg)
                pos += len(seg)
    finally:
        _, err = proc.communicate()

    if proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, proc.args, stderr=err)
    return written


def _stream_chunks_to_disk(
    repo_dir: Path,
    from_ref: str,
    to_ref: str,
    kept: list[FileChange],
    out_dir: Path,
    file_prefix: str,
    tier: str,
    start_seq: int,
    max_lines: int,
    max_chars: int,
    max_files: int,
    max_single_chunk_chars: int = MAX_SINGLE_CHUNK_CHARS,
) -> tuple[list[dict[str, object]], int]:
    """Stream all chunks for a tier straight to disk with O(max_single_chunk_chars) peak RAM."""
    packed = _plan_chunk_file_lists(
        repo_dir,
        from_ref,
        to_ref,
        kept,
        max_lines,
        max_chars,
        max_files,
        max_single_chunk_chars=max_single_chunk_chars,
    )
    entries: list[dict[str, object]] = []
    seq = start_seq
    file_idx = 0

    def _next_path() -> Path:
        nonlocal file_idx
        file_idx += 1
        return out_dir / f"{file_prefix}-{file_idx}.diff"

    for files in packed:
        git_paths = [p for f in files for p in f.git_paths]
        diff_len = _git_diff_char_len(repo_dir, from_ref, to_ref, git_paths)
        if diff_len <= max_single_chunk_chars:
            seq += 1
            diff_file = _next_path()
            _stream_git_diff_to_file(repo_dir, from_ref, to_ref, git_paths, diff_file)
            entries.append(
                {
                    "index": seq,
                    "tier": tier,
                    "label": chunk_label(files, tier),
                    "files": [f.path for f in files],
                    "added": sum(f.added for f in files),
                    "deleted": sum(f.deleted for f in files),
                    "diff_file": str(diff_file),
                    "truncated": False,
                }
            )
        else:
            for fc in files:
                part_paths = _stream_file_diff_parts_to_dir(
                    repo_dir,
                    from_ref,
                    to_ref,
                    list(fc.git_paths),
                    _next_path,
                    max_chars=max_single_chunk_chars,
                )
                total_parts = len(part_paths)
                base_lbl = chunk_label([fc], tier)
                for p_idx, part_file in enumerate(part_paths, 1):
                    seq += 1
                    suffix = f" [part {p_idx}/{total_parts}]" if total_parts > 1 else ""
                    entries.append(
                        {
                            "index": seq,
                            "tier": tier,
                            "label": base_lbl + suffix,
                            "files": [fc.path],
                            "added": fc.added if p_idx == 1 else 0,
                            "deleted": fc.deleted if p_idx == 1 else 0,
                            "diff_file": str(part_file),
                            "truncated": False,
                        }
                    )
    return entries, seq


def build_chunks(
    repo_dir: Path,
    from_ref: str,
    to_ref: str,
    kept: list[FileChange],
    max_lines: int,
    max_chars: int,
    max_files: int,
    max_single_chunk_chars: int = MAX_SINGLE_CHUNK_CHARS,
) -> list[tuple[list[FileChange], str, bool]]:
    return [
        (files, diff_text, truncated)
        for files, diff_text, truncated, _ in _iter_chunk_payloads(
            repo_dir,
            from_ref,
            to_ref,
            kept,
            max_lines,
            max_chars,
            max_files,
            max_single_chunk_chars=max_single_chunk_chars,
        )
    ]


def normalize_path(raw: str, repo_dir: Path | None = None) -> str:
    p = raw.strip().split("#", 1)[0]
    if ":" in p and not p.startswith("/"):
        p = p.split(":", 1)[0]
    p = p.lstrip("./")
    if p.startswith(("a/", "b/")):
        if repo_dir is None or not (repo_dir / p).exists():
            p = p[2:]
    return p


def get_dirty_files(repo_dir: Path) -> tuple[list[str], list[str]]:
    """Return (tracked_dirty_files, untracked_files), preserving BOTH rename endpoints."""
    out = run_git(repo_dir, ["status", "--porcelain", "-z"]).stdout
    tracked: list[str] = []
    untracked: list[str] = []
    tokens = out.split("\0")
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        if not entry:
            i += 1
            continue
        code = entry[:2]
        path = entry[3:]
        if code == "??":
            untracked.append(path)
            i += 1
        elif code[0] in ("R", "C") or code[1] in ("R", "C"):
            tracked.append(path)
            if i + 1 < len(tokens) and tokens[i + 1]:
                tracked.append(tokens[i + 1])
            i += 2
        else:
            tracked.append(path)
            i += 1
    return sorted(set(tracked)), sorted(set(untracked))


def get_tree_diff_paths(repo_dir: Path, from_tree: str, to_tree: str) -> set[str]:
    """Return all paths (including both rename endpoints, deletions, additions, untracked)
    that differ between two Git trees."""
    out = run_git(repo_dir, ["diff", "-M", "--name-status", "-z", from_tree, to_tree]).stdout
    paths: set[str] = set()
    tokens = out.split("\0")
    i = 0
    n = len(tokens)
    while i < n:
        status = tokens[i]
        if not status:
            i += 1
            continue
        if status[0] in ("R", "C"):
            if i + 2 < n:
                if tokens[i + 1]:
                    paths.add(tokens[i + 1])
                if tokens[i + 2]:
                    paths.add(tokens[i + 2])
            i += 3
        else:
            if i + 1 < n and tokens[i + 1]:
                paths.add(tokens[i + 1])
            i += 2
    return paths


def cmd_init(args: argparse.Namespace) -> int:
    repo_dir, git_dir = get_repo_paths(Path(args.repo).resolve())
    if args.base:
        base_ref = args.base
        if run_git(repo_dir, ["rev-parse", "--verify", base_ref], check=False).returncode != 0:
            print(json.dumps({"error": f"无效的 --base 引用: {base_ref}"}, ensure_ascii=False))
            return 2
    else:
        base_ref = "HEAD"
        for candidate in ("origin/master", "origin/main", "HEAD"):
            if run_git(repo_dir, ["rev-parse", "--verify", candidate], check=False).returncode == 0:
                base_ref = candidate
                break

    mb = run_git(repo_dir, ["merge-base", base_ref, "HEAD"], check=False)
    diff_base = mb.stdout.strip() if mb.returncode == 0 and mb.stdout.strip() else base_ref
    base_label = f"{base_ref} (merge-base {diff_base[:8]})" if diff_base != base_ref else base_ref

    initial_tree = snapshot_worktree_tree(repo_dir, git_dir)
    if args.committed_only:
        target_tree = run_git(repo_dir, ["rev-parse", "HEAD^{tree}"]).stdout.strip()
        base_label = f"{base_label} [committed-only]"
    else:
        target_tree = initial_tree

    tracked_dirty, untracked_dirty = get_dirty_files(repo_dir)
    raw = run_git(repo_dir, ["diff", "-M", "--numstat", "-z", diff_base, target_tree]).stdout
    all_changes = parse_numstat_z(raw)

    extra_excludes = tuple(args.exclude or ())
    kept: list[FileChange] = []
    skipped_noise: list[str] = []
    skipped_tests: list[str] = []
    skipped_renames: list[str] = []
    for fc in all_changes:
        if fc.is_pure_rename:
            skipped_renames.append(fc.path)
        elif fc.is_binary or all(should_exclude(p, False, extra_excludes) for p in fc.git_paths):
            skipped_noise.append(fc.path)
        elif fc.is_test and not args.include_tests:
            skipped_tests.append(fc.path)
        else:
            kept.append(fc)

    reviewed_set = {p for fc in kept for p in (fc.path, *fc.git_paths)}
    if args.committed_only:
        worktree_delta_paths = get_tree_diff_paths(repo_dir, target_tree, initial_tree)
        all_dirty_paths = set(tracked_dirty) | set(untracked_dirty) | worktree_delta_paths
        dirty_overlap = sorted(reviewed_set.intersection(all_dirty_paths))
    else:
        dirty_overlap = []

    out_dir = (
        Path(args.out_dir).expanduser().resolve()
        if args.out_dir
        else Path(tempfile.mkdtemp(prefix=f"review-loop-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-"))
    )
    out_dir.mkdir(parents=True, exist_ok=True)

    total_lines = sum(f.total_lines for f in kept)
    tiered_mode = args.tiered or total_lines > args.max_lines or len(kept) > args.max_files

    tier1_chunks_data: list[dict[str, object]] = []
    tier2_chunks_data: list[dict[str, object]] = []
    all_chunks_data: list[dict[str, object]] = []

    if tiered_mode and kept:
        core_files = [f for f in kept if f.tier == "core"]
        boiler_files = [f for f in kept if f.tier == "boilerplate"]

        # Tighten core chunk budgets on large diffs to keep reviewer context clean
        core_max_lines = min(args.max_lines, 900) if total_lines > LARGE_DIFF_LINES_THRESHOLD else args.max_lines
        core_max_chars = min(args.max_chars, 32_000) if total_lines > LARGE_DIFF_LINES_THRESHOLD else args.max_chars
        core_max_files = min(args.max_files, 10) if total_lines > LARGE_DIFF_LINES_THRESHOLD else args.max_files

        core_written, seq = _stream_chunks_to_disk(
            repo_dir,
            diff_base,
            target_tree,
            core_files,
            out_dir,
            "r1-tier1-chunk",
            "core",
            0,
            core_max_lines,
            core_max_chars,
            core_max_files,
        )
        boiler_written, seq = _stream_chunks_to_disk(
            repo_dir,
            diff_base,
            target_tree,
            boiler_files,
            out_dir,
            "r1-tier2-chunk",
            "boilerplate",
            seq,
            args.max_lines,
            args.max_chars,
            args.max_files,
        )

        # Preserve single-file naming convention r1-scope.diff when there is exactly 1 core chunk and no boiler chunks.
        if len(core_written) == 1 and not boiler_written:
            old_path = Path(str(core_written[0]["diff_file"]))
            scope_path = out_dir / "r1-scope.diff"
            old_path.replace(scope_path)
            core_written[0]["diff_file"] = str(scope_path)

        tier1_chunks_data.extend(core_written)
        tier2_chunks_data.extend(boiler_written)
        all_chunks_data.extend(core_written)
        all_chunks_data.extend(boiler_written)
    else:
        written, _ = _stream_chunks_to_disk(
            repo_dir,
            diff_base,
            target_tree,
            kept,
            out_dir,
            "r1-chunk",
            "core",
            0,
            args.max_lines,
            args.max_chars,
            args.max_files,
        )
        if len(written) == 1:
            old_path = Path(str(written[0]["diff_file"]))
            scope_path = out_dir / "r1-scope.diff"
            old_path.replace(scope_path)
            written[0]["diff_file"] = str(scope_path)
        tier1_chunks_data.extend(written)
        all_chunks_data.extend(written)

    needs_blast_radius, blast_radius_triggers = detect_blast_radius(kept, args.blast_radius)

    file_map_file: str | None = None
    if len(all_chunks_data) > 1 or skipped_renames or skipped_tests or needs_blast_radius:
        map_lines: list[str] = [f"# 全分支变更文件地图（相对 {base_label}）", ""]
        if needs_blast_radius:
            map_lines.append("## 高危影响面信号（建议先做 Diff 外 Blast-Radius 核查）")
            for trig in blast_radius_triggers:
                reason = trig["reason"]
                files = trig.get("files") or []
                mods = trig.get("modules")
                detail = ", ".join(mods) if isinstance(mods, list) and mods else ", ".join(files[:10])  # type: ignore[arg-type]
                suffix = f" 等 {len(files)} 处" if isinstance(files, list) and len(files) > 10 and not mods else ""
                map_lines.append(f"- `{reason}`: {detail or '手动启用'}{suffix}")
            map_lines.append("")
        if tier1_chunks_data:
            map_lines.append("## Tier 1 核心逻辑分片（双审精审）")
            for c in tier1_chunks_data:
                map_lines.append(
                    f"- [分片 {c['index']}] {c['label']} (+{c['added']}/-{c['deleted']}): "
                    + ", ".join(c["files"])  # type: ignore[arg-type]
                )
            map_lines.append("")
        if tier2_chunks_data:
            map_lines.append("## Tier 2 低风险样板分片（单审快扫或按需点查）")
            for c in tier2_chunks_data:
                map_lines.append(
                    f"- [分片 {c['index']}] {c['label']} (+{c['added']}/-{c['deleted']}): "
                    + ", ".join(c["files"])  # type: ignore[arg-type]
                )
            map_lines.append("")
        if skipped_renames or skipped_tests or skipped_noise:
            map_lines.append("## 已自动过滤（0 Token 跳过）")
            if skipped_renames:
                map_lines.append(f"- 纯重命名 R100（{len(skipped_renames)}）: " + ", ".join(skipped_renames[:20]))
            if skipped_tests:
                map_lines.append(f"- 测试文件（{len(skipped_tests)}，默认跳过；核查保真度可按需点查）: " + ", ".join(skipped_tests[:20]))
            if skipped_noise:
                map_lines.append(f"- 二进制/锁/排除文件（{len(skipped_noise)}）")
            map_lines.append("")
        fmap = out_dir / "file-map.md"
        fmap.write_text("\n".join(map_lines), encoding="utf-8")
        file_map_file = str(fmap)

    is_large_diff = total_lines > LARGE_DIFF_LINES_THRESHOLD or len(tier1_chunks_data) > 3

    payload = {
        "repo_dir": str(repo_dir),
        "out_dir": str(out_dir),
        "base_label": base_label,
        "diff_base": diff_base,
        "initial_tree": initial_tree,
        "target_tree": target_tree,
        "tracked_dirty_files": tracked_dirty,
        "untracked_files": untracked_dirty,
        "dirty_overlap_files": dirty_overlap,
        "total_files": len(kept),
        "added": sum(f.added for f in kept),
        "deleted": sum(f.deleted for f in kept),
        "tiered_mode": tiered_mode,
        "is_large_diff": is_large_diff,
        "needs_blast_radius": needs_blast_radius,
        "blast_radius_triggers": blast_radius_triggers,
        "skipped_renames": skipped_renames,
        "skipped_tests": skipped_tests,
        "skipped_noise": skipped_noise,
        "tier1_chunks": tier1_chunks_data,
        "tier2_chunks": tier2_chunks_data,
        "chunks": all_chunks_data,
        "file_map_file": file_map_file,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def cmd_snapshot(args: argparse.Namespace) -> int:
    repo_dir, git_dir = get_repo_paths(Path(args.repo).resolve())
    print(json.dumps({"tree": snapshot_worktree_tree(repo_dir, git_dir)}, ensure_ascii=False))
    return 0


def cmd_delta(args: argparse.Namespace) -> int:
    repo_dir, git_dir = get_repo_paths(Path(args.repo).resolve())
    post_tree = args.post or snapshot_worktree_tree(repo_dir, git_dir)

    raw = run_git(repo_dir, ["diff", "-M", "--numstat", "-z", args.pre, post_tree]).stdout
    all_changes = parse_numstat_z(raw)
    extra_excludes = tuple(args.exclude or ())

    kept: list[FileChange] = []
    skipped_tests: list[str] = []
    skipped_noise: list[str] = []
    skipped_renames: list[str] = []
    for fc in all_changes:
        if fc.is_pure_rename:
            skipped_renames.append(fc.path)
        elif fc.is_binary or all(should_exclude(p, False, extra_excludes) for p in fc.git_paths):
            skipped_noise.append(fc.path)
        elif fc.is_test and not args.include_tests:
            skipped_tests.append(fc.path)
        else:
            kept.append(fc)

    all_changed_paths = sorted({p for fc in all_changes for p in (fc.path, *fc.git_paths)})
    out_file: str | None = None
    has_delta = False
    if args.out:
        out_path = Path(args.out).expanduser().resolve()
        if kept:
            has_delta = _stream_git_diff_to_file(
                repo_dir, args.pre, post_tree, [p for f in kept for p in f.git_paths], out_path
            )
        else:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text("", encoding="utf-8")
        out_file = str(out_path)
    elif kept:
        has_delta = _git_diff_char_len(
            repo_dir, args.pre, post_tree, [p for f in kept for p in f.git_paths]
        ) > 0

    expected: list[str] = []
    if args.expected_files:
        for item in args.expected_files.split(","):
            norm = normalize_path(item, repo_dir=repo_dir)
            if norm:
                expected.append(norm)
    changed_set = set(all_changed_paths)
    untouched = [f for f in dict.fromkeys(expected) if f not in changed_set]

    payload = {
        "pre_tree": args.pre,
        "post_tree": post_tree,
        "has_delta": has_delta,
        "has_any_change": bool(changed_set),
        "changed_files": [f.path for f in kept],
        "all_changed_files": all_changed_paths,
        "added": sum(f.added for f in kept),
        "deleted": sum(f.deleted for f in kept),
        "skipped_renames": skipped_renames,
        "skipped_tests": skipped_tests,
        "skipped_noise": skipped_noise,
        "untouched_expected_files": untouched,
        "diff_file": out_file,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Deterministic Git helper for review-loop")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Initialize review scope, snapshot, and tiered diff file(s)")
    p_init.add_argument("--repo", default=".")
    p_init.add_argument("--base", default=None)
    p_init.add_argument("--committed-only", action="store_true")
    p_init.add_argument("--include-tests", action="store_true")
    p_init.add_argument("--tiered", action="store_true", help="Force tier1/tier2 risk stratification")
    br_group = p_init.add_mutually_exclusive_group()
    br_group.add_argument("--blast-radius", dest="blast_radius", action="store_true", default=None, help="Force blast-radius outside-diff check")
    br_group.add_argument("--no-blast-radius", dest="blast_radius", action="store_false", help="Disable automatic blast-radius trigger")
    p_init.add_argument("--exclude", action="append", default=[])
    p_init.add_argument("--max-lines", type=int, default=1200)
    p_init.add_argument("--max-chars", type=int, default=40_000)
    p_init.add_argument("--max-files", type=int, default=15)
    p_init.add_argument("--out-dir", default=None)
    p_init.set_defaults(func=cmd_init)

    p_snap = sub.add_parser("snapshot", help="Capture non-mutating worktree tree SHA")
    p_snap.add_argument("--repo", default=".")
    p_snap.set_defaults(func=cmd_snapshot)

    p_delta = sub.add_parser("delta", help="Compute round delta diff and verify expected files")
    p_delta.add_argument("--repo", default=".")
    p_delta.add_argument("--pre", required=True)
    p_delta.add_argument("--post", default=None)
    p_delta.add_argument("--expected-files", default="")
    p_delta.add_argument("--out", default=None)
    p_delta.add_argument("--include-tests", action="store_true")
    p_delta.add_argument("--exclude", action="append", default=[])
    p_delta.set_defaults(func=cmd_delta)

    args = parser.parse_args()
    try:
        return args.func(args)
    except subprocess.CalledProcessError as exc:
        print(json.dumps({"error": exc.stderr.strip() or str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
