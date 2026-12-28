from datetime import date
from decimal import Decimal as D

import psycopg
import pytest
from conftest import ADMIN_DSN, MCP_DSN

from db import DataUnavailable, FinanceDb, SearchFilters
from rules import Split


@pytest.fixture
def user(seed_user):
    return seed_user(allowed=True)


@pytest.fixture
def db(user):
    finance = FinanceDb(MCP_DSN, str(user.id))
    yield finance
    finance.close()


def add_txn(user, n, **kw):
    values = {"date": "2026-12-05", "amount": 5, "account_id": user.account} | kw
    return user.add("transactions", plaid_transaction_id=f"{user.id}-{n}", **values)


def found(db, **filters):
    rows, _ = db.search(SearchFilters(**filters), limit=100, offset=0)
    return [r["merchant"] for r in rows]


def test_transactions_carry_category_splits_tags_and_account(user, db):
    rows = {t.merchant: t for t in db.transactions(date(2026, 12, 1), date(2026, 12, 31))}
    shop, split = rows["Corner Shop"], rows["Split Shop"]
    assert (shop.amount, shop.category, shop.tags) == (D(25), "Pets", ("Trip",))
    assert (shop.account, shop.effective_date) == ("Checking", date(2026, 12, 2))
    assert (split.category, split.splits) == (None, (Split("Pets", D(10)),))


def test_transactions_respect_the_date_range_inclusively(user, db):
    assert [t.merchant for t in db.transactions(date(2026, 12, 2), date(2026, 12, 2))] == [
        "Corner Shop"
    ]


def test_manual_account_balance_is_the_sum_of_its_entries(user, db):
    [manual] = [a for a in db.accounts() if a["manual"]]
    assert (manual["name"], manual["balance"], manual["bank"]) == ("House fund", D(500), None)
    assert manual["balance_date"] == date(2026, 12, 1)


def test_accounts_show_the_bank_and_latest_balance(user, db):
    user.add(
        "account_balance_history", account_id=user.account, date="2026-12-10", current_balance=1200
    )
    [linked] = [a for a in db.accounts() if not a["manual"]]
    assert (linked["bank"], linked["balance"]) == ("Test Bank", D(1200))
    assert linked["balance_date"] == date(2026, 12, 10)


def test_account_totals_match_the_app_net_worth(user, db):
    card = user.add("accounts", plaid_account_id=f"c-{user.id}", name="Card", type="credit")
    user.add("account_balance_history", account_id=card, date="2026-12-01", current_balance=400)
    overdrawn = user.add(
        "accounts", plaid_account_id=f"o-{user.id}", name="Overdrawn", type="depository"
    )
    user.add(
        "account_balance_history", account_id=overdrawn, date="2026-12-01", current_balance=-50
    )
    accounts = db.accounts()
    assets = sum(max(a["balance"], D(0)) for a in accounts if not a["is_liability"])
    debts = sum(max(a["balance"], D(0)) for a in accounts if a["is_liability"])
    current = db.current_net_worth()
    assert (assets, debts) == (D(1500), D(400))
    assert (current["total_assets"], current["total_liabilities"]) == (assets, debts)
    assert current["net_worth"] == D(1100)


def test_no_accounts_means_no_net_worth_rather_than_zero(user, db, admin_conn):
    admin_conn.execute("delete from accounts")
    admin_conn.execute("delete from separate_accounts")
    assert db.current_net_worth() is None


def test_net_worth_rows(user, db):
    [row] = db.net_worth_rows(date(2026, 1, 1), date(2026, 12, 31))
    assert (row.date, row.net_worth) == (date(2026, 12, 1), D(1500))


def test_search_text_is_literal(user, db):
    add_txn(user, 1, merchant_name="Sale 100%_o'x store")
    add_txn(user, 2, merchant_name="Sale 100 percent box")
    assert found(db, text="100%_O'X") == ["Sale 100%_o'x store"]
    assert found(db, text="%") == ["Sale 100%_o'x store"]
    assert found(db, text="\\") == []


def test_search_covers_description_and_notes(user, db):
    add_txn(user, 1, description="ACH DEBIT", notes="new laptop")
    assert found(db, text="ach debit") == found(db, text="LAPTOP") == ["ACH DEBIT"]


def test_search_by_size_ignores_direction(user, db):
    add_txn(user, 1, merchant_name="Pay", amount=-3000)
    add_txn(user, 2, merchant_name="Sofa", amount=2000)
    assert sorted(found(db, min_amount=D(1000))) == ["Pay", "Sofa"]
    assert found(db, min_amount=D(1000), max_amount=D(2500)) == ["Sofa"]


def test_search_by_account_and_category(user, db):
    other = user.add("accounts", plaid_account_id=f"x-{user.id}", name="Other", type="credit")
    add_txn(user, 1, merchant_name="Cafe", plaid_category="FOOD_AND_DRINK", account_id=other)
    assert found(db, account_id=str(other)) == ["Cafe"]
    assert found(db, category="food and drink") == ["Cafe"]
    assert sorted(found(db, category="pets")) == ["Corner Shop", "Split Shop"]


def test_search_marks_rows_left_out_of_totals(user, db):
    add_txn(user, 1, merchant_name="Moved", exclude_from_totals=True)
    [row], _ = db.search(SearchFilters(text="Moved"), limit=1, offset=0)
    assert row["counted_in_totals"] is False


def test_search_limit_and_count(user, db):
    for i in range(503):
        add_txn(user, i, merchant_name="Bulk")
    rows, total = db.search(SearchFilters(text="Bulk"), limit=9999, offset=0)
    assert (len(rows), total) == (500, 503)
    rows, total = db.search(SearchFilters(text="Bulk"), limit=100, offset=500)
    assert (len(rows), total) == (3, 503)
    rows, total = db.search(SearchFilters(text="Bulk"), limit=100, offset=900)
    assert (len(rows), total) == (0, 503)


def test_budgets_compare_limits_with_spending(user, db):
    rows = {b["kind"]: b for b in db.budgets(date(2026, 12, 15))}
    assert {k: (b["limit"], b["spent"]) for k, b in rows.items()} == {
        "category": (D(50), D(35)),
        "group": (D(60), D(35)),
        "tag": (D(70), D(25)),
    }


def test_budgets_use_the_limit_in_effect_that_month(user, db):
    user.add(
        "budget_limits", category_id=user.category, effective_month="2027-01-01", monthly_limit=0
    )
    assert db.budgets(date(2026, 11, 1)) == []
    kinds = {b["kind"] for b in db.budgets(date(2027, 2, 1))}
    assert kinds == {"group", "tag"}  # a limit of 0 means the budget was removed


def test_overrides_sync_status_and_first_date(user, db):
    assert db.recurring_overrides() == {"corner shop": "confirmed"}
    [bank] = db.sync_status()
    assert bank["bank"] == "Test Bank" and bank["last_synced_at"].year == 2026
    assert db.first_transaction_date() == date(2026, 12, 2)


def test_unreachable_database_raises_data_unavailable():
    db = FinanceDb("host=127.0.0.1 port=1 user=x dbname=x", "someone", timeout=1)
    try:
        with pytest.raises(DataUnavailable):
            db.accounts()
    finally:
        db.close()


def test_recovers_after_its_connection_is_dropped(user, db):
    db.accounts()
    with psycopg.connect(ADMIN_DSN, autocommit=True) as conn:
        conn.execute(
            "select pg_terminate_backend(pid) from pg_stat_activity where usename='pocketlens_mcp'"
        )
    assert db.accounts()


@pytest.mark.parametrize(
    "change",
    ["delete from mcp_access", "update mcp_access set user_id = (select id from other)"],
    ids=["no user allowed", "a different user allowed"],
)
def test_wrong_access_row_is_an_error_not_an_empty_result(user, seed_user, db, admin_conn, change):
    other = seed_user()
    admin_conn.execute(change.replace("(select id from other)", f"'{other.id}'"))
    for read in (db.accounts, db.current_net_worth, db.first_transaction_date):
        with pytest.raises(DataUnavailable):
            read()
    with pytest.raises(DataUnavailable):
        db.search(SearchFilters(), limit=1, offset=0)


def test_search_shows_how_a_purchase_was_split(user, db):
    rows, _ = db.search(SearchFilters(category="Pets"), limit=10, offset=0)
    splits = {r["merchant"]: r["splits"] for r in rows}
    assert splits == {
        "Corner Shop": None,
        "Split Shop": [{"category": "Pets", "amount": 10}],
    }
