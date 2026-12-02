import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    StringConstraints,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

Reference = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._-]{1,100}$")]
Currency = Literal["USD", "EUR", "GBP", "JPY"]
Kind = Literal["deposit", "withdrawal", "fee", "transfer"]
MINOR_DIGITS: dict[Currency, int] = {"USD": 2, "EUR": 2, "GBP": 2, "JPY": 0}


def check_client_ref(value: str) -> str:
    if value in (".", ".."):
        raise ValueError("Client reference cannot be a reserved URL path segment")
    return value


ClientReference = Annotated[Reference, AfterValidator(check_client_ref)]


def check_date_text(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("Use YYYY-MM-DD")
    return value


def check_not_future(value: date) -> date:
    if value > datetime.now(UTC).date():
        raise ValueError("Effective date cannot be in the future (UTC)")
    return value


CalendarDate = Annotated[date, BeforeValidator(check_date_text)]
EffectiveDate = Annotated[CalendarDate, AfterValidator(check_not_future)]


def check_month(value: str) -> str:
    if value.startswith("0000"):
        raise ValueError("Year must be 0001 or later")
    return value


YearMonth = Annotated[
    str, StringConstraints(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$"), AfterValidator(check_month)
]


def format_amount(amount_minor: int, currency: Currency) -> str:
    digits = MINOR_DIGITS[currency]
    if digits == 0:
        return str(amount_minor)
    whole, fraction = divmod(abs(amount_minor), 10**digits)
    sign = "-" if amount_minor < 0 else ""
    return f"{sign}{whole}.{fraction:0{digits}d}"


@dataclass(frozen=True)
class Movement:
    external_ref: str
    client_ref: str
    to_client_ref: str | None
    kind: Kind
    currency: Currency
    amount_minor: int
    effective_on: str
    reversal_of: str | None = None


class EntryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    external_ref: Reference
    client_ref: ClientReference
    kind: Kind
    currency: Currency
    amount: Annotated[str, StringConstraints(pattern=r"^[0-9]{1,13}(\.[0-9]{1,2})?$")]
    effective_on: EffectiveDate
    to_client_ref: ClientReference | None = None

    @field_validator("amount")
    @classmethod
    def check_amount(cls, value: str, info: ValidationInfo) -> str:
        currency = info.data.get("currency")
        if currency is not None and len(value.partition(".")[2]) > MINOR_DIGITS[currency]:
            raise ValueError(f"Too many decimal places for {currency}")
        if not value.strip("0."):
            raise ValueError("Amount must be positive")
        return value

    @model_validator(mode="after")
    def check_destination(self) -> Self:
        if self.kind == "transfer":
            if self.to_client_ref is None or self.to_client_ref == self.client_ref:
                raise ValueError("A transfer needs a different to_client_ref")
        elif self.to_client_ref is not None:
            raise ValueError("Only transfers accept to_client_ref")
        return self

    def to_movement(self) -> Movement:
        whole, _, fractional = self.amount.partition(".")
        return Movement(
            external_ref=self.external_ref,
            client_ref=self.client_ref,
            to_client_ref=self.to_client_ref,
            kind=self.kind,
            currency=self.currency,
            amount_minor=int(whole + fractional.ljust(MINOR_DIGITS[self.currency], "0")),
            effective_on=self.effective_on.isoformat(),
        )


class InputError(BaseModel):
    field: str
    code: str
    message: str


def validation_details(exc: ValidationError) -> list[InputError]:
    return [
        InputError(
            field=".".join(map(str, error["loc"])) if error["type"] != "extra_forbidden" else "",
            code=error["type"],
            message=error["msg"],
        )
        for error in exc.errors(include_input=False, include_context=False, include_url=False)
    ]


class ImportResult(BaseModel):
    index: int
    status: Literal["created", "duplicate", "conflict", "invalid"]
    entry_id: str | None = None
    errors: list[InputError] | None = None


class ReversalInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    external_ref: Reference
    effective_on: EffectiveDate


class ReversalResult(BaseModel):
    entry_id: str
    status: Literal["created", "duplicate"]


class EntryDetail(BaseModel):
    entry_id: str
    external_ref: str
    client_ref: str
    to_client_ref: str | None
    kind: Kind
    currency: Currency
    amount: str
    effective_on: date
    actor: str
    recorded_at: datetime
    reversal_of: str | None
    reversed_by: str | None


class ClientBalance(BaseModel):
    client_ref: str
    as_of: date
    balances: dict[Currency, str]


class CurrencySummary(BaseModel):
    inflows: str
    outflows: str
    fees: str
    net_change: str


class MonthlySummary(BaseModel):
    client_ref: str
    month: str
    currencies: dict[Currency, CurrencySummary]
