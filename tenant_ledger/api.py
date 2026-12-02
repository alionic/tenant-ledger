import os
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import Body, Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from tenant_ledger.auth import Writer, load_keys
from tenant_ledger.models import EntryInput, ImportResult, InputError, Movement, validation_details
from tenant_ledger.store import LedgerStore

BULK_EXAMPLE = [
    [
        {
            "external_ref": "custodian-456",
            "client_ref": "acct-101",
            "kind": "deposit",
            "currency": "USD",
            "amount": "250.00",
            "effective_on": "2025-01-31",
        },
    ]
]


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    app.state.keys = load_keys()
    app.state.store = LedgerStore(Path(os.getenv("LEDGER_DB", "ledger.sqlite3")).resolve())
    app.state.store.initialize()
    yield


def get_store(request: Request) -> LedgerStore:
    return request.app.state.store


Store = Annotated[LedgerStore, Depends(get_store)]


def create_app() -> FastAPI:
    service = FastAPI(title="Tenant Ledger", version="0.1.0", lifespan=lifespan)

    @service.exception_handler(sqlite3.OperationalError)
    async def handle_sqlite_error(_request: Request, exc: sqlite3.OperationalError) -> JSONResponse:
        error_code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
        if error_code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise exc
        return JSONResponse(
            status_code=503,
            content={"detail": "Ledger is busy; retry"},
            headers={"Retry-After": "1"},
        )

    @service.post("/entries/bulk", response_model_exclude_none=True)
    def import_entries(
        rows: Annotated[list[Any], Body(min_length=1, max_length=500, examples=BULK_EXAMPLE)],
        principal: Writer,
        store: Store,
    ) -> list[ImportResult]:
        """Import up to 500 entries, with an outcome for each zero-based row.

        Amounts are positive decimal strings in USD, EUR, GBP or JPY. The kinds are
        deposit, withdrawal, fee and transfer (the last requires a to_client_ref).
        An identical retry returns the original ID; changed data under the same
        external_ref produces a conflict.
        """
        results: dict[int, ImportResult] = {}
        movements: dict[int, Movement] = {}
        for index, row in enumerate(rows):
            try:
                movements[index] = EntryInput.model_validate(row).to_movement()
            except ValidationError as exc:
                results[index] = ImportResult(
                    index=index, status="invalid", errors=validation_details(exc)
                )

        if movements:
            with store.write_transaction() as db:
                for index, movement in movements.items():
                    result = store.write(db, principal, movement)
                    errors = None
                    if result.status == "conflict":
                        errors = [
                            InputError(
                                field="external_ref",
                                code="idempotency_conflict",
                                message="Reference already used for a different entry",
                            )
                        ]
                    results[index] = ImportResult(
                        index=index, status=result.status, entry_id=result.entry_id, errors=errors
                    )
        return [results[index] for index in range(len(rows))]

    return service


app = create_app()
