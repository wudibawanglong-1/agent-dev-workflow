---
name: gen-test-case
description: Use when designing traceable QA test cases from requirements or code. Publish the default deliverable to a Feishu Doc/Wiki (Markdown matrix table); support Feishu Base when requested. Not for writing or running automated tests.
---

# Generate Test Cases

Generate actionable, evidence-backed test cases from the available requirements and/or code. Treat requirements as expected behavior and code as the current implementation. Never silently turn current behavior into the expected result.

## Scope

- Produce test cases, a traceability matrix, and material requirement/code gaps.
- Inspect code and existing tests, but do not modify them unless the user separately asks for implementation.
- Publish the deliverable to a **Feishu Doc/Wiki** by default (structured Markdown with an executable matrix table; read [references/output-format.md](references/output-format.md)). Only publish to a Feishu Base when the user explicitly asks for a Base/多维表格 or supplies a Base URL (read [references/base-output.md](references/base-output.md)).
- When the repository provides an automated test-matrix harness, read and follow its local adapter rules, and save a companion copy of the executable matrix under `<test_dir_root>/<deliverable_id>/matrix.md` (or `/tmp/flow-test/<deliverable_id>/matrix.md` fallback) so downstream integration/env-verify skills can ingest it directly.
- Destination rules:
  - If the user supplies a target Feishu Doc/Wiki URL specifically for test cases, update it (or create a child Doc/Wiki node under a supplied requirement/folder Wiki so source docs are never overwritten).
  - If the user supplies a Base URL or asks for a Base, create/update that Base.
  - Otherwise create a new Feishu Doc (`<Feature> - 测试用例`) in the user's Feishu Drive/Wiki and return its link.
- Preserve source requirement documents and other features' test-case docs. Never overwrite an existing document belonging to another feature.
- Return only the document link, companion `matrix.md` path (when applicable), case counts by layer, evidence mode, and material gaps/blockers in chat. Do not duplicate the full case set in chat.
- If Feishu access or authorization is unavailable, prepare the same structured Markdown locally and state the exact persistence blocker. Never claim the remote document was written.
- Follow repository instructions and existing test conventions.

## Evidence Modes

Choose one mode from the available sources and state it in the output:

- `dual-source`: Requirements and relevant code are available. Reconcile them and produce full traceability.
- `requirements-only`: Generate requirement-driven cases. Mark implementation coverage and testability as unverified; do not claim the code supports the cases.
- `code-only`: Produce a risk list and provisional characterization cases. Business expectations remain `unknown` unless a contract, standard, repository rule, or existing approved test supplies an independent oracle. A characterization expectation may describe observed implementation behavior only when labeled `provisional implementation behavior — not a business expectation`.

If neither source is available, request at least one source before generating cases. If one source is inaccessible, continue in the applicable partial mode unless the missing source prevents a meaningful expected result.

## Gather Evidence

1. Identify the requirement sources and code scope supplied by the user.
2. Select the evidence mode before designing coverage.
3. Resolve code scope in this order: user-specified files, symbols, or ranges; explicit diff baseline and target; requirement-linked changes; relevant current worktree changes.
4. Exclude unrelated dirty or generated changes. If relevance cannot be established, list the change as excluded instead of silently expanding scope.
5. Read applicable repository instructions, requirement documents, API or message contracts, and relevant existing tests.
6. Trace each affected path from its entry point through business logic to important boundaries such as persistence, messages, external services, and UI state.
7. Record requirement sections and code locations precisely enough for another person to verify the evidence.

Use available native document tools for remote requirements. Obey workspace-specific routing rules, including any required CLI or connector.

Ask a question only when an ambiguity changes the expected behavior or makes the target scope unsafe to infer. Otherwise continue and list the uncertainty.

## Build the Behavior Model

Extract only supported facts:

- User-visible or externally observable behaviors
- Acceptance criteria and business rules
- Roles, permissions, states, transitions, and invariants
- Inputs, outputs, errors, and boundary constraints
- Data, API, message, persistence, and external-service contracts
- Relevant non-functional requirements with explicit targets

Assign a stable source label to each requirement. Preserve existing IDs. If none exist, create a local label such as `REQ-D1` and mark it as derived.

Classify the relationship between requirement and code:

- `aligned`: code appears to implement the requirement
- `missing-implementation`: requirement has no matching implementation
- `implementation-unverified`: requirements are available but code is not
- `undocumented-behavior`: code exposes behavior absent from requirements
- `oracle-missing`: code is available but no independent source defines expected business behavior
- `conflict`: code contradicts the requirement or contract
- `unknown`: evidence is insufficient

For `conflict`, generate the case using the documented requirement as the oracle. Flag the current behavior as a likely defect; do not rewrite the expected result to match the code.

## Design Coverage

Choose techniques based on the actual behavior and risk. Do not add generic edge cases without evidence that the dimension exists.

- Map every in-scope requirement or changed observable behavior to at least one case, gap, or explicit exclusion.
- Prefer the cheapest test level that can expose the failure (`L1`, `L2`, `L1+L2`, or `MANUAL` when a tiered test harness is present; otherwise unit, integration, contract, end-to-end, or manual). Reserve dual-layer `L1+L2` strictly for critical main flows and cross-layer contracts. **Shared-environment testability gate**: in shared test environments, do **not** tag cases as `L2` or `L1+L2` when they require uncontrollable fault injection, toggling global shared switches, irreversible masked-log comparisons, or `unknown`/`MANUAL` preconditions (route them to `L1` and/or `MANUAL`, and inherit `MANUAL` when a prerequisite is `MANUAL`).
- Cover positive, negative, boundary, state, permission, and failure paths when relevant. Collapse homogeneous invalid-parameter variants into representative equivalence classes rather than Cartesian-expanding every type combination. For cross-layer/RPC/API rejections, specify the observable error contract matching the confirmed contract and logging spec (status, business code/message keyword, expected error logging rather than banning legitimate system `ERROR` logs) rather than vague "returns error".
- For integrations, consider mapping, timeout, retry, idempotency, partial failure, transactions, and compatibility only when the code or contract makes them applicable.
- For messages, consider duplication, ordering, redelivery, poison messages, acknowledgement, and consumer failure when applicable.
- Reuse existing fixtures, builders, test data conventions, and naming patterns.

Read [references/test-design-techniques.md](references/test-design-techniques.md) when the behavior involves non-trivial inputs, states, combinations, concurrency, persistence, messages, or external dependencies.

If the user requests a fixed number of cases, treat it as a limit. Select the highest-risk coverage and state what the limit leaves uncovered.

## Write the Cases

Read [references/output-format.md](references/output-format.md) for the default Feishu Doc/Wiki Markdown format before producing the result (and [references/base-output.md](references/base-output.md) only when publishing to a Feishu Base).

Each case must include:

- Stable pure-numeric case ID (`TC-<digits>`, e.g. `TC-01`, `TC-02`; never embed domain/part prefixes in the ID column — put domain/module/part in separate columns) and behavior-focused title
- Priority and chosen test level
- Requirement source, code evidence, and existing/recommended automated test mapping (`L1映射`, e.g. `` `XxxTest#method` ``) when code is in scope
- Expectation basis: requirement, contract, standard, user-provided assumption, or `provisional implementation behavior — not a business expectation`
- Preconditions and safe, concrete test data
- Ordered actions with observable expected results
- Final oracle or post-condition when needed
- Testability status: `ready`, `blocked`, or `unknown`
- Automation recommendation when it adds value

Write `测试步骤与预期` for the tester who executes the case, not for the developer who implemented it. Use short business-facing actions and observable results. Keep internal methods, class names, queue names, header keys, and storage field names in `代码证据` unless the tester must enter or inspect that exact value.

Do not invent credentials, production data, error codes, thresholds, UI text, environment details, or testing facilities. A precondition must be supported by the supplied sources or identified environment. Move unverified facilities such as controllable clocks, databases, test accounts, or mocks to `unknown` or `blocked` testability notes. Never expose secrets found in code or documents.

## Validate Before Delivery

- Every in-scope requirement or changed behavior maps to a case, gap, or exclusion.
- Every case traces to requirement evidence, code evidence, or both; no orphan cases remain.
- Business expected results never come solely from current code. In `code-only` mode, a characterization expectation may describe observed implementation behavior only when explicitly labeled provisional and non-business.
- Requirement/code conflicts and unknowns are visible.
- `ready` cases have executable steps and observable results. `blocked` cases identify the blocker and state which planned steps become executable after resolution.
- Cases do not duplicate the same behavior without a distinct risk or test level.
- Test data contains no real secrets or personal data.
- The output distinguishes known facts, reasonable inferences, and unresolved assumptions.
- Document sections, stable pure-numeric `TC-<digits>` IDs, layer counts, and source links match the generated cases (and when publishing to a Base, table names, field order, and row counts match).
- When the repository includes a matrix validator / secret-leak checker, validate the companion `matrix.md` before delivery: **parsed `TC-<digits>` ID set == planned ID set** (0 unparsed IDs), **0 `UNKNOWN` layers**, and **0 leak hits**.
- Only perform browser-driven Base UI column-width/row-height styling when the user explicitly asks to polish a Base view.
