"""OAuth 2.1 for the MCP connector, with Home Assistant as the login.

Claude (claude.ai, the Claude apps, Claude Duet) connects to the MCP server and
is sent through the standard MCP authorization flow:

  Claude --/authorize--> Pantry Agent --redirect--> HA login (/auth/authorize)
  HA --code--> Pantry Agent /ha/callback: exchange HA code, ask HA who logged in,
               revoke the HA token immediately, map the HA user to a household
               member, then issue OUR authorization code back to Claude.
  Claude --/token--> Pantry Agent: access + refresh tokens scoped to the pantry.

Pantry Agent never keeps a Home Assistant token: an HA token can control the
whole house, and the connector only needs to know *who* signed in.

Security choices:
* Dynamic client registration is open (that is how claude.ai registers), so
  registration only accepts redirect URIs on allow-listed hosts (Claude's).
* Tokens are random 256-bit strings stored as SHA-256 hashes.
* Access tokens last 1 hour; refresh tokens 30 days and rotate on use.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlencode, urlparse

import httpx
import websockets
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
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from .db import Database

log = logging.getLogger(__name__)

SCOPE = "pantry"
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 86400
CODE_TTL = 300
PENDING_TTL = 600

OAUTH_SCHEMA = """
CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id TEXT PRIMARY KEY,
    info TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_tokens (
    token_hash TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('access', 'refresh')),
    family TEXT NOT NULL,          -- an access/refresh pair and its rotations
    client_id TEXT NOT NULL,
    person TEXT NOT NULL,
    scopes TEXT NOT NULL,
    resource TEXT,
    expires_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS oauth_tokens_family ON oauth_tokens(family);
"""


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class HaUser:
    id: str
    name: str


class HomeAssistantLogin:
    """Talks to Home Assistant's own OAuth (IndieAuth-style) endpoints.

    `public_url` is what your browser uses (https://ha.example.com); `internal_url`
    is how the add-on reaches HA Core on the Supervisor network.
    """

    def __init__(self, public_url: str, internal_url: str, client_id: str, redirect_uri: str):
        self.public_url = public_url.rstrip("/")
        self.internal_url = internal_url.rstrip("/")
        # HA requires client_id to be a URL on the same host as redirect_uri.
        self.client_id = client_id
        self.redirect_uri = redirect_uri

    def authorize_url(self, state: str) -> str:
        q = urlencode({"response_type": "code", "client_id": self.client_id,
                       "redirect_uri": self.redirect_uri, "state": state})
        return f"{self.public_url}/auth/authorize?{q}"

    async def exchange(self, code: str) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=15) as http:
            r = await http.post(f"{self.internal_url}/auth/token", data={
                "grant_type": "authorization_code", "code": code, "client_id": self.client_id})
            r.raise_for_status()
            return r.json()

    async def identify(self, access_token: str) -> HaUser:
        ws_url = self.internal_url.replace("http", "ws", 1) + "/api/websocket"
        async with websockets.connect(ws_url) as ws:
            await ws.recv()  # auth_required
            await ws.send(json.dumps({"type": "auth", "access_token": access_token}))
            if json.loads(await ws.recv()).get("type") != "auth_ok":
                raise RuntimeError("Home Assistant rejected the login token")
            await ws.send(json.dumps({"id": 1, "type": "auth/current_user"}))
            msg = json.loads(await ws.recv())
            if not msg.get("success"):
                raise RuntimeError(f"auth/current_user failed: {msg}")
            return HaUser(id=msg["result"]["id"], name=msg["result"]["name"])

    async def revoke(self, refresh_token: str) -> None:
        async with httpx.AsyncClient(timeout=15) as http:
            r = await http.post(f"{self.internal_url}/auth/revoke", data={"token": refresh_token})
            if r.status_code == 404:  # older HA versions
                await http.post(f"{self.internal_url}/auth/token", data={"action": "revoke", "token": refresh_token})


@dataclass
class _Pending:
    client_id: str
    params: AuthorizationParams
    created: float


class PantryOAuthProvider:
    """Implements mcp.server.auth.provider.OAuthAuthorizationServerProvider."""

    def __init__(self, db: Database, ha: HomeAssistantLogin, people: Callable[[HaUser], str | None],
                 resource_url: str, allowed_redirect_hosts: list[str]):
        self.db = db
        self.ha = ha
        self.people = people
        self.resource_url = resource_url
        self.allowed_redirect_hosts = [h.lower() for h in allowed_redirect_hosts]
        with db._lock:
            db._conn.executescript(OAUTH_SCHEMA)
        self._pending: dict[str, _Pending] = {}
        self._codes: dict[str, AuthorizationCode] = {}

    # ---- clients ------------------------------------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        rows = self.db.query("SELECT info FROM oauth_clients WHERE client_id = ?", (client_id,))
        return OAuthClientInformationFull.model_validate_json(rows[0]["info"]) if rows else None

    def _redirect_allowed(self, uri: str) -> bool:
        p = urlparse(uri)
        host = (p.hostname or "").lower()
        return p.scheme == "https" and any(host == h or host.endswith("." + h) for h in self.allowed_redirect_hosts)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        bad = [str(u) for u in client_info.redirect_uris or [] if not self._redirect_allowed(str(u))]
        if bad or not client_info.redirect_uris:
            raise RegistrationError("invalid_redirect_uri",
                                    f"redirect URIs must be https on: {', '.join(self.allowed_redirect_hosts)}")
        self.db.execute("INSERT OR REPLACE INTO oauth_clients (client_id, info, created_at) VALUES (?, ?, ?)",
                        (client_info.client_id, client_info.model_dump_json(), int(time.time())))
        log.info("registered OAuth client %s (%s)", client_info.client_name, client_info.client_id)

    # ---- authorization: hand off to Home Assistant ---------------------------

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        self._gc()
        state = secrets.token_urlsafe(32)
        self._pending[state] = _Pending(client.client_id, params, time.time())
        return self.ha.authorize_url(state)

    async def complete_ha_login(self, ha_code: str | None, state: str | None, error: str | None) -> str:
        """Handles /ha/callback. Returns the URL to send the browser to."""
        pending = self._pending.pop(state or "", None)
        if pending is None or time.time() - pending.created > PENDING_TTL:
            raise AuthorizeError("invalid_request", "sign-in expired; start again from Claude")
        params = pending.params

        def back(**q: str | None) -> str:
            return construct_redirect_uri(str(params.redirect_uri), state=params.state, **q)

        if error or not ha_code:
            return back(error="access_denied", error_description="Home Assistant sign-in was cancelled")
        tokens = await self.ha.exchange(ha_code)
        try:
            user = await self.ha.identify(tokens["access_token"])
        finally:
            if tokens.get("refresh_token"):
                try:
                    await self.ha.revoke(tokens["refresh_token"])
                except Exception:
                    log.exception("could not revoke the temporary Home Assistant token")
        person = self.people(user)
        if person is None:
            log.warning("HA user %r is not in the household; connector access denied", user.name)
            return back(error="access_denied",
                        error_description=f"{user.name} is not in this Pantry Agent household")
        code = secrets.token_urlsafe(32)
        self._codes[code] = AuthorizationCode(
            code=code, scopes=params.scopes or [SCOPE], expires_at=time.time() + CODE_TTL,
            client_id=pending.client_id, code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri, redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=self.resource_url, subject=person,
        )
        log.info("%s connected a Claude client (%s)", person, pending.client_id)
        return back(code=code)

    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        code = self._codes.get(authorization_code)
        if not code or code.client_id != client.client_id or code.expires_at < time.time():
            return None
        return code

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        if self._codes.pop(authorization_code.code, None) is None:
            raise TokenError("invalid_grant", "authorization code already used")
        return self._issue(client.client_id, authorization_code.subject or "", authorization_code.scopes,
                           family=secrets.token_hex(16))

    # ---- tokens -------------------------------------------------------------

    def _issue(self, client_id: str, person: str, scopes: list[str], family: str) -> OAuthToken:
        now = int(time.time())
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        rows = [(access, "access", now + ACCESS_TTL), (refresh, "refresh", now + REFRESH_TTL)]
        with self.db._lock, self.db._conn:
            self.db._conn.executemany(
                "INSERT INTO oauth_tokens (token_hash, kind, family, client_id, person, scopes, resource, "
                "expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(_hash(t), kind, family, client_id, person, " ".join(scopes), self.resource_url, exp, now)
                 for t, kind, exp in rows])
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=ACCESS_TTL,
                          scope=" ".join(scopes), refresh_token=refresh)

    def _row(self, token: str, kind: str):
        rows = self.db.query("SELECT * FROM oauth_tokens WHERE token_hash = ? AND kind = ?", (_hash(token), kind))
        if not rows or rows[0]["expires_at"] < time.time():
            return None
        return rows[0]

    async def load_access_token(self, token: str) -> AccessToken | None:
        r = self._row(token, "access")
        if r is None:
            return None
        return AccessToken(token=token, client_id=r["client_id"], scopes=r["scopes"].split(),
                           expires_at=r["expires_at"], resource=r["resource"], subject=r["person"])

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        r = self._row(refresh_token, "refresh")
        if r is None or r["client_id"] != client.client_id:
            return None
        return RefreshToken(token=refresh_token, client_id=r["client_id"], scopes=r["scopes"].split(),
                            expires_at=r["expires_at"], resource=r["resource"], subject=r["person"])

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        r = self._row(refresh_token.token, "refresh")
        if r is None:
            raise TokenError("invalid_grant", "refresh token is no longer valid")
        family = r["family"]
        self.db.execute("DELETE FROM oauth_tokens WHERE family = ?", (family,))  # rotate the whole pair
        return self._issue(client.client_id, r["person"], scopes or r["scopes"].split(), family)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        rows = self.db.query("SELECT family FROM oauth_tokens WHERE token_hash = ?", (_hash(token.token),))
        if rows:
            self.db.execute("DELETE FROM oauth_tokens WHERE family = ?", (rows[0]["family"],))

    # ---- household management (Pantry panel) --------------------------------

    def connections(self) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT t.client_id, t.person, MIN(t.created_at) AS since, MAX(t.expires_at) AS until, c.info "
            "FROM oauth_tokens t LEFT JOIN oauth_clients c ON c.client_id = t.client_id "
            "WHERE t.kind = 'refresh' AND t.expires_at > ? GROUP BY t.client_id, t.person ORDER BY t.person",
            (int(time.time()),))
        out = []
        for r in rows:
            name = json.loads(r["info"]).get("client_name") if r["info"] else None
            out.append({"client_id": r["client_id"], "person": r["person"], "client_name": name or "Claude",
                        "since": r["since"], "until": r["until"]})
        return out

    def disconnect(self, client_id: str, person: str) -> None:
        self.db.execute("DELETE FROM oauth_tokens WHERE client_id = ? AND person = ?", (client_id, person))

    def _gc(self) -> None:
        now = time.time()
        for k in [k for k, p in self._pending.items() if now - p.created > PENDING_TTL]:
            del self._pending[k]
        for k in [k for k, c in self._codes.items() if c.expires_at < now]:
            del self._codes[k]
        self.db.execute("DELETE FROM oauth_tokens WHERE expires_at < ?", (int(now),))


def household_matcher(people: list[Any]) -> Callable[[HaUser], str | None]:
    """people: [{name, ha_user}] where ha_user is an HA user id or display name.
    With no ha_user, the household name must match the HA display name (or its
    first word, so 'Ben Hawks' matches 'Ben')."""
    def match(user: HaUser) -> str | None:
        uname = user.name.strip().lower()
        for p in people:
            if p.ha_user and p.ha_user.strip().lower() in (user.id.lower(), uname):
                return p.name
        for p in people:
            if not p.ha_user and p.name.strip().lower() in (uname, uname.split(" ")[0]):
                return p.name
        return None
    return match

