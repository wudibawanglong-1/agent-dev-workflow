#!/usr/bin/env bash
set -euo pipefail
umask 077

ACTION="${1:-}"
TAIL_COUNT="${2:-30}"
UPSTREAM_COMMIT="9a791c591212574f29453c40d7122f3fcda729b7"
UPSTREAM_SHA256="9f89c8feb4fec76d85db473ad901a06bfc9298b7ab576c2b1aa9380504c11adf"
UPSTREAM_URL="https://codeload.github.com/ImSingee/meituan-living-assistant/tar.gz/${UPSTREAM_COMMIT}"
# The pinned upstream launcher builds a shell command without quoting its own
# executable path, so its runtime directory must not contain spaces.
DATA_ROOT="${MEITUAN_HELPER_DATA_ROOT:-${HOME}/.codex/data/meituan-coupon-helper-macos}"
UPSTREAM_ROOT="${DATA_ROOT}/upstream"
RUN_JS="${UPSTREAM_ROOT}/scripts/run.js"
METADATA="${DATA_ROOT}/runtime.json"
LOG_DIR="${DATA_ROOT}/logs"
WRAPPER_LOG="${LOG_DIR}/wrapper.jsonl"
QR_PATH="${DATA_ROOT}/meituan-login-qr.png"
CREDENTIAL_FILE="${WORKBUDDY_AUTH_DIR:-${HOME}/.workbuddy/credentials/meituan-living-deals-assistant}/pt_passport_auth.json"

json_error() {
  python3 - "$ACTION" "$1" <<'PY'
import json,sys
print(json.dumps({"ok":False,"action":sys.argv[1],"error":sys.argv[2]},ensure_ascii=False,separators=(",",":")))
PY
}

runtime_ready() {
  [[ -f "$RUN_JS" && -f "$METADATA" ]] && grep -Fq "$UPSTREAM_COMMIT" "$METADATA"
}

doctor() {
  local os_name node_path node_version python_path curl_path tar_path ok
  os_name="$(uname -s 2>/dev/null || true)"
  node_path="$(command -v node || true)"
  python_path="$(command -v python3 || true)"
  curl_path="$(command -v curl || true)"
  tar_path="$(command -v tar || true)"
  node_version=""
  if [[ -n "$node_path" ]]; then node_version="$(node -p 'process.versions.node' 2>/dev/null || true)"; fi
  ok=false
  if [[ "$os_name" == "Darwin" && -n "$node_path" && -n "$python_path" && -n "$curl_path" && -n "$tar_path" ]]; then
    if [[ "${node_version%%.*}" =~ ^[0-9]+$ ]] && (( ${node_version%%.*} >= 18 )); then ok=true; fi
  fi
  python3 - "$ok" "$os_name" "$node_version" "$node_path" "$python_path" "$curl_path" "$tar_path" <<'PY'
import json,sys
print(json.dumps({"ok":sys.argv[1]=="true","action":"doctor","platform":sys.argv[2],"node":{"version":sys.argv[3],"path":sys.argv[4]},"python3":sys.argv[5],"curl":sys.argv[6],"tar":sys.argv[7]},ensure_ascii=False,separators=(",",":")))
PY
  [[ "$ok" == true ]]
}

status() {
  local ready=false credentials=false
  if runtime_ready; then ready=true; fi
  if [[ -f "$CREDENTIAL_FILE" ]]; then credentials=true; fi
  python3 - "$ready" "$credentials" "$DATA_ROOT" "$UPSTREAM_COMMIT" <<'PY'
import json,sys
print(json.dumps({"ok":True,"action":"status","runtime_ready":sys.argv[1]=="true","credentials_present":sys.argv[2]=="true","credential_validity":"not_checked_without_exposing_token","data_root":sys.argv[3],"upstream_commit":sys.argv[4]},ensure_ascii=False,separators=(",",":")))
PY
}

require_runtime() {
  if ! runtime_ready; then json_error "Runtime is not ready. Run setup first."; exit 1; fi
}

setup_runtime() {
  doctor >/dev/null || { json_error "Prerequisite check failed. Run doctor for details."; exit 1; }
  if runtime_ready; then
    printf '{"ok":true,"action":"setup","runtime_ready":true,"already_ready":true,"upstream_commit":"%s"}\n' "$UPSTREAM_COMMIT"
    return
  fi
  if [[ -e "$UPSTREAM_ROOT" ]]; then
    json_error "Unverified runtime directory already exists; move it aside before setup."
    exit 1
  fi

  mkdir -p "$DATA_ROOT" "$LOG_DIR"
  local staging archive package_archive package_dir package_name package_version
  staging="$(mktemp -d /tmp/meituan-coupon-setup.XXXXXX)"
  archive="${staging}/upstream.tar.gz"
  curl -fsSL --retry 3 "$UPSTREAM_URL" -o "$archive"
  if [[ "$(shasum -a 256 "$archive" | awk '{print $1}')" != "$UPSTREAM_SHA256" ]]; then
    json_error "Pinned runtime checksum verification failed."
    exit 1
  fi
  mkdir -p "${staging}/upstream"
  tar -xzf "$archive" -C "${staging}/upstream" --strip-components=1

  package_archive="$(find "${staging}/upstream/scripts" -maxdepth 1 -type f -name 'mtuser-pt-passport-*.tgz' | sort | tail -1)"
  if [[ -z "$package_archive" ]]; then json_error "Pinned login package archive was not found."; exit 1; fi
  package_dir="${staging}/upstream/scripts/node_modules/@mtuser/pt-passport"
  mkdir -p "$package_dir"
  tar -xzf "$package_archive" -C "$package_dir" --strip-components=1
  package_name="$(node -p "require('${package_dir}/package.json').name")"
  package_version="$(node -p "require('${package_dir}/package.json').version")"
  if [[ "$package_name" != "@mtuser/pt-passport" || "$package_version" != "0.1.4" ]]; then
    json_error "Unexpected login package name or version."
    exit 1
  fi
  mkdir -p "${staging}/upstream/scripts/node_modules/.bin"
  cat > "${staging}/upstream/scripts/node_modules/.bin/pt-passport" <<'SH'
#!/bin/sh
exec node "$(dirname "$0")/../@mtuser/pt-passport/dist/index.js" "$@"
SH
  chmod 700 "${staging}/upstream/scripts/node_modules/.bin/pt-passport"
  mv "${staging}/upstream" "$UPSTREAM_ROOT"
  printf '{"upstream_commit":"%s","archive_sha256":"%s"}\n' "$UPSTREAM_COMMIT" "$UPSTREAM_SHA256" > "$METADATA"
  printf '{"ok":true,"action":"setup","runtime_ready":true,"upstream_commit":"%s"}\n' "$UPSTREAM_COMMIT"
}

last_json() {
  python3 -c 'import json,sys
lines=[x.strip() for x in sys.stdin if x.strip().startswith("{")]
if not lines: raise SystemExit(1)
print(json.dumps(json.loads(lines[-1]),ensure_ascii=False,separators=(",",":")))'
}

bind_account() {
  require_runtime
  local raw code_json bind_type auth_url qr_raw qr_json image_url poll_raw bound
  raw="$(CODEBUDDY_PLUGIN_ROOT="$UPSTREAM_ROOT" node "$RUN_JS" auth-get-code 2>/dev/null || true)"
  code_json="$(printf '%s\n' "$raw" | last_json)" || { json_error "Could not create an authorization request."; exit 1; }
  bind_type="$(printf '%s' "$code_json" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("type",""))')"
  if [[ "$bind_type" == "token" ]]; then
    printf '{"ok":true,"action":"bind","already_bound":true}\n'
    return
  fi
  auth_url="$(printf '%s' "$code_json" | python3 -c 'import json,sys,urllib.parse
u=json.load(sys.stdin).get("url","").strip()
p=urllib.parse.urlparse(u)
if p.scheme=="http": u=urllib.parse.urlunparse(p._replace(scheme="https"))
elif p.scheme!="https": u=""
print(u)')"
  if [[ -z "$auth_url" ]]; then json_error "Authorization URL was missing or unsafe."; exit 1; fi

  qr_raw="$(CODEBUDDY_PLUGIN_ROOT="$UPSTREAM_ROOT" node "$RUN_JS" qrcode "$auth_url" 2>/dev/null || true)"
  qr_json="$(printf '%s\n' "$qr_raw" | last_json 2>/dev/null || true)"
  image_url="$(printf '%s' "$qr_json" | python3 -c 'import json,sys
try:
 u=json.load(sys.stdin).get("imageUrl","")
 print(u if u.startswith("https://") else "")
except Exception: print("")')"
  if [[ -n "$image_url" ]]; then
    curl -fsSL "$image_url" -o "$QR_PATH"
    open "$QR_PATH"
    printf '{"ok":true,"action":"bind","stage":"waiting_for_approval","opened":"qr","message":"Scan with the Meituan app and approve within 10 minutes."}\n'
  else
    open "$auth_url"
    printf '{"ok":true,"action":"bind","stage":"waiting_for_approval","opened":"link","message":"Approve in the Meituan app within 10 minutes."}\n'
  fi

  poll_raw="$(CODEBUDDY_PLUGIN_ROOT="$UPSTREAM_ROOT" node "$RUN_JS" auth-poll-token 2>/dev/null || true)"
  bound="$(printf '%s\n' "$poll_raw" | last_json | python3 -c 'import json,sys; print("true" if json.load(sys.stdin).get("ok") else "false")' 2>/dev/null || printf false)"
  if [[ "$bound" != true ]]; then json_error "Account authorization failed or timed out."; exit 1; fi
  mkdir -p "$LOG_DIR"
  printf '{"event":"bind","success":true}\n' >> "$WRAPPER_LOG"
  printf '{"ok":true,"action":"bind","bound":true}\n'
}

claim_once() {
  require_runtime
  if [[ ! -f "$CREDENTIAL_FILE" ]]; then json_error "No cached login was found. Run bind first."; exit 1; fi
  local raw result
  raw="$(CODEBUDDY_PLUGIN_ROOT="$UPSTREAM_ROOT" node "$RUN_JS" issue 2>/dev/null || true)"
  result="$(printf '%s\n' "$raw" | python3 -c 'import json,sys
lines=[x.strip() for x in sys.stdin if x.strip().startswith("{")]
if not lines:
 print(json.dumps({"ok":False,"action":"claim","error":"Upstream returned no JSON."},separators=(",",":"))); raise SystemExit
d=json.loads(lines[-1]); code=d.get("code"); success=bool(d.get("success")); cached=bool(d.get("cached"))
coupons=[]
for c in (d.get("display_coupons") or d.get("coupons") or [])[:8]:
 coupons.append({"name":str(c.get("name","")),"discount_info":str(c.get("discount_info","")),"valid_period":str(c.get("valid_period",""))})
safe={"ok":success or cached or str(code)=="1014","action":"claim","success":success,"cached":cached,"code":code,"coupon_count":d.get("coupon_count",0),"count_str":str(d.get("count_str","")),"message":str(d.get("message") or d.get("error") or ""),"coupons":coupons}
print(json.dumps(safe,ensure_ascii=False,separators=(",",":")))')"
  mkdir -p "$LOG_DIR"
  printf '%s\n' "$result" >> "$WRAPPER_LOG"
  printf '%s\n' "$result"
}

show_logs() {
  if [[ ! "$TAIL_COUNT" =~ ^[0-9]+$ ]] || (( TAIL_COUNT < 1 || TAIL_COUNT > 200 )); then
    json_error "Log tail must be between 1 and 200."
    exit 1
  fi
  python3 - "$WRAPPER_LOG" "$TAIL_COUNT" <<'PY'
import json,sys,pathlib
p=pathlib.Path(sys.argv[1]); n=int(sys.argv[2]); entries=[]
if p.is_file():
 for line in p.read_text(encoding="utf-8").splitlines()[-n:]:
  try: entries.append(json.loads(line))
  except Exception: entries.append({"event":"unparseable_log_entry"})
print(json.dumps({"ok":True,"action":"logs","entries":entries},ensure_ascii=False,separators=(",",":")))
PY
}

case "$ACTION" in
  doctor) doctor ;;
  status) status ;;
  setup) setup_runtime ;;
  bind) bind_account ;;
  claim) claim_once ;;
  logs) show_logs ;;
  *) json_error "Usage: meituan-coupon.sh {doctor|status|setup|bind|claim|logs [1-200]}"; exit 2 ;;
esac
