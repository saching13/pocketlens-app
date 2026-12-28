import base64
import hashlib
import json
import re
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from conftest import MCP_DSN
from starlette.testclient import TestClient

from server import Settings, create_app

BASE = "https://finance-mcp.example.com"
CLAUDE = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 64
CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
)
JWT_SECRET = "a-test-secret-that-is-long-enough-for-hs256"


class Clock:
    offset = 0.0

    def __call__(self):
        return time.time() + self.offset


def environment(tmp_path, user_id="11111111-1111-1111-1111-111111111111"):
    return {
        "PUBLIC_URL": BASE,
        "ALLOWED_USER_ID": str(user_id),
        "NET_WORTH_RELIABLE_FROM": "2026-05-15",
        "DATABASE_URL": MCP_DSN,
        "SUPABASE_URL": "http://supabase",
        "SUPABASE_ANON_KEY": "anon-key",
        "AUTH_DB": str(tmp_path / "auth.db"),
    }


class Claude:
    """Does what Claude does, over HTTP."""

    def __init__(self, http):
        self.http = http

    def register(self, redirect=CLAUDE):
        return self.http.post(
            "/register",
            json={
                "client_name": "Claude",
                "redirect_uris": [redirect],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            },
        )

    def connect(self):
        self.client_id = self.register().json()["client_id"]
        page = self.http.get(
            "/authorize",
            params={
                "client_id": self.client_id,
                "redirect_uri": CLAUDE,
                "response_type": "code",
                "code_challenge": CHALLENGE,
                "code_challenge_method": "S256",
                "state": "abc",
                "scope": "finance.read",
                "resource": f"{BASE}/mcp",
            },
        )
        page = self.http.get(page.headers["location"])
        form = dict(re.findall(r'name="(id|form_token)" value="([^"]*)"', page.text))
        form |= {"email": "me@example.com", "password": "pw", "action": "approve"}
        back = self.http.post("/mcp-login", data=form)
        query = parse_qs(urlsplit(back.headers["location"]).query)
        assert query["state"] == ["abc"]
        return self.token(
            grant_type="authorization_code",
            code=query["code"][0],
            redirect_uri=CLAUDE,
            code_verifier=VERIFIER,
        ).json()

    def token(self, **data):
        return self.http.post("/token", data={"client_id": self.client_id} | data)

    def rpc(self, token, method, **params):
        return self.http.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            headers={
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2025-06-18",
            }
            | ({"Authorization": f"Bearer {token}"} if token else {}),
        )


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def claude(seed_user, tmp_path, clock):
    user = seed_user(allowed=True)

    def supabase(request):
        if request.url.path == "/auth/v1/logout":
            return httpx.Response(204)
        return httpx.Response(200, json={"access_token": "s", "user": {"id": str(user.id)}})

    app = create_app(
        Settings.from_env(environment(tmp_path, user.id)),
        transport=httpx.MockTransport(supabase),
        clock=clock,
    )
    with TestClient(
        app, base_url=BASE, follow_redirects=False, client=("172.18.0.5", 5000)
    ) as http:
        yield Claude(http)


def test_the_whole_path_from_connecting_to_reading(claude):
    tokens = claude.connect()
    listed = claude.rpc(tokens["access_token"], "tools/list").json()["result"]["tools"]
    assert len(listed) == 8
    reply = claude.rpc(
        tokens["access_token"], "tools/call", name="get_overview", arguments={}
    ).json()["result"]
    assert not reply.get("isError"), reply
    overview = json.loads(reply["content"][0]["text"])
    assert overview["net_worth"]["net_worth"] == 1500.0
    assert overview["assets_by_bank"] == {"Test Bank": 1000.0, "Manual accounts": 500.0}

    renewed = claude.token(grant_type="refresh_token", refresh_token=tokens["refresh_token"])
    assert renewed.status_code == 200
    assert claude.rpc(renewed.json()["access_token"], "tools/list").status_code == 200


@pytest.mark.parametrize(
    "name",
    [
        "list_accounts",
        "get_spending",
        "get_cash_flow",
        "search_transactions",
        "get_recurring_charges",
        "get_budgets",
        "get_net_worth_history",
    ],
)
def test_every_tool_works_against_the_real_database(claude, name):
    token = claude.connect()["access_token"]
    reply = claude.rpc(token, "tools/call", name=name, arguments={}).json()["result"]
    assert not reply.get("isError"), reply


def assert_refused(reply):
    assert reply.status_code == 401
    where = re.search(r'resource_metadata="([^"]+)"', reply.headers["www-authenticate"])[1]
    assert where == f"{BASE}/.well-known/oauth-protected-resource/mcp"


def test_no_token_and_unknown_tokens_are_refused(claude):
    assert_refused(claude.rpc(None, "tools/list"))
    assert_refused(claude.rpc("made-up", "tools/list"))


def test_expired_token_is_refused(claude, clock):
    token = claude.connect()["access_token"]
    clock.offset = 3601
    assert_refused(claude.rpc(token, "tools/list"))


def test_revoked_token_is_refused(claude):
    token = claude.connect()["access_token"]
    done = claude.http.post("/revoke", data={"client_id": claude.client_id, "token": token})
    assert done.status_code == 200
    assert_refused(claude.rpc(token, "tools/list"))


def test_passes_do_not_work_across_services(claude):
    ours = claude.connect()["access_token"]
    with pytest.raises(jwt.InvalidTokenError):
        jwt.decode(ours, JWT_SECRET, algorithms=["HS256", "ES256"], audience="authenticated")
    theirs = jwt.encode(
        {"sub": "user", "aud": "authenticated", "exp": time.time() + 600}, JWT_SECRET
    )
    assert_refused(claude.rpc(theirs, "tools/list"))


def test_discovery_points_claude_to_sign_in(claude):
    resource = claude.http.get("/.well-known/oauth-protected-resource/mcp").json()
    assert resource["resource"] == f"{BASE}/mcp"
    assert resource["authorization_servers"] == [BASE]
    server = claude.http.get("/.well-known/oauth-authorization-server").json()
    assert server["registration_endpoint"] == f"{BASE}/register"
    assert server["code_challenge_methods_supported"] == ["S256"]


def test_unlisted_return_address_cannot_register(claude):
    reply = claude.register("https://evil.example/callback")
    assert reply.status_code == 400
    assert reply.json()["error"] == "invalid_redirect_uri"


def test_wrong_code_verifier_is_refused(claude, monkeypatch):
    monkeypatch.setattr("test_server.VERIFIER", "w" * 64)
    assert claude.connect()["error"] == "invalid_grant"


def test_other_host_names_are_refused(claude):
    token = claude.connect()["access_token"]
    claude.http.headers["Host"] = "evil.example"
    assert claude.rpc(token, "tools/list").status_code == 421


def test_health_needs_no_token_and_says_nothing_else(claude):
    reply = claude.http.get("/health")
    assert (reply.status_code, reply.json()) == (200, {"status": "ok"})


@pytest.mark.parametrize(
    "name",
    [
        "PUBLIC_URL",
        "ALLOWED_USER_ID",
        "NET_WORTH_RELIABLE_FROM",
        "DATABASE_URL",
        "SUPABASE_URL",
        "SUPABASE_ANON_KEY",
    ],
)
def test_missing_setting_is_named(tmp_path, name):
    env = environment(tmp_path) | {name: ""}
    with pytest.raises(SystemExit, match=name):
        Settings.from_env(env)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("PUBLIC_URL", "http://finance-mcp.example.com"),
        ("PUBLIC_URL", "https://finance-mcp.example.com/mcp"),
        ("ALLOWED_USER_ID", "me"),
        ("NET_WORTH_RELIABLE_FROM", "July"),
    ],
)
def test_bad_setting_is_named(tmp_path, name, value):
    with pytest.raises(SystemExit, match=name):
        Settings.from_env(environment(tmp_path) | {name: value})
