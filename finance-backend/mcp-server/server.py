"""Finance MCP server: read-only PocketLens data for Claude."""

import logging
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from auth_provider import SCOPE, PocketLensOAuth
from auth_store import AuthStore
from db import FinanceDb
from login import PasswordChecker, Throttle, login_routes
from tools import INSTRUCTIONS, register_tools


@dataclass(frozen=True, repr=False)  # no repr: it holds the database password
class Settings:
    public_url: str
    allowed_user_id: str
    net_worth_reliable_from: date
    database_url: str
    supabase_url: str
    supabase_anon_key: str
    auth_db: str

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "Settings":
        def need(name: str) -> str:
            value = env.get(name, "").strip()
            if not value:
                raise SystemExit(f"Missing setting: {name}. See .env.example.")
            return value

        def parsed(name: str, parse: Callable, hint: str):
            try:
                return parse(need(name))
            except ValueError:
                raise SystemExit(f"Bad setting: {name} must be {hint}.") from None

        def origin(value: str) -> str:
            parts = urlsplit(value)
            if parts.scheme != "https" or not parts.netloc or parts.path.strip("/"):
                raise ValueError
            return f"https://{parts.netloc}"

        return cls(
            public_url=parsed("PUBLIC_URL", origin, "an https address with no path"),
            allowed_user_id=str(parsed("ALLOWED_USER_ID", UUID, "a user id (UUID)")),
            net_worth_reliable_from=parsed(
                "NET_WORTH_RELIABLE_FROM", date.fromisoformat, "a date like 2026-01-31"
            ),
            database_url=need("DATABASE_URL"),
            supabase_url=need("SUPABASE_URL"),
            supabase_anon_key=need("SUPABASE_ANON_KEY"),
            auth_db=env.get("AUTH_DB") or "/data/auth.db",
        )


def create_app(
    settings: Settings,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Callable[[], float] = time.time,
) -> Starlette:
    provider = PocketLensOAuth(AuthStore(settings.auth_db, now=clock), settings.public_url)
    checker = PasswordChecker(
        settings.supabase_url,
        settings.supabase_anon_key,
        settings.allowed_user_id,
        transport=transport,
    )
    server = MCPServer(
        "pocketlens-finance",
        title="PocketLens Finance",
        instructions=INSTRUCTIONS.format(reliable_from=settings.net_worth_reliable_from),
        auth_server_provider=provider,
        auth=AuthSettings(
            issuer_url=settings.public_url,
            resource_server_url=provider.resource,
            validate_token_resource=True,
            required_scopes=[SCOPE],
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]
            ),
            revocation_options=RevocationOptions(enabled=True),
        ),
        log_level=None,
    )
    db = FinanceDb(settings.database_url, settings.allowed_user_id)
    register_tools(server, db, settings.net_worth_reliable_from)

    async def health(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    app = server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[urlsplit(settings.public_url).netloc],
            allowed_origins=[settings.public_url, "https://claude.ai", "https://claude.com"],
        ),
    )
    app.router.routes.extend(
        [*login_routes(provider, checker, Throttle()), Route("/health", health)]
    )
    return app


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # httpx would log a line for every password check.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    uvicorn.run(
        create_app(Settings.from_env()),
        host="0.0.0.0",
        port=8000,
        access_log=False,  # request addresses include one-time sign-in ids
        proxy_headers=False,  # login.py decides when to trust Cloudflare's address header
        server_header=False,
        log_config=None,
    )


if __name__ == "__main__":
    main()
