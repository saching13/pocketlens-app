"""OAuth for this server only. Its tokens mean nothing to any other PocketLens API."""

import json
import secrets
from dataclasses import dataclass
from urllib.parse import urlsplit

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl

from auth_store import AuthStore

SCOPE = "finance.read"
SIGN_IN_TTL = 600
CODE_TTL = 300
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 86400
# A refresh whose reply was lost, or two sent at once, may be repeated this soon after the
# first. Any later reuse is treated as a stolen token.
REUSE_GRACE = 30

HOSTED_CALLBACKS = {
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
}


def _loopback_host(uri: str) -> str | None:
    """The host of a http://localhost:PORT/callback address, or None for anything else."""
    try:
        parts = urlsplit(uri)
        port_ok = parts.port is None or parts.port > 0
    except ValueError:
        return None
    host = parts.hostname
    if host not in ("localhost", "127.0.0.1") or not port_ok:
        return None
    expected = f"http://{host}" + (f":{parts.port}" if parts.port else "") + "/callback"
    return host if uri == expected else None


def allowed_redirect(uri: str) -> bool:
    return uri in HOSTED_CALLBACKS or _loopback_host(uri) is not None


class Client(OAuthClientInformationFull):
    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        """Match exactly, except that a loopback address may use any port (RFC 8252)."""
        host = _loopback_host(str(redirect_uri)) if redirect_uri else None
        if host and any(_loopback_host(str(u)) == host for u in self.redirect_uris or ()):
            return redirect_uri
        uri = super().validate_redirect_uri(redirect_uri)
        if not allowed_redirect(str(uri)):
            raise InvalidRedirectUriError("Redirect URI is not allowed")
        return uri


@dataclass(frozen=True)
class PendingSignIn:
    client_name: str
    return_to: str


class PocketLensOAuth:
    """Implements the SDK's OAuthAuthorizationServerProvider."""

    def __init__(self, store: AuthStore, public_url: str):
        self.store = store
        self.public_url = public_url.rstrip("/")
        self.resource = f"{self.public_url}/mcp"

    # --- clients -----------------------------------------------------------------------

    async def get_client(self, client_id: str) -> Client | None:
        info = self.store.client(client_id)
        return Client.model_validate_json(info) if info else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in client_info.redirect_uris or ()]
        if not uris or not all(allowed_redirect(u) for u in uris):
            raise RegistrationError("invalid_redirect_uri", "Only Claude's addresses are allowed")
        info = client_info.model_dump_json(exclude_none=True)
        if len(info) > 10_000:
            raise RegistrationError("invalid_client_metadata", "Too much client metadata")
        self.store.add_client(client_info.client_id, info)

    # --- signing in --------------------------------------------------------------------

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        if params.resource and params.resource.rstrip("/") not in (self.resource, self.public_url):
            raise AuthorizeError("invalid_target", "Unknown resource")
        pending_id = secrets.token_urlsafe(32)
        self.store.add_pending(pending_id, client.client_id, params.model_dump_json(), SIGN_IN_TTL)
        return f"{self.public_url}/mcp-login?id={pending_id}"

    def pending(self, pending_id: str) -> PendingSignIn | None:
        row = self.store.pending(pending_id)
        info = self.store.client(row["client_id"]) if row else None
        if not info:
            return None
        return PendingSignIn(
            client_name=(json.loads(info).get("client_name") or "An unnamed app")[:80],
            return_to=json.loads(row["params"])["redirect_uri"],
        )

    def complete_login(self, pending_id: str, user_id: str) -> str:
        """Finish a sign-in the user approved. Returns the address to send them back to."""
        row = self.store.take_pending(pending_id)
        if row is None:
            raise LookupError("This sign-in has expired")
        code = secrets.token_urlsafe(32)
        self.store.add_code(code, row["client_id"], user_id, row["params"], CODE_TTL)
        params = AuthorizationParams.model_validate_json(row["params"])
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    def cancel_login(self, pending_id: str) -> str:
        row = self.store.take_pending(pending_id)
        if row is None:
            raise LookupError("This sign-in has expired")
        params = AuthorizationParams.model_validate_json(row["params"])
        return construct_redirect_uri(
            str(params.redirect_uri), error="access_denied", state=params.state
        )

    # --- codes -------------------------------------------------------------------------

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        row = self.store.code(authorization_code)
        if row is None or row["client_id"] != client.client_id:
            return None
        params = AuthorizationParams.model_validate_json(row["params"])
        return AuthorizationCode(
            code=authorization_code,
            scopes=[SCOPE],
            expires_at=row["expires"],
            client_id=row["client_id"],
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=self.resource,
            subject=row["user_id"],
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        row = self.store.take_code(authorization_code.code)
        if row is None or row["client_id"] != client.client_id:
            raise TokenError("invalid_grant", "This code was already used")
        return self._issue(self.store.add_grant(row["client_id"], row["user_id"]))

    # --- tokens ------------------------------------------------------------------------

    def _issue(self, grant_id: int) -> OAuthToken:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        self.store.add_token(access, "access", grant_id, ACCESS_TTL)
        self.store.add_token(refresh, "refresh", grant_id, REFRESH_TTL)
        return OAuthToken(
            access_token=access, refresh_token=refresh, expires_in=ACCESS_TTL, scope=SCOPE
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        row = self.store.token(refresh_token, "refresh")
        if row is None or row["client_id"] != client.client_id:
            return None
        if row["used_at"] is not None and self.store.now() - row["used_at"] > REUSE_GRACE:
            self.store.revoke_grant(row["grant_id"])  # somebody has a copy of this token
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=row["client_id"],
            scopes=[SCOPE],
            expires_at=int(row["expires"]),
            resource=self.resource,
            subject=row["user_id"],
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        row = self.store.use_refresh(refresh_token.token, REUSE_GRACE)
        if row is None:
            raise TokenError("invalid_grant", "This refresh token was already used")
        return self._issue(row["grant_id"])

    async def load_access_token(self, token: str) -> AccessToken | None:
        row = self.store.token(token, "access")
        if row is None:
            return None
        return AccessToken(
            token=token,
            client_id=row["client_id"],
            scopes=[SCOPE],
            expires_at=int(row["expires"]),
            resource=self.resource,
            subject=row["user_id"],
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        kind = "refresh" if isinstance(token, RefreshToken) else "access"
        row = self.store.token(token.token, kind)
        if row:
            self.store.revoke_grant(row["grant_id"])
