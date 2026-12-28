"""Read-only queries, run as the pocketlens_mcp role.

Row-level security already limits every query to the allowed user, so none of them
filter by user id.
"""

import logging
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolTimeout

from rules import NetWorthRow, Split, Txn

logger = logging.getLogger("finance_mcp.db")

MAX_ROWS = 500


class DataUnavailable(Exception):
    """The database could not answer. Never treat this as having no data."""


@dataclass(frozen=True)
class SearchFilters:
    start: date | None = None
    end: date | None = None
    text: str | None = None
    min_amount: Decimal | None = None
    max_amount: Decimal | None = None
    account_id: str | None = None
    category: str | None = None


# strpos, not LIKE, so % and _ in the search text are ordinary characters.
_SEARCH_WHERE = """
  (%(start)s::date is null or t.effective_date >= %(start)s)
  and (%(end)s::date is null or t.effective_date <= %(end)s)
  and (%(text)s::text is null or strpos(
        lower(concat_ws(E'\\n', t.merchant_name, t.description, t.notes)), lower(%(text)s)) > 0)
  and (%(min_amount)s::numeric is null or abs(t.amount) >= %(min_amount)s)
  and (%(max_amount)s::numeric is null or abs(t.amount) <= %(max_amount)s)
  and (%(account_id)s::text is null or t.account_id::text = %(account_id)s)
  and (%(category)s::text is null
    or lower(c.name) = lower(%(category)s)
    or exists (select 1 from transaction_splits s join categories sc on sc.id = s.category_id
               where s.transaction_id = t.id and lower(sc.name) = lower(%(category)s))
    or (t.category_id is null
        and not exists (select 1 from transaction_splits s where s.transaction_id = t.id)
        and replace(lower(t.plaid_category), '_', ' ') =
            replace(lower(%(category)s), '_', ' ')))
"""

_BUDGETS = """
with limits as (
  select 'category' as kind, x.category_id as target, x.monthly_limit from (
    select distinct on (category_id) * from budget_limits
    where effective_month <= %(month)s order by category_id, effective_month desc) x
  union all
  select 'group', x.group_id, x.monthly_limit from (
    select distinct on (group_id) * from group_budget_limits
    where effective_month <= %(month)s order by group_id, effective_month desc) x
  union all
  select 'tag', x.tag_id, x.monthly_limit from (
    select distinct on (tag_id) * from tag_budget_limits
    where effective_month <= %(month)s order by tag_id, effective_month desc) x
), spent as (
  select 'category' as kind, category_id as target, spent from category_spend
  where month = %(month)s
  union all
  select 'group', c.group_id, sum(cs.spent) from category_spend cs
  join categories c on c.id = cs.category_id
  where cs.month = %(month)s and c.group_id is not null group by c.group_id
  union all
  select 'tag', tag_id, spent from tag_spend where month = %(month)s
)
select l.kind, coalesce(c.name, g.name, t.name) as name, l.monthly_limit as "limit",
       coalesce(s.spent, 0) as spent
from limits l
left join spent s on s.kind = l.kind and s.target = l.target
left join categories c on l.kind = 'category' and c.id = l.target
left join category_groups g on l.kind = 'group' and g.id = l.target
left join tags t on l.kind = 'tag' and t.id = l.target
where l.monthly_limit > 0
order by l.kind, name
"""


class FinanceDb:
    def __init__(self, dsn: str, allowed_user_id: str, timeout: float = 5):
        self._allowed_user_id = allowed_user_id
        self._pool = ConnectionPool(
            dsn,
            min_size=0,
            max_size=4,
            timeout=timeout,
            kwargs={"row_factory": dict_row, "connect_timeout": 5},
            check=ConnectionPool.check_connection,
            open=True,
        )

    def close(self) -> None:
        self._pool.close()

    @contextmanager
    def _connection(self):
        try:
            with self._pool.connection() as conn:
                # Without the right row, row-level security returns nothing (or somebody
                # else's data) and every total would look like a genuine zero.
                row = conn.execute("select user_id::text from mcp_access").fetchone()
                if row is None or row["user_id"] != self._allowed_user_id:
                    logger.error("public.mcp_access does not match ALLOWED_USER_ID")
                    raise DataUnavailable("The allowed user is not set up")
                yield conn
        except (psycopg.Error, PoolTimeout) as error:
            raise DataUnavailable("The finance database is not available") from error

    def _rows(self, sql: str, params: dict[str, Any] | None = None) -> list[dict]:
        with self._connection() as conn:
            return conn.execute(sql, params).fetchall()

    def transactions(self, start: date, end: date) -> list[Txn]:
        rows = self._rows(
            """
            select t.id::text, t.effective_date, t.amount, t.merchant_name, t.description,
                   c.name as category, t.plaid_category, t.pending, t.exclude_from_totals,
                   t.is_reimbursement, a.name as account,
                   (select json_agg(json_build_array(sc.name, s.amount::text) order by s.id)
                    from transaction_splits s join categories sc on sc.id = s.category_id
                    where s.transaction_id = t.id) as splits,
                   (select array_agg(g.name order by g.name)
                    from transaction_tags tt join tags g on g.id = tt.tag_id
                    where tt.transaction_id = t.id) as tags
            from transactions t
            left join categories c on c.id = t.category_id
            left join accounts a on a.id = t.account_id
            where t.effective_date between %(start)s and %(end)s
            order by t.effective_date, t.id
            """,
            {"start": start, "end": end},
        )
        for row in rows:
            row["splits"] = tuple(Split(n, Decimal(a)) for n, a in row["splits"] or ())
            row["tags"] = tuple(row["tags"] or ())
        return [Txn(**row) for row in rows]

    def search(self, filters: SearchFilters, limit: int, offset: int) -> tuple[list[dict], int]:
        params = vars(filters) | {
            "limit": max(1, min(limit, MAX_ROWS)),
            "offset": max(0, offset),
        }
        source = """from transactions t
            left join categories c on c.id = t.category_id
            left join accounts a on a.id = t.account_id
            where """
        with self._connection() as conn:
            total = conn.execute(
                f"select count(*) as n {source} {_SEARCH_WHERE}", params
            ).fetchone()["n"]
            rows = conn.execute(
                f"""
                select t.id::text, t.effective_date as date,
                       coalesce(nullif(t.merchant_name, ''), nullif(t.description, ''), 'Unknown')
                         as merchant,
                       t.description, t.notes, t.amount, a.name as account,
                       c.name as category, t.plaid_category,
                       (select json_agg(json_build_object('category', sc.name, 'amount', s.amount)
                                        order by s.id)
                        from transaction_splits s join categories sc on sc.id = s.category_id
                        where s.transaction_id = t.id) as splits,
                       t.pending, t.is_reimbursement,
                       not t.exclude_from_totals as counted_in_totals
                {source} {_SEARCH_WHERE}
                order by t.effective_date desc, t.id
                limit %(limit)s offset %(offset)s
                """,
                params,
            ).fetchall()
        return rows, total

    def accounts(self) -> list[dict]:
        return self._rows(
            """
            select a.id::text, a.name, i.institution_name as bank, a.type, a.subtype,
                   coalesce(a.currency, 'USD') as currency, b.current_balance as balance,
                   b.date as balance_date, false as manual,
                   a.type in ('credit', 'loan') as is_liability
            from accounts a
            left join plaid_items i on i.id = a.plaid_item_id
            left join latest_balances b on b.account_id = a.id
            where a.is_active
            union all
            select s.id::text, s.name, null, s.type, null, coalesce(s.currency, 'USD'),
                   coalesce(sum(v.amount), 0), max(v.date), true, s.type in ('credit', 'loan')
            from separate_accounts s
            left join separate_account_values v on v.separate_account_id = s.id
            where s.is_active group by s.id
            order by is_liability, balance desc nulls last
            """
        )

    def current_net_worth(self) -> dict | None:
        rows = self._rows(
            "select total_assets, total_liabilities, net_worth, as_of from current_net_worth"
        )
        return rows[0] if rows else None

    def net_worth_rows(self, start: date, end: date) -> list[NetWorthRow]:
        rows = self._rows(
            """select date, total_assets, total_liabilities,
                      total_assets - total_liabilities as net_worth
               from net_worth_snapshots where date between %(start)s and %(end)s order by date""",
            {"start": start, "end": end},
        )
        return [NetWorthRow(**row) for row in rows]

    def recurring_overrides(self) -> dict[str, str]:
        rows = self._rows("select merchant_key, status from recurring_overrides")
        return {r["merchant_key"]: r["status"] for r in rows}

    def budgets(self, month: date) -> list[dict]:
        return self._rows(_BUDGETS, {"month": month.replace(day=1)})

    def sync_status(self) -> list[dict]:
        return self._rows(
            """select institution_name as bank, last_synced_at from plaid_items
               where is_active order by last_synced_at nulls first"""
        )

    def first_transaction_date(self) -> date | None:
        return self._rows("select min(effective_date) as first from transactions")[0]["first"]
