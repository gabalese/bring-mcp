"""OAuth login page of the remote server: password check, Bring account and lockout."""

import asyncio
import types

import pytest
from bring_api.exceptions import BringAuthException, BringRequestException
from mcp.server.auth.provider import AuthorizationParams, RegistrationError
from mcp.shared.auth import OAuthClientInformationFull
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from bring_mcp import auth
from bring_mcp.store import Store

PASSWORD = "correct-horse-battery-staple"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    async def no_sleep(_):
        return None

    # Skip the 2 s delay after a wrong password.
    monkeypatch.setattr(auth, "asyncio", types.SimpleNamespace(sleep=no_sleep))
    provider = auth.PasswordOAuthProvider(Store(tmp_path / "db.sqlite"), PASSWORD, "https://mcp.example.com")
    app = Starlette(routes=[Route("/login", provider.login_page, methods=["GET", "POST"])])
    client = TestClient(app, follow_redirects=False)

    def new_request() -> str:
        info = OAuthClientInformationFull(client_id="c1", redirect_uris=[REDIRECT])
        params = AuthorizationParams(
            state="s", scopes=[auth.SCOPE], code_challenge="x" * 43, redirect_uri=REDIRECT,
            redirect_uri_provided_explicitly=True, resource=None,
        )
        url = asyncio.run(provider.authorize(info, params))
        return url.split("req=", 1)[1]

    return provider, client, new_request


def test_short_password_refused(tmp_path):
    with pytest.raises(SystemExit):
        auth.PasswordOAuthProvider(Store(tmp_path / "db.sqlite"), "too-short", "https://x")


def test_login_ok_redirects_with_code(setup):
    provider, client, new_request = setup
    r = client.post("/login", data={"req": new_request(), "password": PASSWORD})
    assert r.status_code == 302
    assert r.headers["location"].startswith(REDIRECT + "?code=")
    assert "state=s" in r.headers["location"]


def test_unknown_request_refused(setup):
    _, client, _ = setup
    assert client.post("/login", data={"req": "nope", "password": PASSWORD}).status_code == 400


def test_request_is_single_use(setup):
    _, client, new_request = setup
    req = new_request()
    assert client.post("/login", data={"req": req, "password": PASSWORD}).status_code == 302
    assert client.post("/login", data={"req": req, "password": PASSWORD}).status_code == 400


def test_lockout_after_five_failures(setup):
    _, client, new_request = setup
    req = new_request()
    codes = [client.post("/login", data={"req": req, "password": "wrong"}).status_code for _ in range(6)]
    assert codes == [401] * 5 + [429]
    # Even the right password is refused while locked.
    assert client.post("/login", data={"req": req, "password": PASSWORD}).status_code == 429


def test_lockout_expires(setup, monkeypatch):
    provider, client, new_request = setup
    req = new_request()
    for _ in range(5):
        client.post("/login", data={"req": req, "password": "wrong"})
    provider.failures = [t - auth.FAILURE_WINDOW - 1 for t in provider.failures]
    assert client.post("/login", data={"req": req, "password": PASSWORD}).status_code == 302


def test_login_page_escapes_request_id(setup):
    _, client, new_request = setup
    r = client.get("/login", params={"req": new_request()})
    assert r.status_code == 200 and "<form" in r.text


# --- registration hardening ---

def _client(client_id: str, redirect: str = REDIRECT, name: str = "Claude", issued_at: int = 0):
    return OAuthClientInformationFull(
        client_id=client_id, redirect_uris=[redirect], client_name=name, client_id_issued_at=issued_at
    )


def test_registration_refuses_unknown_redirect(setup):
    provider, _, _ = setup
    with pytest.raises(RegistrationError) as exc:
        asyncio.run(provider.register_client(_client("evil", "https://attacker.example/cb")))
    assert exc.value.error == "invalid_redirect_uri"
    assert asyncio.run(provider.get_client("evil")) is None


def test_registration_accepts_claude_callback(setup):
    provider, _, _ = setup
    asyncio.run(provider.register_client(_client("ok")))
    assert asyncio.run(provider.get_client("ok")) is not None


def test_custom_redirect_allowlist(tmp_path):
    provider = auth.PasswordOAuthProvider(
        Store(tmp_path / "db.sqlite"), PASSWORD, "https://x", ["http://localhost:6274/oauth/callback"]
    )
    asyncio.run(provider.register_client(_client("inspector", "http://localhost:6274/oauth/callback")))
    with pytest.raises(RegistrationError):
        asyncio.run(provider.register_client(_client("claude")))


def _count_clients(provider) -> int:
    return provider.store.db.execute("SELECT count(*) FROM kv WHERE kind = 'client'").fetchone()[0]


def test_client_count_is_capped_by_evicting_idle_ones(setup):
    provider, _, _ = setup
    for i in range(auth.MAX_CLIENTS + 15):
        asyncio.run(provider.register_client(_client(f"c{i}", issued_at=i)))
    assert _count_clients(provider) == auth.MAX_CLIENTS
    assert asyncio.run(provider.get_client("c0")) is None  # oldest evicted
    assert asyncio.run(provider.get_client(f"c{auth.MAX_CLIENTS + 14}")) is not None


def test_clients_with_tokens_are_never_evicted(setup):
    provider, _, _ = setup
    for i in range(auth.MAX_CLIENTS):
        asyncio.run(provider.register_client(_client(f"c{i}", issued_at=i)))
        provider._issue(f"c{i}", [auth.SCOPE], None)
    with pytest.raises(RegistrationError):
        asyncio.run(provider.register_client(_client("one-too-many", issued_at=999)))
    assert _count_clients(provider) == auth.MAX_CLIENTS


def test_pending_requests_are_capped(setup):
    provider, _, new_request = setup
    for _ in range(auth.MAX_PENDING + 30):
        new_request()
    assert len(provider.pending) == auth.MAX_PENDING


# --- password page ---

def test_page_has_security_headers(setup):
    _, client, new_request = setup
    for r in (client.get("/login", params={"req": new_request()}), client.get("/login", params={"req": "nope"})):
        assert r.headers["x-frame-options"] == "DENY"
        assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
        assert r.headers["referrer-policy"] == "no-referrer"
        assert r.headers["cache-control"] == "no-store"


def test_page_shows_requester_escaped(setup):
    provider, client, new_request = setup
    asyncio.run(provider.register_client(_client("c1", name="<script>x</script>Claude")))
    r = client.get("/login", params={"req": new_request()})
    assert "&lt;script&gt;x&lt;/script&gt;Claude" in r.text and "<script>" not in r.text
    assert "<b>claude.ai</b>" in r.text
    assert "clicked <i>Connect</i> yourself" in r.text


def test_page_without_registered_client(setup):
    _, client, new_request = setup
    assert "Unknown client" in client.get("/login", params={"req": new_request()}).text


def test_logs_use_resolved_client_ip_not_raw_header(setup, caplog):
    _, client, new_request = setup
    with caplog.at_level("WARNING", logger="bring-mcp.auth"):
        client.post("/login", data={"req": new_request(), "password": "wrong"},
                    headers={"X-Forwarded-For": "1.2.3.4"})
    assert "1.2.3.4" not in caplog.text


# --- Bring accounts: the login says which account the tokens belong to ---

BRING = {"email": "Ann@example.com", "bring_password": "ann-pw"}


@pytest.fixture
def multi(setup):
    """The provider of `setup`, with a Bring sign-in that accepts BRING and records its calls."""
    provider, client, new_request = setup
    calls = []

    async def sign_in(email, password):
        calls.append(email)
        if email == "down@example.com":
            raise BringRequestException("timeout")
        if (email, password) != (BRING["email"], BRING["bring_password"]):
            raise BringAuthException("refused")
        return email.lower()

    provider.sign_in = sign_in
    return provider, client, new_request, calls


def _tokens_for(provider, location: str):
    """Exchange the code of a login redirect, then refresh once: the subjects along the chain."""
    code = location.split("code=", 1)[1].split("&")[0]
    info = OAuthClientInformationFull(client_id="c1", redirect_uris=[REDIRECT])

    async def chain():
        first = await provider.exchange_authorization_code(info, await provider.load_authorization_code(info, code))
        refresh = await provider.load_refresh_token(info, first.refresh_token)
        second = await provider.exchange_refresh_token(info, refresh, [])
        return [
            (await provider.load_access_token(first.access_token)),  # revoked by the refresh
            refresh.subject,
            (await provider.load_access_token(second.access_token)).subject,
            (await provider.load_refresh_token(info, second.refresh_token)).subject,
        ]

    return asyncio.run(chain())


def test_bring_login_sets_the_subject_through_refresh(multi):
    provider, client, new_request, _ = multi
    r = client.post("/login", data={"req": new_request(), "password": PASSWORD, **BRING})
    assert r.status_code == 302
    assert _tokens_for(provider, r.headers["location"]) == [None, "ann@example.com"] + ["ann@example.com"] * 2


def test_empty_bring_fields_use_the_server_account(multi):
    provider, client, new_request, calls = multi
    r = client.post("/login", data={"req": new_request(), "password": PASSWORD})
    assert r.status_code == 302 and calls == []
    assert _tokens_for(provider, r.headers["location"])[1:] == ["owner"] * 3


def test_bring_fields_required_without_a_server_account(multi):
    provider, client, new_request, _ = multi
    provider.default_subject = None
    req = new_request()
    page = client.get("/login", params={"req": req}).text
    assert 'name="email"' in page and "Leave both empty" not in page
    assert client.post("/login", data={"req": req, "password": PASSWORD}).status_code == 401
    assert client.post("/login", data={"req": req, "password": PASSWORD, **BRING}).status_code == 302


def test_bring_login_not_tried_without_the_server_password(multi):
    _, client, new_request, calls = multi
    assert client.post("/login", data={"req": new_request(), "password": "wrong", **BRING}).status_code == 401
    assert calls == []


def test_wrong_bring_password_counts_toward_the_lockout(multi):
    _, client, new_request, _ = multi
    req = new_request()
    wrong = {"req": req, "password": PASSWORD, "email": BRING["email"], "bring_password": "guess"}
    assert [client.post("/login", data=wrong).status_code for _ in range(6)] == [401] * 5 + [429]
    assert client.post("/login", data={"req": req, "password": PASSWORD, **BRING}).status_code == 429


def test_bring_unreachable_is_not_a_failed_attempt(multi):
    provider, client, new_request, _ = multi
    req = new_request()
    data = {"req": req, "password": PASSWORD, "email": "down@example.com", "bring_password": "x"}
    assert [client.post("/login", data=data).status_code for _ in range(6)] == [502] * 6
    assert provider.failures == []
    assert client.post("/login", data={"req": req, "password": PASSWORD, **BRING}).status_code == 302  # still usable


def test_bring_password_never_logged_or_echoed(multi, caplog):
    _, client, new_request, _ = multi
    with caplog.at_level("INFO", logger="bring-mcp.auth"):
        bad = client.post("/login", data={"req": new_request(), "password": PASSWORD,
                                          "email": BRING["email"], "bring_password": "s3cret-guess"})
        client.post("/login", data={"req": new_request(), "password": PASSWORD, **BRING})
    assert "s3cret-guess" not in caplog.text + bad.text and BRING["bring_password"] not in caplog.text
    assert "account ann@example.com" in caplog.text


def test_page_without_sign_in_has_no_bring_fields(setup):
    _, client, new_request = setup
    assert 'name="email"' not in client.get("/login", params={"req": new_request()}).text
