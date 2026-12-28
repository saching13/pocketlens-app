"""Finance calculations. Pure functions: no database, no clock.

The totals follow the PocketLens app so both show the same numbers:
income and spending from web/src/types/domain.ts, categories from the category_spend
view, and recurring charges from web/src/lib/recurring.ts.

Amounts are positive for money out and negative for money in.
"""

import calendar
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from statistics import median
from typing import Literal

ZERO = Decimal(0)
Grain = Literal["day", "month", "year"]

# Plaid categories that mean money moving between accounts, not income or purchases.
TRANSFER_CATEGORIES = {"TRANSFER_IN", "TRANSFER_OUT", "LOAN_PAYMENTS"}


@dataclass(frozen=True)
class Split:
    category: str
    amount: Decimal


@dataclass(frozen=True)
class Txn:
    id: str
    effective_date: date
    amount: Decimal
    merchant_name: str | None = None
    description: str | None = None
    category: str | None = None
    plaid_category: str | None = None
    pending: bool = False
    exclude_from_totals: bool = False
    is_reimbursement: bool = False
    account: str | None = None
    splits: tuple[Split, ...] = ()
    tags: tuple[str, ...] = ()

    @property
    def merchant(self) -> str:
        return self.merchant_name or self.description or "Unknown"

    @property
    def merchant_key(self) -> str:
        return (self.merchant_name or self.description or "").strip().lower()


# --- income and spending ---------------------------------------------------------------


def income(txns: Iterable[Txn]) -> Decimal:
    return sum(
        (
            -t.amount
            for t in txns
            if not t.exclude_from_totals
            and t.amount < 0
            and not t.is_reimbursement
            and t.plaid_category not in TRANSFER_CATEGORIES
        ),
        ZERO,
    )


def spend_amount(t: Txn) -> Decimal:
    """What one transaction adds to net spending. Negative for a reimbursement."""
    if t.exclude_from_totals:
        return ZERO
    if t.is_reimbursement:
        return -abs(t.amount)
    return max(t.amount, ZERO)


def net_spend(txns: Iterable[Txn]) -> Decimal:
    return sum((spend_amount(t) for t in txns), ZERO)


def is_possible_transfer(t: Txn) -> bool:
    """Counted as spending by the app, but labelled a transfer or loan payment by Plaid.

    A PocketLens category means the user has already said what it was, so it is not flagged.
    """
    return (
        t.plaid_category in TRANSFER_CATEGORIES
        and t.category is None
        and not t.splits
        and spend_amount(t) != 0
    )


def possible_transfers(txns: Iterable[Txn]) -> Decimal:
    return net_spend(t for t in txns if is_possible_transfer(t))


@dataclass(frozen=True)
class CashFlow:
    income: Decimal
    spending: Decimal
    possible_transfers: Decimal
    net: Decimal
    savings_rate: Decimal | None
    net_excl_transfers: Decimal
    savings_rate_excl_transfers: Decimal | None


def cash_flow(txns: Iterable[Txn]) -> CashFlow:
    txns = list(txns)
    earned, spent, moved = income(txns), net_spend(txns), possible_transfers(txns)
    net = earned - spent

    def rate(value: Decimal) -> Decimal | None:
        return value / earned if earned else None

    return CashFlow(earned, spent, moved, net, rate(net), net + moved, rate(net + moved))


# --- categories ------------------------------------------------------------------------


@dataclass(frozen=True)
class CategorySpend:
    name: str
    amount: Decimal
    source: Literal["pocketlens", "plaid"]


def category_of(t: Txn) -> tuple[str, Literal["pocketlens", "plaid"]]:
    if t.category:
        return t.category, "pocketlens"
    if t.plaid_category:
        return t.plaid_category.replace("_", " ").capitalize(), "plaid"
    return "Uncategorized", "plaid"


def spend_by_category(txns: Iterable[Txn]) -> list[CategorySpend]:
    totals: dict[tuple, Decimal] = defaultdict(Decimal)
    for t in txns:
        amount = spend_amount(t)
        if not amount:
            continue
        if t.splits and not t.is_reimbursement:
            for split in t.splits:
                if split.amount > 0:
                    totals[split.category, "pocketlens"] += split.amount
        else:
            totals[category_of(t)] += amount
    result = [CategorySpend(name, amount, source) for (name, source), amount in totals.items()]
    return sorted(result, key=lambda c: (-c.amount, c.name))


# --- net worth -------------------------------------------------------------------------


@dataclass(frozen=True)
class NetWorthRow:
    date: date
    total_assets: Decimal
    total_liabilities: Decimal
    net_worth: Decimal


@dataclass(frozen=True)
class Point:
    period: str
    date: date
    total_assets: Decimal
    total_liabilities: Decimal
    net_worth: Decimal
    estimated: bool


@dataclass(frozen=True)
class Change:
    start: date
    end: date
    amount: Decimal
    percent: Decimal | None


def period_label(day: date, grain: Grain) -> str:
    return day.isoformat()[: {"day": 10, "month": 7, "year": 4}[grain]]


def net_worth_points(rows: Iterable[NetWorthRow], grain: Grain, reliable_from: date) -> list[Point]:
    last: dict[str, NetWorthRow] = {}
    for row in sorted(rows, key=lambda r: r.date):
        last[period_label(row.date, grain)] = row
    return [
        Point(
            label,
            r.date,
            r.total_assets,
            r.total_liabilities,
            r.net_worth,
            estimated=r.date < reliable_from,
        )
        for label, r in last.items()
    ]


def net_worth_change(points: list[Point]) -> Change | None:
    """Change from the first to the last point, or None if either one is an estimate."""
    if len(points) < 2 or points[0].estimated or points[-1].estimated:
        return None
    first, last = points[0], points[-1]
    amount = last.net_worth - first.net_worth
    percent = amount / first.net_worth if first.net_worth > 0 else None
    return Change(first.date, last.date, amount, percent)


# --- periods ---------------------------------------------------------------------------


def _full_period(day: date, grain: Grain) -> tuple[date, date]:
    if grain == "year":
        return date(day.year, 1, 1), date(day.year, 12, 31)
    if grain == "month":
        return day.replace(day=1), day.replace(day=calendar.monthrange(day.year, day.month)[1])
    return day, day


def periods(start: date, end: date, grain: Grain) -> list[tuple[str, date, date]]:
    result = []
    current = start
    while current <= end:
        stop = min(_full_period(current, grain)[1], end)
        result.append((period_label(current, grain), current, stop))
        current = stop + timedelta(days=1)
    return result


def is_partial(start: date, end: date, grain: Grain, today: date, data_start: date | None) -> bool:
    """True when the figures cannot cover the whole month or year."""
    full_start, full_end = _full_period(start, grain)
    return (
        start > full_start
        or end < full_end
        or end >= today
        or data_start is None
        or start < data_start
    )


# --- recurring charges -----------------------------------------------------------------

RECURRING_WINDOW_DAYS = 400
MIN_OCCURRENCES = 3
AMOUNT_TOLERANCE = Decimal("0.25")
# name, days between charges, shortest and longest median gap that still counts
CADENCES = [
    ("weekly", 7, 5, 9),
    ("biweekly", 14, 12, 16),
    ("monthly", 30, 26, 35),
    ("yearly", 365, 350, 380),
]


@dataclass(frozen=True)
class Series:
    name: str
    cadence: str
    average_amount: Decimal
    count: int
    last_date: date
    next_expected: date
    status: str


def recurring(txns: Iterable[Txn], overrides: Mapping[str, str]) -> list[Series]:
    groups: dict[str, list[Txn]] = defaultdict(list)
    for t in txns:
        if t.amount > 0 and not t.pending and t.merchant_key:
            groups[t.merchant_key].append(t)

    result = []
    for key, rows in groups.items():
        status = overrides.get(key, "suggested")
        if len(rows) < MIN_OCCURRENCES or status == "removed":
            continue
        rows.sort(key=lambda t: t.effective_date)
        gap = median(
            (b.effective_date - a.effective_date).days for a, b in zip(rows, rows[1:], strict=False)
        )
        cadence = next((c for c in CADENCES if c[2] <= gap <= c[3]), None)
        typical = median(t.amount for t in rows)
        if cadence is None or any(
            abs(t.amount - typical) > typical * AMOUNT_TOLERANCE for t in rows
        ):
            continue
        last = rows[-1]
        result.append(
            Series(
                name=last.merchant,
                cadence=cadence[0],
                average_amount=sum((t.amount for t in rows), ZERO) / len(rows),
                count=len(rows),
                last_date=last.effective_date,
                next_expected=last.effective_date + timedelta(days=cadence[1]),
                status=status,
            )
        )
    return sorted(result, key=lambda s: (s.next_expected, s.name))
