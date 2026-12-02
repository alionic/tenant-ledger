import json

import pytest
from fastapi.testclient import TestClient

from tenant_ledger.api import create_app

KEYS = {
    "north_writer": "north-writer-token-0123456789abcdef",
    "north_reader": "north-reader-token-0123456789abcdef",
    "north_support": "north-support-token-0123456789abcdef",
    "south_writer": "south-writer-token-0123456789abcdef",
}


@pytest.fixture
def database_path(tmp_path, monkeypatch):
    path = tmp_path / "test.sqlite3"
    credentials = {}
    for name, key in KEYS.items():
        tenant, role = name.split("_")
        credentials[key] = {"tenant": tenant, "actor": name, "role": role}
    monkeypatch.setenv("LEDGER_DB", str(path))
    monkeypatch.setenv("LEDGER_KEYS", json.dumps(credentials))
    return path


@pytest.fixture
def client(database_path):
    with TestClient(create_app()) as api:
        yield api


@pytest.fixture
def auth():
    def headers(name="north_writer"):
        return {"Authorization": f"Bearer {KEYS[name]}"}

    return headers


@pytest.fixture
def entry():
    def make(ref="source-1", **fields):
        return {
            "external_ref": ref,
            "client_ref": "account-1",
            "kind": "deposit",
            "currency": "USD",
            "amount": "10.50",
            "effective_on": "2024-01-15",
        } | fields

    return make
