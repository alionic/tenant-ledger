import pytest


def import_rows(client, headers, *rows):
    response = client.post("/entries/bulk", headers=headers, json=rows)
    assert response.status_code == 200
    assert all(row["status"] == "created" for row in response.json())
    return [row["entry_id"] for row in response.json()]


def test_balance_is_exact_as_of_inclusive_date_and_is_tenant_scoped(client, auth, entry):
    import_rows(
        client,
        auth(),
        entry("jan1", amount="0.10", effective_on="2024-01-30"),
        entry("jan2", amount="0.20", effective_on="2024-01-31"),
        entry("feb1", amount="50.00", effective_on="2024-02-01"),
        entry("yen", amount="120", currency="JPY"),
    )
    import_rows(client, auth("south_writer"), entry("jan1", amount="500.00"))

    path = "/clients/account-1/balance?as_of=2024-01-31"
    response = client.get(path, headers=auth("north_support"))
    assert response.status_code == 200
    assert response.json() == {
        "client_ref": "account-1",
        "as_of": "2024-01-31",
        "balances": {"USD": "0.30", "JPY": "120"},
    }
    assert client.get(path, headers=auth("south_writer")).json()["balances"] == {"USD": "500.00"}
    assert client.get(path).status_code == 401
    before = client.get("/clients/account-1/balance?as_of=2024-01-01", headers=auth())
    assert before.json()["balances"] == {}


def test_monthly_totals_keep_fees_separate_and_account_for_both_transfer_legs(client, auth, entry):
    import_rows(
        client,
        auth(),
        entry("deposit", amount="100.10", effective_on="2024-02-01"),
        entry("withdrawal", kind="withdrawal", amount="7.95", effective_on="2024-02-02"),
        entry("fee", kind="fee", amount="2.05", effective_on="2024-02-15"),
        entry(
            "transfer",
            kind="transfer",
            to_client_ref="account-2",
            amount="30.10",
            effective_on="2024-02-29",
        ),
        entry("euro", amount="4.00", currency="EUR", effective_on="2024-02-15"),
        entry("before", amount="500.00", effective_on="2024-01-31"),
        entry("after", amount="400.00", effective_on="2024-03-01"),
    )
    path = "/clients/account-1/monthly-summary?month=2024-02"
    summary = client.get(path, headers=auth("north_reader"))
    assert summary.status_code == 200
    assert summary.json() == {
        "client_ref": "account-1",
        "month": "2024-02",
        "currencies": {
            "USD": {
                "inflows": "100.10",
                "outflows": "38.05",
                "fees": "2.05",
                "net_change": "60.00",
            },
            "EUR": {"inflows": "4.00", "outflows": "0.00", "fees": "0.00", "net_change": "4.00"},
        },
    }
    received = client.get("/clients/account-2/monthly-summary?month=2024-02", headers=auth())
    assert received.json()["currencies"]["USD"]["inflows"] == "30.10"
    assert client.get(path, headers=auth("north_support")).status_code == 403
    assert client.get(path, headers=auth("south_writer")).json()["currencies"] == {}


def test_transfer_reversal_unwinds_both_legs_on_its_effective_date(client, auth, entry):
    _, transfer = import_rows(
        client,
        auth(),
        entry("fund", amount="50.50"),
        entry("move", kind="transfer", to_client_ref="account-2", amount="12.34"),
    )
    result = client.post(
        f"/entries/{transfer}/reversals",
        headers=auth(),
        json={"external_ref": "undo-move", "effective_on": "2024-02-01"},
    )
    assert result.status_code == 201

    def report(account, route):
        return client.get(f"/clients/{account}/{route}", headers=auth()).json()

    assert report("account-1", "balance?as_of=2024-01-31")["balances"] == {"USD": "38.16"}
    assert report("account-2", "balance?as_of=2024-01-31")["balances"] == {"USD": "12.34"}
    assert report("account-1", "balance?as_of=2024-02-01")["balances"] == {"USD": "50.50"}
    assert report("account-2", "balance?as_of=2024-02-01")["balances"] == {"USD": "0.00"}
    source = report("account-1", "monthly-summary?month=2024-02")["currencies"]["USD"]
    target = report("account-2", "monthly-summary?month=2024-02")["currencies"]["USD"]
    assert source["outflows"] == "-12.34"
    assert source["net_change"] == "12.34"
    assert target["inflows"] == target["net_change"] == "-12.34"


@pytest.mark.parametrize(
    "route",
    [
        "monthly-summary?month=2024-13",
        "monthly-summary?month=0000-01",
        "balance?as_of=2024-02-30",
        "balance?as_of=1705276800",
    ],
)
def test_report_dates_must_be_real_calendar_dates(client, auth, route):
    assert client.get(f"/clients/account-1/{route}", headers=auth()).status_code == 422
