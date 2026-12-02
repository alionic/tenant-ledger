import os
import sqlite3
from calendar import monthrange
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from datetime import date
from pathlib import Path
from typing import Annotated, Any

from fastapi import Body, Depends, FastAPI, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from tenant_ledger.auth import Authenticated, Reader, Writer, load_keys
from tenant_ledger.models import (
    CalendarDate,
    ClientBalance,
    ClientReference,
    CurrencySummary,
    EntryDetail,
    EntryInput,
    ImportResult,
    InputError,
    MonthlySummary,
    Movement,
    ReversalInput,
    ReversalResult,
    YearMonth,
    format_amount,
    validation_details,
)
from tenant_ledger.store import LedgerStore, is_busy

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
    await run_in_threadpool(app.state.store.initialize)
    yield


def get_store(request: Request) -> LedgerStore:
    return request.app.state.store


Store = Annotated[LedgerStore, Depends(get_store)]


def create_app() -> FastAPI:
    service = FastAPI(
        title="Tenant Ledger", version="0.1.0", lifespan=lifespan, max_body_size=1024 * 1024
    )

    @service.exception_handler(sqlite3.OperationalError)
    async def handle_sqlite_error(_request: Request, exc: sqlite3.OperationalError) -> JSONResponse:
        if not is_busy(exc):
            raise exc
        return JSONResponse(
            status_code=503,
            content={"detail": "Ledger is busy; retry"},
            headers={"Retry-After": "1"},
        )

    @service.exception_handler(RequestValidationError)
    async def invalid_request(_request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            {
                "loc": error["loc"][:-1] if error["type"] == "extra_forbidden" else error["loc"],
                "type": error["type"],
                "msg": error["msg"],
            }
            for error in exc.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": errors})

    @service.post(
        "/entries/bulk",
        response_model_exclude_none=True,
        responses={413: {"description": "Request body exceeds 1 MiB"}},
    )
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

    @service.get("/entries/{entry_id}")
    def entry_detail(entry_id: str, principal: Reader, store: Store) -> EntryDetail:
        """Read an entry and its audit metadata."""
        with closing(store.connect()) as db:
            row = store.get_entry(db, principal.tenant, entry_id)
        if row is None:
            raise HTTPException(404, "Entry not found")
        return EntryDetail.model_validate(
            dict(row)
            | {
                "entry_id": row["id"],
                "amount": format_amount(row["amount_minor"], row["currency"]),
            }
        )

    @service.post(
        "/entries/{entry_id}/reversals",
        status_code=201,
        responses={
            200: {"model": ReversalResult, "description": "Identical reversal already exists"},
            404: {"description": "Entry not found"},
            409: {"description": "Reversal or reference conflicts with the ledger"},
        },
    )
    def reverse_entry(
        entry_id: str, body: ReversalInput, response: Response, principal: Writer, store: Store
    ) -> ReversalResult:
        """Append an equal and opposite correction without changing the original entry."""
        with store.write_transaction() as db:
            original = store.get_entry(db, principal.tenant, entry_id)
            if original is None:
                raise HTTPException(404, "Entry not found")
            if original["reversal_of"] is not None:
                raise HTTPException(409, "A reversal cannot itself be reversed")
            if body.effective_on < date.fromisoformat(original["effective_on"]):
                raise HTTPException(422, "Reversal date cannot precede the original effective date")
            result = store.write(
                db,
                principal,
                Movement(
                    external_ref=body.external_ref,
                    client_ref=original["client_ref"],
                    to_client_ref=original["to_client_ref"],
                    kind=original["kind"],
                    currency=original["currency"],
                    amount_minor=original["amount_minor"],
                    effective_on=body.effective_on.isoformat(),
                    reversal_of=entry_id,
                ),
            )
            if result.status == "conflict":
                raise HTTPException(409, "Entry already reversed or reference already used")

        if result.status == "duplicate":
            response.status_code = 200
        assert result.entry_id is not None
        return ReversalResult(entry_id=result.entry_id, status=result.status)

    @service.get("/clients/{client_ref}/balance")
    def client_balance(
        client_ref: ClientReference, as_of: CalendarDate, principal: Authenticated, store: Store
    ) -> ClientBalance:
        """Return only balances by currency through the inclusive effective date."""
        totals = store.totals(principal.tenant, client_ref, date.min, as_of)
        return ClientBalance(
            client_ref=client_ref,
            as_of=as_of,
            balances={
                currency: format_amount(amounts.net, currency)
                for currency, amounts in totals.items()
            },
        )

    @service.get("/clients/{client_ref}/monthly-summary")
    def monthly_summary(
        client_ref: ClientReference, month: YearMonth, principal: Reader, store: Store
    ) -> MonthlySummary:
        """Summarize a YYYY-MM month by currency; reversals subtract in their effective month."""
        first = date.fromisoformat(f"{month}-01")
        last = first.replace(day=monthrange(first.year, first.month)[1])
        totals = store.totals(principal.tenant, client_ref, first, last)
        return MonthlySummary(
            client_ref=client_ref,
            month=month,
            currencies={
                currency: CurrencySummary(
                    inflows=format_amount(amounts.inflows, currency),
                    outflows=format_amount(amounts.outflows, currency),
                    fees=format_amount(amounts.fees, currency),
                    net_change=format_amount(amounts.net, currency),
                )
                for currency, amounts in totals.items()
            },
        )

    return service


app = create_app()
