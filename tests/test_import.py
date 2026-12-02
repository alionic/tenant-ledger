import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from tenant_ledger.api import create_app

BULK = "/entries/bulk"


def test_bulk_accepts_good_rows_and_preserves_retry_outcomes(client, auth, entry):
    rows = [
        entry(),
        entry("invalid", amount="-3"),
        {"external_ref": "missing"},
        None,
        entry("another", currency="JPY", amount="80"),
        entry(amount="10.5"),
        entry(amount="10.51"),
    ]
    response = client.post(BULK, headers=auth(), json=rows)
    assert response.status_code == 200
    results = response.json()
    assert [row["index"] for row in results] == list(range(len(rows)))
    assert [row["status"] for row in results] == [
        "created",
        "invalid",
        "invalid",
        "invalid",
        "created",
        "duplicate",
        "conflict",
    ]
    assert results[1]["errors"][0]["field"] == "amount"
    assert results[0]["entry_id"] == results[5]["entry_id"]

    retry = client.post(BULK, headers=auth(), json=rows).json()
    assert retry[0] == results[5] | {"index": 0}
    assert retry[4]["entry_id"] == results[4]["entry_id"]
    assert retry[6]["status"] == "conflict"


@pytest.mark.parametrize(
    "invalid",
    [
        {"amount": "0"},
        {"amount": 0.1},
        {"amount": "1.001"},
        {"amount": "1000000000000000"},
        {"amount": "1e3"},
        {"amount": "1.0", "currency": "JPY"},
        {"currency": "ZZZ"},
        {"kind": "chargeback"},
        {"effective_on": "2024-02-30"},
        {"effective_on": 1705276800},
        {"tenant": "south"},
        {"kind": "transfer"},
        {"kind": "transfer", "to_client_ref": "account-1"},
        {"client_ref": "."},
        {"kind": "transfer", "to_client_ref": ".."},
        {"to_client_ref": "account-2"},
    ],
)
def test_invalid_rows_are_rejected_and_do_not_reserve_reference(client, auth, entry, invalid):
    result = client.post(BULK, headers=auth(), json=[entry(**invalid), entry()])
    assert result.status_code == 200
    assert [row["status"] for row in result.json()] == ["invalid", "created"]


def test_future_effective_date_is_rejected(client, auth, entry):
    tomorrow = datetime.now(UTC).date() + timedelta(days=1)
    result = client.post(BULK, headers=auth(), json=[entry(effective_on=tomorrow.isoformat())])
    assert result.json()[0]["errors"][0]["field"] == "effective_on"


@pytest.mark.parametrize("payload", [[], {"entries": []}, [None] * 501])
def test_batch_envelope_has_limits(client, auth, payload):
    assert client.post(BULK, headers=auth(), json=payload).status_code == 422


def test_bulk_accepts_full_batch_of_large_valid_rows(client, auth, entry):
    rows = [
        entry(
            f"{i:0100d}",
            client_ref="a" * 100,
            kind="transfer",
            to_client_ref="b" * 100,
            amount="9999999999999.99",
        )
        for i in range(500)
    ]
    response = client.post(BULK, headers=auth(), json=rows)
    assert response.status_code == 200
    assert len(response.json()) == len(rows)
    assert all(row["status"] == "created" for row in response.json())


def test_oversized_streamed_request_is_rejected_before_writing(client, auth, entry):
    payload = iter([json.dumps([entry()]).encode(), b" " * (1024 * 1024)])
    response = client.post(
        BULK, headers=auth() | {"Content-Type": "application/json"}, content=payload
    )
    assert "content-length" not in response.request.headers
    assert response.status_code == 413
    assert client.post(BULK, headers=auth(), json=[entry()]).json()[0]["status"] == "created"


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        (BULK, b"1e400"),
        ("/entries/example/reversals", b'{"external_ref":1e400,"effective_on":"2024-01-01"}'),
    ],
)
def test_validation_errors_do_not_echo_invalid_values(client, auth, path, payload):
    response = client.post(
        path, headers=auth() | {"Content-Type": "application/json"}, content=payload
    )
    assert response.status_code == 422
    assert set(response.json()["detail"][0]) == {"loc", "type", "msg"}


def test_only_writers_can_import_and_tenants_have_separate_idempotency_keys(client, auth, entry):
    assert client.post(BULK, json=[entry()]).status_code == 401
    assert (
        client.post(BULK, headers={"Authorization": "Bearer unknown"}, json=[entry()]).status_code
        == 401
    )
    assert client.post(BULK, headers=auth("north_reader"), json=[entry()]).status_code == 403
    assert client.post(BULK, headers=auth("north_support"), json=[entry()]).status_code == 403

    north = client.post(BULK, headers=auth(), json=[entry()]).json()[0]
    south = client.post(BULK, headers=auth("south_writer"), json=[entry(amount="20")]).json()[0]
    assert north["status"] == south["status"] == "created"
    assert north["entry_id"] != south["entry_id"]


def test_concurrent_imports_across_app_instances_create_one_entry(client, auth, entry):
    workers = 8
    barrier = Barrier(workers)

    def submit(index):
        api = client if index % 2 == 0 else other
        barrier.wait(timeout=10)
        response = api.post(BULK, headers=auth(), json=[entry()])
        assert response.status_code == 200
        return response.json()[0]

    with TestClient(create_app()) as other, ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(submit, range(workers)))

    assert [row["status"] for row in results].count("created") == 1
    assert [row["status"] for row in results].count("duplicate") == workers - 1
    assert len({row["entry_id"] for row in results}) == 1
