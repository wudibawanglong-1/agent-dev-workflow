# Test Design Techniques

Select the smallest set that exposes the identified risks. Do not apply every technique mechanically.

## Input and Rule Selection

- **Equivalence partitioning:** Group inputs that should receive the same behavior. Test one representative per meaningful partition.
- **Boundary value analysis:** Test values immediately below, at, and above a documented boundary. Include type or storage limits only when relevant.
- **Decision tables:** Use when multiple conditions jointly determine the result. Cover distinct outcomes, not the full Cartesian product.
- **Pairwise selection:** Use for many independent configuration dimensions when exhaustive combinations are impractical. Add known high-risk combinations separately.
- **Error guessing:** Use defect history and code evidence. Do not invent a catalog unrelated to the feature.

## States and Workflows

- Model legal states and transitions from requirements and code.
- Cover each required transition, prohibited transition, terminal state, and recovery transition.
- Verify observable side effects and invariants after transitions.
- Treat retries, callbacks, scheduled actions, and repeated commands as transitions when they change behavior.

## Permissions and Isolation

- Cover allowed and denied roles defined by the source material.
- Verify object-level authorization when users can address another user's or tenant's resource.
- Check that denial causes no state change or information disclosure.
- Do not invent roles or tenant models absent from the product.

## Persistence and Transactions

Use when code crosses a persistence boundary:

- Fresh and existing production-shaped records
- Unique constraints and concurrent updates
- Commit, rollback, and partial-failure behavior
- Schema or data migration compatibility
- Retry behavior and duplicate-write prevention
- Read-after-write consistency when relevant

## APIs and External Services

- Request and response mapping, including required fields and explicit error contracts
- Authentication, authorization, timeout, unavailable dependency, malformed response, and rate limit when supported by evidence
- Retry and fallback behavior only when configured or required
- Backward and rolling-deployment compatibility when contracts change
- Verify that secrets and sensitive data do not appear in logs or responses

## Messaging

Use when producers, consumers, or message contracts are in scope:

- Contract serialization and required headers
- At-least-once delivery and duplicate handling
- Redelivery after consumer failure
- Ordering only when the business rule depends on it
- Retry exhaustion, dead-lettering, and poison messages when configured
- Acknowledgement timing and transaction boundaries
- Producer success/failure reporting
- Idempotency and side effects across repeated delivery

Follow project-specific messaging components and listener conventions found in repository instructions. Do not replace them with generic library usage.

## Time, Money, and Concurrency

- Timezone, daylight-saving, precision, expiry equality, and clock control when time affects behavior
- Rounding, scale, negative values, zero, maximum supported amount, and currency rules when money is involved
- Lost updates, duplicate commands, lock behavior, and race windows when multiple actors can touch the same state

Business expected values must come from a documented rule or independently calculable oracle. A `code-only` characterization value may reflect observed implementation behavior only when labeled `provisional implementation behavior — not a business expectation`.

## UI Behavior

- Required states: initial, loading, empty, success, error, disabled, and permission-denied when present
- Keyboard, focus, and accessibility requirements when specified or when the user requests accessibility coverage
- Responsive behavior only for supported breakpoints or explicit designs
- Visual values only from an authoritative design source

## Prioritization

Rank by likelihood and impact using evidence such as:

- Changed or complex code paths
- Defect history or thin existing coverage
- Money, data integrity, security, permissions, or tenant isolation
- Irreversible operations or weak rollback
- Concurrency, retries, schedules, migrations, and external dependencies
- Breadth of affected users or downstream systems

Suggested labels:

- `P0`: catastrophic risk or mandatory release gate
- `P1`: high-impact or likely regression
- `P2`: normal functional coverage
- `P3`: low-risk variation or optional depth

Adapt labels to repository conventions when they differ.
