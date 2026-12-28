import re
from pathlib import Path

import psycopg
import pytest
from psycopg.errors import InsufficientPrivilege

HERE = Path(__file__).parent

TABLES = [
    "accounts",
    "account_balance_history",
    "separate_accounts",
    "separate_account_values",
    "net_worth_snapshots",
    "transactions",
    "transaction_splits",
    "transaction_tags",
    "tags",
    "categories",
    "category_groups",
    "budget_limits",
    "group_budget_limits",
    "tag_budget_limits",
    "recurring_overrides",
]
VIEWS = ["current_net_worth", "category_spend", "latest_balances", "tag_spend"]


def denied(conn, sql):
    with pytest.raises(InsufficientPrivilege):
        conn.execute(sql)


@pytest.mark.parametrize("relation", [*TABLES, *VIEWS, "plaid_items"])
def test_reads_only_allowed_user(seed_user, mcp_conn, relation):
    allowed = seed_user(allowed=True)
    seed_user()
    rows = mcp_conn.execute(f"select user_id from public.{relation}").fetchall()
    assert rows and {r[0] for r in rows} == {allowed.id}


def test_nothing_visible_until_a_user_is_allowed(seed_user, mcp_conn):
    seed_user()
    assert mcp_conn.execute("select count(*) from public.transactions").fetchone()[0] == 0


@pytest.mark.parametrize("table", [*TABLES, "plaid_items", "mcp_access"])
def test_writes_refused(seed_user, mcp_conn, table):
    seed_user(allowed=True)
    mcp_conn.execute("set default_transaction_read_only = off")
    denied(mcp_conn, f"insert into public.{table} default values")
    denied(mcp_conn, f"update public.{table} set user_id = user_id")
    denied(mcp_conn, f"delete from public.{table}")


def test_sessions_start_read_only(mcp_conn):
    assert mcp_conn.execute("show default_transaction_read_only").fetchone()[0] == "on"


@pytest.mark.parametrize(
    "sql",
    [
        "select access_token from public.plaid_items",
        "select cursor from public.plaid_items",
        "select * from public.plaid_items",
        "select * from public.plaid_credentials",
        "select * from public.device_tokens",
        "select * from auth.users",
    ],
)
def test_secrets_refused(mcp_conn, sql):
    denied(mcp_conn, sql)


def test_cannot_read_any_other_public_table(mcp_conn):
    readable = mcp_conn.execute(
        """select c.relname from pg_class c
           where c.relnamespace = 'public'::regnamespace and c.relkind in ('r', 'v', 'm', 'p')
             and has_any_column_privilege(c.oid, 'select')"""
    ).fetchall()
    assert {r[0] for r in readable} == {*TABLES, *VIEWS, "plaid_items", "mcp_access"}


def test_cannot_run_privileged_functions(mcp_conn):
    rows = mcp_conn.execute(
        """select proname from pg_proc where pronamespace = 'public'::regnamespace
           and prosecdef and has_function_privilege(oid, 'execute')"""
    ).fetchall()
    assert rows == []


@pytest.mark.parametrize("role", ["anon", "authenticated"])
def test_app_users_cannot_see_mcp_access(admin_conn, role):
    admin_conn.execute(f"set role {role}")
    try:
        denied(admin_conn, "select * from public.mcp_access")
        denied(admin_conn, "insert into public.mcp_access values (gen_random_uuid())")
        denied(admin_conn, "delete from public.mcp_access")
    finally:
        admin_conn.execute("reset role")


def test_only_one_user_can_be_allowed(seed_user, admin_conn):
    seed_user(allowed=True)
    with pytest.raises(psycopg.errors.UniqueViolation):
        seed_user(allowed=True)


def test_role_flags(mcp_conn):
    flags = mcp_conn.execute(
        """select rolsuper, rolbypassrls, rolcreaterole, rolcreatedb, rolreplication
           from pg_roles where rolname = current_user"""
    ).fetchone()
    assert flags == (False,) * 5
    memberships = mcp_conn.execute(
        "select count(*) from pg_auth_members where member = current_user::regrole"
    ).fetchone()[0]
    assert memberships == 0
    assert mcp_conn.execute("show statement_timeout").fetchone()[0] == "10s"


def test_migration_is_safe_to_run_twice(admin_conn):
    migrations = HERE.parents[1] / "supabase" / "migrations"
    admin_conn.execute((migrations / "20261227000000_mcp_readonly_role.sql").read_text())


def test_removal_steps_in_the_readme_work(admin_conn):
    readme = (HERE.parent / "README.md").read_text()
    steps = re.search(r"Remove it completely.*?```sql\n(.*?)```", readme, re.S)[1]
    with admin_conn.transaction(force_rollback=True):
        admin_conn.execute(steps)
        left = admin_conn.execute(
            """select (select count(*) from pg_policies where policyname = 'mcp_read')
                    + (select count(*) from pg_roles where rolname = 'pocketlens_mcp')"""
        ).fetchone()[0]
        assert left == 0
