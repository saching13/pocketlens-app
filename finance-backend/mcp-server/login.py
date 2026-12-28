"""The sign-in and approval page. Passwords are checked by Supabase and never kept."""

import hmac
import ipaddress
import logging
import secrets
import time
from collections import defaultdict, deque
from collections.abc import Callable
from html import escape
from pathlib import Path
from string import Template
from urllib.parse import parse_qs, urlsplit

import httpx
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from auth_provider import PocketLensOAuth

logger = logging.getLogger("finance_mcp.login")

COOKIE = "__Host-finance-mcp-login"
MAX_FORM_BYTES = 10_000
WRONG = "That email or password is not right."
PAUSED = "Too many attempts. Wait 15 minutes, then try again."
TROUBLE = "PocketLens sign-in is not responding. Try again in a minute."
EXPIRED = "This sign-in has expired. Go back to Claude and connect again."
_PAGE = Template((Path(__file__).parent / "templates" / "login.html").read_text())


class LoginUnavailable(Exception):
    """Supabase could not check the password, so the attempt proves nothing."""


class PasswordChecker:
    def __init__(
        self,
        supabase_url: str,
        anon_key: str,
        allowed_user_id: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._url = supabase_url.rstrip("/")
        self._headers = {"apikey": anon_key}
        self._allowed_user_id = allowed_user_id
        self._transport = transport

    async def check(self, email: str, password: str) -> str | None:
        """The user id if the password is right and this user may sign in, else None."""
        try:
            async with httpx.AsyncClient(
                base_url=self._url, headers=self._headers, timeout=10, transport=self._transport
            ) as http:
                reply = await http.post(
                    "/auth/v1/token",
                    params={"grant_type": "password"},
                    json={"email": email, "password": password},
                )
                if reply.status_code in (400, 422):
                    return None
                if reply.status_code != 200:
                    raise LoginUnavailable(f"status {reply.status_code}")
                session = reply.json()
                await self._end_session(http, session["access_token"])
                user_id = session["user"]["id"]
        except (httpx.HTTPError, KeyError, ValueError) as error:
            raise LoginUnavailable(type(error).__name__) from None
        return user_id if user_id == self._allowed_user_id else None

    async def _end_session(self, http: httpx.AsyncClient, token: str) -> None:
        """Only the password check was needed, so end the session it created."""
        try:
            reply = await http.post(
                "/auth/v1/logout",
                params={"scope": "local"},
                headers={"Authorization": f"Bearer {token}"},
            )
            if reply.status_code >= 400:
                logger.warning("could not end the temporary session: %s", reply.status_code)
        except httpx.HTTPError as error:
            logger.warning("could not end the temporary session: %s", type(error).__name__)


class Throttle:
    """Limits failed sign-ins per address and overall."""

    def __init__(
        self,
        per_address: int = 5,
        overall: int = 30,
        window: float = 15 * 60,
        now: Callable[[], float] = time.monotonic,
    ):
        self._limits = (per_address, overall)
        self._window = window
        self._now = now
        self._by_address: dict[str, deque[float]] = defaultdict(deque)
        self._all: deque[float] = deque()

    def start(self, address: str) -> bool:
        """Count an attempt as failed until forgive() says otherwise. False when paused.

        Counting first means attempts sent at the same moment cannot slip past the limit.
        """
        cutoff = self._now() - self._window
        for key in list(self._by_address):
            self._expire(self._by_address[key], cutoff)
            if not self._by_address[key]:
                del self._by_address[key]
        self._expire(self._all, cutoff)
        per_address, overall = self._limits
        if len(self._by_address.get(address, ())) >= per_address or len(self._all) >= overall:
            return False
        self._by_address[address].append(self._now())
        self._all.append(self._now())
        return True

    def forgive(self, address: str) -> None:
        for attempts in (self._by_address.get(address), self._all):
            if attempts:
                attempts.pop()

    @staticmethod
    def _expire(attempts: deque[float], cutoff: float) -> None:
        while attempts and attempts[0] <= cutoff:
            attempts.popleft()


def visitor_address(request: Request) -> str:
    """Who is signing in. Cloudflare's header counts only when the tunnel delivered it."""
    peer = request.client.host if request.client else ""
    address = _parse_ip(peer)
    if address is None:
        return "unknown"
    if address.is_private:
        address = _parse_ip(request.headers.get("cf-connecting-ip", "")) or address
    if address.version == 6:
        # One home or phone usually controls a whole /64.
        return str(ipaddress.ip_network((address, 64), strict=False))
    return str(address)


def _parse_ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(value.strip())
    except ValueError:
        return None


def _respond(status: int, body: str, nonce: str = "") -> HTMLResponse:
    return HTMLResponse(
        body,
        status,
        headers={
            "Cache-Control": "no-store",
            # form-action covers the redirect back to Claude, not just the form itself.
            "Content-Security-Policy": (
                f"default-src 'none'; style-src 'nonce-{nonce}'; base-uri 'none'; "
                "frame-ancestors 'none'; form-action 'self' https://claude.ai https://claude.com "
                "http://localhost:* http://127.0.0.1:*"
            ),
            "X-Frame-Options": "DENY",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        },
    )


async def _read_form(request: Request) -> dict[str, str] | None:
    """The form fields, or None if the body is larger than any real sign-in."""
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_FORM_BYTES:
            return None
    fields = parse_qs(body.decode(errors="replace"), keep_blank_values=True)
    return {name: values[0] for name, values in fields.items()}


def login_routes(
    provider: PocketLensOAuth, checker: PasswordChecker, throttle: Throttle
) -> list[Route]:
    def page(request: Request, pending_id: str, status: int = 200, message: str = "") -> Response:
        nonce = secrets.token_urlsafe(16)
        pending = provider.pending(pending_id)
        if pending is None:
            return _respond(400, EXPIRED)
        # Reuse the browser's token so a second open tab keeps working.
        form_token = request.cookies.get(COOKIE) or secrets.token_urlsafe(32)
        response = _respond(
            status,
            _PAGE.substitute(
                nonce=nonce,
                app=escape(pending.client_name),
                site=escape(urlsplit(pending.return_to).netloc),
                return_to=escape(pending.return_to),
                message=f'<p class="error" role="alert">{escape(message)}</p>' if message else "",
                id=escape(pending_id),
                form_token=escape(form_token),
            ),
            nonce,
        )
        # Lax, not Strict: the browser arrives here from Claude, and must send the cookie then
        # for a second tab to reuse it. The form token is what protects the POST.
        response.set_cookie(COOKIE, form_token, secure=True, httponly=True, samesite="lax")
        return response

    async def show(request: Request) -> Response:
        return page(request, request.query_params.get("id", ""))

    async def submit(request: Request) -> Response:
        form = await _read_form(request)
        if form is None:
            return _respond(413, "That form is too large.")
        pending_id = form.get("id", "")
        cookie = request.cookies.get(COOKIE, "")
        if not cookie or not hmac.compare_digest(
            cookie.encode(), form.get("form_token", "").encode()
        ):
            return _respond(400, EXPIRED)
        if provider.pending(pending_id) is None:
            return _respond(400, EXPIRED)
        if form.get("action") == "cancel":
            return RedirectResponse(provider.cancel_login(pending_id), 303)

        address = visitor_address(request)
        if not throttle.start(address):
            logger.warning("sign-in paused after repeated failures")
            return page(request, pending_id, 429, PAUSED)
        try:
            user_id = await checker.check(form.get("email", "").strip(), form.get("password", ""))
        except LoginUnavailable as error:
            throttle.forgive(address)
            logger.error("password check unavailable: %s", error)
            return page(request, pending_id, 503, TROUBLE)
        if user_id is None:
            logger.warning("sign-in refused")
            return page(request, pending_id, 401, WRONG)
        throttle.forgive(address)
        try:
            destination = provider.complete_login(pending_id, user_id)
        except LookupError:
            return _respond(400, EXPIRED)
        logger.info("sign-in approved")
        return RedirectResponse(destination, 303, headers={"Cache-Control": "no-store"})

    return [
        Route("/mcp-login", show, methods=["GET"]),
        Route("/mcp-login", submit, methods=["POST"]),
    ]
