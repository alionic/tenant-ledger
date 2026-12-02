# Operating notes
- Bulk import returns one result per row: clean rows commit together, and invalid rows or reference conflicts don't block them. An unexpected database failure rolls back the batch.
- Use stable source references: the same tenant and reference replay only identical normalized data. Two different references can still describe the same real movement.
- Amounts use integer minor units for USD, EUR, GBP and JPY; there is no rounding, FX or combined cross-currency figure. A same-currency transfer records both legs in one row.
- Audit detail includes the posting actor, UTC recording timestamp and reversal links. Correct an entry with a reversal and, if needed, a new posting under its own reference.
- Reports use inclusive effective dates: late entries can change historical balances. Reversals subtract from the original category in the reversal's effective month.
- `LEDGER_KEYS` maps operator-issued bearer keys to a firm, actor and role. Writers can post, readers can see audit details and reports, and support sees only balance snapshots.
- `LEDGER_DB` defaults to `ledger.sqlite3`. SQLite WAL is for a local disk on one host; database administrators are inside the trust boundary.
- At 100× traffic, SQLite's single writer and report scans on long histories become bottlenecks. Move writes to PostgreSQL and add per-client monthly rollups and balance checkpoints.
- The service records posted movements and permits negative balances. Settlement, overdraft enforcement, SSO, rate limits and automated suspicious-activity detection are outside its scope.
