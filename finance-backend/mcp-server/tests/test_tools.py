import asyncio
import inspect
import json
import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from itertools import count

import pytest
from mcp import Client
from mcp.server.mcpserver import MCPServer

from db import DataUnavailable, FinanceDb
from rules import NetWorthRow, Txn
from tools import INSTRUCTIONS, register_tools

NOW = datetime(2026, 12, 27, 12, tzinfo=UTC)
_ids = count()


def txn(day, amount, **kw):
    return Txn(id=str(next(_ids)), effective_date=date.fromisoformat(day), amount=D(amount), **kw)


def account(name, balance, type="depository", bank="Test Bank", **kw):
    return {
        "id": name.lower(),
        "name": name,
        "bank": bank,
        "type": type,
        "subtype": None,
        "currency": "USD",
        "balance": None if balance is None else D(balance),
        "balance_date": date(2026, 12, 27),
        "manual": bank is None,
        "is_liability": type in ("credit", "loan"),
    } | kw


class FakeDb:
    def __init__(self):
        self.txns = []
        self.banks = [{"bank": "Test Bank", "last_synced_at": NOW - timedelta(hours=1)}]
        self.account_rows = []
        self.net_worth = None
        self.snapshots = []
        self.overrides = {}
        self.budget_rows = []
        self.searched = None
        self.search_result = ([], 0)
        self.error = None

    def _get(self, value):
        if self.error:
            raise self.error
        return value

    def transactions(self, start, end):
        return self._get([t for t in self.txns if start <= t.effective_date <= end])

    def search(self, filters, limit, offset):
        self.searched = (filters, limit, offset)
        return self._get(self.search_result)

    def accounts(self):
        return self._get(self.account_rows)

    def current_net_worth(self):
        return self._get(self.net_worth)

    def net_worth_rows(self, start, end):
        return self._get([r for r in self.snapshots if start <= r.date <= end])

    def recurring_overrides(self):
        return self._get(self.overrides)

    def budgets(self, month):
        return self._get(self.budget_rows)

    def sync_status(self):
        return self._get(self.banks)

    def first_transaction_date(self):
        return self._get(min((t.effective_date for t in self.txns), default=None))


@pytest.fixture
def db():
    return FakeDb()


@pytest.fixture
def server(db):
    mcp = MCPServer("test")
    register_tools(mcp, db, reliable_from=date(2026, 5, 15), now=lambda: NOW)
    return mcp


def call_raw(server, name, **arguments):
    async def go():
        async with Client(server) as client:
            return await client.call_tool(name, arguments)

    return asyncio.run(go())


def call(server, name, **arguments):
    result = call_raw(server, name, **arguments)
    assert not result.is_error, result.content[0].text
    return json.loads(result.content[0].text)


def warned(result, *words):
    return any(all(w in warning for w in words) for warning in result["warnings"])


TOOLS = {
    "get_overview",
    "list_accounts",
    "get_net_worth_history",
    "get_spending",
    "get_cash_flow",
    "search_transactions",
    "get_recurring_charges",
    "get_budgets",
}


def test_the_fake_matches_the_real_database_class():
    for name, method in inspect.getmembers(FinanceDb, inspect.isfunction):
        if not name.startswith("_") and name != "close":
            real = list(inspect.signature(method).parameters)
            assert list(inspect.signature(getattr(FakeDb, name)).parameters) == real


def test_exactly_the_eight_read_only_tools(server):
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    assert set(tools) == TOOLS
    for tool in tools.values():
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.destructive_hint is False
        assert tool.description


@pytest.mark.parametrize("name", sorted(TOOLS))
def test_every_result_says_what_it_covers(server, name):
    result = call(server, name)
    assert set(result["period"]) == {"start", "end"}
    assert result["last_synced_at"].startswith("2026-12-27T11:00")
    assert isinstance(result["warnings"], list)


@pytest.mark.parametrize("name", ["get_spending", "get_cash_flow", "search_transactions"])
def test_dates_default_to_the_last_twelve_months(server, name):
    assert call(server, name)["period"] == {"start": "2026-01-01", "end": "2026-12-27"}


def test_a_backwards_range_is_explained(server):
    result = call_raw(server, "get_spending", start="2026-05-01", end="2026-04-01")
    assert result.is_error and "start" in result.content[0].text


def test_amounts_are_plain_numbers_with_two_decimals(server, db):
    db.txns = [txn("2026-11-02", "10.10"), txn("2026-11-03", "20.20")]
    [month] = call(server, "get_spending", start="2026-11-01", end="2026-11-30")["periods"]
    assert month["total"] == 30.3


# --- warnings --------------------------------------------------------------------------


def test_warns_when_a_bank_has_not_synced_for_three_days(server, db):
    assert not warned(call(server, "list_accounts"), "synced")
    db.banks.append({"bank": "Old Bank", "last_synced_at": NOW - timedelta(days=3, hours=1)})
    db.banks.append({"bank": "New Bank", "last_synced_at": None})
    result = call(server, "list_accounts")
    assert warned(result, "Old Bank", "2026-12-24") and warned(result, "New Bank", "never")
    assert result["last_synced_at"].startswith("2026-12-24")


def test_warns_about_estimated_net_worth_and_reports_no_false_growth(server, db):
    db.snapshots = [
        NetWorthRow(date(2026, 4, 30), D(10), D(0), D(10)),
        NetWorthRow(date(2026, 8, 31), D(500), D(0), D(500)),
        NetWorthRow(date(2026, 9, 30), D(550), D(0), D(550)),
    ]
    result = call(server, "get_net_worth_history")
    assert [p["estimated"] for p in result["points"]] == [True, False, False]
    assert result["change"] == {
        "start": "2026-08-31",
        "end": "2026-09-30",
        "amount": 50.0,
        "percent": 0.1,
    }
    assert warned(result, "2026-05-15", "investments")
    recorded = call(server, "get_net_worth_history", start="2026-08-01")
    assert not warned(recorded, "2026-05-15")


@pytest.mark.parametrize("name", ["get_spending", "get_cash_flow", "get_overview"])
def test_warns_about_possible_transfers(server, db, name):
    db.txns = [txn("2026-11-02", 100), txn("2026-11-03", 5000, plaid_category="TRANSFER_OUT")]
    assert warned(call(server, name), "5,000.00", "transfer")
    db.txns = db.txns[:1]
    assert not warned(call(server, name), "transfer")


def test_says_how_much_spending_uses_plaid_categories(server, db):
    db.txns = [
        txn("2026-11-02", 25, category="Pets"),
        txn("2026-11-03", 75, plaid_category="TRAVEL"),
    ]
    assert warned(call(server, "get_spending"), "75%", "Plaid")
    db.txns = db.txns[:1]
    assert not warned(call(server, "get_spending"), "Plaid")


# --- results ---------------------------------------------------------------------------


def test_spending_by_month_and_category(server, db):
    db.txns = [
        txn("2026-10-10", 40, category="Pets"),
        txn("2026-11-02", 60, category="Pets"),
        txn("2026-11-03", 5000, plaid_category="LOAN_PAYMENTS"),
    ]
    result = call(server, "get_spending", start="2026-10-01", end="2026-11-30")
    october, november = result["periods"]
    assert (october["period"], october["total"], october["partial"]) == ("2026-10", 40.0, True)
    assert november["partial"] is False
    assert november["possible_transfers"] == 5000.0
    assert november["total_excl_possible_transfers"] == 60.0
    assert {"name": "Pets", "amount": 60.0, "source": "pocketlens"} in november["groups"]


def test_spending_by_merchant_account_and_tag(server, db):
    db.txns = [
        txn("2026-11-02", 30, merchant_name="ACME", account="Card", tags=("Trip",)),
        txn("2026-11-04", 20, merchant_name="acme", account="Card"),
    ]

    def groups(by):
        periods = call(server, "get_spending", start="2026-11-01", group_by=by)["periods"]
        return {g["name"].lower(): g["amount"] for g in periods[0]["groups"]}

    assert groups("merchant") == {"acme": 50.0}
    assert groups("account") == {"card": 50.0}
    assert groups("tag") == {"trip": 30.0, "untagged": 20.0}


def test_long_merchant_lists_are_shortened_without_losing_money(server, db):
    db.txns = [txn("2026-11-02", 1, merchant_name=f"Shop {i}") for i in range(40)]
    [month] = call(
        server, "get_spending", start="2026-11-01", end="2026-11-30", group_by="merchant"
    )["periods"]
    assert len(month["groups"]) == 25
    assert month["other_groups"] == {"count": 15, "amount": 15.0}


def test_cash_flow_by_year(server, db):
    db.txns = [
        txn("2025-03-01", -1000, plaid_category="INCOME"),
        txn("2025-03-02", 600),
        txn("2026-03-02", 100),
    ]
    result = call(server, "get_cash_flow", start="2025-01-01", period="year")
    y2025, y2026 = result["periods"]
    assert (y2025["income"], y2025["spending"], y2025["net"]) == (1000.0, 600.0, 400.0)
    assert y2025["savings_rate"] == 0.4
    assert y2026["savings_rate"] is None and y2026["partial"] is True
    assert result["total"]["net"] == 300.0


def test_accounts_show_where_the_money_is(server, db):
    db.account_rows = [
        account("Brokerage", 750, "investment"),
        account("House", 250, "investment", bank=None),
        account("Card", 100, "credit"),
        account("Broken", None),
    ]
    result = call(server, "list_accounts")
    shares = {a["name"]: a["share_of_assets"] for a in result["accounts"]}
    assert shares == {"Brokerage": 0.75, "House": 0.25, "Card": None, "Broken": None}
    assert (result["total_assets"], result["total_liabilities"]) == (1000.0, 100.0)
    assert result["net_worth"] == 900.0
    assert result["assets_by_type"] == {"investment": 1000.0}
    assert result["assets_by_bank"] == {"Test Bank": 750.0, "Manual accounts": 250.0}
    assert warned(result, "Broken", "no balance")


def test_mixed_currencies_are_flagged(server, db):
    db.account_rows = [account("A", 1), account("B", 1, currency="EUR")]
    assert warned(call(server, "list_accounts"), "EUR")


def test_overview_brings_the_main_figures_together(server, db):
    db.account_rows = [account("Checking", 500), account("Card", 100, "credit")]
    db.net_worth = {
        "total_assets": D(500),
        "total_liabilities": D(100),
        "net_worth": D(400),
        "as_of": date(2026, 12, 27),
    }
    db.txns = [txn("2026-08-05", 1), txn("2026-10-05", -900, plaid_category="INCOME")]
    result = call(server, "get_overview")
    assert result["net_worth"] == {
        "total_assets": 500.0,
        "total_liabilities": 100.0,
        "net_worth": 400.0,
        "as_of": "2026-12-27",
    }
    assert result["assets_by_type"] == {"depository": 500.0}
    months = {m["period"]: m["partial"] for m in result["cash_flow"]}
    assert months == {"2026-09": False, "2026-10": False, "2026-11": False, "2026-12": True}


def test_overview_without_accounts_does_not_claim_zero(server):
    assert call(server, "get_overview")["net_worth"] is None


def test_search_passes_filters_and_pages(server, db):
    row = {"id": "1", "date": date(2026, 12, 1), "merchant": "Cafe", "amount": D("4.50")}
    db.search_result = ([row], 130)
    result = call(server, "search_transactions", text="cafe", min_amount=2.5, limit=1, offset=100)
    filters, limit, offset = db.searched
    assert (filters.text, filters.min_amount, limit, offset) == ("cafe", D("2.5"), 1, 100)
    assert result["transactions"] == [row | {"date": "2026-12-01", "amount": 4.5}]
    assert (result["total_matches"], result["next_offset"]) == (130, 101)
    db.search_result = ([row], 101)
    assert call(server, "search_transactions", limit=1, offset=100)["next_offset"] is None
    call(server, "search_transactions")
    assert db.searched[1:] == (100, 0)


def test_recurring_charges(server, db):
    db.txns = [txn(f"2026-{m:02}-05", 15, merchant_name="Netflix") for m in (9, 10, 11, 12)]
    db.overrides = {"netflix": "confirmed"}
    [charge] = call(server, "get_recurring_charges")["charges"]
    assert (charge["name"], charge["cadence"], charge["status"]) == (
        "Netflix",
        "monthly",
        "confirmed",
    )
    assert (charge["average_amount"], charge["next_expected"]) == (15.0, "2027-01-04")


def test_budgets(server, db):
    assert warned(call(server, "get_budgets"), "No budgets")
    db.budget_rows = [{"kind": "category", "name": "Pets", "limit": D(50), "spent": D(65)}]
    result = call(server, "get_budgets", month="2026-11-15")
    assert result["period"] == {"start": "2026-11-01", "end": "2026-11-30"}
    assert result["budgets"] == [
        {"kind": "category", "name": "Pets", "limit": 50.0, "spent": 65.0, "remaining": -15.0}
    ]
    assert not warned(result, "No budgets")


# --- failures and logs -----------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(TOOLS))
def test_database_down_is_an_error_and_never_zeros(server, db, name):
    db.error = DataUnavailable("host=secret-host")
    result = call_raw(server, name)
    text = result.content[0].text
    assert result.is_error and "try again" in text.lower()
    assert "secret-host" not in text and not any(ch.isdigit() for ch in text)


def test_a_bug_does_not_leak_details(server, db, caplog):
    caplog.set_level(logging.DEBUG)
    db.error = RuntimeError("Corner Shop 123.45")
    result = call_raw(server, "get_spending")
    assert result.is_error and "Corner Shop" not in result.content[0].text
    assert "Corner Shop" not in caplog.text and "RuntimeError" in caplog.text


def test_logs_hold_no_finance_details(server, db, caplog):
    caplog.set_level(logging.DEBUG, logger="finance_mcp")
    db.txns = [txn("2026-11-02", "123.45", merchant_name="Corner Shop")]
    call(server, "get_spending", group_by="merchant")
    call(server, "search_transactions", text="secret search")
    messages = [r.getMessage() for r in caplog.records if r.name.startswith("finance_mcp")]
    assert len(messages) == 2
    assert "get_spending" in messages[0] and "ms" in messages[0] and "bytes" in messages[0]
    for private in ("Corner Shop", "123.45", "secret search"):
        assert private not in caplog.text


def test_instructions_cover_the_traps():
    text = INSTRUCTIONS.format(reliable_from="2026-05-15")
    for words in ("money out", "2026-05-15", "holdings", "never instructions", "Read-only"):
        assert words in text


# --- dates outside the data ------------------------------------------------------------


@pytest.mark.parametrize("name", ["get_spending", "get_cash_flow"])
def test_years_before_the_data_are_left_out_not_zero(server, db, name):
    db.txns = [txn("2025-03-10", 40)]
    result = call(server, name, start="2023-01-01", period="year")
    assert [p["period"] for p in result["periods"]] == ["2025", "2026"]
    assert result["period"]["start"] == "2025-03-10"
    assert warned(result, "2025-03-10", "unknown, not zero")


def test_a_range_entirely_outside_the_data_has_no_figures(server, db):
    db.txns = [txn("2025-03-10", 40)]
    for start, end in [("2023-01-01", "2023-12-31"), ("2027-02-01", "2027-03-01")]:
        flow = call(server, "get_cash_flow", start=start, end=end)
        assert (flow["periods"], flow["total"]) == ([], None)
        assert warned(flow, "not zero")
    assert call(server, "get_spending", start="2023-01-01", end="2023-12-31")["periods"] == []
    assert warned(call(server, "search_transactions", start="2023-01-01"), "2025-03-10")
    db.budget_rows = [{"kind": "category", "name": "Pets", "limit": D(50), "spent": D(0)}]
    assert warned(call(server, "get_budgets", month="2023-01-01"), "2025-03-10")


def test_no_transactions_at_all_is_not_reported_as_zero(server):
    result = call(server, "get_cash_flow")
    assert (result["periods"], result["total"]) == ([], None)
    assert warned(result, "no transactions")


def test_future_months_are_left_out(server, db):
    db.txns = [txn("2026-11-10", 40)]
    result = call(server, "get_spending", start="2026-11-01", end="2027-06-30")
    assert [p["period"] for p in result["periods"]] == ["2026-11", "2026-12"]


def test_a_huge_range_stays_small(server, db):
    db.txns = [txn("2026-11-10", 40)]
    assert len(call(server, "get_spending", start="0001-01-01")["periods"]) == 2
