import asyncio
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from mcp.server.auth.provider import AuthorizationParams, AuthorizeError, RegistrationError
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull
from pydantic import AnyUrl

from auth_provider import PocketLensOAuth, allowed_redirect
from auth_store import AuthStore

BASE = "https://finance-mcp.example.com"
CLAUDE = "https://claude.ai/api/mcp/auth_callback"
DAY = 86400


class Clock:
    now = 1_800_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def path(tmp_path):
    return tmp_path / "auth.db"


@pytest.fixture
def provider(path, clock):
    return PocketLensOAuth(AuthStore(path, now=clock), BASE)


def run(coro):
    return asyncio.run(coro)


def register(provider, client_id="c1", redirect=CLAUDE):
    client = OAuthClientInformationFull(
        client_id=client_id, redirect_uris=[redirect], client_name="Claude", scope="finance.read"
    )
    run(provider.register_client(client))
    return run(provider.get_client(client_id))


def begin(provider, client, redirect=CLAUDE, **kw):
    params = AuthorizationParams(
        state="s1",
        scopes=None,
        code_challenge="challenge",
        redirect_uri=AnyUrl(redirect),
        redirect_uri_provided_explicitly=True,
        **kw,
    )
    url = run(provider.authorize(client, params))
    assert url.startswith(f"{BASE}/mcp-login?id=")
    return parse_qs(urlsplit(url).query)["id"][0]


def get_code(provider, client):
    url = provider.complete_login(begin(provider, client), "user-1")
    assert url.startswith(CLAUDE + "?")
    query = parse_qs(urlsplit(url).query)
    assert query["state"] == ["s1"]
    return query["code"][0]


def sign_in(provider, client):
    code = run(provider.load_authorization_code(client, get_code(provider, client)))
    return run(provider.exchange_authorization_code(client, code))


def refresh(provider, client, token):
    loaded = run(provider.load_refresh_token(client, token))
    return loaded and run(provider.exchange_refresh_token(client, loaded, loaded.scopes))


def works(provider, tokens):
    return run(provider.load_access_token(tokens.access_token)) is not None


# --- return addresses ------------------------------------------------------------------


@pytest.mark.parametrize(
    "uri",
    [
        CLAUDE,
        "https://claude.com/api/mcp/auth_callback",
        "http://localhost:3118/callback",
        "http://localhost/callback",
        "http://127.0.0.1:53280/callback",
    ],
)
def test_allowed_return_addresses(provider, uri):
    assert allowed_redirect(uri)
    assert register(provider, redirect=uri)


@pytest.mark.parametrize(
    "uri",
    [
        "https://evil.com/api/mcp/auth_callback",
        "http://claude.ai/api/mcp/auth_callback",
        "https://claude.ai.evil.com/api/mcp/auth_callback",
        "https://claude.ai/other",
        "https://claude.ai/api/mcp/auth_callback?next=x",
        "https://user@claude.ai/api/mcp/auth_callback",
        "https://claude.ai:444/api/mcp/auth_callback",
        "http://localhost@evil.com/callback",
        "http://localhost.evil.com/callback",
        "http://localhost:3118/other",
        "https://localhost:3118/callback",
        "http://x@localhost:3118/callback",
        "http://localhost:3118/callback#x",
        "javascript:alert(1)",
    ],
)
def test_refused_return_addresses(provider, uri):
    assert not allowed_redirect(uri)
    with pytest.raises(RegistrationError):
        register(provider, redirect=uri)


def test_every_registered_address_must_be_allowed(provider):
    client = OAuthClientInformationFull(
        client_id="c", redirect_uris=[CLAUDE, "https://evil.com/callback"]
    )
    with pytest.raises(RegistrationError):
        run(provider.register_client(client))


def test_loopback_port_may_change_but_nothing_else(provider):
    client = register(provider, redirect="http://localhost:3118/callback")
    assert client.validate_redirect_uri(AnyUrl("http://localhost:4000/callback"))
    for uri in ("http://localhost:4000/x", "http://127.0.0.1:3118/callback", CLAUDE):
        with pytest.raises(InvalidRedirectUriError):
            client.validate_redirect_uri(AnyUrl(uri))


def test_hosted_client_must_match_exactly(provider):
    client = register(provider)
    assert client.validate_redirect_uri(AnyUrl(CLAUDE))
    for uri in ("http://localhost:1/callback", "https://claude.com/api/mcp/auth_callback"):
        with pytest.raises(InvalidRedirectUriError):
            client.validate_redirect_uri(AnyUrl(uri))


# --- codes and tokens ------------------------------------------------------------------


def test_sign_in_gives_tokens_tied_to_this_server(provider, clock):
    tokens = sign_in(provider, register(provider))
    access = run(provider.load_access_token(tokens.access_token))
    assert access.resource == f"{BASE}/mcp"
    assert (access.subject, access.scopes) == ("user-1", ["finance.read"])
    assert tokens.expires_in == 3600 and access.expires_at == int(clock.now) + 3600


def test_a_request_for_another_resource_is_refused(provider):
    client = register(provider)
    assert begin(provider, client, resource=f"{BASE}/mcp")
    with pytest.raises(AuthorizeError):
        begin(provider, client, resource="https://other.example.com/mcp")


def test_code_works_once(provider):
    client = register(provider)
    raw = get_code(provider, client)
    first = run(provider.load_authorization_code(client, raw))
    second = run(provider.load_authorization_code(client, raw))
    assert run(provider.exchange_authorization_code(client, first))
    with pytest.raises(Exception, match="invalid_grant|already"):
        run(provider.exchange_authorization_code(client, second))
    assert run(provider.load_authorization_code(client, raw)) is None


def test_code_expires_after_five_minutes(provider, clock):
    client = register(provider)
    raw = get_code(provider, client)
    clock.now += 299
    assert run(provider.load_authorization_code(client, raw))
    clock.now += 2
    assert run(provider.load_authorization_code(client, raw)) is None


def test_code_and_refresh_token_belong_to_one_client(provider):
    mine, other = register(provider, "c1"), register(provider, "c2")
    assert run(provider.load_authorization_code(other, get_code(provider, mine))) is None
    tokens = sign_in(provider, mine)
    assert run(provider.load_refresh_token(other, tokens.refresh_token)) is None
    assert refresh(provider, mine, tokens.refresh_token)


def test_sign_in_page_expires_and_works_once(provider, clock):
    client = register(provider)
    pending = begin(provider, client)
    assert provider.pending(pending)
    provider.complete_login(pending, "user-1")
    assert provider.pending(pending) is None
    with pytest.raises(LookupError):
        provider.complete_login(pending, "user-1")
    late = begin(provider, client)
    clock.now += 601
    assert provider.pending(late) is None


def test_access_token_expires_after_an_hour(provider, clock):
    tokens = sign_in(provider, register(provider))
    clock.now += 3599
    assert works(provider, tokens)
    clock.now += 2
    assert not works(provider, tokens)


def test_refresh_lasts_thirty_days_from_last_use(provider, clock):
    client = register(provider)
    tokens = sign_in(provider, client)
    clock.now += 29 * DAY
    tokens = refresh(provider, client, tokens.refresh_token)
    clock.now += 29 * DAY
    tokens = refresh(provider, client, tokens.refresh_token)
    assert works(provider, tokens)
    clock.now += 30 * DAY + 1
    assert refresh(provider, client, tokens.refresh_token) is None


def test_reusing_a_refresh_token_cancels_only_that_sign_in(provider, clock):
    client = register(provider)
    laptop, phone = sign_in(provider, client), sign_in(provider, client)
    renewed = refresh(provider, client, laptop.refresh_token)
    assert works(provider, renewed)
    clock.now += 60
    assert refresh(provider, client, laptop.refresh_token) is None
    assert not works(provider, renewed)
    assert refresh(provider, client, renewed.refresh_token) is None
    assert works(provider, phone) and refresh(provider, client, phone.refresh_token)


def test_a_refresh_can_be_retried_when_its_reply_was_lost(provider, clock):
    client = register(provider)
    tokens = sign_in(provider, client)
    first = refresh(provider, client, tokens.refresh_token)
    clock.now += 29
    second = refresh(provider, client, tokens.refresh_token)
    assert works(provider, first) and works(provider, second)
    clock.now += 2  # retries do not extend the window
    assert refresh(provider, client, tokens.refresh_token) is None
    assert not works(provider, first) and not works(provider, second)


def test_disconnecting_one_device_leaves_the_other(provider):
    client = register(provider)
    laptop, phone = sign_in(provider, client), sign_in(provider, client)
    run(provider.revoke_token(run(provider.load_access_token(laptop.access_token))))
    assert not works(provider, laptop)
    assert refresh(provider, client, laptop.refresh_token) is None
    assert works(provider, phone)


def test_no_raw_code_or_token_is_stored(provider, path):
    client = register(provider)
    code = get_code(provider, client)
    tokens = sign_in(provider, client)
    stored = b"".join(p.read_bytes() for p in path.parent.iterdir())
    for secret in (code, tokens.access_token, tokens.refresh_token):
        assert secret.encode() not in stored
    assert path.stat().st_mode & 0o077 == 0


def test_tokens_survive_a_restart(provider, path, clock):
    tokens = sign_in(provider, register(provider))
    assert works(PocketLensOAuth(AuthStore(path, now=clock), BASE), tokens)


def test_revoke_all_signs_everyone_out(path):
    provider = PocketLensOAuth(AuthStore(path), BASE)
    client = register(provider)
    code = get_code(provider, client)
    sessions = [sign_in(provider, client), sign_in(provider, client)]
    script = Path(__file__).parents[1] / "revoke_all.py"
    done = subprocess.run(
        [sys.executable, script, path], check=True, capture_output=True, text=True
    )
    assert "2" in done.stdout
    assert not any(works(provider, s) for s in sessions)
    assert all(refresh(provider, client, s.refresh_token) is None for s in sessions)
    assert run(provider.load_authorization_code(client, code)) is None
    assert works(provider, sign_in(provider, client))  # signing in again still works


# --- registration limits ---------------------------------------------------------------


def test_registering_forever_never_drops_a_client_in_use(provider):
    used = register(provider, "used")
    tokens = sign_in(provider, used)
    for i in range(150):
        register(provider, f"spam-{i}")
    assert provider.store.client_count() <= 100
    assert run(provider.get_client("used")) and works(provider, tokens)
    assert run(provider.get_client("spam-149"))


def test_unused_clients_are_cleared_after_a_day(provider, clock):
    register(provider, "old")
    used = register(provider, "used")
    sign_in(provider, used)
    clock.now += 40 * DAY  # long enough for the used client's tokens to expire too
    register(provider, "new")
    assert run(provider.get_client("old")) is None
    assert run(provider.get_client("used"))
