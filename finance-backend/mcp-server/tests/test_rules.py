from datetime import date, timedelta
from decimal import Decimal as D
from itertools import count

import pytest

import rules
from rules import NetWorthRow, Split, Txn

CUTOFF = date(2026, 5, 15)
_ids = count()


def txn(amount, **kw):
    kw.setdefault("effective_date", date(2026, 10, 5))
    return Txn(id=str(next(_ids)), amount=D(str(amount)), **kw)


# --- income and spending ---------------------------------------------------------------


def test_income_leaves_out_transfers_and_reimbursements():
    rows = [
        txn(-1000, plaid_category="INCOME"),
        txn(-500, plaid_category="TRANSFER_IN"),
        txn(-50, is_reimbursement=True),
    ]
    assert rules.income(rows) == D("1000")


def test_reimbursement_reduces_spending():
    assert rules.net_spend([txn(200), txn(-50, is_reimbursement=True)]) == D("150")


def test_unmarked_refund_does_not_change_spending():
    assert rules.net_spend([txn(200), txn(-30)]) == D("200")


def test_excluded_rows_never_count_and_pending_rows_do():
    rows = [
        txn(10, pending=True),
        txn(99, exclude_from_totals=True),
        txn(-99, exclude_from_totals=True),
    ]
    assert rules.net_spend(rows) == D("10")
    assert rules.income(rows) == 0
    assert [c.amount for c in rules.spend_by_category(rows)] == [D("10")]


def test_refund_heavy_month_gives_negative_spending():
    assert rules.net_spend([txn(20), txn(-80, is_reimbursement=True)]) == D("-60")


# --- possible transfers ----------------------------------------------------------------


@pytest.mark.parametrize("category", ["LOAN_PAYMENTS", "TRANSFER_OUT"])
def test_uncategorized_transfer_is_a_possible_transfer(category):
    assert rules.possible_transfers([txn(5000, plaid_category=category), txn(20)]) == D("5000")


def test_transfer_the_user_categorized_is_real_spending():
    rows = [
        txn(5000, plaid_category="LOAN_PAYMENTS", category="Rent"),
        txn(70, plaid_category="TRANSFER_OUT", splits=(Split("Gifts", D("70")),)),
    ]
    assert rules.possible_transfers(rows) == 0
    assert rules.net_spend(rows) == D("5070")


def test_possible_transfers_net_out_their_own_reimbursements():
    rows = [
        txn(5000, plaid_category="LOAN_PAYMENTS"),
        txn(-200, plaid_category="LOAN_PAYMENTS", is_reimbursement=True),
    ]
    assert rules.possible_transfers(rows) == D("4800")


# --- cash flow -------------------------------------------------------------------------


def test_cash_flow_reports_both_views():
    flow = rules.cash_flow([txn(-1000), txn(300), txn(500, plaid_category="TRANSFER_OUT")])
    assert (flow.income, flow.spending, flow.possible_transfers) == (D(1000), D(800), D(500))
    assert (flow.net, flow.savings_rate) == (D(200), D("0.2"))
    assert (flow.net_excl_transfers, flow.savings_rate_excl_transfers) == (D(700), D("0.7"))


def test_no_income_means_no_savings_rate():
    flow = rules.cash_flow([txn(300)])
    assert flow.savings_rate is None
    assert flow.savings_rate_excl_transfers is None
    assert flow.net == D(-300)


# --- categories ------------------------------------------------------------------------


def by_name(rows):
    return {(c.name, c.source): c.amount for c in rules.spend_by_category(rows)}


def test_split_purchase_lands_in_each_category():
    row = txn(100, category="Other", splits=(Split("Food", D(60)), Split("Home", D(40))))
    assert by_name([row]) == {("Food", "pocketlens"): D(60), ("Home", "pocketlens"): D(40)}


def test_category_falls_back_to_plaid_then_uncategorized():
    rows = [
        txn(10, category="Dining", plaid_category="FOOD_AND_DRINK"),
        txn(20, plaid_category="FOOD_AND_DRINK"),
        txn(5),
    ]
    assert by_name(rows) == {
        ("Dining", "pocketlens"): D(10),
        ("Food and drink", "plaid"): D(20),
        ("Uncategorized", "plaid"): D(5),
    }


def test_categories_add_up_to_net_spending_largest_first():
    rows = [
        txn(100, category="Food"),
        txn(-30, category="Food", is_reimbursement=True),
        txn(200, category="Home"),
        txn(-15, category="Home"),
    ]
    result = rules.spend_by_category(rows)
    assert [c.name for c in result] == ["Home", "Food"]
    assert sum(c.amount for c in result) == rules.net_spend(rows) == D(270)


# --- net worth -------------------------------------------------------------------------


def nw(day, value):
    return NetWorthRow(day, D(value), D(0), D(value))


def test_points_before_the_cutoff_are_estimated():
    rows = [nw(date(2026, 5, 14), 10), nw(date(2026, 5, 15), 500)]
    assert [p.estimated for p in rules.net_worth_points(rows, "day", CUTOFF)] == [True, False]


def test_month_and_year_use_the_last_point_in_each_period():
    rows = [
        nw(date(2026, 8, 31), 2),
        nw(date(2026, 8, 1), 1),
        nw(date(2026, 9, 10), 3),
        nw(date(2027, 1, 4), 4),
    ]
    months = rules.net_worth_points(rows, "month", CUTOFF)
    assert [(p.period, p.net_worth) for p in months] == [
        ("2026-08", D(2)),
        ("2026-09", D(3)),
        ("2027-01", D(4)),
    ]
    years = rules.net_worth_points(rows, "year", CUTOFF)
    assert [(p.period, p.net_worth) for p in years] == [("2026", D(3)), ("2027", D(4))]


def test_no_change_is_calculated_from_an_estimated_point():
    rows = [nw(date(2026, 5, 14), 10), nw(date(2026, 8, 26), 500)]
    assert rules.net_worth_change(rules.net_worth_points(rows, "day", CUTOFF)) is None


def test_change_between_recorded_points():
    rows = [nw(date(2026, 8, 1), 100), nw(date(2026, 9, 1), 125)]
    change = rules.net_worth_change(rules.net_worth_points(rows, "day", CUTOFF))
    assert (change.amount, change.percent) == (D(25), D("0.25"))
    assert (change.start, change.end) == (date(2026, 8, 1), date(2026, 9, 1))


def test_change_needs_two_points_and_has_no_percent_from_zero():
    points = rules.net_worth_points(
        [nw(date(2026, 8, 1), 0), nw(date(2026, 9, 1), 5)], "day", CUTOFF
    )
    assert rules.net_worth_change(points[:1]) is None
    assert rules.net_worth_change(points).percent is None


# --- periods ---------------------------------------------------------------------------


def test_periods_are_clipped_to_the_requested_range():
    assert rules.periods(date(2026, 11, 15), date(2027, 1, 3), "month") == [
        ("2026-11", date(2026, 11, 15), date(2026, 11, 30)),
        ("2026-12", date(2026, 12, 1), date(2026, 12, 31)),
        ("2027-01", date(2027, 1, 1), date(2027, 1, 3)),
    ]
    assert rules.periods(date(2025, 1, 1), date(2026, 12, 31), "year") == [
        ("2025", date(2025, 1, 1), date(2025, 12, 31)),
        ("2026", date(2026, 1, 1), date(2026, 12, 31)),
    ]


@pytest.mark.parametrize(
    ("start", "end", "partial"),
    [
        (date(2024, 3, 1), date(2024, 3, 31), True),  # data begins part-way through
        (date(2024, 4, 1), date(2024, 4, 30), False),
        (date(2026, 12, 1), date(2026, 12, 31), True),  # still running
        (date(2026, 12, 1), date(2026, 12, 27), True),  # today may still change
        (date(2026, 11, 15), date(2026, 11, 30), True),  # clipped by the request
    ],
)
def test_partial_periods(start, end, partial):
    today, first = date(2026, 12, 27), date(2024, 3, 10)
    assert rules.is_partial(start, end, "month", today, first) is partial


# --- recurring charges (cases ported from web/src/lib/recurring.test.ts) ---------------


def series(merchant, amount, start, gap, n):
    first = date.fromisoformat(start)
    return [
        txn(amount, merchant_name=merchant, effective_date=first + timedelta(days=i * gap))
        for i in range(n)
    ]


def on(merchant, *pairs):
    return [txn(a, merchant_name=merchant, effective_date=date.fromisoformat(d)) for a, d in pairs]


def test_detects_a_monthly_subscription():
    [s] = rules.recurring(series("Netflix", 15.99, "2026-01-05", 30, 4), {})
    assert (s.cadence, s.count, s.name, s.status) == ("monthly", 4, "Netflix", "suggested")
    assert s.average_amount == D("15.99")
    assert s.next_expected == s.last_date + timedelta(days=30)


def test_detects_weekly_biweekly_and_yearly():
    for gap, n, cadence in [(7, 5, "weekly"), (14, 4, "biweekly"), (365, 3, "yearly")]:
        assert rules.recurring(series("X", 20, "2020-01-01", gap, n), {})[0].cadence == cadence


@pytest.mark.parametrize(
    "rows",
    [
        series("Once", 9.99, "2026-01-01", 30, 2),
        on("Random", (10, "2026-01-01"), (10, "2026-01-04"), (10, "2026-03-20")),
        on("Grocer", (20, "2026-01-01"), (85, "2026-01-31"), (140, "2026-03-02")),
        series("Payroll", -2000, "2026-01-01", 14, 4),
        [t for t in series("", 5, "2026-01-01", 30, 4)],
    ],
    ids=["too few", "irregular", "variable amounts", "income", "no merchant"],
)
def test_not_recurring(rows):
    assert rules.recurring(rows, {}) == []


def test_soonest_expected_comes_first():
    rows = series("App", 5, "2026-01-01", 30, 3) + series("Bpp", 5, "2026-02-01", 7, 4)
    assert [s.name for s in rules.recurring(rows, {})] == ["Bpp", "App"]


def test_user_decisions_are_applied():
    rows = [r for m in ("Gone", "Muted", "Kept") for r in series(m, 5, "2026-01-01", 30, 3)]
    result = rules.recurring(rows, {"gone": "removed", "muted": "ignored", "kept": "confirmed"})
    assert {s.name: s.status for s in result} == {"Muted": "ignored", "Kept": "confirmed"}


def test_pending_charges_are_not_used_to_detect_a_pattern():
    rows = series("Netflix", 15, "2026-01-05", 30, 2)
    rows.append(txn(15, merchant_name="Netflix", effective_date=date(2026, 3, 6), pending=True))
    assert rules.recurring(rows, {}) == []
