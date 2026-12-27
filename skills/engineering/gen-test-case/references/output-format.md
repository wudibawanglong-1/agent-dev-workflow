# Test Case Content Model (Default: Feishu Doc / Wiki Markdown)

This reference defines the default deliverable written to a **Feishu Doc/Wiki** via `lark-doc` / `lark-wiki` (`lark-cli --as user`). Publish to a Feishu Base using [base-output.md](base-output.md) only when the user explicitly asks for a Base or supplies a Base URL. Omit empty sections and keep the content proportional to the tested scope.

## 1. Sources and Scope

```markdown
## Sources and Scope

- Requirement sources: document names, URLs, sections, or IDs
- Code scope: branch/diff baseline, modules, entry points
- Evidence mode: dual-source | requirements-only | code-only
- Existing tests reviewed: paths or `None found`
- Assumptions: only assumptions that affect coverage
```

Separate facts from assumptions. State an omitted or unreadable source explicitly.

## 2. Requirement and Implementation Findings

Include only material gaps, conflicts, or evidence limitations.

```markdown
## Requirement and Implementation Findings

| ID | Requirement source | Code evidence | Status | Impact |
|---|---|---|---|---|
| GAP-01 | REQ-12, section 3.2 | `src/.../Service.java:84` | conflict | Current code accepts an input the requirement rejects |
```

Allowed status values:

- `missing-implementation`
- `implementation-unverified`
- `undocumented-behavior`
- `oracle-missing`
- `conflict`
- `unknown`

Do not list every aligned behavior here; the coverage matrix already shows it.

## 3. Traceability Matrix

```markdown
## Traceability Matrix

| Requirement / behavior | Requirement source | Code evidence | Risk | Test level | Test cases |
|---|---|---|---|---|---|
| Reject an expired payment request | AC-4 | `src/.../PaymentService.java:112` | High | Unit + integration | TC-004, TC-005 |
```

Use `No implementation found` or `Requirement missing` instead of leaving evidence blank.

In `requirements-only` mode, use `Code not provided — implementation unverified`. In `code-only` mode, use `Requirement not provided — business oracle unknown` unless an independent contract or standard supplies the oracle.

## 3.5 Executable Matrix Table (for Test Harness / Wiki)

When writing a companion `matrix.md` for an automated test harness or publishing a Markdown table into a Feishu Wiki/Doc, include this machine-parseable summary table: one TC per row, **strictly pure-numeric `TC-<digits>` IDs (`^TC-\d+$`, e.g. `TC-01`, `TC-02`)** in column 1, domain/part/module in separate columns (never `TC-CMS-01` or `TC-A-01`), canonical `L1`/`L2`/`L1+L2`/`MANUAL` layers, backticked `L1映射`, and role aliases without real secrets. Before delivery, verify **parsed ID set == planned ID set** with 0 `UNKNOWN` layers:

```markdown
| 用例编号 | 所属域/分卷 | 模块 | 场景与边界 | 角色 / 前置条件 | 预期结果（可量化断言） | 验证层级 | L1映射 |
|---|---|---|---|---|---|---|---|
| TC-01 | 交易 | 支付校验 | 拒绝过期支付请求 | `buyer` 提交 `expiresAt` 早于当前时间 1s 的请求 | 返回契约业务错误码与提示，禁止 `-1` 通用兜底；无新增支付记录；无下游消息与 `ERROR` 日志 | L1 | `PaymentServiceTest#rejectsExpiredRequest` |
```

## 4. Detailed Test Cases

```markdown
## TC-001: Reject an expired payment request

- Priority: P1
- Test level: Integration
- Testability status: Blocked — no clock-control mechanism or inspectable persistence is verified
- Requirement source: AC-4, “Expiration handling”
- Code evidence: `src/.../PaymentService.java:112`; `src/.../PaymentRepository.java:46`
- Expectation basis: Requirement AC-4
- Purpose: Verify that an expired request cannot create a payment record.

### Testability Blockers

- Verify a non-production persistence store that can be inspected.
- Verify controllable time or another documented expiration setup.

### Test Data

| Field | Value | Basis |
|---|---|---|
| expiresAt | One second before controlled current time | Boundary derived from AC-4 |

### Steps

1. After both blockers are resolved, set the controlled current time.
   - Expected: Test clock reports the configured instant.
2. Submit a request whose `expiresAt` is one second earlier.
   - Expected: Request is rejected using the contract-defined response.
3. Query persisted payment records using the request identifier.
   - Expected: No payment record exists.

### Post-condition

- No message or downstream call is emitted for the rejected request.

### Automation Recommendation

- After clock control and inspectable persistence are verified, automate at integration level because transaction and persistence behavior are part of the oracle.
```

Rules:

- Use one observable behavior or risk per case.
- Put an expected result after each action when intermediate state matters.
- Name exact values only when evidence defines them.
- Use placeholders such as `<contract-defined error code>` when required evidence is missing.
- Mark the case `unknown` or `blocked` when a required test facility is not verified. Do not present the facility as an available precondition.
- In `code-only` mode, label observed characterization expectations `provisional implementation behavior — not a business expectation`.
- Priority reflects business and technical risk. Severity belongs to observed defects, not planned test cases.

## 5. Exclusions and Unknowns

```markdown
## Exclusions and Unknowns

| Area | Reason | Risk / needed evidence |
|---|---|---|
| Peak throughput | No performance target or production-shaped workload | Obtain NFR and representative volume before defining a performance oracle |
```

Include deliberate exclusions, missing sources, and coverage sacrificed by a user-specified case limit.

## Compact Output

For a small request, use only the detailed cases plus a short source line. Preserve traceability and unknowns even when compressing the format.

