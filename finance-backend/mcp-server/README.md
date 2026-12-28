# PocketLens finance MCP server

Lets Claude read one user's PocketLens finances: accounts, balances, net worth, spending, cash
flow, transactions, recurring charges and budgets. It cannot change anything.

## How it stays read-only

- It connects as `pocketlens_mcp`, a database role that can only `SELECT` the tables it needs. It
  has no access to bank tokens, Plaid credentials or passwords.
- Row-level security limits that role to the one user in `public.mcp_access`.
- You sign in with your PocketLens email and password. Supabase checks them and this server never
  stores them. Its access tokens do not work on any other PocketLens API.

## Set up

1. Apply `supabase/migrations/20261227000000_mcp_readonly_role.sql`.
2. As the database owner, choose the user and give the role a password:

   ```sql
   insert into public.mcp_access (user_id) values ('YOUR-USER-ID');
   alter role pocketlens_mcp password 'A-LONG-RANDOM-PASSWORD';
   ```

3. Copy `.env.example` to `.env` and fill it in.
4. Add the service to `docker-compose.yml`. The external network is the one your Supabase
   containers use.

   ```yaml
   mcp:
     build:
       context: ./finance-backend/mcp-server
     image: pocketlens-mcp
     env_file:
       - ./finance-backend/mcp-server/.env
     ports:
       - "127.0.0.1:8002:8000"
     volumes:
       - mcp-data:/data
     networks:
       - default
       - pocketlens-supabase_default
     mem_limit: 256m
     read_only: true
     cap_drop: [ALL]
     security_opt: ["no-new-privileges:true"]
     restart: unless-stopped
   ```

   Also add `mcp-data:` under the top-level `volumes:`.
5. Publish it at an https address. The web app's `web/nginx.conf` already passes the paths it
   needs to the `mcp` service, so `PUBLIC_URL` can be your web app's address. Or give it an address
   of its own, for example with a Cloudflare tunnel to port 8000. Sign-in
   attempts are limited per visitor using the `CF-Connecting-IP` header. Behind another proxy, all
   visitors share one limit.
6. In Claude, add a custom connector with the address `https://YOUR-ADDRESS/mcp`.

## Everyday tasks

- **Sign out every Claude app:** `docker compose exec mcp python revoke_all.py`. Changing your
  PocketLens password does not do this.
- **Staying signed in:** Claude renews access by itself. You sign in again after 30 days without use.
- **Remove it completely:** stop the service, then run:

  ```sql
  grant pocketlens_mcp to postgres;
  drop owned by pocketlens_mcp;
  drop role pocketlens_mcp;
  drop table public.mcp_access;
  ```

  Run it as `postgres`, with the name written out. On supabase/postgres 17.6.1.136,
  `grant ... to current_user` crashes the whole database server.

## What the numbers mean

- Totals follow the PocketLens app. Transfers and loan payments it could not match still count as
  spending there, so results also show the total without them.
- Transactions without a PocketLens category use Plaid's category, and results say so.
- Net worth before `NET_WORTH_RELIABLE_FROM` is marked estimated.
- Investment accounts show balances only, not holdings.

## Tests

Needs Docker, for a throwaway database on port 55432. All test data is invented.

```sh
python -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest && .venv/bin/ruff check .
```
