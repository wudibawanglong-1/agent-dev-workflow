"""Privacy & secret-leakage gate for git commits, pushes, PR bodies, and Feishu cards."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Sequence

BANNED_EXTENSIONS = frozenset({
    ".env", ".pem", ".key", ".p12", ".sqlite", ".sqlite3", ".db", ".jsonl", ".log", ".tsv",
})

CONTENT_PATTERNS: Sequence[tuple[str, re.Pattern[str]]] = (
    ("feishu_webhook", re.compile(r"open-apis/bot/v2/hook/[A-Za-z0-9-]+")),
    ("feishu_chat_id", re.compile(r"\boc_[0-9a-f]{20,}\b")),
    ("feishu_user_id", re.compile(r"\bou_[0-9a-f]{20,}\b")),
    ("feishu_app_id", re.compile(r"\bcli_[0-9a-f]{12,}\b")),
    ("feishu_doc_url", re.compile(r"https?://[^\s]*feishu\.cn/(wiki|docx|base|sheets)/[A-Za-z0-9]+")),
    ("feishu_bitable_id", re.compile(r"\b(?:tbl|fld)[A-Za-z0-9]{12,}\b")),
    ("volc_ak", re.compile(r"\bAKLT[A-Za-z0-9+/=_-]{8,}\b")),
    ("aws_ak", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_pat", re.compile(r"\b(?:ghp|gho|ghu|ghs|github_pat)_[A-Za-z0-9_]{20,}\b")),
    ("jwt_token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("private_key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    ("mongodb_cred", re.compile(r"mongodb(?:\+srv)?://[^/\s:@]+:[^/\s@]+@")),
    ("bearer_secret", re.compile(r"(?i)Bearer\s+[A-Za-z0-9._~+/-]{20,}")),
    ("local_user_path", re.compile(r"/Users/[A-Za-z0-9._-]+/")),
)

COMMIT_MSG_PATTERNS: Sequence[tuple[str, re.Pattern[str]]] = (
    ("conversation_uri", re.compile(r"conversation://[0-9a-f-]{8,}", re.I)),
    ("raw_uuid", re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)),
)


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    rule: str
    snippet: str


def _is_banned_path(rel_path: str) -> str | None:
    p = Path(rel_path)
    if p.name == ".env" or p.name.startswith(".env."):
        return "banned_env_file"
    if p.name.endswith(".local.md") or p.name == "config.local.json":
        return "banned_local_override"
    if p.suffix.lower() in BANNED_EXTENSIONS:
        return f"banned_ext:{p.suffix.lower()}"
    if any(part in {"cache", "evidence", "evaluations", "worktrees", ".local", "private"} for part in p.parts):
        return "banned_runtime_dir"
    return None


def _extra_local_patterns() -> List[tuple[str, re.Pattern[str]]]:
    """Load optional local-only deny regexes from ~/.config/dev-flywheel/privacy_extra.txt."""
    extra_file = Path.home() / ".config/dev-flywheel/privacy_extra.txt"
    if not extra_file.is_file():
        return []
    out: List[tuple[str, re.Pattern[str]]] = []
    for idx, line in enumerate(extra_file.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        try:
            out.append((f"local_extra_{idx}", re.compile(s)))
        except re.error:
            continue
    return out


def scan_text(text: str, path: str = "<text>", *, check_commit_rules: bool = False) -> List[Finding]:
    """Scan a text payload for privacy/secret violations."""
    findings: List[Finding] = []
    patterns = list(CONTENT_PATTERNS) + _extra_local_patterns() + (list(COMMIT_MSG_PATTERNS) if check_commit_rules else [])
    for lineno, line in enumerate(text.splitlines(), 1):
        for rule, pat in patterns:
            m = pat.search(line)
            if m:
                findings.append(Finding(path=path, line=lineno, rule=rule, snippet=m.group(0)[:48]))
    return findings


def _git(repo: Path, args: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False)


def scan_staged(repo: Path) -> List[Finding]:
    """Scan git staged blobs (and optional gitleaks if installed)."""
    findings: List[Finding] = []
    res = _git(repo, ["diff", "--cached", "--name-only", "--diff-filter=ACMR"])
    if res.returncode != 0:
        return [Finding("<git>", 0, "git_error", res.stderr.decode("utf-8", "replace")[:120])]

    files = [f for f in res.stdout.decode("utf-8", "replace").splitlines() if f.strip()]
    for rel in files:
        banned = _is_banned_path(rel)
        if banned:
            findings.append(Finding(rel, 0, banned, rel))
            continue
        blob = _git(repo, ["show", f":{rel}"])
        if blob.returncode != 0 or b"\x00" in blob.stdout[:4096]:
            continue
        # Skip self-definition patterns inside privacy.py and its tests
        if rel in {"flywheel/privacy.py", "tests/test_batch0.py"}:
            continue
        findings.extend(scan_text(blob.stdout.decode("utf-8", "replace"), path=rel))

    if shutil.which("gitleaks"):
        gl = subprocess.run(
            ["gitleaks", "protect", "--staged", "--no-banner", "--redact"],
            cwd=str(repo),
            capture_output=True,
            text=True,
            check=False,
        )
        if gl.returncode != 0:
            findings.append(Finding("<gitleaks>", 0, "gitleaks_staged", (gl.stderr or gl.stdout)[:160]))
    return findings


def scan_commits(repo: Path, rev_range: str) -> List[Finding]:
    """Scan commit messages and added lines across a git revision range."""
    findings: List[Finding] = []
    msgs = _git(repo, ["log", "--format=%H%x1f%B%x1e", rev_range])
    if msgs.returncode == 0:
        for entry in msgs.stdout.decode("utf-8", "replace").split("\x1e"):
            if "\x1f" not in entry:
                continue
            sha, body = entry.split("\x1f", 1)
            findings.extend(scan_text(body, path=f"commit:{sha[:8]}", check_commit_rules=True))

    files = _git(repo, ["log", "--name-only", "--pretty=format:", rev_range])
    seen = sorted({f for f in files.stdout.decode("utf-8", "replace").splitlines() if f.strip()})
    for rel in seen:
        banned = _is_banned_path(rel)
        if banned:
            findings.append(Finding(rel, 0, banned, rel))
            continue
        if rel in {"flywheel/privacy.py", "tests/test_batch0.py"}:
            continue
        blob = _git(repo, ["show", f"HEAD:{rel}"])
        if blob.returncode == 0 and b"\x00" not in blob.stdout[:4096]:
            findings.extend(scan_text(blob.stdout.decode("utf-8", "replace"), path=rel))
    return findings


def redact_text(text: str, max_chars: int = 1000) -> str:
    """Redact sensitive tokens before writing evidence summaries or Feishu cards."""
    out = text
    for rule, pat in CONTENT_PATTERNS:
        out = pat.sub(f"[REDACTED:{rule}]", out)
    return out[:max_chars]


def _main(argv: Iterable[str]) -> int:
    args = list(argv)
    repo = Path(os.environ.get("DEV_WORKFLOW_REPO", Path(__file__).resolve().parent.parent))
    mode = args[0] if args else "--staged"
    if mode == "--staged":
        findings = scan_staged(repo)
    elif mode == "--commit-msg" and len(args) >= 2:
        findings = scan_text(Path(args[1]).read_text(encoding="utf-8", errors="replace"), path="COMMIT_MSG", check_commit_rules=True)
    elif mode == "--pre-push":
        rev_range = args[1] if len(args) >= 2 else "HEAD"
        findings = scan_commits(repo, rev_range)
    else:
        print("Usage: python3 -m flywheel.privacy [--staged | --commit-msg <file> | --pre-push <range>]", file=sys.stderr)
        return 2

    if findings:
        print(f"[privacy-gate] BLOCKED ({len(findings)} violation(s)):", file=sys.stderr)
        for f in findings[:20]:
            print(f"  - {f.path}:{f.line} [{f.rule}] {f.snippet}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
