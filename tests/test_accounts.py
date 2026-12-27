"""Several Bring accounts on the remote server: sign-in, and each token reaching its own account."""

import asyncio

import pytest
from bring_api.exceptions import BringAuthException
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from starlette.testclient import TestClient

from bring_mcp import auth, tools
from bring_mcp.accounts import OWNER, Accounts
from bring_mcp.bring_client import BringClient
from bring_mcp.store import Store

PASSWORDS = {"ann@example.com": "ann-pw", "bob@example.com": "bob-pw"}


class FakeClient(BringClient):
    """Logs in against PASSWORDS; its only list is named after the account."""

    closed = False

    async def bring(self):
        if PASSWORDS.get(self.email.lower()) != self.password:
            raise BringAuthException("refused")

    async def close(self):
        self.closed = True

    async def lists(self):
        return [{"name": self.email, "uuid": "u1"}]


@pytest.fixture
def accounts(tmp_path):
    return Accounts(Store(tmp_path / "db.sqlite"), FakeClient("me@example.com", "owner-pw", None), FakeClient)


def test_sign_in_remembers_the_account(accounts):
    assert asyncio.run(accounts.sign_in(" Ann@Example.com ", "ann-pw")) == "ann@example.com"
    assert accounts.store.get("account", "ann@example.com") == {"email": "Ann@Example.com", "password": "ann-pw"}
    assert accounts.client("ann@example.com").email == "Ann@Example.com"
    assert accounts.subjects() == [OWNER, "ann@example.com"]
    # After a restart the client is rebuilt from the store.
    again = Accounts(accounts.store, None, FakeClient)
    assert again.client("ann@example.com").password == "ann-pw"
    assert again.subjects() == ["ann@example.com"]


def test_sign_in_refused_stores_nothing(accounts):
    for email, password in [("ann@example.com", "wrong"), ("owner", "x"), ("ann@example.com", ""), ("", "ann-pw")]:
        with pytest.raises(BringAuthException):
            asyncio.run(accounts.sign_in(email, password))
    assert accounts.store.keys("account") == []


def test_sign_in_again_replaces_the_client(accounts, monkeypatch):
    asyncio.run(accounts.sign_in("ann@example.com", "ann-pw"))
    old = accounts.client("ann@example.com")
    monkeypatch.setitem(PASSWORDS, "ann@example.com", "new-pw")
    asyncio.run(accounts.sign_in("ann@example.com", "new-pw"))
    assert old.closed and accounts.client("ann@example.com").password == "new-pw"


def test_owner_email_maps_to_the_owner_without_storing_it(accounts):
    assert asyncio.run(accounts.sign_in("ME@example.com", "owner-pw")) == OWNER
    with pytest.raises(BringAuthException):
        asyncio.run(accounts.sign_in("me@example.com", "wrong"))
    assert accounts.store.keys("account") == []


def test_unknown_subject_and_missing_owner(accounts):
    with pytest.raises(ValueError, match="connect again"):
        accounts.client("nobody@example.com")
    with pytest.raises(ValueError):
        Accounts(accounts.store).client(OWNER)
    with pytest.raises(ValueError, match="no account"):
        accounts.current()  # no authenticated request: not the owner's account by default


# --- over HTTP: the account is the one of the request's token ---

HEADERS = {"Accept": "application/json, text/event-stream", "Host": "localhost:8765"}


def _rpc(http, token, method, params=None, id=1, session=None):
    headers = {**HEADERS, "Authorization": f"Bearer {token}"}
    if session:
        headers["Mcp-Session-Id"] = session
    body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if id is not None:
        body["id"] = id
    return http.post("/mcp", json=body, headers=headers)


def _open_session(http, token) -> str:
    r = _rpc(http, token, "initialize", {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"},
    })
    assert r.status_code == 200, r.text
    session = r.headers["mcp-session-id"]
    _rpc(http, token, "notifications/initialized", id=None, session=session)
    return session


def _lists(http, token, session) -> str:
    r = _rpc(http, token, "tools/call", {"name": "list_lists", "arguments": {}}, id=2, session=session)
    assert r.status_code == 200, r.text
    return r.text  # JSON, or an event stream holding it


@pytest.mark.parametrize("json_response", [False, True])  # False is what server.py runs
def test_each_token_reaches_its_own_account(accounts, caplog, json_response):
    provider = auth.PasswordOAuthProvider(accounts.store, "x" * 24, "http://localhost:8765")
    asyncio.run(accounts.sign_in("ann@example.com", "ann-pw"))
    asyncio.run(accounts.sign_in("bob@example.com", "bob-pw"))
    token = {s: provider._issue("c1", [auth.SCOPE], None, s).access_token for s in accounts.subjects()}
    mcp = MCPServer(
        "test", auth_server_provider=provider,
        auth=AuthSettings(
            issuer_url="http://localhost:8765", resource_server_url="http://localhost:8765/mcp",
            validate_token_resource=False, required_scopes=[auth.SCOPE],
        ),
    )
    tools.register(mcp, accounts.current, accounts.store, log_calls=True)
    with TestClient(mcp.streamable_http_app(json_response=json_response), base_url="http://localhost:8765") as http:
        assert _rpc(http, "not-a-token", "initialize").status_code == 401
        ann, bob = _open_session(http, token["ann@example.com"]), _open_session(http, token["bob@example.com"])
        with caplog.at_level("INFO", logger="bring-mcp.audit"):
            for _ in range(2):  # interleaved: nothing sticks from the previous call
                assert "ann@example.com" in _lists(http, token["ann@example.com"], ann)
                assert "bob@example.com" in _lists(http, token["bob@example.com"], bob)
            assert "me@example.com" in _lists(http, token[OWNER], _open_session(http, token[OWNER]))
        assert "user=ann@example.com tool=list_lists" in caplog.text
        # A session opened by one account is never served with another account's data.
        crossed = _rpc(http, token["bob@example.com"], "tools/call", {"name": "list_lists", "arguments": {}},
                       id=3, session=ann)
        assert "ann@example.com" not in crossed.text
