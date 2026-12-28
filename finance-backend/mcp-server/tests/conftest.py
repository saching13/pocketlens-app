import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest

HERE = Path(__file__).parent
NAME = os.environ.get("MCP_TEST_DB_NAME", "pocketlens-mcp-test-db")
PORT = os.environ.get("MCP_TEST_DB_PORT", "55432")
BASE = f"host=127.0.0.1 port={PORT} dbname=postgres"
ADMIN_DSN = f"{BASE} user=postgres password=test-only"
MCP_DSN = f"{BASE} user=pocketlens_mcp password=mcp-test-only"


@pytest.fixture(scope="session")
def database():
    subprocess.run([HERE / "start_test_db.sh"], check=True)
    try:
        with psycopg.connect(ADMIN_DSN, autocommit=True) as conn:
            if conn.execute("select 1 from pg_roles where rolname = 'pocketlens_mcp'").fetchone():
                conn.execute("alter role pocketlens_mcp password 'mcp-test-only'")
        yield
    finally:
        subprocess.run(["docker", "rm", "-f", NAME], check=False, capture_output=True)


@pytest.fixture
def admin_conn(database):
    with psycopg.connect(ADMIN_DSN, autocommit=True) as conn:
        conn.execute("delete from auth.users")
        if conn.execute("select to_regclass('public.mcp_access')").fetchone()[0]:
            conn.execute("delete from public.mcp_access")
        yield conn


@pytest.fixture
def mcp_conn(admin_conn):
    with psycopg.connect(MCP_DSN, autocommit=True) as conn:
        yield conn


def insert(conn, table, **values):
    """Insert one row and return its id (None for tables without one)."""
    columns = ", ".join(values)
    marks = ", ".join(["%s"] * len(values))
    returning = "" if table == "transaction_tags" else " returning id"
    row = conn.execute(
        f"insert into public.{table} ({columns}) values ({marks}){returning}",
        list(values.values()),
    )
    return None if table == "transaction_tags" else row.fetchone()[0]


@pytest.fixture
def seed_user(admin_conn):
    """Create a user with at least one row in every table the server may read."""

    def _seed(*, allowed=False):
        uid = uuid4()
        c = admin_conn
        c.execute("insert into auth.users (id, email) values (%s, %s)", (uid, f"{uid}@example.com"))
        if allowed:
            c.execute("insert into public.mcp_access (user_id) values (%s)", (uid,))

        def add(table, **values):
            return insert(c, table, user_id=uid, **values)

        item = add(
            "plaid_items",
            plaid_item_id=f"item-{uid}",
            access_token="secret-token",
            institution_name="Test Bank",
            last_synced_at="2026-12-20T00:00:00Z",
        )
        account = add(
            "accounts",
            plaid_account_id=f"acct-{uid}",
            plaid_item_id=item,
            name="Checking",
            type="depository",
            subtype="checking",
            currency="USD",
        )
        add(
            "account_balance_history",
            account_id=account,
            date="2026-12-01",
            current_balance=1000,
        )
        manual = add("separate_accounts", name="House fund", type="investment")
        add("separate_account_values", separate_account_id=manual, date="2026-11-01", amount=300)
        add("separate_account_values", separate_account_id=manual, date="2026-12-01", amount=200)
        add(
            "net_worth_snapshots",
            date="2026-12-01",
            total_assets=1500,
            total_liabilities=0,
        )
        group = add("category_groups", name=f"Group {uid}")
        category = add("categories", name="Pets", kind="spend", group_id=group)
        tag = add("tags", name="Trip")
        txn = add(
            "transactions",
            plaid_transaction_id=f"txn-{uid}",
            account_id=account,
            date="2026-12-02",
            amount=25,
            merchant_name="Corner Shop",
            category_id=category,
        )
        split_txn = add(
            "transactions",
            plaid_transaction_id=f"split-{uid}",
            account_id=account,
            date="2026-12-03",
            amount=10,
            merchant_name="Split Shop",
        )
        add("transaction_splits", transaction_id=split_txn, category_id=category, amount=10)
        add("transaction_tags", transaction_id=txn, tag_id=tag)
        add("budget_limits", category_id=category, effective_month="2026-12-01", monthly_limit=50)
        add("group_budget_limits", group_id=group, effective_month="2026-12-01", monthly_limit=60)
        add("tag_budget_limits", tag_id=tag, effective_month="2026-12-01", monthly_limit=70)
        add("recurring_overrides", merchant_key="corner shop", status="confirmed")
        return SimpleNamespace(
            id=uid,
            item=item,
            account=account,
            manual=manual,
            category=category,
            group=group,
            tag=tag,
            txn=txn,
            add=add,
        )

    return _seed
