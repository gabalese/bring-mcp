"""Bring accounts of the remote server: one per person who signed in on the login page.

The account from BRING_EMAIL / BRING_PASSWORD, when set, is the "owner". The others type
their Bring email and password on the login page; both are kept in the store (Bring has no
way to restore a session without the password), and the OAuth tokens issued for that login
carry the account as their subject. A tool call then runs with the account of its token.
"""

import hmac

from bring_api.exceptions import BringAuthException
from mcp.server.auth.middleware.auth_context import get_access_token

from .bring_client import BringClient
from .store import Store

OWNER = "owner"  # subject of the account configured in the environment
MAX_EMAIL_LENGTH = 254
MAX_PASSWORD_LENGTH = 200


class Accounts:
    def __init__(self, store: Store, owner: BringClient | None = None, make_client=BringClient):
        self.store = store
        self.owner = owner
        self._make_client = make_client
        self._clients: dict[str, BringClient] = {}

    async def sign_in(self, email: str, password: str) -> str:
        """Check the credentials with Bring, remember them and return the account's subject.

        Raises BringAuthException when Bring refuses them."""
        email = email.strip()
        subject = email.lower()
        if "@" not in email or len(email) > MAX_EMAIL_LENGTH or not 0 < len(password) <= MAX_PASSWORD_LENGTH:
            raise BringAuthException("Invalid email or password")
        if self.owner and subject == self.owner.email.strip().lower():
            if not hmac.compare_digest(password.encode(), self.owner.password.encode()):
                raise BringAuthException("Invalid email or password")
            return OWNER
        client = self._make_client(email, password, None)
        try:
            await client.bring()  # logs in
        except BaseException:
            await client.close()
            raise
        self.store.put("account", subject, {"email": email, "password": password})
        if old := self._clients.pop(subject, None):
            await old.close()
        self._clients[subject] = client
        return subject

    def client(self, subject: str) -> BringClient:
        if subject == OWNER and self.owner:
            return self.owner
        if subject not in self._clients:
            data = self.store.get("account", subject)
            if not data:
                raise ValueError("No Bring account for this connection: disconnect the connector and connect again.")
            self._clients[subject] = self._make_client(data["email"], data["password"], None)
        return self._clients[subject]

    def current(self) -> tuple[BringClient, str]:
        """(client, subject) of the account whose token authenticated the current request."""
        token = get_access_token()
        if not token or not token.subject:  # never fall back to someone's account
            raise ValueError("This request carries no account: disconnect the connector and connect again.")
        return self.client(token.subject), token.subject

    def subjects(self) -> list[str]:
        return ([OWNER] if self.owner else []) + self.store.keys("account")

    async def close(self) -> None:
        for client in [self.owner, *self._clients.values()]:
            if client:
                await client.close()
        self._clients.clear()
