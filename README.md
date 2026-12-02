# Tenant Ledger
An append-only cash ledger for advisory firms, built with FastAPI and SQLite.
1. Install (Python 3.11+, SQLite 3.37+): `python -m venv .venv && . .venv/bin/activate && python -m pip install -e '.[test]'`.
2. Run locally: `LEDGER_KEYS='{"local-demo-key-replace-before-use":{"tenant":"demo","actor":"owner","role":"writer"}}' python -m uvicorn tenant_ledger.api:app`; open [Swagger UI](http://127.0.0.1:8000/docs) and authorize with `local-demo-key-replace-before-use`.
3. Test: `python -m pytest`. See [operating notes](NOTES.md) for roles, reporting semantics, and limits.
