# Upstream and safety

## Provenance

- macOS wrapper source reviewed: `https://github.com/shawnancy/meituan-coupon-helper`, commit `e6504fc6e1540ca9cba914faa5a925cbf63ccc19`.
- Runtime: `https://github.com/ImSingee/meituan-living-assistant`, pinned to commit `9a791c591212574f29453c40d7122f3fcda729b7`.
- Runtime archive SHA-256: `9f89c8feb4fec76d85db473ad901a06bfc9298b7ab576c2b1aa9380504c11adf`.
- The wrapper repository is MIT licensed. The reviewed runtime commit has no top-level license file, so this skill downloads it during setup instead of redistributing it.

## Storage

- Skill: `~/.codex/skills/meituan-coupon-helper-macos`
- Runtime and sanitized wrapper logs: `~/Library/Application Support/Codex/meituan-coupon-helper-macos`
- Login credentials managed by the upstream component: `~/.workbuddy/credentials/meituan-living-deals-assistant`

Never open or display credential contents. Credential presence does not guarantee that the login remains valid.

## Reviewed behavior

The wrapper permits prerequisite checks, pinned runtime setup, login-link/QR creation, login polling, sanitized logs, and one-time coupon issuance. It intentionally omits the source repository's launchd automation.

Observed QR and coupon flows may contact Meituan-controlled endpoints including `media.meituan.com` and `click.meituan.com`. Login is delegated to the bundled `@mtuser/pt-passport` package, whose distributed JavaScript is bundled/obfuscated; do not claim that every request has been independently audited.
