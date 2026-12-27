# Feishu Base Test Case Deliverable (Optional — On Request)

Use this reference only when the user explicitly requests a Feishu Base (多维表格) or supplies a Base URL. Otherwise publish the structured Markdown document to a Feishu Doc/Wiki per [output-format.md](output-format.md).

## Destination and Tools

1. Use the installed `lark-base` skill and `lark-cli --as user` for Base schema and record operations.
2. Resolve a supplied Base URL and update that Base.
3. For a supplied Feishu Doc or Wiki URL, create a new Base and place it beside or under the supplied node when permissions allow.
4. If no destination is supplied, create the Base in the user's Feishu Drive and return its link.
5. Preserve source documents and their review history. Creating the Base does not authorize deleting or replacing them.
6. If the target already contains the same stable case IDs, update those rows instead of adding duplicates. Do not erase unrelated user rows.

Use a concise title derived from the feature, followed by `- 测试用例`.

## Required Tables

Create these four tables. A table may contain zero findings, but keep its schema so later evidence can be added.

### 测试用例

Use one row per case. Keep fields in this order:

1. `用例ID` — text and primary display field; stable and unique.
2. `标题` — text; behavior-focused.
3. `测试准备` — text; tester-facing environment, account, switch, and data setup.
4. `测试步骤与预期` — multiline text written for the tester; numbered actions with an observable expected result after each action.
5. `结果检查` — text; concise final business or system state to verify.
6. `功能域` — single select; options come from the actual feature domains.
7. `优先级` — single select: `P0`, `P1`, `P2`, `P3`.
8. `测试层级` — single select: `L1`, `L2`, `L1+L2`, `MANUAL` (for tiered test-harness repos; otherwise concise text such as `Unit + integration`).
9. `可测状态` — single select: `ready`, `blocked`, `unknown`.
10. `状态说明` — text; blocker or uncertainty details.
11. `需求来源` — text; requirement IDs, sections, or derived labels.
12. `代码证据` — text; file paths and line ranges, or the applicable missing-evidence marker.
13. `L1映射` — text; backticked existing or recommended L1 test class/method (e.g. `` `XxxTest#method` ``), or `—` for pure `L2`/`MANUAL`.
14. `预期依据` — text; requirement, contract, standard, approved assumption, or provisional characterization label.
15. `自动化建议` — text; include only when it adds value.
16. `源文档` — URL text field; link to the requirement or source test-case document.

Do not split steps into separate rows. Preserve their order inside `测试步骤与预期`. Keep missing facilities in `状态说明`; do not invent them as available test setup.

### Tester-facing writing rules

- Assume the reader is a functional or integration tester, not the feature developer.
- Use the shortest steps that still make the case executable, usually 2–5 steps.
- Write one action and one observable result per numbered step: `操作：……；预期：……。`
- Prefer business terms such as “发送测试消息”“等待重试”“查看失败消息记录”“检查订单和余额”.
- Do not expose internal identifiers such as `q.dead.*`, `q.retry.*`, method names, class names, ACK API calls, header keys, or database field names in steps.
- Keep those implementation details in `代码证据`. If an exact technical value is required for execution, explain it in plain language first, then add the identifier in parentheses.
- Do not repeat setup already present in `测试准备`.
- Do not combine several assertions into one long sentence. Remove code-level assertions that a tester cannot observe with the available tools.

Bad: `消费失败后进入 q.retry.A.1，retryCount=1；Confirm 后 basicAck。`

Good: `1. 操作：让消息首次处理失败；预期：消息在约 5 秒后重新处理，原消息不会重复保留。`

### Setup and final-check writing rules

- `测试准备` states only what the tester must prepare: environment, test account or role, feature switch, initial order/data state, and required failure simulation.
- Start with plain phrases such as “准备……”“开启……”“关闭……”“模拟……”. Group related data; do not dump raw Java types, method names, queue names, header keys, or database fields.
- Exact identifiers belong in `代码证据`. Include one in `测试准备` only when the tester must enter that exact value, and explain its purpose first.
- `结果检查` states the final observable business or system state in one or two short sentences. Prefer “订单状态正确”“资产只变更一次”“无新增记录”“日志不含敏感内容”.
- Do not repeat every step expectation in `结果检查`. Keep only the cross-step invariant, cleanup result, or release decision.
- Put unresolved facilities or contracts in `状态说明`; do not disguise them as available preparation or a passing result.

Bad setup: `consumerQueue=q.test；deliveryTag=101；handler 正常返回。`

Good setup: `准备一条格式正确的测试消息；业务处理设置为成功。`

Bad final check: `仅调用 basicAck(101,false)，不调用 NACK。`

Good final check: `消息只处理一次，不进入重试或失败消息列表。`

### 需求追踪

Use one row per requirement or observable behavior:

1. `需求或行为` — text and primary display field.
2. `需求来源` — text.
3. `代码证据` — text.
4. `风险` — single select: `Critical`, `High`, `Medium`, `Low`.
5. `测试层级` — text.
6. `测试用例` — text containing stable case IDs.
7. `源文档` — URL text field.

Every in-scope requirement or changed observable behavior must map to cases, a finding, or an explicit exclusion.

### 差异与风险

Use one row per material finding:

1. `差异ID` — text and primary display field; stable and unique.
2. `需求来源` — text.
3. `代码证据` — text.
4. `状态` — single select using only `missing-implementation`, `implementation-unverified`, `undocumented-behavior`, `oracle-missing`, `conflict`, or `unknown`.
5. `影响` — text.
6. `发布门禁` — checkbox; true only when evidence or the user makes it a release gate.
7. `源文档` — URL text field.

### 范围与说明

Use this table for evidence metadata and deliberate boundaries:

1. `项目` — text and primary display field.
2. `类别` — single select: `元数据`, `范围`, `排除项`, `未知项`, `安全约束`.
3. `说明` — text.
4. `风险或所需证据` — text.
5. `源文档` — URL text field.

Include evidence mode, code baseline or diff baseline, case/finding counts, execution status, exclusions, unknowns, and safety constraints when applicable. Test-case design is not test execution; state that distinction.

## Default Grid View

Use a grid view. Set the visible fields via `lark-cli` to the exact order above.

Only open the browser to adjust UI-only column widths and row heights (`超高`) when the user explicitly requests visual view polishing; skip browser UI adjustments on standard runs to avoid unnecessary latency and token overhead. When explicitly requested, confirm the page reports that changes were saved to the cloud.

## Write and Verification Rules

- Build all record arrays before writing. Batch at no more than 200 records per request and keep writes to the same table serial.
- Use stable IDs for idempotency. Search or read existing IDs before deciding whether to create or update rows.
- Use real Base field names and supported CellValue formats from `lark-base`; do not guess field IDs or select options.
- Verify each table's record count after writing. For record reads, use the `lark-base` NDJSON workflow and project only needed fields.
- Verify the grid field order after setting visible fields.
- Verify source links and ensure no secret or personal production data entered the Base.
- Report the Base link, counts per table, evidence mode, ready/blocked/unknown totals, and any persistence or testability blockers.
