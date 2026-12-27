"""OAuth 2.1 authorization server for the MCP endpoint, for one household.

claude.ai registers itself through dynamic client registration, then sends the
user to /authorize. We redirect to a small login page: the server password
(MCP_PASSWORD) lets someone in, and their Bring email and password say which
Bring account the connection uses (accounts.py). The authorization code and the
tokens carry that account as their subject. Clients and tokens live in SQLite
so the connector survives container restarts.

Hardening:
- only redirect URIs from ALLOWED_REDIRECT_URIS (claude.ai's callback by default)
  can be registered, and the number of stored clients is capped;
- the password page shows which client is asking and where the code will go,
  and can't be framed by another site;
- a global lockout after repeated wrong passwords (the server's or a Bring
  account's: the page must not become a way to guess Bring passwords). The server
  is for a few people, so locking everyone out is acceptable: tokens already
  issued keep working, only new logins wait;
- the Bring login is only tried once the server password matched.

Known limit: someone who adds *your* server URL as a connector in *their own*
claude.ai account gets a genuine claude.ai authorization link. If you open it
and type your password, their account gets access. Only type the password right
after clicking "Connect" yourself.
"""

import asyncio
import hmac
import html
import json
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from bring_api.exceptions import BringAuthException
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from .accounts import OWNER
from .store import Store

ACCESS_TTL = 3600
REFRESH_TTL = 90 * 24 * 3600
CODE_TTL = 300
PENDING_TTL = 600
SCOPE = "bring"
MAX_FAILURES = 5          # wrong passwords allowed...
FAILURE_WINDOW = 15 * 60  # ...within this many seconds, then login is locked for the same duration
MIN_PASSWORD_LENGTH = 20
MAX_CLIENTS = 20          # registered OAuth clients kept; oldest unused ones are evicted
MAX_PENDING = 50          # login requests waiting for the password
DEFAULT_REDIRECT_URIS = ("https://claude.ai/api/mcp/auth_callback", "https://claude.com/api/mcp/auth_callback")

# The password page needs no script, no external resource, and must not be framed.
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

log = logging.getLogger("bring-mcp.auth")


class PasswordOAuthProvider:
    def __init__(
        self, store: Store, password: str, public_url: str,
        allowed_redirect_uris: tuple[str, ...] | list[str] = DEFAULT_REDIRECT_URIS,
        sign_in: Callable[[str, str], Awaitable[str]] | None = None,
        default_subject: str | None = OWNER,
    ):
        """`sign_in(email, password)` checks a Bring account and returns its subject (`Accounts.sign_in`);
        without it the page only asks for the server password. `default_subject` is the account
        used when the Bring fields are left empty, None if there is none."""
        if len(password) < MIN_PASSWORD_LENGTH:
            raise SystemExit(f"MCP_PASSWORD must be at least {MIN_PASSWORD_LENGTH} characters")
        self.store = store
        self.password = password
        self.sign_in = sign_in
        self.default_subject = default_subject
        self.failures: list[float] = []
        self.public_url = public_url.rstrip("/")
        self.allowed_redirect_uris = {u.strip() for u in allowed_redirect_uris if u.strip()}
        self.pending: dict[str, tuple[float, str, AuthorizationParams]] = {}

    # Client registration

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        data = self.store.get("client", client_id)
        return OAuthClientInformationFull.model_validate(data) if data else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in client_info.redirect_uris or []]
        refused = [u for u in uris if u not in self.allowed_redirect_uris]
        if not uris or refused:
            log.warning("registration refused, redirect_uris=%s", uris)
            raise RegistrationError("invalid_redirect_uri", "redirect_uri not allowed by this server")
        self._make_room_for_client()
        self.store.put("client", client_info.client_id, client_info.model_dump(mode="json"))
        log.info("client registered: %s (%s)", client_info.client_name, client_info.client_id)

    def _make_room_for_client(self) -> None:
        """Keep at most MAX_CLIENTS clients: evict the oldest ones that hold no token."""
        rows = self.store.db.execute("SELECT key, value FROM kv WHERE kind = 'client'").fetchall()
        if len(rows) < MAX_CLIENTS:
            return
        in_use = {
            json.loads(v)["client_id"]
            for (v,) in self.store.db.execute("SELECT value FROM kv WHERE kind IN ('access', 'refresh')")
        }
        idle = sorted(
            (json.loads(v).get("client_id_issued_at") or 0, k) for k, v in rows if k not in in_use
        )
        for _, client_id in idle[: len(rows) - MAX_CLIENTS + 1]:
            self.store.delete("client", client_id)
        if len(rows) - len(idle) >= MAX_CLIENTS:
            raise RegistrationError("invalid_client_metadata", "too many active clients, revoke one first")

    # Authorization: hand off to the password page

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        now = time.time()
        self.pending = {k: v for k, v in self.pending.items() if v[0] > now}
        while len(self.pending) >= MAX_PENDING:
            self.pending.pop(next(iter(self.pending)))  # drop the oldest
        request_id = secrets.token_urlsafe(24)
        self.pending[request_id] = (now + PENDING_TTL, client.client_id, params)
        return f"{self.public_url}/login?req={request_id}"

    async def _requester(self, client_id: str, params: AuthorizationParams) -> tuple[str, str]:
        client = await self.get_client(client_id)
        name = (client.client_name if client else None) or "Unknown client"
        return name, urlsplit(str(params.redirect_uri)).netloc

    async def login_page(self, request: Request) -> Response:
        expired = "Request expired, start the connection again from Claude."
        if request.method == "GET":
            request_id = request.query_params.get("req", "")
            entry = self.pending.get(request_id)
            if not entry or entry[0] < time.time():
                return _html(_page(expired), 400)
            return _html(self._form(request_id, await self._requester(entry[1], entry[2])))

        form = await request.form()
        request_id = str(form.get("req", ""))
        entry = self.pending.get(request_id)
        if not entry or entry[0] < time.time():
            return _html(_page(expired), 400)
        now = time.time()
        self.failures = [t for t in self.failures if t > now - FAILURE_WINDOW]
        # uvicorn already resolved the client address from the trusted proxy's X-Forwarded-For.
        client_ip = request.client.host if request.client else "?"
        if len(self.failures) >= MAX_FAILURES:
            log.warning("login locked, attempt from %s", client_ip)
            return _html(_page("Too many attempts. Try again in 15 minutes."), 429)
        if not hmac.compare_digest(str(form.get("password", "")).encode(), self.password.encode()):
            self.failures.append(now)
            log.warning("wrong password from %s (%d/%d)", client_ip, len(self.failures), MAX_FAILURES)
            await asyncio.sleep(2)
            return _html(self._form(request_id, await self._requester(entry[1], entry[2]), "Wrong password."), 401)

        email, bring_password = str(form.get("email", "")).strip(), str(form.get("bring_password", ""))
        subject = self.default_subject
        if self.sign_in and (email or bring_password or not subject):
            status, message = 401, "Bring refused this email and password."
            try:
                subject = await self.sign_in(email, bring_password)
            except BringAuthException:
                self.failures.append(now)
                log.warning("Bring login refused from %s (%d/%d)", client_ip, len(self.failures), MAX_FAILURES)
                await asyncio.sleep(2)
            except Exception as e:  # Bring unreachable: not a guess, so not counted
                log.warning("Bring login failed from %s: %s", client_ip, type(e).__name__)
                status, message = 502, "Could not reach Bring, try again in a moment."
            else:
                status = 0
            if status:
                return _html(self._form(request_id, await self._requester(entry[1], entry[2]), message), status)

        log.info("login ok from %s, client %s, account %s", client_ip, entry[1], subject)
        self.failures.clear()
        del self.pending[request_id]
        _, client_id, params = entry
        code = AuthorizationCode(
            code=secrets.token_urlsafe(32),
            scopes=params.scopes or [SCOPE],
            expires_at=time.time() + CODE_TTL,
            client_id=client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
            subject=subject,
        )
        self.store.put("code", code.code, code.model_dump(mode="json"))
        response = RedirectResponse(
            construct_redirect_uri(str(params.redirect_uri), code=code.code, state=params.state), status_code=302
        )
        response.headers.update({"Referrer-Policy": "no-referrer", "Cache-Control": "no-store"})
        return response

    # Tokens

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str):
        data = self.store.get("code", authorization_code)
        if not data or data["client_id"] != client.client_id:
            return None
        return AuthorizationCode.model_validate(data)

    async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode) -> OAuthToken:
        self.store.delete("code", authorization_code.code)
        return self._issue(
            client.client_id, authorization_code.scopes, authorization_code.resource, authorization_code.subject
        )

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str):
        data = self.store.get("refresh", refresh_token)
        if not data or data["client_id"] != client.client_id:
            return None
        return RefreshToken.model_validate(data)

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        if scopes and not set(scopes) <= set(refresh_token.scopes):
            raise TokenError("invalid_scope", "requested scopes exceed the original grant")
        self._revoke_pair(refresh_token.token)
        return self._issue(
            client.client_id, scopes or refresh_token.scopes, refresh_token.resource, refresh_token.subject
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        data = self.store.get("access", token)
        if not data or data["expires_at"] < time.time():
            return None
        return AccessToken.model_validate(data)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        data = self.store.get("access", token.token)
        self._revoke_pair(data["refresh"] if data else token.token)
        self.store.delete("access", token.token)

    async def exchange_identity_assertion(self, client, params) -> OAuthToken:
        raise TokenError("unsupported_grant_type")

    def _form(self, request_id: str, requester: tuple[str, str], message: str = "") -> str:
        accounts = None if not self.sign_in else "optional" if self.default_subject else "required"
        return _page(message, form_request_id=request_id, requester=requester, accounts=accounts)

    def _issue(
        self, client_id: str, scopes: list[str], resource: str | None, subject: str | None = None
    ) -> OAuthToken:
        self.store.purge_expired()
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = int(time.time())
        common = {"client_id": client_id, "scopes": scopes, "resource": resource, "subject": subject or OWNER}
        self.store.put(
            "access", access, {**common, "token": access, "expires_at": now + ACCESS_TTL, "refresh": refresh}
        )
        self.store.put(
            "refresh", refresh, {**common, "token": refresh, "expires_at": now + REFRESH_TTL, "access": access}
        )
        return OAuthToken(
            access_token=access, expires_in=ACCESS_TTL, refresh_token=refresh, scope=" ".join(scopes)
        )

    def _revoke_pair(self, refresh_token: str) -> None:
        data = self.store.get("refresh", refresh_token)
        if data:
            self.store.delete("access", data["access"])
        self.store.delete("refresh", refresh_token)


def _html(content: str, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(content, status_code=status_code, headers=SECURITY_HEADERS)


def _page(
    message: str = "", form_request_id: str | None = None, requester: tuple[str, str] | None = None,
    accounts: str | None = None,
) -> str:
    """`accounts`: None hides the Bring fields, "optional" / "required" shows them."""
    form = ""
    if form_request_id:
        who = ""
        if requester:
            name, host = (html.escape(x) for x in requester)
            who = f"""<div class="who"><b>{name}</b> asks for access to your Bring! shopping lists.<br>
The authorization will be sent to <b>{host}</b>.</div>
<div class="warn">Only continue if you just clicked <i>Connect</i> yourself.
If someone sent you this link, close this page.</div>"""
        bring = ""
        if accounts:
            required = " required" if accounts == "required" else ""
            hint = "" if required else " Leave both empty to use the server's own account."
            bring = f"""
  <label>Your Bring! account. The server keeps this password to reach your lists.{hint}</label>
  <input type="email" name="email" placeholder="Bring! email" autocomplete="username" maxlength="254"{required}>
  <input type="password" name="bring_password" placeholder="Bring! password" autocomplete="off"
         maxlength="200"{required}>"""
        form = f"""{who}<form method="post" action="login">
  <input type="hidden" name="req" value="{html.escape(form_request_id)}">
  <input type="password" name="password" placeholder="Server password" autofocus required>{bring}
  <button type="submit">Authorize</button>
</form>"""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Bring! MCP</title>
<style>
body {{ font-family: system-ui, sans-serif; background: #f4f4f2; color: #222; display: grid;
       place-items: center; min-height: 100vh; margin: 0; padding: 0 16px; }}
main {{ background: #fff; padding: 2rem; border-radius: 12px; max-width: 360px; width: 100%;
       box-shadow: 0 2px 12px #0001; }}
input, button {{ width: 100%; box-sizing: border-box; padding: .7rem; margin-top: .6rem; font-size: 1rem;
                border-radius: 8px; border: 1px solid #ccc; }}
button {{ background: #ee524f; color: #fff; border: 0; cursor: pointer; }}
p {{ color: #b33; }}
label {{ display: block; margin-top: 1.2rem; font-size: .9rem; }}
.who {{ margin: .4rem 0 .8rem; line-height: 1.5; }}
.warn {{ font-size: .9rem; padding: .6rem .8rem; border-radius: 8px; background: #fff4d6; color: #5c4400; }}
@media (prefers-color-scheme: dark) {{ body {{ background: #1b1b1b; color: #eee; }} main {{ background: #262626; }}
  .warn {{ background: #3a3020; color: #f3dca0; }} }}
</style></head>
<body><main><h1>Bring! MCP</h1><p>{html.escape(message)}</p>{form}</main></body></html>"""
