#!/usr/bin/env bash
set -euo pipefail

# Unified Codex CLI (codex exec) delegation wrapper.
# Features:
# - Extracts session_id and tokens_used from stderr.log for resume and cost tracking.
# - Supports --resume <session_id> via `codex exec resume` (rejects mixing with new --worktree).
# - Auto-skips repo/Java Quality Hook in read-only sandbox; cleanly unsets inherited hook env vars.
# - Supports --worktree <name> for ephemeral git worktree isolation (Option 3.B).
# - Records lightweight metrics to ${ORCH_METRICS_DB:-$HOME/.local/share/agent-orch/metrics.sqlite} and trims bulky logs on clean success.

WORKTREE_BIN="${HOME}/.agents/skills/orchestrator/scripts/worktree.sh"
STATS_BIN="${HOME}/.agents/skills/orchestrator/scripts/orch_stats.py"

model="gpt-6.3-astra"
effort="medium"
sandbox="danger-full-access"
sandbox_explicit="0"
resume_id=""
cwd_dir="$(pwd)"
out_dir=""
prompt_file=""
timeout_val="${GPT_DEFAULT_TIMEOUT:-2h}"
idle_timeout_val="${GPT_IDLE_TIMEOUT:-15m}"
skip_hook="auto"
hook_files=""
hook_files_file=""
ephemeral="0"
skip_git_check="0"
worktree_name=""
base_ref="HEAD"
keep_logs="0"
save_result=""
profile="auto"
tag=""

usage() {
  cat <<'EOF'
Usage: run_gpt.sh [options] [--prompt-file <path>]
If --prompt-file is omitted, prompt is read from stdin.

Options:
  --model <id>              Model ID (default: gpt-6.3-astra)
  --effort <level>          low | medium | high | xhigh (default: medium)
  --sandbox <mode>          danger-full-access | workspace-write | read-only (default: danger-full-access)
  --resume <session_id>     Resume an existing Codex session ID (cannot combine with --worktree)
  --cwd <dir>               Target working directory (default: current directory)
  --out-dir <dir>           Output artifact directory (default: mktemp in TMPDIR)
  --save-result <path>      Atomically copy result.txt to <path> only on exit=0 and non-empty output
  --prompt-file <path>      File containing delegation prompt
  --timeout <duration>      Wall-clock timeout e.g. 20m, 1800s (default: ${GPT_DEFAULT_TIMEOUT:-2h}; pass 0/none to disable)
  --idle-timeout <duration> Idle watchdog timeout when no output grows (default: ${GPT_IDLE_TIMEOUT:-15m}; pass 0/none to disable)
  --skip-repo-hook          Disable repo quality hook (required for read-only / non-code / review-only tasks; alias: --skip-java-hook)
  --enable-repo-hook        Force-enable repo quality hook (alias: --enable-java-hook)
  --hook-files <paths>      Comma/colon-separated file paths or dir prefixes to scope hook checks
  --hook-files-file <file>  File listing scoped paths (one per line)
  --ephemeral               Pass --ephemeral to codex exec
  --skip-git-repo-check     Pass --skip-git-repo-check to codex exec (auto-enabled outside git repos)
  --worktree <name>         Create and run inside an ephemeral git worktree (Option 3.B)
  --base-ref <ref>          Base git ref for --worktree (default: HEAD)
  --profile <name>          Codex Profile V2 name (default: exec-lean if present; pass 'none' to disable)
  --tag <name>              Optional telemetry tag (auto-detected from prompt if omitted: l1|l2|l3|review|general)
  --keep-logs               Keep stdout.log and stderr.log even on success
  -h, --help                Show this help
EOF
}

require_arg() {
  if [[ "$2" -lt 2 ]]; then
    echo "Missing value for option: $1" >&2
    exit 2
  fi
}

abspath() {
  python3 -c 'import os,sys; print(os.path.abspath(sys.argv[1]))' "$1"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --model) require_arg "$1" "$#"; model="$2"; shift 2 ;;
    --effort) require_arg "$1" "$#"; effort="$2"; shift 2 ;;
    --sandbox) require_arg "$1" "$#"; sandbox="$2"; sandbox_explicit="1"; shift 2 ;;
    --resume) require_arg "$1" "$#"; resume_id="$2"; shift 2 ;;
    --cwd) require_arg "$1" "$#"; cwd_dir="$2"; shift 2 ;;
    --out-dir) require_arg "$1" "$#"; out_dir="$2"; shift 2 ;;
    --save-result) require_arg "$1" "$#"; save_result="$2"; shift 2 ;;
    --prompt-file) require_arg "$1" "$#"; prompt_file="$2"; shift 2 ;;
    --timeout) require_arg "$1" "$#"; timeout_val="$2"; shift 2 ;;
    --idle-timeout) require_arg "$1" "$#"; idle_timeout_val="$2"; shift 2 ;;
    --skip-repo-hook|--skip-java-hook) skip_hook="1"; shift ;;
    --enable-repo-hook|--enable-java-hook) skip_hook="0"; shift ;;
    --hook-files) require_arg "$1" "$#"; hook_files="$2"; shift 2 ;;
    --hook-files-file) require_arg "$1" "$#"; hook_files_file="$2"; shift 2 ;;
    --ephemeral) ephemeral="1"; shift ;;
    --skip-git-repo-check) skip_git_check="1"; shift ;;
    --worktree) require_arg "$1" "$#"; worktree_name="$2"; shift 2 ;;
    --base-ref) require_arg "$1" "$#"; base_ref="$2"; shift 2 ;;
    --profile) require_arg "$1" "$#"; profile="$2"; shift 2 ;;
    --tag) require_arg "$1" "$#"; tag="$2"; shift 2 ;;
    --keep-logs) keep_logs="1"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -n "$resume_id" && -n "$worktree_name" ]]; then
  echo "Cannot combine --resume with --worktree; pass --cwd <existing_worktree_dir> when resuming." >&2
  exit 2
fi

parse_duration() {
  local flag="$1" raw="$2"
  if [[ -z "$raw" || "$raw" == "0" || "$raw" == "none" ]]; then
    echo ""
    return 0
  fi
  python3 - "$flag" "$raw" <<'PY'
import re, sys
flag, raw = sys.argv[1], sys.argv[2].strip().lower()
m = re.fullmatch(r"(\d+(?:\.\d+)?)(s|m|h)?", raw)
if not m:
    sys.stderr.write(f"Invalid {flag} duration: {raw}\n")
    sys.exit(2)
val = float(m.group(1))
unit = m.group(2) or "s"
mult = {"s": 1.0, "m": 60.0, "h": 3600.0}[unit]
sec = val * mult
print("" if sec <= 0 else sec)
PY
}

# Validate duration flags and input paths BEFORE creating out_dir or git worktrees.
timeout_sec="$(parse_duration --timeout "$timeout_val")"
idle_timeout_sec="$(parse_duration --idle-timeout "$idle_timeout_val")"

if [[ -n "$prompt_file" && ! -f "$prompt_file" ]]; then
  echo "Prompt file not found: $prompt_file" >&2
  exit 2
fi
if [[ -n "$hook_files_file" && ! -f "$hook_files_file" ]]; then
  echo "Hook files list not found: $hook_files_file" >&2
  exit 2
fi

run_cwd="$(abspath "$cwd_dir")"
if [[ ! -d "$run_cwd" ]]; then
  echo "Target --cwd directory does not exist: $run_cwd" >&2
  exit 2
fi

if [[ -z "$out_dir" ]]; then
  out_dir="$(mktemp -d "${TMPDIR:-/tmp}/gpt-delegate.XXXXXX")"
else
  mkdir -p "$out_dir"
fi
out_dir="$(abspath "$out_dir")"
if [[ -n "$save_result" ]]; then
  save_result="$(abspath "$save_result")"
fi

# Per-run isolated staging directory inside out_dir so concurrent runs sharing --out-dir
# cannot clobber each other's prompt, logs, result, exit code, or --save-result.
run_stage="$(mktemp -d "$out_dir/.run.XXXXXX")"
cleanup_run_stage() {
  rm -rf "${run_stage:-}" 2>/dev/null || true
}
trap cleanup_run_stage EXIT

if [[ -n "$prompt_file" ]]; then
  prompt_path="$(abspath "$prompt_file")"
else
  prompt_path="$run_stage/prompt.txt"
  cat >"$prompt_path"
fi

if [[ ! -s "$prompt_path" ]]; then
  echo "Delegation prompt is empty." >&2
  exit 2
fi

if [[ -n "$hook_files_file" ]]; then
  hook_files_file="$(abspath "$hook_files_file")"
fi

run_result_tmp="$run_stage/result.raw"

worktree_dir=""
worktree_branch=""
worktree_base_sha=""
if [[ -n "$worktree_name" ]]; then
  if [[ ! -x "$WORKTREE_BIN" ]]; then
    echo "Worktree helper not found or not executable: $WORKTREE_BIN" >&2
    exit 2
  fi
  wt_out="$("$WORKTREE_BIN" create --repo "$run_cwd" --name "$worktree_name" --base "$base_ref")"
  worktree_dir="$(printf '%s\n' "$wt_out" | sed -n 's/^worktree_dir=//p' | head -n1)"
  worktree_branch="$(printf '%s\n' "$wt_out" | sed -n 's/^worktree_branch=//p' | head -n1)"
  worktree_base_sha="$(printf '%s\n' "$wt_out" | sed -n 's/^base_sha=//p' | head -n1)"
  if [[ -z "$worktree_dir" || ! -d "$worktree_dir" ]]; then
    echo "Failed to create worktree: $wt_out" >&2
    exit 2
  fi
  run_cwd="$worktree_dir"
fi

# Auto-enable --skip-git-repo-check (and auto-skip repo/Java hook) when cwd is outside any Git repository.
if ! git -C "$run_cwd" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  skip_git_check="1"
  if [[ "$skip_hook" == "auto" ]]; then
    skip_hook="1"
  fi
fi

# `codex exec resume` inherits original session sandbox and does not accept --sandbox.
effective_sandbox="$sandbox"
if [[ -n "$resume_id" ]]; then
  effective_sandbox="inherited"
fi

if [[ "$skip_hook" == "auto" ]]; then
  if [[ -z "$resume_id" && "$sandbox" == "read-only" ]]; then
    skip_hook="1"
  elif [[ -n "$resume_id" && "$sandbox_explicit" == "1" && "$sandbox" == "read-only" ]]; then
    skip_hook="1"
  else
    skip_hook="0"
  fi
fi

# Always reset inherited repo/Java Hook env vars before applying explicit flags,
# and suppress global Caveman SessionStart style injection in headless delegation runs.
env_args=(-u SKIP_REPO_QUALITY_HOOK -u SKIP_JAVA_QUALITY_HOOK -u JAVA_QUALITY_HOOK_FILES -u JAVA_QUALITY_HOOK_FILES_FILE CAVEMAN_DEFAULT_MODE="${GPT_CAVEMAN_MODE:-off}")
[[ "$skip_hook" == "1" ]] && env_args+=(SKIP_REPO_QUALITY_HOOK=1 SKIP_JAVA_QUALITY_HOOK=1)
[[ -n "$hook_files" ]] && env_args+=(JAVA_QUALITY_HOOK_FILES="$hook_files")
[[ -n "$hook_files_file" ]] && env_args+=(JAVA_QUALITY_HOOK_FILES_FILE="$hook_files_file")

effective_profile=""
if [[ "$profile" == "auto" ]]; then
  if [[ -f "${CODEX_HOME:-$HOME/.codex}/exec-lean.config.toml" ]]; then
    effective_profile="exec-lean"
  fi
elif [[ "$profile" != "none" && -n "$profile" ]]; then
  effective_profile="$profile"
fi

cmd=(codex)
[[ -n "$effective_profile" ]] && cmd+=(-p "$effective_profile")
cmd+=(exec)
if [[ -n "$resume_id" ]]; then
  cmd+=(resume)
fi
cmd+=(-m "$model" -c "model_reasoning_effort=\"$effort\"")
if [[ -z "$resume_id" ]]; then
  cmd+=(--sandbox "$sandbox")
fi
[[ "$ephemeral" == "1" ]] && cmd+=(--ephemeral)
[[ "$skip_git_check" == "1" ]] && cmd+=(--skip-git-repo-check)
cmd+=(--output-last-message "$run_result_tmp")
if [[ -n "$resume_id" ]]; then
  cmd+=("$resume_id" -)
else
  cmd+=(-)
fi

rc=0
start_ts="$(python3 -c 'import time; print(f"{time.monotonic():.3f}")')"
python3 - "$run_cwd" "${timeout_sec:-0}" "${idle_timeout_sec:-0}" "$prompt_path" "$run_stage/stdout.log" "$run_stage/stderr.log" "$run_result_tmp" env ${env_args[@]+"${env_args[@]}"} "${cmd[@]}" <<'PY' &
import os, signal, subprocess, sys, time

cwd = sys.argv[1]
wall_limit = float(sys.argv[2])
idle_limit = float(sys.argv[3])
stdin_p, stdout_p, stderr_p, result_p = sys.argv[4], sys.argv[5], sys.argv[6], sys.argv[7]
argv = sys.argv[8:]

cancelled_sig = None

def _on_signal(signum, _frame):
    global cancelled_sig
    if cancelled_sig is None:
        cancelled_sig = signum

signal.signal(signal.SIGTERM, _on_signal)
signal.signal(signal.SIGINT, _on_signal)

def total_output_bytes():
    total = 0
    for p in (stdout_p, stderr_p, result_p):
        try:
            total += os.path.getsize(p)
        except OSError:
            pass
    return total

def pgrp_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True

def terminate_group(proc, pgid):
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if proc.poll() is not None and not pgrp_alive(pgid):
            return
        time.sleep(0.1)
    if pgrp_alive(pgid) or proc.poll() is None:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass

timed_out_msg = ""
exit_code = None
proc = None
pgid = None
try:
    with open(stdin_p, "rb") as fin, open(stdout_p, "wb") as fout, open(stderr_p, "wb") as ferr:
        proc = subprocess.Popen(argv, cwd=cwd, stdin=fin, stdout=fout, stderr=ferr, start_new_session=True)
        pgid = proc.pid
        started = time.monotonic()
        last_activity = started
        last_bytes = 0
        while True:
            if cancelled_sig is not None:
                timed_out_msg = f"\nrun_gpt.sh: interrupted by signal {cancelled_sig}\n"
                exit_code = 128 + cancelled_sig
                break
            code = proc.poll()
            if code is not None:
                exit_code = code
                break
            now = time.monotonic()
            cur_bytes = total_output_bytes()
            if cur_bytes != last_bytes:
                last_bytes = cur_bytes
                last_activity = now
            if wall_limit > 0 and (now - started) >= wall_limit:
                timed_out_msg = f"\nrun_gpt.sh: command timed out after {wall_limit:g}s\n"
                exit_code = 124
                break
            if idle_limit > 0 and (now - last_activity) >= idle_limit:
                timed_out_msg = f"\nrun_gpt.sh: command idle timed out after {idle_limit:g}s (no stdout/stderr/result growth)\n"
                exit_code = 124
                break
            time.sleep(min(0.5, idle_limit / 4.0 if idle_limit > 0 else 0.5))
finally:
    if proc is not None and pgid is not None:
        if cancelled_sig is not None or exit_code == 124 or proc.poll() is None or pgrp_alive(pgid):
            terminate_group(proc, pgid)
    if timed_out_msg:
        with open(stderr_p, "ab") as ferr_append:
            ferr_append.write(timed_out_msg.encode("utf-8"))

sys.exit(exit_code if exit_code is not None else 1)
PY
watchdog_pid=$!
trap 'kill -TERM "$watchdog_pid" 2>/dev/null || true' TERM INT
while true; do
  rc=0
  wait "$watchdog_pid" || rc=$?
  if kill -0 "$watchdog_pid" 2>/dev/null; then
    continue
  fi
  break
done
trap - TERM INT
end_ts="$(python3 -c 'import time; print(f"{time.monotonic():.3f}")')"

python3 - "$out_dir" "$run_stage" "$rc" "$model" "$effort" "$effective_sandbox" "$run_cwd" "$worktree_dir" "$worktree_branch" "$worktree_base_sha" "$skip_hook" "$resume_id" "$start_ts" "$end_ts" "$tag" "$prompt_path" "$run_result_tmp" "$keep_logs" <<'PY'
import collections
import fcntl
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

out_dir = Path(sys.argv[1])
run_stage = Path(sys.argv[2])
rc = int(sys.argv[3])
model = sys.argv[4]
effort = sys.argv[5]
sandbox = sys.argv[6]
run_cwd = sys.argv[7]
wt_dir = sys.argv[8]
wt_branch = sys.argv[9]
wt_base_sha = sys.argv[10]
skip_hook = sys.argv[11]
resume_id = sys.argv[12]
duration_seconds = round(max(0.0, float(sys.argv[14]) - float(sys.argv[13])), 3)
tag = re.sub(r"\s+", "-", sys.argv[15].strip())
prompt_path = Path(sys.argv[16])
run_result_tmp = Path(sys.argv[17])
keep_logs = sys.argv[18] == "1"

if not tag:
    p_text = ""
    if prompt_path.exists():
        with prompt_path.open("r", encoding="utf-8", errors="replace") as pfh:
            p_text = pfh.read(16384)
    if "integration-test" in p_text:
        tag = "l1"
    elif "env-verify" in p_text:
        tag = "l2"
    elif "release-watch" in p_text:
        tag = "l3"
    elif re.search(r"code\s*review|审查", p_text, re.I):
        tag = "review"
    else:
        tag = "general"

if not wt_dir and (run_cwd.startswith("/tmp/agent-wt/") or run_cwd.startswith("/private/tmp/agent-wt/")):
    wt_dir = run_cwd

def read_tail_text(path: Path, max_bytes: int = 8192) -> str:
    if not path.exists():
        return ""
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(-max_bytes, os.SEEK_END)
            return fh.read(max_bytes).decode("utf-8", errors="replace")
    except OSError:
        return ""

# Stream per-run stderr.log line-by-line with O(1) memory to extract session_id, tokens_used, and bounded error tail.
stderr_path = run_stage / "stderr.log"
stdout_path = run_stage / "stdout.log"
session_id = ""
tokens_used = ""
recent_err_lines: collections.deque[str] = collections.deque(maxlen=32)
tail_chunks: collections.deque[str] = collections.deque()
tail_chars = 0
TAIL_CHAR_BUDGET = 8192
sid_re = re.compile(r"session id:\s*([a-f0-9-]+)")
tok_inline_re = re.compile(r"tokens used\s+([0-9,]+)")
tok_header_re = re.compile(r"tokens used\s*$")
tok_num_re = re.compile(r"^\s*([0-9,]+)\s*$")
expect_tok_num = False

if stderr_path.exists():
    with stderr_path.open("r", encoding="utf-8", errors="replace") as efh:
        for raw_line in efh:
            line_no_nl = raw_line.rstrip("\r\n")
            stripped_ln = line_no_nl.strip()

            if not session_id:
                m_sid = sid_re.search(line_no_nl)
                if m_sid:
                    session_id = m_sid.group(1)

            if expect_tok_num:
                if stripped_ln:
                    m_num = tok_num_re.match(stripped_ln)
                    if m_num:
                        tokens_used = m_num.group(1).replace(",", "")
                    expect_tok_num = False
            if tok_header_re.search(line_no_nl):
                expect_tok_num = True
            else:
                m_inline = tok_inline_re.search(line_no_nl)
                if m_inline:
                    tokens_used = m_inline.group(1).replace(",", "")

            if stripped_ln and not stripped_ln.startswith("tokens used"):
                recent_err_lines.append(stripped_ln[:512])

            piece = line_no_nl[:1024] + "\n"
            tail_chunks.append(piece)
            tail_chars += len(piece)
            while tail_chars > TAIL_CHAR_BUDGET and tail_chunks:
                tail_chars -= len(tail_chunks.popleft())

if not session_id:
    session_id = resume_id

stderr_tail = "".join(tail_chunks)
stdout_tail = read_tail_text(stdout_path, max_bytes=8192)

def has_nonempty_text(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        if path.stat().st_size == 0:
            return False
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            while True:
                chunk = fh.read(4096)
                if not chunk:
                    return False
                if chunk.strip():
                    return True
    except OSError:
        return False

stage_result_path = run_stage / "result.txt"
run_id = run_stage.name.lstrip(".").replace("run.", "", 1) or str(os.getpid())
per_run_result_path = out_dir / f"result.{run_id}.txt"
latest_result_path = out_dir / "result.txt"
missing_result = False
if rc == 0:
    if has_nonempty_text(run_result_tmp):
        os.replace(str(run_result_tmp), str(stage_result_path))
    else:
        missing_result = True
        rc = 1
        run_result_tmp.unlink(missing_ok=True)
        stage_result_path.write_text("", encoding="utf-8")
else:
    run_result_tmp.unlink(missing_ok=True)
    stage_result_path.write_text("", encoding="utf-8")

result_bytes = stage_result_path.stat().st_size if stage_result_path.exists() else 0

error_msg = ""
if rc != 0:
    if missing_result:
        error_msg = "run_gpt.sh: missing or empty result output from codex"
    elif recent_err_lines:
        error_msg = recent_err_lines[-1]
    elif stdout_tail.strip():
        error_msg = stdout_tail.strip().splitlines()[-1][:512]

def classify_failure(exit_code, stderr_str, stdout_str):
    if exit_code == 0:
        return "ok"
    hay = f"{stderr_str}\n{stdout_str[-2000:]}".lower()
    if exit_code == 124 or any(k in hay for k in ("timed out", "timeout", "deadline exceeded")):
        return "timeout"
    if any(k in hay for k in ("quota", "rate limit", "rate_limit", "429", "insufficient_quota", "usage limit", "capacity", "credits")):
        return "quota"
    if any(k in hay for k in ("unexpected eof", "eof", "connection reset", "connection refused", "broken pipe", "stream", "tls", "502", "503", "504", "network", "dns")):
        return "network"
    return "error"

failure_kind = classify_failure(rc, stderr_tail, stdout_tail)

meta = {
    "exit": rc,
    "failure_kind": failure_kind,
    "session_id": session_id,
    "model": model,
    "effort": effort,
    "sandbox": sandbox,
    "cwd": run_cwd,
    "worktree_dir": wt_dir,
    "worktree_branch": wt_branch,
    "base_sha": wt_base_sha,
    "tag": tag,
    "skip_java_hook": skip_hook == "1",
    "duration_seconds": duration_seconds,
    "tokens_used": int(tokens_used) if tokens_used.isdigit() else None,
    "error": error_msg,
    "deliverable_id": os.environ.get("FLOW_DELIVERABLE_ID", "").strip() or None,
    "flow_stage": os.environ.get("FLOW_STAGE", "").strip() or None,
    "result_bytes": result_bytes,
    "result_dir": str(out_dir),
    "result_file": str(per_run_result_path),
}
meta_text = json.dumps(meta, ensure_ascii=False, indent=2)
(run_stage / "meta.json").write_text(meta_text, encoding="utf-8")

def atomic_copy_to(src: Path, dst: Path) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=str(dst.parent), prefix=f".{dst.name}.", suffix=".tmp")
    os.close(fd)
    try:
        shutil.copy2(str(src), tmp_name)
        os.replace(tmp_name, str(dst))
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise

# Publish an immutable per-run result file (reported as result_file=) plus latest result.txt alias
# atomically under flock so concurrent runs sharing --out-dir cannot overwrite each other's result_file.
lock_path = out_dir / ".publish.flock"
with lock_path.open("a+", encoding="utf-8") as lkf:
    fcntl.flock(lkf.fileno(), fcntl.LOCK_EX)
    try:
        atomic_copy_to(stage_result_path, per_run_result_path)
        atomic_copy_to(stage_result_path, latest_result_path)
        atomic_copy_to(run_stage / "meta.json", out_dir / "meta.json")
        if prompt_path == run_stage / "prompt.txt" and prompt_path.exists():
            atomic_copy_to(prompt_path, out_dir / "prompt.txt")
        if rc != 0 or keep_logs or result_bytes == 0:
            if stdout_path.exists():
                atomic_copy_to(stdout_path, out_dir / "stdout.log")
            if stderr_path.exists():
                atomic_copy_to(stderr_path, out_dir / "stderr.log")
        else:
            (out_dir / "stdout.log").unlink(missing_ok=True)
            (out_dir / "stderr.log").unlink(missing_ok=True)
    finally:
        fcntl.flock(lkf.fileno(), fcntl.LOCK_UN)

def kv(k, v):
    if v is not None and v != "":
        print(f"{k}={v}")

kv("exit", rc)
kv("failure_kind", failure_kind)
kv("session_id", session_id)
kv("model", model)
kv("effort", effort)
kv("sandbox", sandbox)
kv("cwd", run_cwd)
kv("worktree_dir", wt_dir)
kv("worktree_branch", wt_branch)
kv("base_sha", wt_base_sha)
kv("tag", tag)
kv("duration_seconds", duration_seconds)
kv("tokens_used", tokens_used)
kv("result_bytes", result_bytes)
kv("result_dir", out_dir)
kv("result_file", per_run_result_path)
if error_msg:
    kv("error", error_msg[:240])
PY

# Always read this run's private meta.json & result.txt so concurrent --out-dir runs cannot interfere.
if [[ -f "$run_stage/meta.json" ]]; then
  rc="$(python3 -c 'import json,sys; print(int(json.load(open(sys.argv[1])).get("exit", 1)))' "$run_stage/meta.json" 2>/dev/null || echo 1)"
fi

if [[ -f "$STATS_BIN" && -f "$run_stage/meta.json" ]]; then
  resumed_flag=()
  [[ -n "$resume_id" ]] && resumed_flag=(--resumed)
  python3 "$STATS_BIN" record --meta "$run_stage/meta.json" --runner gpt ${resumed_flag[@]+"${resumed_flag[@]}"} >/dev/null 2>&1 || true
fi

# Append lightweight single-line cost ledger for quick local token auditing.
if [[ -f "$run_stage/meta.json" ]]; then
  python3 - "$run_stage/meta.json" "$effective_profile" <<'PY' 2>/dev/null || true
import datetime, fcntl, json, os, pathlib, sys, tempfile
meta = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
profile = sys.argv[2] or "default"
ledger = pathlib.Path(os.environ.get("GPT_USAGE_LEDGER", "/tmp/gpt-usage.tsv"))
lock_path = pathlib.Path(f"{ledger}.lock")
old_hdr = "timestamp\tmodel\teffort\tprofile\tduration_s\ttokens_used\texit\tfailure_kind\tcwd"
new_hdr = f"{old_hdr}\ttag\tskip_java_hook"
ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
row = "\t".join(str(x).replace("\t", " ").replace("\n", " ") for x in (
    ts, meta.get("model", ""), meta.get("effort", ""), profile,
    meta.get("duration_seconds", ""), meta.get("tokens_used") or 0,
    meta.get("exit", ""), meta.get("failure_kind", ""), meta.get("cwd", ""),
    meta.get("tag", "general"), 1 if meta.get("skip_java_hook") else 0,
)) + "\n"
with lock_path.open("a+", encoding="utf-8") as lk:
    fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
    try:
        if not ledger.exists() or ledger.stat().st_size == 0:
            ledger.write_text(new_hdr + "\n" + row, encoding="utf-8")
        else:
            lines = ledger.read_text(encoding="utf-8").splitlines()
            if lines and lines[0] == old_hdr:
                upgraded = [new_hdr]
                for ln in lines[1:]:
                    cols = ln.split("\t")
                    if len(cols) < 11:
                        cols.extend([""] * (11 - len(cols)))
                    upgraded.append("\t".join(cols))
                upgraded.append(row.rstrip("\n"))
                fd, tmp_name = tempfile.mkstemp(dir=str(ledger.parent), prefix=".gpt-usage.", suffix=".tmp")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as tf:
                        tf.write("\n".join(upgraded) + "\n")
                    os.replace(tmp_name, ledger)
                except Exception:
                    if os.path.exists(tmp_name):
                        os.unlink(tmp_name)
                    raise
            else:
                with ledger.open("a", encoding="utf-8") as fh:
                    fh.write(row)
    finally:
        fcntl.flock(lk.fileno(), fcntl.LOCK_UN)
PY
fi

# Atomically persist this run's private result.txt to --save-result only on clean non-empty success.
if [[ -n "$save_result" && "$rc" -eq 0 && -s "$run_stage/result.txt" ]]; then
  save_dir="$(dirname "$save_result")"
  mkdir -p "$save_dir"
  save_tmp="$(mktemp "$save_dir/.save-result.XXXXXX")"
  if cp "$run_stage/result.txt" "$save_tmp" && mv -f "$save_tmp" "$save_result"; then
    echo "saved_result=$save_result"
  else
    rm -f "$save_tmp"
  fi
fi

exit "$rc"
