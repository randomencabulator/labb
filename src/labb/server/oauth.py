"""labb as its own OAuth 2.1 authorization server, for MCP clients (Claude's apps, Claude Code) using
labb's MCP server `/mcp` (labb_mcp.py) as you. Routes are in oauth_routes.py.

How a client gets in: it registers itself (dynamic client registration, RFC 7591), sends you to
`/oauth/authorize`, which waits here as a request and sends the browser to labb's page
(`/?connect=<id>`), where you log in and approve or deny. Approving gives the client a code it trades,
with its PKCE verifier (S256 only), for an access token (`lbo_…`, an hour) and a refresh token
(`lbr_…`), which is replaced on every use: using an old one again ends the whole grant, since only a
copy that leaked would be used twice. Only SHA-256 hashes of tokens are kept. A grant is what you
approved for one client; Settings → API keys lists yours, and revoking one ends its tokens at once.

A client may only send people back to an address in `redirects()`: Claude's callbacks, loopback (any
port, as Claude Code listens on one it picks) and `MCP_OAUTH_REDIRECTS`. Anyone can register a client,
so this is what keeps a page elsewhere from asking you to approve itself."""

import base64
import hashlib
import json
import os
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta
from urllib.parse import urlencode, urlsplit

from labb.chats import conn, lock
from labb.server import auth

ACCESS_PREFIX = "lbo_"
REFRESH_PREFIX = "lbr_"
SCOPE = "labb"
ACCESS_SECONDS = 3600
REFRESH_DAYS = 30
# A refresh token used again this soon is a client trying twice (a retry, two requests at once), not a copy
REUSE_GRACE_SECONDS = 30
# How long a sign-in waits for you to approve it, and its code to be traded
REQUEST_SECONDS = 600
CODE_SECONDS = 300
# Registered clients nothing was approved for are forgotten after a day; at most this many wait
UNUSED_CLIENT_HOURS = 24
MAX_UNUSED_CLIENTS = 200

# Where Claude's apps come back to after you approve (web, desktop, mobile; Desktop's plugins)
CLAUDE_REDIRECTS = ("https://claude.ai/api/mcp/auth_callback", "https://claude.com/api/mcp/auth_callback",
                    "claude://claude.ai/mcp-auth-callback/sdk")
LOOPBACK = {"localhost", "127.0.0.1", "[::1]"}

with lock, conn:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS oauth_clients ("
        "id TEXT PRIMARY KEY, name TEXT NOT NULL, redirect_uris TEXT NOT NULL, created_at TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS oauth_grants ("
        "id TEXT PRIMARY KEY, user_id TEXT NOT NULL, client_id TEXT NOT NULL, client_name TEXT NOT NULL, "
        "scope TEXT NOT NULL, resource TEXT NOT NULL, created_at TEXT NOT NULL, last_used_at TEXT, revoked_at TEXT)"
    )
    # kind: access or refresh; used_at: a refresh token traded already
    conn.execute(
        "CREATE TABLE IF NOT EXISTS oauth_tokens ("
        "token_hash TEXT PRIMARY KEY, grant_id TEXT NOT NULL, kind TEXT NOT NULL, expires_at TEXT NOT NULL, used_at TEXT)"
    )


class OAuthError(ValueError):
    """An OAuth error answer: `error` is RFC 6749's code"""

    def __init__(self, error: str, description: str, status: int = 400):
        super().__init__(description)
        self.error, self.description, self.status = error, description, status

    def body(self) -> dict:
        return {"error": self.error, "error_description": self.description}


def now() -> datetime:
    return auth.now()


def stamp(moment: datetime) -> str:
    return auth.stamp(moment)


# --- Clients -------------------------------------------------------------------------------------

def redirects() -> set[str]:
    """The addresses besides loopback a client may send people back to"""
    extra = {uri.strip() for uri in os.getenv("MCP_OAUTH_REDIRECTS", "").split(",") if uri.strip()}
    return set(CLAUDE_REDIRECTS) | extra


def _loopback(uri: str) -> tuple[str, str] | None:
    """(host, path) of an http address on this machine, whose port a client picks each time"""
    try:
        parts = urlsplit(uri)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    host = f"[{host}]" if ":" in host else host
    if parts.scheme == "http" and host in LOOPBACK and not parts.username and not parts.fragment:
        return host, parts.path or "/"
    return None


def allowed_redirect(uri: str) -> bool:
    return uri in redirects() or _loopback(uri) is not None


def redirect_matches(given: str, registered: list[str]) -> bool:
    """Exactly one the client registered; for loopback, any port (RFC 8252)"""
    if given in registered:
        return True
    found = _loopback(given)
    return found is not None and any(_loopback(uri) == found for uri in registered)


def register(metadata: dict) -> dict:
    """A new client from its registration request; its answer (RFC 7591)"""
    uris = metadata.get("redirect_uris")
    if not isinstance(uris, list) or not uris or len(uris) > 10 or not all(isinstance(u, str) and len(u) <= 500 for u in uris):
        raise OAuthError("invalid_redirect_uri", "redirect_uris should be a list of 1 to 10 addresses")
    if refused := [uri for uri in uris if not allowed_redirect(uri)]:
        raise OAuthError("invalid_redirect_uri", f"This server doesn't send people back to {refused[0]}. Its admin can "
                                                 "allow it with MCP_OAUTH_REDIRECTS.")
    method = metadata.get("token_endpoint_auth_method", "none")
    if method != "none":
        raise OAuthError("invalid_client_metadata", "Clients here are public: token_endpoint_auth_method is none, with PKCE")
    for grant in metadata.get("grant_types") or []:
        if grant not in ("authorization_code", "refresh_token"):
            raise OAuthError("invalid_client_metadata", f"No grant type {grant} here")
    name = " ".join(str(metadata.get("client_name") or "An MCP client").split())[:80] or "An MCP client"
    client_id = "mcp-" + secrets.token_urlsafe(16)
    created = now()
    with lock, conn:
        cutoff = stamp(created - timedelta(hours=UNUSED_CLIENT_HOURS))
        conn.execute("DELETE FROM oauth_clients WHERE created_at < ? AND id NOT IN (SELECT client_id FROM oauth_grants)",
                     (cutoff,))
        waiting = conn.execute("SELECT COUNT(*) FROM oauth_clients WHERE id NOT IN (SELECT client_id FROM oauth_grants)").fetchone()[0]
        if waiting >= MAX_UNUSED_CLIENTS:
            raise OAuthError("temporarily_unavailable", "Too many clients are waiting to be approved; try again later", 503)
        conn.execute("INSERT INTO oauth_clients (id, name, redirect_uris, created_at) VALUES (?, ?, ?, ?)",
                     (client_id, name, json.dumps(uris), stamp(created)))
    return {"client_id": client_id, "client_id_issued_at": int(created.timestamp()), "client_name": name,
            "redirect_uris": uris, "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"], "scope": SCOPE}


def client(client_id: str) -> dict | None:
    with lock:
        row = conn.execute("SELECT id, name, redirect_uris FROM oauth_clients WHERE id = ?", (client_id,)).fetchone()
    return {"id": row[0], "name": row[1], "redirect_uris": json.loads(row[2])} if row else None


# --- Sign-ins waiting for you, and codes (in memory: the server is one process) ------------------

_requests: dict[str, dict] = {}
_codes: dict[str, dict] = {}
_memory = threading.Lock()


def _tidy():
    moment = time.monotonic()
    for store in (_requests, _codes):
        for key in [key for key, value in store.items() if value["expires"] < moment]:
            del store[key]


def start(found_client: dict, redirect_uri: str, challenge: str, state: str | None, resource: str) -> str:
    """A sign-in waiting for its person; the id the page shows it by"""
    request_id = secrets.token_urlsafe(24)
    with _memory:
        _tidy()
        _requests[request_id] = {"client_id": found_client["id"], "client_name": found_client["name"],
                                 "redirect_uri": redirect_uri, "challenge": challenge, "state": state,
                                 "resource": resource, "expires": time.monotonic() + REQUEST_SECONDS}
    return request_id


def waiting(request_id: str) -> dict | None:
    """What the page shows: who asks, and where you'd be sent back to"""
    with _memory:
        _tidy()
        found = _requests.get(request_id)
    if found is None:
        return None
    where = urlsplit(found["redirect_uri"])
    return {"client_name": found["client_name"], "redirect_host": where.hostname or where.scheme, "resource": found["resource"]}


def answer(request_id: str, user: dict, approve: bool) -> str:
    """Where to send the browser: back to the client, with a code or with access_denied"""
    with _memory:
        _tidy()
        found = _requests.pop(request_id, None)
        if found is None:
            raise OAuthError("invalid_request", "That sign-in isn't waiting any more: start it again from the app", 404)
        if approve:
            code = secrets.token_urlsafe(32)
            _codes[auth.digest(code)] = {**found, "user_id": user["id"], "expires": time.monotonic() + CODE_SECONDS}
    params = {"code": code} if approve else {"error": "access_denied", "error_description": "The user didn't allow it"}
    if found["state"] is not None:
        params["state"] = found["state"]
    return with_params(found["redirect_uri"], params)


def with_params(uri: str, params: dict) -> str:
    return f"{uri}{'&' if '?' in uri else '?'}{urlencode(params)}"


def challenge_of(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


# --- Tokens --------------------------------------------------------------------------------------

def _issue(grant_id: str) -> dict:
    access = ACCESS_PREFIX + secrets.token_urlsafe(32)
    refresh = REFRESH_PREFIX + secrets.token_urlsafe(32)
    moment = now()
    conn.execute("DELETE FROM oauth_tokens WHERE expires_at < ?", (stamp(moment),))
    conn.execute("INSERT INTO oauth_tokens (token_hash, grant_id, kind, expires_at) VALUES (?, ?, 'access', ?)",
                 (auth.digest(access), grant_id, stamp(moment + timedelta(seconds=ACCESS_SECONDS))))
    conn.execute("INSERT INTO oauth_tokens (token_hash, grant_id, kind, expires_at) VALUES (?, ?, 'refresh', ?)",
                 (auth.digest(refresh), grant_id, stamp(moment + timedelta(days=REFRESH_DAYS))))
    return {"access_token": access, "token_type": "Bearer", "expires_in": ACCESS_SECONDS, "refresh_token": refresh,
            "scope": SCOPE}


def trade_code(code: str, client_id: str, redirect_uri: str, verifier: str, resource: str | None) -> dict:
    """Tokens for a code, once"""
    with _memory:
        _tidy()
        found = _codes.pop(auth.digest(code), None)
    if found is None or found["client_id"] != client_id:
        raise OAuthError("invalid_grant", "That code isn't valid (used already, ran out, or another client's)")
    if found["redirect_uri"] != redirect_uri:
        raise OAuthError("invalid_grant", "redirect_uri isn't the one the sign-in started with")
    if not 43 <= len(verifier) <= 128 or not secrets.compare_digest(challenge_of(verifier), found["challenge"]):
        raise OAuthError("invalid_grant", "code_verifier doesn't match the code_challenge")
    if resource and resource.rstrip("/") != found["resource"]:
        raise OAuthError("invalid_target", "resource isn't the one the sign-in started with")
    person = auth.get_user(found["user_id"])
    if person is None or person["disabled"]:
        raise OAuthError("invalid_grant", "That account can't sign in")
    grant_id = str(uuid.uuid4())
    with lock, conn:
        conn.execute("INSERT INTO oauth_grants (id, user_id, client_id, client_name, scope, resource, created_at) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (grant_id, person["id"], client_id, found["client_name"], SCOPE, found["resource"], stamp(now())))
        return _issue(grant_id)


def refresh(token: str, client_id: str) -> dict:
    """New tokens for a refresh token, which stops working; one used twice ends its grant"""
    with lock:
        row = conn.execute(
            "SELECT t.grant_id, t.expires_at, t.used_at, g.client_id, g.revoked_at, g.user_id FROM oauth_tokens t "
            "JOIN oauth_grants g ON g.id = t.grant_id WHERE t.token_hash = ? AND t.kind = 'refresh'",
            (auth.digest(token),)).fetchone()
    if row is None or row[3] != client_id:
        raise OAuthError("invalid_grant", "That refresh token isn't valid")
    grant_id, expires_at, used_at, _, revoked_at, user_id = row
    if used_at is not None and now() - datetime.fromisoformat(used_at) > timedelta(seconds=REUSE_GRACE_SECONDS):
        # A copy: whoever has the newer one, or this, isn't to be trusted
        with lock, conn:
            conn.execute("UPDATE oauth_grants SET revoked_at = ? WHERE id = ?", (stamp(now()), grant_id))
            conn.execute("DELETE FROM oauth_tokens WHERE grant_id = ?", (grant_id,))
        raise OAuthError("invalid_grant", "That refresh token was used already, so its sign-in has ended")
    # Looked up outside the lock, which get_user takes too
    person = auth.get_user(user_id)
    if revoked_at is not None or datetime.fromisoformat(expires_at) < now() or person is None or person["disabled"]:
        raise OAuthError("invalid_grant", "That sign-in has ended: sign in again")
    with lock, conn:
        if used_at is None:
            # Kept a day as used, so a copy turning up is noticed
            conn.execute("UPDATE oauth_tokens SET used_at = ?, expires_at = ? WHERE token_hash = ?",
                         (stamp(now()), stamp(now() + timedelta(days=1)), auth.digest(token)))
        return _issue(grant_id)


def user_for_access(token: str, resource: str) -> dict | None:
    """The user an access token is for, if it's valid for this resource"""
    if not token.startswith(ACCESS_PREFIX):
        return None
    with lock:
        row = conn.execute(
            "SELECT g.id, g.user_id, g.resource, g.last_used_at, t.expires_at FROM oauth_tokens t "
            "JOIN oauth_grants g ON g.id = t.grant_id WHERE t.token_hash = ? AND t.kind = 'access' AND g.revoked_at IS NULL",
            (auth.digest(token),)).fetchone()
    if row is None or datetime.fromisoformat(row[4]) < now() or row[2] != resource:
        return None
    person = auth.get_user(row[1])
    if person is None or person["disabled"]:
        return None
    if row[3] is None or now() - datetime.fromisoformat(row[3]) > timedelta(minutes=1):
        with lock, conn:
            conn.execute("UPDATE oauth_grants SET last_used_at = ? WHERE id = ?", (stamp(now()), row[0]))
    return person


def revoke_token(token: str):
    """RFC 7009: the token's grant ends (an unknown token is no error)"""
    with lock, conn:
        row = conn.execute("SELECT grant_id FROM oauth_tokens WHERE token_hash = ?", (auth.digest(token),)).fetchone()
        if row:
            conn.execute("UPDATE oauth_grants SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL", (stamp(now()), row[0]))
            conn.execute("DELETE FROM oauth_tokens WHERE grant_id = ?", (row[0],))


# --- Your grants ---------------------------------------------------------------------------------

def grants(user_id: str) -> list[dict]:
    """The clients you approved, newest first, ended ones too"""
    with lock:
        rows = conn.execute("SELECT id, client_name, created_at, last_used_at, revoked_at FROM oauth_grants "
                            "WHERE user_id = ? ORDER BY created_at DESC", (user_id,)).fetchall()
    return [{"id": r[0], "client_name": r[1], "created_at": r[2], "last_used_at": r[3], "revoked_at": r[4]} for r in rows]


def revoke_grant(grant_id: str, user_id: str) -> bool:
    with lock, conn:
        row = conn.execute("SELECT id FROM oauth_grants WHERE id = ? AND user_id = ? AND revoked_at IS NULL",
                           (grant_id, user_id)).fetchone()
        if row is None:
            return False
        conn.execute("UPDATE oauth_grants SET revoked_at = ? WHERE id = ?", (stamp(now()), grant_id))
        conn.execute("DELETE FROM oauth_tokens WHERE grant_id = ?", (grant_id,))
    return True
