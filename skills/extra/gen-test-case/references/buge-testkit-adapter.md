# `buge-testkit` v2.4 Adapter (Load Only When `tools/buge-testkit` Exists)

Apply these rules whenever the target repository contains `tools/buge-testkit`. They keep human-readable Feishu deliverables aligned with automated L1 (`$buge-integration-test`) and L2 (`$buge-env-verify`) coverage tracking via `buge-testkit matrix-report --strict`.

## 1. Machine-Readable Matrix Contract

Publish this exact 7-column Markdown table into the target Feishu Doc/Wiki (one feature, one document), and also save a clean companion copy at `/tmp/buge-test/matrix-<req-or-branch>.md` (never dirty the git worktree):

```markdown
| 用例编号 | 模块 | 场景与边界 | 角色 / 前置条件 | 预期结果（可量化断言） | 验证层级 | L1映射 |
|---|---|---|---|---|---|---|
| TC-AS-01 | 售后权限 | 已移除队友调用 `anchor/contactSupport` | `expert_sub`（已移除）对已接单发起 | HTTP 200，`code=400`，`msg` 含 `无权`（禁止 `-1`/`服务器打瞌睡`）；写操作未生效；`order` TLS 0 ERROR | L1+L2 | `OrderAfterSaleExceptionHandlerTest#unauthorizedAnchorReturnsBusinessMessage` |
```

Parser rules (`tools/buge-testkit/src/buge_testkit/matrix.py`):

- **Case IDs (`用例编号`)**: First column, one ID per row, uppercase `TC-01` or domain-prefixed `TC-CMS-01` / `TC-RULE-01` / `TC-STAR-01`. Never bundle multiple assertions with distinct risks into one row.
- **Test Levels (`验证层级`)**: Use **only** these 4 canonical values:
  - `L1`: Unit, contract, formula/boundary, state-machine, concurrency/lock-order, idempotency, Mongo transaction/rollback, serialization, and local Docker (`27018`) integration tests.
  - `L2`: Live `test`-environment routing, real Dubbo cross-service pass-through, Nacos config, Blue CMS multi-role RBAC, XLSX/CSV exports, async MQ/Outbox eventual consistency, and TLS log checks.
  - `L1+L2`: Reserve strictly for critical happy paths and cross-layer contracts (~10%–20% of cases). `matrix-report --strict` requires **both** L1 and L2 evidence before marking `L1+L2` as `PASS`; over-tagging inflates `UNCOVERED`.
  - `MANUAL`: Real-device UI/audio/video, irreversible real-money payouts/WeChat callbacks, load/capacity tests, destructive shared-env switches, or unprovisioned test roles (`--strict` exempts `MANUAL` automatically).
- **L1 Mapping (`L1映射`)**: Column header must be `L1映射` (or `测试类` / `Surefire`). Put backticked Java test classes or methods (`` `XxxTest` `` or `` `XxxTest#methodName` ``, comma-separated) discovered in the repo; write `待补` or `—` only when no L1 test exists yet (and list in gaps if high-risk). For Python suites, note `--junitxml` export so Surefire ingestion links them.
- **Safe Actor Aliases (Zero `check-leak` Hits)**: Never put raw passwords, SSO cookies, tokens, or real sensitive phone numbers in cases. Use standard harness role aliases:
  - C-end 4-role pool: `buyer`, `expert_main`, `expert_sub`, `expert_alt`, `anon`
  - Blue CMS `test-token` roles: `cms_admin(60989)`, `cms_role_admin(60078)`, `cms_low_priv(61011)` (or role IDs), `cms_anon`
- **One Feature, One Document**: Never overwrite an existing Wiki/Base belonging to another feature. When requirements intentionally evolve, update or retire obsolete TCs rather than leaving stale contradictions.

## 2. `buge-ec` 8-Dimension Backend Boundary Checklist

Apply only the dimensions evidenced by the requirement or diff; do not pad unrelated cases:

1. **Role, Object-Level & CMS RBAC Isolation**: Anonymous (`401`), owner/primary actor (`200`), **in-team non-primary member / removed teammate / unrelated third party** (rejected with explicit permission error), CMS super-admin vs role-admin (no privilege escalation) vs no-perm built-in role (`403`, empty data) vs category-scope isolation.
2. **Cross-Layer & Dubbo Exception Contracts**: Never write vague "returns error". Specify exact HTTP status, business `code`, message keyword, **no generic fallback (`code=-1` / `服务器打瞌睡了`)**, and **no unexpected `ERROR` logs in TLS** (catches `RpcExceptionFilter` swallowing non-`BaseException` `RuntimeException` and `GlobalExceptionHandler` catch-all leaks).
3. **State Machine & Terminal-State Guards**: Every legal transition, illegal skip/reverse transition, and repeated action on terminal states (cancelled, completed, settled, exited/archived).
4. **Numeric, Time, Null & Cap Extremes**: `0`, negative, decimal scale/sum boundaries (`99.99`/`100.00`/`100.01`), denominator floor / divide-by-zero, collection/export row caps, month/midnight effective-time cutovers, empty arrays, and `null` optional fields.
5. **Money Conservation, Idempotency & Concurrency**: Duplicate `requestId`/order replay idempotency, concurrent grab/refund/audit lock ordering (no deadlock or double debit), conservation invariant (`buyer_paid == platform + primary + teammates + refund`, zero balance drift on failure/rollback).
6. **Async Eventual Consistency & Dependency Failures**: After HTTP `200`, assert persisted DB / Outbox / search-projection final state; MQ duplicate/out-of-order/poison handling; downstream Dubbo timeout or empty-response degradation.
7. **Legacy Compatibility & Decommissioning**: Pre-existing records missing new fields remain readable; decommissioned legacy endpoints/menus reject cleanly; zero legacy writes after switchover.
8. **Exports & Config Lifecycle**: XLSX/CSV validity, column count, formula/masking safety, row-cap enforcement; CMS draft -> preview/simulate -> publish/schedule -> cancel -> operation audit log chain.

## 3. Mandatory Self-Check Before Delivery

When `tools/buge-testkit/bin/buge-testkit` is available, run both zero-token checks on `/tmp/buge-test/matrix-<req-or-branch>.md`:

```bash
tools/buge-testkit/bin/buge-testkit matrix-report --matrix /tmp/buge-test/matrix-<req-or-branch>.md
tools/buge-testkit/bin/buge-testkit check-leak /tmp/buge-test/matrix-<req-or-branch>.md
```

Require **0 `UNKNOWN` layers** and **0 leak hits** before reporting completion. Return the companion `matrix.md` path alongside the Feishu link.
