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
    diff_file: Path | None = None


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
        # Classify renames using BOTH endpoints: only test-only when ALL endpoints are test paths.
        all_endpoints_test = all(is_test_file(p) for p in git_paths)
        changes.append(
            FileChange(
                path=path,
                git_paths=git_paths,
                added=added,
                deleted=deleted,
                is_binary=is_binary,
                is_test=all_endpoints_test,
            )
        )
    return changes


def _git_diff_char_len(
    repo_dir: Path, from_ref: str, to_ref: str, git_paths: list[str]
) -> int:
    """Measure diff byte length by streaming git diff stdout in 64 KiB chunks (O(1) RAM)."""
    dedup_paths = list(dict.fromkeys(git_paths))
    proc = subprocess.Popen(
        ["git", "diff", "-M", from_ref, to_ref, "--", *dedup_paths],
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


def _git_stat_for_paths(
    repo_dir: Path, from_ref: str, to_ref: str, git_paths: list[str]
) -> str:
    dedup_paths = list(dict.fromkeys(git_paths))
    return subprocess.run(
        ["git", "diff", "-M", "--stat", from_ref, to_ref, "--", *dedup_paths],
        cwd=str(repo_dir),
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()


def _stream_file_diff_parts_to_dir(
    repo_dir: Path,
    from_ref: str,
    to_ref: str,
    git_paths: list[str],
    next_path_fn,
    max_chars: int = MAX_SINGLE_CHUNK_CHARS,
) -> list[Path]:
    """Stream git diff line-by-line for a single file (or small group) and flush each completed
    <= max_chars part directly to disk, keeping peak RAM O(max_chars) even for multi-MB diffs."""
    dedup_paths = list(dict.fromkeys(git_paths))
    proc = subprocess.Popen(
        ["git", "diff", "-M", from_ref, to_ref, "--", *dedup_paths],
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

            # Flush existing accumulated hunk lines before starting a continuation part.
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

            # Giant single line exceeding remaining budget -> slice with advancing cursor directly to disk.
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
            # Non-hunk diff (e.g., pure rename/mode change); stream in <= max_chars slices.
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

    budget = max(64, max_chars - len(header))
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


def _plan_packed_file_lists(
    repo_dir: Path,
    from_ref: str,
    to_ref: str,
    *,
    max_lines: int = 1200,
    max_chars: int = 40_000,
    max_files: int = 15,
    extra_excludes: tuple[str, ...] = (),
    include_tests: bool = False,
    max_single_chunk_chars: int = MAX_SINGLE_CHUNK_CHARS,
) -> tuple[list[list[FileChange]], list[str], list[str]]:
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
        if fc.is_binary or all(should_exclude(p, False, extra_excludes) for p in fc.git_paths):
            skipped_noise.append(fc.path)
        elif fc.is_test and not include_tests:
            skipped_tests.append(fc.path)
        else:
            kept.append(fc)

    if not kept:
        return [], skipped_noise, skipped_tests

    total_lines = sum(f.total_lines for f in kept)
    if total_lines <= max_lines and len(kept) <= max_files:
        git_paths = [p for f in kept for p in f.git_paths]
        full_len = _git_diff_char_len(repo_dir, from_ref, to_ref, git_paths)
        if full_len <= min(max_chars, max_single_chunk_chars):
            return [kept], skipped_noise, skipped_tests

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

    units: list[tuple[list[FileChange], int, int]] = []
    for grp in dir_groups:
        grp_lines = sum(f.total_lines for f in grp)
        if len(grp) <= max_files and grp_lines <= max_lines:
            grp_len = _git_diff_char_len(
                repo_dir, from_ref, to_ref, [p for f in grp for p in f.git_paths]
            )
            if grp_len <= max_chars or len(grp) == 1:
                units.append((grp, grp_lines, grp_len))
                continue
        for fc in grp:
            f_len = _git_diff_char_len(repo_dir, from_ref, to_ref, list(fc.git_paths))
            units.append(([fc], fc.total_lines, f_len))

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

    return packed_file_lists, skipped_noise, skipped_tests


def stream_diff_chunks_to_dir(
    repo_dir: Path,
    from_ref: str,
    to_ref: str,
    out_dir: Path,
    prefix: str = "chunk",
    max_lines: int = 1200,
    max_chars: int = 40_000,
    max_files: int = 15,
    extra_excludes: tuple[str, ...] = (),
    include_tests: bool = False,
    max_single_chunk_chars: int = MAX_SINGLE_CHUNK_CHARS,
) -> tuple[list[DiffChunk], list[str], list[str]]:
    """Stream each chunk's diff payload directly to disk one group at a time,
    returning lightweight DiffChunk descriptors with diff_file set and diff_text=''."""
    packed_file_lists, skipped_noise, skipped_tests = _plan_packed_file_lists(
        repo_dir,
        from_ref,
        to_ref,
        max_lines=max_lines,
        max_chars=max_chars,
        max_files=max_files,
        extra_excludes=extra_excludes,
        include_tests=include_tests,
        max_single_chunk_chars=max_single_chunk_chars,
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    descriptors: list[DiffChunk] = []
    seq = 0

    def _next_diff_path() -> Path:
        nonlocal seq
        seq += 1
        return out_dir / f"{prefix}-{seq}.diff"

    for fl in packed_file_lists:
        git_paths = [p for f in fl for p in f.git_paths]
        diff_len = _git_diff_char_len(repo_dir, from_ref, to_ref, git_paths)
        if diff_len <= max_single_chunk_chars:
            stat = _git_stat_for_paths(repo_dir, from_ref, to_ref, git_paths)
            diff_file = _next_diff_path()
            proc = subprocess.Popen(
                ["git", "diff", "-M", from_ref, to_ref, "--", *list(dict.fromkeys(git_paths))],
                cwd=str(repo_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            assert proc.stdout is not None
            with diff_file.open("wb") as fh:
                while True:
                    buf = proc.stdout.read(65536)
                    if not buf:
                        break
                    fh.write(buf)
            _, err = proc.communicate()
            if proc.returncode != 0:
                raise subprocess.CalledProcessError(
                    proc.returncode, proc.args, stderr=err.decode("utf-8", errors="replace")
                )
            descriptors.append(
                DiffChunk(
                    index=0,
                    total=0,
                    label=_chunk_label(fl),
                    files=[f.path for f in fl],
                    added=sum(f.added for f in fl),
                    deleted=sum(f.deleted for f in fl),
                    stat=stat,
                    diff_text="",
                    truncated=False,
                    diff_file=diff_file,
                )
            )
        else:
            # Oversized group/file: stream each file line-by-line into <= max_single_chunk_chars parts on disk.
            for fc in fl:
                stat = _git_stat_for_paths(repo_dir, from_ref, to_ref, list(fc.git_paths))
                part_paths = _stream_file_diff_parts_to_dir(
                    repo_dir,
                    from_ref,
                    to_ref,
                    list(fc.git_paths),
                    _next_diff_path,
                    max_chars=max_single_chunk_chars,
                )
                base_label = _chunk_label([fc])
                total_parts = len(part_paths)
                for p_idx, part_file in enumerate(part_paths, 1):
                    label = f"{base_label} [part {p_idx}/{total_parts}]" if total_parts > 1 else base_label
                    descriptors.append(
                        DiffChunk(
                            index=0,
                            total=0,
                            label=label,
                            files=[fc.path],
                            added=fc.added if p_idx == 1 else 0,
                            deleted=fc.deleted if p_idx == 1 else 0,
                            stat=stat,
                            diff_text="",
                            truncated=False,
                            diff_file=part_file,
                        )
                    )

    total = len(descriptors)
    for idx, ch in enumerate(descriptors, 1):
        ch.index = idx
        ch.total = total
    return descriptors, skipped_noise, skipped_tests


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
    """Build 1 or more module-grouped diff chunks in memory.
    Returns (chunks, skipped_noise_files, skipped_test_files)."""
    packed_file_lists, skipped_noise, skipped_tests = _plan_packed_file_lists(
        repo_dir,
        from_ref,
        to_ref,
        max_lines=max_lines,
        max_chars=max_chars,
        max_files=max_files,
        extra_excludes=extra_excludes,
        include_tests=include_tests,
        max_single_chunk_chars=max_single_chunk_chars,
    )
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
