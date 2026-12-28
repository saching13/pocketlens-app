-- Read-only database role for the finance MCP server (finance-backend/mcp-server).
--
-- The role can only SELECT the tables listed here, and row-level security limits it to
-- the single user in public.mcp_access. With no row there, it sees nothing.
-- It is created without a password, so it cannot log in until the operator sets one:
--   alter role pocketlens_mcp password '...';
-- Safe to run more than once.

do $$
begin
  if not exists (select 1 from pg_roles where rolname = 'pocketlens_mcp') then
    create role pocketlens_mcp login noinherit nocreatedb nocreaterole;
  end if;
end $$;

-- Extra safeguards. The missing write grants are what actually prevent writes.
alter role pocketlens_mcp set default_transaction_read_only = on;
alter role pocketlens_mcp set statement_timeout = '10s';

create table if not exists public.mcp_access (
  user_id   uuid not null references auth.users (id) on delete cascade,
  singleton boolean primary key default true check (singleton)
);
comment on table public.mcp_access is
  'The one user whose finances the MCP server may read. Set by the operator.';

alter table public.mcp_access enable row level security;
-- Supabase grants new public tables to the API roles by default.
revoke all on public.mcp_access from public, anon, authenticated;

grant usage on schema public to pocketlens_mcp;
grant select on public.mcp_access to pocketlens_mcp;
drop policy if exists mcp_read on public.mcp_access;
create policy mcp_read on public.mcp_access for select to pocketlens_mcp using (true);

do $$
declare
  t text;
begin
  foreach t in array array[
    'accounts', 'account_balance_history', 'separate_accounts', 'separate_account_values',
    'net_worth_snapshots', 'transactions', 'transaction_splits', 'transaction_tags', 'tags',
    'categories', 'category_groups', 'budget_limits', 'group_budget_limits',
    'tag_budget_limits', 'recurring_overrides'
  ] loop
    execute format('grant select on public.%I to pocketlens_mcp', t);
  end loop;

  -- Column grant only: access_token and cursor stay unreadable.
  grant select (id, user_id, institution_name, last_synced_at, is_active)
    on public.plaid_items to pocketlens_mcp;

  foreach t in array array[
    'accounts', 'account_balance_history', 'separate_accounts', 'separate_account_values',
    'net_worth_snapshots', 'transactions', 'transaction_splits', 'transaction_tags', 'tags',
    'categories', 'category_groups', 'budget_limits', 'group_budget_limits',
    'tag_budget_limits', 'recurring_overrides', 'plaid_items'
  ] loop
    execute format('drop policy if exists mcp_read on public.%I', t);
    execute format(
      'create policy mcp_read on public.%I for select to pocketlens_mcp '
      'using (user_id = (select a.user_id from public.mcp_access a))', t);
  end loop;
end $$;

-- These views are security_invoker, so the policies above apply through them.
grant select on public.current_net_worth, public.category_spend, public.latest_balances,
  public.tag_spend to pocketlens_mcp;
