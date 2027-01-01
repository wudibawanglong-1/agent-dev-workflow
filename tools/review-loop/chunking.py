from __future__ import annotations

import fnmatch
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

MAX_SINGLE_CHUNK_CHARS = 60_000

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


@dataclass(frozen=True)
class FileChange:
    path: str
    git_paths: tuple[str, ...]
    added: int
    deleted: int
    is_binary: bool
    is_test: bool

    @property
    def total_lines(self) -> int:
        return self.added + self.deleted


@dataclass
class DiffChunk:
    index: int
    total: int
    label: str
    files: list[str]
    added: int
    deleted: int
    stat: str
    diff_text: str
    truncated: bool = False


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
    if ".test." in name or ".spec." in name:
        return True
    return False


def should_exclude(path: str, is_binary: bool, extra_excludes: tuple[str, ...] = ()) -> bool:
    if is_binary:
        return True
    name = Path(path).name
    for pat in DEFAULT_NOISE_PATTERNS + extra_excludes:
        if fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(path, pat):
            return True
    return False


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
        if path_s == "":
            # Rename entry in `git diff --numstat -z`: <add>\t<del>\t\0<old>\0<new>\0
            if i + 2 >= n:
                break
            old_path = tokens[i + 1]
            new_path = tokens[i + 2]
            i += 3
            path = new_path
            git_paths = (old_path, new_path) if old_path != new_path else (new_path,)
        else:
            path = path_s
            git_paths = (path_s,)
            i += 1

        is_binary = add_s == "-" or del_s == "-"
        added = int(add_s) if add_s.isdigit() else 0
        deleted = int(del_s) if del_s.isdigit() else 0
        changes.append(
            FileChange(
                path=path,
                git_paths=git_paths,
                added=added,
                deleted=deleted,
                is_binary=is_binary,
                is_test=is_test_file(path),
            )
        )
    return changes


def _git_diff_for_paths(
    repo_dir: Path, from_ref: str, to_ref: str, git_paths: list[str]
) -> tuple[str, str]:
    dedup_paths = list(dict.fromkeys(git_paths))
    stat = subprocess.run(
        ["git", "diff", "-M", "--stat", from_ref, to_ref, "--", *dedup_paths],
        cwd=str(repo_dir),
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()
    diff_text = subprocess.run(
        ["git", "diff", "-M", from_ref, to_ref, "--", *dedup_paths],
        cwd=str(repo_dir),
        text=True,
        capture_output=True,
        check=True,
    ).stdout
    return stat, diff_text


def split_oversized_file_diff(
    diff_text: str, max_chars: int = MAX_SINGLE_CHUNK_CHARS
) -> list[str]:
    """Split an oversized single-file unified diff by hunks (and lines for giant hunks)
    without dropping any tail content."""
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

    budget = max(256, max_chars - len(header))
    parts: list[str] = []

    if not hunks:
        # No @@ hunks (e.g. giant non-hunk diff): slice lines directly.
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

        # Single hunk exceeds budget -> split by lines, repeating hunk header on each slice.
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
                for start in range(0, len(bl), line_budget):
                    seg = bl[start : start + line_budget]
                    parts.append(header + active_hdr + seg)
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


def _chunk_label(files: list[FileChange]) -> str:
    if not files:
        return "empty"
    all_test = all(f.is_test for f in files)
    if len(files) == 1:
        label = files[0].path
    else:
        parents = [str(Path(f.path).parent) for f in files]
        try:
            common = os.path.commonpath(parents)
        except ValueError:
            common = ""
        if common and common != ".":
            label = common
        else:
            label = f"{Path(files[0].path).parent} 等"
    if len(label) > 64:
        label = "..." + label[-61:]
    return f"[test] {label}" if all_test else label


def _make_chunks_for_files(
    repo_dir: Path,
    from_ref: str,
    to_ref: str,
    files: list[FileChange],
    precomputed_stat: str | None = None,
    precomputed_diff: str | None = None,
    max_single_chunk_chars: int = MAX_SINGLE_CHUNK_CHARS,
) -> list[DiffChunk]:
    git_paths = [p for f in files for p in f.git_paths]
    if precomputed_stat is not None and precomputed_diff is not None:
        stat, diff_text = precomputed_stat, precomputed_diff
    else:
        stat, diff_text = _git_diff_for_paths(repo_dir, from_ref, to_ref, git_paths)

    if len(diff_text) <= max_single_chunk_chars:
        return [
            DiffChunk(
                index=0,
                total=0,
                label=_chunk_label(files),
                files=[f.path for f in files],
                added=sum(f.added for f in files),
                deleted=sum(f.deleted for f in files),
                stat=stat,
                diff_text=diff_text,
                truncated=False,
            )
        ]

    # Oversized diff: split by file first if multi-file, then hunk/line-split each oversized file.
    if len(files) > 1:
        out: list[DiffChunk] = []
        for fc in files:
            out.extend(
                _make_chunks_for_files(
                    repo_dir,
                    from_ref,
                    to_ref,
                    [fc],
                    max_single_chunk_chars=max_single_chunk_chars,
                )
            )
        return out

    parts = split_oversized_file_diff(diff_text, max_chars=max_single_chunk_chars)
    base_label = _chunk_label(files)
    total_parts = len(parts)
    result: list[DiffChunk] = []
    for part_idx, part_diff in enumerate(parts, 1):
        label = f"{base_label} [part {part_idx}/{total_parts}]" if total_parts > 1 else base_label
        result.append(
            DiffChunk(
                index=0,
                total=0,
                label=label,
                files=[f.path for f in files],
                added=sum(f.added for f in files) if part_idx == 1 else 0,
                deleted=sum(f.deleted for f in files) if part_idx == 1 else 0,
                stat=stat,
                diff_text=part_diff,
                truncated=False,
            )
        )
    return result


def build_diff_chunks(
    repo_dir: Path,
    from_ref: str,
    to_ref: str,
    max_lines: int = 1200,
    max_chars: int = 40_000,
    max_files: int = 15,
    extra_excludes: tuple[str, ...] = (),
    include_tests: bool = False,
    max_single_chunk_chars: int = MAX_SINGLE_CHUNK_CHARS,
) -> tuple[list[DiffChunk], list[str], list[str]]:
    """Build 1 or more module-grouped diff chunks.
    Returns (chunks, skipped_noise_files, skipped_test_files)."""
    raw = subprocess.run(
        ["git", "diff", "-M", "--numstat", "-z", from_ref, to_ref],
        cwd=str(repo_dir),
        text=True,
        capture_output=True,
        check=True,
    ).stdout
    all_changes = parse_numstat_z(raw)
    if not all_changes:
        return [], [], []

    kept: list[FileChange] = []
    skipped_noise: list[str] = []
    skipped_tests: list[str] = []
    for fc in all_changes:
        if should_exclude(fc.path, fc.is_binary, extra_excludes):
            skipped_noise.append(fc.path)
        elif fc.is_test and not include_tests:
            skipped_tests.append(fc.path)
        else:
            kept.append(fc)

    if not kept:
        return [], skipped_noise, skipped_tests

    total_lines = sum(f.total_lines for f in kept)

    # Fast path: fits cleanly into a single chunk
    if total_lines <= max_lines and len(kept) <= max_files:
        git_paths = [p for f in kept for p in f.git_paths]
        stat, diff_text = _git_diff_for_paths(repo_dir, from_ref, to_ref, git_paths)
        if len(diff_text) <= min(max_chars, max_single_chunk_chars):
            chunks = _make_chunks_for_files(
                repo_dir,
                from_ref,
                to_ref,
                kept,
                precomputed_stat=stat,
                precomputed_diff=diff_text,
                max_single_chunk_chars=max_single_chunk_chars,
            )
            for idx, ch in enumerate(chunks, 1):
                ch.index = idx
                ch.total = len(chunks)
            return chunks, skipped_noise, skipped_tests

    # Sharded path: sort by (is_test, directory, path) so related files stay together
    kept.sort(key=lambda f: (f.is_test, str(Path(f.path).parent), f.path))

    dir_groups: list[list[FileChange]] = []
    for fc in kept:
        key = (fc.is_test, str(Path(fc.path).parent))
        if dir_groups:
            prev = dir_groups[-1][0]
            if (prev.is_test, str(Path(prev.path).parent)) == key:
                dir_groups[-1].append(fc)
                continue
        dir_groups.append([fc])

    # Break any single directory group that exceeds limits into individual file units
    # without retaining full diff strings in memory during planning.
    units: list[tuple[list[FileChange], int, int]] = []
    for grp in dir_groups:
        grp_lines = sum(f.total_lines for f in grp)
        if len(grp) <= max_files and grp_lines <= max_lines:
            _, grp_diff = _git_diff_for_paths(
                repo_dir, from_ref, to_ref, [p for f in grp for p in f.git_paths]
            )
            grp_len = len(grp_diff)
            del grp_diff
            if grp_len <= max_chars or len(grp) == 1:
                units.append((grp, grp_lines, grp_len))
                continue
        # Directory group is too big -> split to file level
        for fc in grp:
            _, f_diff = _git_diff_for_paths(repo_dir, from_ref, to_ref, list(fc.git_paths))
            f_len = len(f_diff)
            del f_diff
            units.append(([fc], fc.total_lines, f_len))

    # Greedily pack adjacent units (without mixing test and prod chunks)
    packed_file_lists: list[list[FileChange]] = []
    cur_files: list[FileChange] = []
    cur_lines = 0
    cur_chars = 0
    cur_is_test: bool | None = None

    for unit_files, u_lines, u_chars in units:
        u_is_test = unit_files[0].is_test
        would_exceed = (
            cur_files
            and (
                cur_is_test != u_is_test
                or len(cur_files) + len(unit_files) > max_files
                or cur_lines + u_lines > max_lines
                or cur_chars + u_chars > max_chars
            )
        )
        if would_exceed:
            packed_file_lists.append(cur_files)
            cur_files = []
            cur_lines = 0
            cur_chars = 0
            cur_is_test = None

        cur_files.extend(unit_files)
        cur_lines += u_lines
        cur_chars += u_chars
        cur_is_test = u_is_test

    if cur_files:
        packed_file_lists.append(cur_files)

    chunks: list[DiffChunk] = []
    for fl in packed_file_lists:
        chunks.extend(
            _make_chunks_for_files(
                repo_dir,
                from_ref,
                to_ref,
                fl,
                max_single_chunk_chars=max_single_chunk_chars,
            )
        )
    total = len(chunks)
    for idx, ch in enumerate(chunks, 1):
        ch.index = idx
        ch.total = total
    return chunks, skipped_noise, skipped_tests
