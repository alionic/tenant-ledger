import os
from hashlib import sha256
from typing import Annotated, Literal

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, StringConstraints, TypeAdapter, ValidationError

from tenant_ledger.models import Reference

Token = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._~+/=-]{32,256}$")]


class Principal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant: Reference
    actor: Reference
    role: Literal["writer", "reader", "support"]


def load_keys() -> dict[bytes, Principal]:
    raw = os.getenv("LEDGER_KEYS", "{}")
    try:
        credentials = TypeAdapter(dict[Token, Principal]).validate_json(raw)
    except ValidationError:
        raise RuntimeError(
            "LEDGER_KEYS must map valid bearer keys to tenant, actor and role"
        ) from None
    if not credentials:
        raise RuntimeError("Configure at least one bearer key in LEDGER_KEYS")
    return {sha256(token.encode()).digest(): principal for token, principal in credentials.items()}


bearer = HTTPBearer(auto_error=False)


def current_principal(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> Principal:
    if credentials:
        key = sha256(credentials.credentials.encode()).digest()
        principal = request.app.state.keys.get(key)
        if principal is not None:
            return principal
    raise HTTPException(
        401, "Invalid or missing bearer key", headers={"WWW-Authenticate": "Bearer"}
    )


Authenticated = Annotated[Principal, Depends(current_principal)]


def require_writer(principal: Authenticated) -> Principal:
    if principal.role != "writer":
        raise HTTPException(403, "Writer access required")
    return principal


Writer = Annotated[Principal, Depends(require_writer)]


def require_reader(principal: Authenticated) -> Principal:
    if principal.role == "support":
        raise HTTPException(403, "Reader or writer access required")
    return principal


Reader = Annotated[Principal, Depends(require_reader)]
