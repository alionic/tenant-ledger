# AI usage

OpenCode with GPT-6.2 Sol was used to design, implement and verify Tenant Ledger.

## Key prompts, summarized

- Build a standalone tenant ledger API in Python, with compact run instructions and tests.
- Prioritize per-row import errors, stable tenant-scoped retries, exact currency arithmetic and append-only corrections.
- Check the money calculations, permissions, and concurrent writes using real SQLite files.

## Decisions made during implementation

- Validated rows individually so one malformed movement doesn't cause a whole-request validation error.
- Rejected floating-point amounts and silent rounding; stored exact minor units and verified currency precision and date cutoffs.
- Used one immutable row for both transfer legs and a separately dated reversal row, rather than changing committed entries.
- Bound identity and role to server-side credentials and tested access across two firms and across support, reader and writer roles.
- Review found unbounded request bytes, unreliable errors for malformed inputs, and client references that could not be looked up. Added an early body limit, safe validation responses, and reference checks.
- Concurrent startup testing exposed SQLite journal-mode contention on a fresh file; added bounded retries for that startup transition.
