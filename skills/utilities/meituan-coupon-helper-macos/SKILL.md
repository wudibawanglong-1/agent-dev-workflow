---
name: meituan-coupon-helper-macos
description: Set up, bind, inspect, troubleshoot, or manually run the third-party Meituan coupon helper on macOS. Use only when the user explicitly asks to configure the helper, connect a Meituan account, check status or logs, or claim coupons now. Do not trigger for general Meituan or restaurant discussions.
---

# Meituan Coupon Helper for macOS

Use `scripts/meituan-coupon.sh`; do not run the downloaded upstream `run.js` directly.

## Boundaries

- This is a third-party helper, not an official Meituan integration. Tell the user to follow Meituan's terms and accept the account risk before setup, binding, or claiming.
- Keep claims manual by default. Create a scheduled or recurring claim only when the user explicitly requests one, and use the Codex Automations tool. Do not create launchd, cron, or other local background jobs.
- Treat binding and claiming as external actions. Run `bind` only when requested or when an explicitly requested claim lacks credentials. Run `claim` only after a fresh, explicit request such as “领券”, “立即领券”, or “手动领券”.
- Never display or summarize tokens or credential-file contents. Presence is sufficient for status checks.
- Do not run upstream ordering, searching, location, token-display, logout, or device-token commands.
- Before first setup, security review, update troubleshooting, or explaining storage, read `references/upstream-and-safety.md`.

## Commands

Resolve the skill root as the directory containing this file:

```bash
helper="<skill-root>/scripts/meituan-coupon.sh"
```

Use:

```bash
"$helper" status
"$helper" doctor
"$helper" setup
"$helper" bind
"$helper" claim
"$helper" logs 30
```

## Workflow

1. Run `status` for a read-only overview, then `doctor` if prerequisites may be missing.
2. If the runtime is not ready, tell the user that `setup` downloads a pinned third-party runtime and ask before running it.
3. If credentials are absent, offer `bind`. During binding, tell the user to scan the opened QR code with the Meituan app and approve it; do not expose the underlying link or token.
4. For an explicitly requested claim, run `claim` once and report its sanitized JSON result. Do not retry automatically.
5. For an explicitly requested scheduled claim, create or update a Codex Automation that invokes this skill and runs one claim per scheduled occurrence. Keep credentials out of the automation prompt. Do not retry a failed claim automatically.
6. Treat `code=1014` with `cached=true` as already claimed today; without cache, report that no coupon is currently available.

The helper emits compact JSON. Summarize it without dumping unrelated process output.
