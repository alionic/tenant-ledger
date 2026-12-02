import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from threading import Barrier

import pytest


def import_one(client, headers, row):
    response = client.post("/entries/bulk", headers=headers, json=[row])
    assert response.status_code == 200
    result = response.json()[0]
    assert result["status"] == "created"
    return result["entry_id"]


def test_audit_detail_uses_server_side_identity_and_is_tenant_scoped(client, auth, entry):
    entry_id = import_one(client, auth(), entry(amount="0.01"))
    path = f"/entries/{entry_id}"
    response = client.get(path, headers=auth("north_reader"))
    assert response.status_code == 200
    audit = response.json()
    assert audit["actor"] == "north_writer"
    assert audit["external_ref"] == "source-1"
    assert audit["amount"] == "0.01"
    assert audit["reversal_of"] is None
    assert audit["reversed_by"] is None
    assert datetime.fromisoformat(audit["recorded_at"]).utcoffset().total_seconds() == 0
    assert client.get(path, headers=auth("south_writer")).status_code == 404
    assert client.get(path, headers=auth("north_support")).status_code == 403


def test_reversal_is_append_only_and_its_retry_returns_the_original_reversal(client, auth, entry):
    original_id = import_one(client, auth(), entry(kind="fee"))
    path = f"/entries/{original_id}/reversals"
    payload = {"external_ref": "reverse-1", "effective_on": "2024-02-01"}
    reversal = client.post(path, headers=auth(), json=payload)
    assert reversal.status_code == 201
    reversal_id = reversal.json()["entry_id"]
    retry = client.post(path, headers=auth(), json=payload)
    assert retry.status_code == 200
    assert retry.json() == {"entry_id": reversal_id, "status": "duplicate"}
    assert (
        client.post(path, headers=auth(), json=payload | {"external_ref": "other"}).status_code
        == 409
    )
    assert (
        client.post(path, headers=auth(), json=payload | {"effective_on": "2024-02-02"}).status_code
        == 409
    )

    original = client.get(f"/entries/{original_id}", headers=auth()).json()
    correction = client.get(f"/entries/{reversal_id}", headers=auth()).json()
    assert original["effective_on"] == "2024-01-15"
    assert original["reversed_by"] == reversal_id
    assert correction["reversal_of"] == original_id
    assert correction["effective_on"] == "2024-02-01"
    assert correction["kind"] == original["kind"] == "fee"
    assert correction["amount"] == original["amount"] == "10.50"
    assert (
        client.post(f"/entries/{reversal_id}/reversals", headers=auth(), json=payload).status_code
        == 409
    )


def test_reversal_checks_tenant_role_date_and_shared_external_refs(client, auth, entry):
    original_id = import_one(client, auth(), entry())
    path = f"/entries/{original_id}/reversals"
    payload = {"external_ref": "reversal", "effective_on": "2024-01-15"}
    assert client.post(path, headers=auth("south_writer"), json=payload).status_code == 404
    assert client.post(path, headers=auth("north_reader"), json=payload).status_code == 403
    assert (
        client.post(path, headers=auth(), json=payload | {"effective_on": "2024-01-14"}).status_code
        == 422
    )
    assert (
        client.post(path, headers=auth(), json=payload | {"external_ref": "source-1"}).status_code
        == 409
    )
    assert client.post(path, headers=auth(), json=payload).status_code == 201


def test_concurrent_corrections_with_different_references_can_reverse_only_once(
    client, auth, entry
):
    original_id = import_one(client, auth(), entry())
    barrier = Barrier(2)

    def reverse(index):
        barrier.wait(timeout=10)
        return client.post(
            f"/entries/{original_id}/reversals",
            headers=auth(),
            json={"external_ref": f"reverse-{index}", "effective_on": "2024-02-01"},
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(reverse, range(2))) == [201, 409]


@pytest.mark.parametrize("statement", ["UPDATE entries SET actor = 'other'", "DELETE FROM entries"])
def test_database_rejects_edits_to_existing_entries(client, auth, entry, database_path, statement):
    import_one(client, auth(), entry())
    with closing(sqlite3.connect(database_path)) as db:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            db.execute(statement)
