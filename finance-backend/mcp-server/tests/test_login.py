import asyncio
import json
import logging
import re
from html import unescape
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from mcp.server.auth.provider import AuthorizationParams
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl
from starlette.applications import Starlette
from starlette.testclient import TestClient

from auth_provider import PocketLensOAuth
from auth_store import AuthStore
from login import PasswordChecker, Throttle, login_routes

BASE = "https://finance-mcp.example.com"
CLAUDE = "https://claude.ai/api/mcp/auth_callback"
PASSWORDS = {
    "me@example.com": ("right-password", "user-1"),
    "you@example.com": ("theirs", "user-2"),
}


class FakeSupabase:
    """Behaves like the Supabase password endpoint."""

    def __init__(self):
        self.down = False
        self.status = None
        self.signed_out = []

    def __call__(self, request):
        if self.down:
            raise httpx.ConnectError("refused")
        assert request.headers["apikey"] == "anon-key"
        if request.url.path == "/auth/v1/logout":
            self.signed_out.append((request.headers["authorization"], request.url.params["scope"]))
            return httpx.Response(204)
        assert request.url.path == "/auth/v1/token"
        assert request.url.params["grant_type"] == "password"
        if self.status:
            return httpx.Response(self.status, json={"msg": "problem"})
        body = json.loads(request.content)
        password, user_id = PASSWORDS.get(body["email"], (None, None))
        if password is None or body["password"] != password:
            return httpx.Response(400, json={"error_code": "invalid_credentials"})
        return httpx.Response(200, json={"access_token": "session", "user": {"id": user_id}})


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


class Site:
    def __init__(self, tmp_path):
        self.supabase = FakeSupabase()
        self.clock = Clock()
        self.provider = PocketLensOAuth(AuthStore(tmp_path / "auth.db"), BASE)
        checker = PasswordChecker(
            "http://supabase",
            "anon-key",
            allowed_user_id="user-1",
            transport=httpx.MockTransport(self.supabase),
        )
        self.app = Starlette(routes=login_routes(self.provider, checker, Throttle(now=self.clock)))
        self.browser = self.new_browser()

    def new_browser(self, peer="172.18.0.5"):
        return TestClient(self.app, base_url=BASE, follow_redirects=False, client=(peer, 5000))

    def begin(self, name="Claude"):
        client = OAuthClientInformationFull(
            client_id=f"c-{name}", redirect_uris=[CLAUDE], client_name=name
        )
        if asyncio.run(self.provider.get_client(client.client_id)) is None:
            asyncio.run(self.provider.register_client(client))
        params = AuthorizationParams(
            state="s1",
            scopes=None,
            code_challenge="x",
            redirect_uri=AnyUrl(CLAUDE),
            redirect_uri_provided_explicitly=True,
        )
        return asyncio.run(self.provider.authorize(client, params)).removeprefix(BASE)

    def submit(
        self,
        password="right-password",
        email="me@example.com",
        ip="203.0.113.5",
        browser=None,
        **changes,
    ):
        browser = browser or self.browser
        page = browser.get(self.begin())
        form = dict(re.findall(r'name="(id|form_token)" value="([^"]*)"', page.text))
        form |= {"email": email, "password": password, "action": "approve"} | changes
        return browser.post("/mcp-login", data=form, headers={"CF-Connecting-IP": ip})


@pytest.fixture
def site(tmp_path):
    return Site(tmp_path)


def test_page_names_the_app_and_where_it_returns(site):
    page = site.browser.get(site.begin("<b>Bad</b> & Co"))
    assert page.status_code == 200
    assert "<b>Bad</b>" not in page.text
    assert "<b>Bad</b> & Co" in unescape(page.text)
    assert "claude.ai" in page.text
    assert "Approve" in page.text and "Cancel" in page.text


def test_page_cannot_be_framed_or_cached(site):
    headers = site.browser.get(site.begin()).headers
    assert "frame-ancestors 'none'" in headers["content-security-policy"]
    assert headers["x-frame-options"] == "DENY"
    assert headers["cache-control"] == "no-store"


def test_browsers_may_follow_the_redirect_back_to_claude(site):
    # Chrome applies form-action to the redirect after a form is submitted.
    csp = site.browser.get(site.begin()).headers["content-security-policy"]
    form_action = re.search(r"form-action ([^;]*)", csp)[1].split()
    assert {"'self'", "https://claude.ai", "https://claude.com"} <= set(form_action)
    assert {"http://localhost:*", "http://127.0.0.1:*"} <= set(form_action)


def test_right_password_returns_to_claude_with_a_code(site):
    done = site.submit()
    assert done.status_code == 303
    assert done.headers["location"].startswith(CLAUDE + "?")
    query = parse_qs(urlsplit(done.headers["location"]).query)
    assert query["state"] == ["s1"] and query["code"]
    assert site.supabase.signed_out == [("Bearer session", "local")]


def test_another_user_looks_the_same_as_a_wrong_password(site):
    wrong = site.submit("nope")
    other = site.submit("theirs", email="you@example.com")
    assert wrong.status_code == other.status_code == 401

    def message(page):
        return re.search(r'role="alert">([^<]*)<', page.text)[1]

    assert message(wrong) == message(other) == "That email or password is not right."
    assert site.supabase.signed_out == [("Bearer session", "local")]


def test_a_wrong_password_can_be_corrected_on_the_same_page(site):
    page = site.submit("nope")
    form = dict(re.findall(r'name="(id|form_token)" value="([^"]*)"', page.text))
    form |= {"email": "me@example.com", "password": "right-password", "action": "approve"}
    assert site.browser.post("/mcp-login", data=form).status_code == 303


def test_cancel_goes_back_without_checking_a_password(site):
    done = site.submit(password="", action="cancel")
    query = parse_qs(urlsplit(done.headers["location"]).query)
    assert (query["error"], query["state"]) == (["access_denied"], ["s1"])


def test_five_failures_pause_that_address(site):
    for _ in range(5):
        assert site.submit("nope").status_code == 401
    assert site.submit().status_code == 429  # even with the right password
    assert site.submit(ip="203.0.113.6").status_code == 303
    site.clock.now += 15 * 60 + 1
    assert site.submit().status_code == 303


def test_thirty_failures_overall_pause_everyone(site):
    for i in range(30):
        assert site.submit("nope", ip=f"203.0.113.{i}").status_code == 401
    assert site.submit(ip="198.51.100.1").status_code == 429


def test_success_does_not_use_up_attempts(site):
    assert [site.submit().status_code for _ in range(8)] == [303] * 8


def test_one_ipv6_network_counts_as_one_address(site):
    for i in range(5):
        site.submit("nope", ip=f"2001:db8:0:1::{i + 1}")
    assert site.submit(ip="2001:db8:0:1:ffff::1").status_code == 429
    assert site.submit(ip="2001:db8:0:2::1").status_code == 303


def test_visitor_address_header_is_ignored_from_a_public_peer(site):
    outsider = site.new_browser(peer="8.8.8.8")
    for i in range(5):
        site.submit("nope", ip=f"203.0.113.{i}", browser=outsider)
    assert site.submit(ip="203.0.113.99", browser=outsider).status_code == 429


@pytest.mark.parametrize("status", [None, 429, 500])
def test_login_service_trouble_is_not_a_failed_attempt(site, status):
    site.supabase.down, site.supabase.status = status is None, status
    for _ in range(6):
        assert site.submit().status_code == 503
    site.supabase.down, site.supabase.status = False, None
    assert site.submit().status_code == 303


@pytest.mark.parametrize("token", ["", "wrong", "é"])
def test_wrong_form_token_is_refused(site, token):
    assert site.submit(form_token=token).status_code == 400
    assert site.supabase.signed_out == []


def test_form_token_needs_the_matching_browser(site):
    page = site.browser.get(site.begin())
    form = dict(re.findall(r'name="(id|form_token)" value="([^"]*)"', page.text))
    form |= {"email": "me@example.com", "password": "right-password", "action": "approve"}
    assert site.new_browser().post("/mcp-login", data=form).status_code == 400


def test_two_open_tabs_both_work(site):
    pages = [site.browser.get(site.begin()) for _ in range(2)]
    for page in pages:
        form = dict(re.findall(r'name="(id|form_token)" value="([^"]*)"', page.text))
        form |= {"email": "me@example.com", "password": "right-password", "action": "approve"}
        assert site.browser.post("/mcp-login", data=form).status_code == 303


def test_unknown_sign_in_explains_what_to_do(site):
    page = site.browser.get("/mcp-login?id=missing")
    assert page.status_code == 400 and "expired" in page.text
    assert site.browser.get("/mcp-login").status_code == 400


def test_huge_form_is_refused(site):
    assert site.submit("x" * 20_000).status_code == 413


def test_passwords_never_reach_the_logs(site, caplog):
    caplog.set_level(logging.DEBUG)
    site.submit("wrong-secret-word")
    site.submit()
    site.supabase.down = True
    site.submit()
    assert "wrong-secret-word" not in caplog.text
    assert "right-password" not in caplog.text
    assert "me@example.com" not in caplog.text


def test_attempts_sent_at_the_same_time_are_all_counted():
    throttle = Throttle(now=Clock())
    assert [throttle.start("a") for _ in range(7)] == [True] * 5 + [False] * 2
    throttle.forgive("a")
    assert throttle.start("a") and not throttle.start("a")


def test_cookie_is_sent_when_claude_opens_the_page(site):
    # Strict would drop it on the way in from claude.ai, so a second tab would break the first.
    cookie = site.browser.get(site.begin()).headers["set-cookie"].lower()
    assert "samesite=lax" in cookie and "secure" in cookie and "httponly" in cookie
