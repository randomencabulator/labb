"""The server's side of the app tester: the browser an app's chat uses to try the app it's building
(browser/src/labb_browser/tester.py, the `app-tester` service; docs/app-tester-design.md).

- `start` opens a chat's tester session: a random token bound to (user, app, chat), kept here only as
  its SHA-256 and in memory (the server is one process), and tells the tester where the app is as its
  page sees it: a made-up origin on the app's two ports.
- POST /app-tester/proxy is where the tester sends every request the page makes. It needs the tester
  service's own token and the chat's session token. It finds the app's address itself, from the
  spawner as that user (checked again every few seconds, so a deleted app stops at once), and sends
  only a path there: no URL from the page, no redirects followed, labb's cookies left out, sizes, time
  and rate limited. Anything but GET, HEAD and OPTIONS waits for the user's yes (`writes`), which the
  tools ask for when the page tried (`take_blocked`).
- By default the page is a scratch copy of the app (the spawner's `POST /apps/{id}/scratch`: its current
  build, empty data, none of its secrets), where writes need no yes, since nothing real changes. With
  `copy=False` it's the app itself, its real data, and writes wait for the yes. A copy goes when its
  session does.
- The live view's frames (`/app-tester/view/…`) are the user's own, from their session."""

import asyncio
import base64
import hashlib
import json
import os
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, WebSocket
from websockets.asyncio.client import connect as connect_socket
from pydantic import BaseModel, Field

from labb.server import apps, limits
from labb.server.auth_routes import COOKIE, SECURE_COOKIE, current_user

TESTER_URL = os.getenv("APP_TESTER_URL", "").strip().rstrip("/") or None
TESTER_TOKEN = os.getenv("APP_TESTER_TOKEN", "").strip()
TESTER_TOKEN_FILE = os.getenv("APP_TESTER_TOKEN_FILE", "").strip()
API_OFFSET = int(os.getenv("APP_API_PORT_OFFSET", "100"))

# A session lasts this long after it was last used
SESSION_SECONDS = 30 * 60
# How often a session's app is looked up again (still the user's, and where it is)
CHECK_SECONDS = 10
MAX_REQUEST_BODY = 10_000_000
# Requests of one tester's page on their way at once; more wait their turn in the page (429)
MAX_IN_FLIGHT = 12
# WebSockets of one tester's page open at once, and the largest message either way
MAX_SOCKETS = 4
SOCKET_MESSAGE = 1_000_000
MAX_RESPONSE = 20_000_000
UPSTREAM_TIMEOUT = httpx.Timeout(30, connect=5)
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
METHODS = SAFE_METHODS | {"POST", "PUT", "PATCH", "DELETE"}
# Never passed to the app either way: hop-by-hop, what httpx sets itself, and what says who's asking
DROPPED_REQUEST = frozenset({"connection", "keep-alive", "proxy-connection", "proxy-authorization", "te", "trailer",
                             "transfer-encoding", "upgrade", "host", "content-length", "accept-encoding", "forwarded", "x-real-ip"})
DROPPED_RESPONSE = frozenset({"connection", "keep-alive", "proxy-connection", "proxy-authenticate", "te", "trailer",
                              "transfer-encoding", "upgrade", "content-length", "content-encoding"})
LABB_COOKIES = frozenset({COOKIE, SECURE_COOKIE})
SIGNUP_PATH = "/auth/signup"


@dataclass
class Session:
    user_id: str
    app_id: str
    app_name: str
    thread_id: str
    token_hash: str
    scheme: str
    port: int
    api_port: int
    upstream: str
    api_upstream: str
    expires: float
    checked: float
    # "ask" until the page first tries to change something, then "allowed" or "refused"
    writes: str = "ask"
    # Writes refused since the tools last looked
    blocked: list = field(default_factory=list)
    # Test users it signed up in the app's own sign-in (the real app's: a copy's go with it)
    accounts: list = field(default_factory=list)
    # The scratch copy it's on (its id), or "" for the app itself; and what the copy runs without
    scratch: str = ""
    left_out: list = field(default_factory=list)
    sent: deque = field(default_factory=deque)
    in_flight: int = 0
    sockets: int = 0


_lock = threading.Lock()
_sessions: dict[str, Session] = {}
_chats: dict[tuple[str, str], str] = {}


class TesterError(ValueError):
    """What went wrong, said for the model"""


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def tester_token() -> str:
    if TESTER_TOKEN:
        return TESTER_TOKEN
    if TESTER_TOKEN_FILE:
        try:
            return Path(TESTER_TOKEN_FILE).read_text().strip()
        except OSError:
            pass
    return ""


def enabled() -> bool:
    """Where there's a tester to use and apps to try: both services, and a token between them"""
    return bool(TESTER_URL and apps.SPAWNER_URL and tester_token())


@cache
def _tester() -> httpx.Client:
    # A page can take a while to load and settle
    return httpx.Client(base_url=TESTER_URL, timeout=httpx.Timeout(120, connect=10), trust_env=False)


@cache
def _upstream_client() -> httpx.AsyncClient:
    # The apps are inside: no proxy from the environment, and their redirects go back to the page as they are.
    # Async, so a slow app holds up none of the server's threads.
    return httpx.AsyncClient(timeout=UPSTREAM_TIMEOUT, follow_redirects=False, trust_env=False)


def _tester_call(method: str, path: str, **kwargs) -> httpx.Response:
    if not TESTER_URL:
        raise TesterError("this server has no app tester (APP_TESTER_URL isn't set)")
    try:
        response = _tester().request(method, path, headers={"Authorization": f"Bearer {tester_token()}"}, **kwargs)
    except httpx.TimeoutException:
        raise TesterError("the app tester took too long to answer")
    except httpx.HTTPError as e:
        raise TesterError(f"couldn't reach the app tester ({e})")
    if response.status_code >= 400:
        try:
            detail = response.json().get("detail")
        except ValueError:
            detail = None
        raise TesterError(str(detail or f"the app tester answered {response.status_code}"))
    return response


def _spawner(method: str, path: str, user_id: str, timeout: float = 60) -> dict:
    from labb.server import app_tools
    try:
        return app_tools.call(method, path, user_id, timeout=timeout).json()
    except ValueError as e:
        raise TesterError(str(e))


def _may_write(session: Session) -> bool:
    """A copy's data is nobody's; the app's own needs the person's yes"""
    return bool(session.scratch) or session.writes == "allowed"


def _drop_scratch(session: Session):
    if not session.scratch:
        return
    from labb.server import app_tools
    try:
        app_tools.call("DELETE", f"/apps/{session.app_id}/scratch/{session.scratch}", session.user_id, timeout=60)
    except ValueError:
        # The spawner's sweep removes it within the hour
        pass


# --- Sessions ----------------------------------------------------------------------------------


def _expired_locked(now: float) -> list[Session]:
    gone = [s for s in _sessions.values() if s.expires < now]
    for session in gone:
        _drop_locked(session)
    return gone


def _drop_locked(session: Session):
    _sessions.pop(session.token_hash, None)
    if _chats.get((session.user_id, session.thread_id)) == session.token_hash:
        _chats.pop((session.user_id, session.thread_id), None)


def _close_on_tester(sessions: list[Session]):
    """Their tabs closed, and their scratch copies removed"""
    for session in sessions:
        try:
            _tester_call("DELETE", "/tester/session", params={"user": session.user_id, "thread": session.thread_id})
        except TesterError:
            # Its tabs close by themselves when idle, and its token is gone here already
            pass
        _drop_scratch(session)


def _later(target, *args):
    """In a thread of its own: closing tabs mustn't hold up a page's request"""
    threading.Thread(target=target, args=args, daemon=True).start()


def start(user_id: str, app_id: str, thread_id: str, scheme: str, copy: bool = True) -> Session:
    """Opens (or opens again) this chat's tester on its app, or on a scratch copy of it (`copy`): a new
    token, the tester told where the app is"""

    if not enabled():
        raise TesterError("this server has no app tester")
    app = _spawner("GET", f"/apps/{apps.checked(app_id)}", user_id)
    if not app.get("port"):
        raise TesterError("this app was made before apps had a port of their own, so it can't be opened")
    # Stopped (by its owner, idle, or after a crash): opening it starts it again, as the app's page does
    if app.get("status") in ("exited", "created"):
        app = _spawner("POST", f"/apps/{app_id}/start", user_id)
    port = int(app["port"])
    api_port = int(app.get("api_port") or port + API_OFFSET)
    upstream, api_upstream, scratch = app.get("upstream") or "", app.get("api_upstream") or "", {}
    if copy:
        # The one it has if it's of the current build, else a new one: a database and migrations can take a while
        scratch = _spawner("POST", f"/apps/{app_id}/scratch", user_id, timeout=180)
        upstream, api_upstream = scratch.get("upstream") or "", scratch.get("api_upstream") or ""
    token = secrets.token_urlsafe(32)
    now = time.monotonic()
    session = Session(user_id, app_id, app.get("name") or app_id, thread_id, _hash(token), "http" if scheme == "http" else "https",
                      port, api_port, upstream, api_upstream, now + SESSION_SECONDS, now,
                      scratch=scratch.get("id") or "", left_out=list(scratch.get("left_out") or []))
    scratch_gone: list[Session] = []
    with _lock:
        closing = _expired_locked(now)
        old = _sessions.get(_chats.get((user_id, thread_id), ""))
        # One tester per app: another of its chats that has one gives it up
        others = [s for s in _sessions.values() if s.app_id == app_id and s is not old]
        leaving = {id(s) for s in others} | ({id(old)} if old else set())
        staying = [s for s in _sessions.values() if id(s) not in leaving]
        mine = sum(1 for s in staying if s.user_id == user_id)
        refused = None
        if mine >= limits.get("tester_per_person"):
            refused = (f"you have {mine} app testers open in other app chats already. Close one there "
                       "(test_app_close), or it closes by itself after a few minutes unused")
        elif len(staying) >= limits.get("tester_total"):
            refused = "the server has as many app testers open as it allows. Try again in a few minutes"
        if refused is None:
            if old:
                # Opened again in the same chat: what it was allowed and signed up carries over, the old token doesn't
                session.writes, session.accounts = old.writes, old.accounts
                _drop_locked(old)
                # A copy it no longer uses goes (the spawner already replaced one of an older build)
                if old.scratch and old.scratch != session.scratch:
                    scratch_gone.append(old)
            for other in others:
                _drop_locked(other)
                closing.append(other)
            _sessions[session.token_hash] = session
            _chats[(user_id, thread_id)] = session.token_hash
        # The spawner keeps one copy per app and gave this session the one it had: closing another session mustn't remove it
        for other in closing:
            if other.scratch and other.scratch == session.scratch:
                other.scratch = ""
    _close_on_tester(closing)
    for gone in scratch_gone:
        _drop_scratch(gone)
    if refused:
        # Not used after all
        with _lock:
            in_use = any(s.scratch == session.scratch for s in _sessions.values())
        if session.scratch and not in_use:
            _drop_scratch(session)
        raise TesterError(refused)
    try:
        _tester_call("PUT", "/tester/session", json={"user": user_id, "thread": thread_id, "token": token,
                                                      "scheme": session.scheme, "port": port, "api_port": api_port})
    except TesterError:
        with _lock:
            _drop_locked(session)
        raise
    return session


def current(user_id: str, thread_id: str) -> Session | None:
    with _lock:
        _expired_locked(time.monotonic())
        found = _chats.get((user_id, thread_id))
        return _sessions.get(found) if found else None


def end(user_id: str, thread_id: str) -> Session | None:
    """Closes this chat's tester; the session it had, if it had one"""

    with _lock:
        found = _chats.get((user_id, thread_id))
        session = _sessions.get(found) if found else None
        if session:
            _drop_locked(session)
    _close_on_tester([session] if session else [_ghost(user_id, thread_id)])
    return session


def chat_deleted(user_id: str, thread_id: str):
    """A chat went: its tester, if it had one, goes at once (its tabs close in the background)"""
    with _lock:
        session = _sessions.get(_chats.get((user_id, thread_id), ""))
        if session:
            _drop_locked(session)
    if session:
        _later(_close_on_tester, [session])


def app_deleted(app_id: str):
    """An app went: every tester on it goes at once, so its token is no use even before the next check"""
    with _lock:
        gone = [s for s in _sessions.values() if s.app_id == app_id]
        for session in gone:
            _drop_locked(session)
    if gone:
        _later(_close_on_tester, gone)


def _ghost(user_id: str, thread_id: str) -> Session:
    """For closing tabs the tester may still have after the server forgot their session (a restart)"""
    return Session(user_id, "", "", thread_id, "", "https", 0, 0, "", "", 0, 0)


def take_blocked(user_id: str, thread_id: str) -> tuple[list[str], str]:
    """The writes the page tried that were refused since the last call, and what writes are now"""

    with _lock:
        found = _chats.get((user_id, thread_id))
        session = _sessions.get(found) if found else None
        if session is None:
            return [], "ask"
        blocked, session.blocked = session.blocked, []
        return blocked, session.writes


def set_writes(user_id: str, thread_id: str, allowed: bool):
    with _lock:
        found = _chats.get((user_id, thread_id))
        if found and (session := _sessions.get(found)):
            session.writes = "allowed" if allowed else "refused"


def act(user_id: str, thread_id: str, action: str, args: dict) -> dict:
    """One thing done in the chat's tester: {"text": …} or {"error": …}"""

    if current(user_id, thread_id) is None:
        return {"error": "the app tester isn't open in this chat: use test_app_open first"}
    try:
        return _tester_call("POST", "/act", json={"user": user_id, "thread": thread_id, "action": action, "args": args}).json()
    except TesterError as e:
        return {"error": str(e)}


# --- The page's requests ----------------------------------------------------------------------

router = APIRouter(prefix="/app-tester")


class Proxied(BaseModel):
    target: Literal["front", "api"]
    method: str = Field(max_length=16)
    path: str = Field(min_length=1, max_length=2000)
    headers: list[tuple[str, str]] = Field(default_factory=list, max_length=200)
    body: str = Field(default="", max_length=(MAX_REQUEST_BODY * 4) // 3 + 4)


def clean_path(path: str) -> str:
    if (not path.startswith("/") or path.startswith("//") or "\\" in path
            or any(ord(c) < 33 or ord(c) == 127 for c in path)):
        raise HTTPException(400, 'The path has to start with one "/" and have no spaces or control characters')
    return path


def _same(a: str, b: str) -> bool:
    return secrets.compare_digest(a.encode(), b.encode())


def _session_for(headers) -> Session:
    """The session the tester service asks for, by its own token and the chat's; counted as one request"""
    service = tester_token()
    if not service or not _same(headers.get("authorization", ""), f"Bearer {service}"):
        raise HTTPException(401, "Only the app tester sends requests here")
    token = headers.get("x-tester-session", "")
    now = time.monotonic()
    with _lock:
        closing = _expired_locked(now)
        session = _sessions.get(_hash(token)) if token else None
    if closing:
        _later(_close_on_tester, closing)
    if session is None:
        raise HTTPException(401, "This tester session is over: open the app again")
    if not _spend(session):
        raise HTTPException(429, "The page sent too many requests in the last minute")
    return session


def _spend(session: Session) -> bool:
    """One more request (or WebSocket message) of the page: False when it's over the minute's limit"""
    now = time.monotonic()
    with _lock:
        session.expires = now + SESSION_SECONDS
        while session.sent and session.sent[0] < now - 60:
            session.sent.popleft()
        if len(session.sent) >= limits.get("tester_requests_per_minute"):
            return False
        session.sent.append(now)
        return True


def _alive(session: Session) -> bool:
    with _lock:
        return _sessions.get(session.token_hash) is session


def _checked(session: Session) -> Session:
    """The session with its app looked up again (the proxy calls it when it's been CHECK_SECONDS): still the
    user's, and where it is now"""

    from labb.server import app_tools
    app = app_tools.owned(session.app_id, session.user_id)
    if app is None:
        with _lock:
            _drop_locked(session)
        _later(_close_on_tester, [session])
        raise HTTPException(403, "This app is gone, or isn't this person's")
    with _lock:
        # A copy's address is its own, kept from when it was made
        if not session.scratch:
            session.upstream = app.get("upstream") or ""
            session.api_upstream = app.get("api_upstream") or ""
        session.checked = time.monotonic()
    return session


def _without_labb_cookies(header: str) -> str:
    kept = [part.strip() for part in header.split(";") if part.strip() and part.split("=", 1)[0].strip() not in LABB_COOKIES]
    return "; ".join(kept)


def request_headers(pairs: list[tuple[str, str]], scheme: str) -> list[tuple[str, str]]:
    out = []
    for name, value in pairs:
        key = name.strip().lower()
        if not key or key in DROPPED_REQUEST or key.startswith((":", "x-forwarded-")) or "\r" in value or "\n" in value:
            continue
        if key == "cookie":
            value = _without_labb_cookies(value)
            if not value:
                continue
        out.append((name.strip(), value))
    out.append(("X-Forwarded-Proto", scheme))
    return out


def _answer(status: int, headers: list, body: bytes, **extra) -> dict:
    return {"status": status, "headers": headers, "body": base64.b64encode(body).decode(), **extra}


def _plain(status: int, text: str, **extra) -> dict:
    return _answer(status, [["content-type", "application/json"]], json.dumps({"detail": text}).encode(), **extra)


@router.post("/proxy")
async def proxy(body: Proxied, request: Request):
    session = _session_for(request.headers)
    method = body.method.upper()
    if method not in METHODS:
        raise HTTPException(400, f"The tester doesn't send {body.method[:16]} requests")
    path = clean_path(body.path)
    if time.monotonic() - session.checked >= CHECK_SECONDS:
        session = await asyncio.to_thread(_checked, session)
    base = session.upstream if body.target == "front" else session.api_upstream
    if not base:
        return _plain(502, "The app has no API to answer this" if body.target == "api" else "The app isn't running")
    where = "the API " if body.target == "api" else ""
    if method not in SAFE_METHODS and not _may_write(session):
        _block(session, f"{method} {where}{path.split('?')[0]}")
        return _plain(403, "The app tester may not change this app's data (the user hasn't allowed it in this session)", blocked=True)
    url = httpx.URL(base + path)
    upstream = httpx.URL(base)
    # Only ever the app: the path can't name another host
    if (url.scheme, url.host, url.port) != (upstream.scheme, upstream.host, upstream.port):
        raise HTTPException(400, "Not a path in the app")
    try:
        content = base64.b64decode(body.body, validate=True) if body.body else b""
    except ValueError:
        raise HTTPException(400, "The body isn't base64")
    if len(content) > MAX_REQUEST_BODY:
        raise HTTPException(413, "The body is too big")
    with _lock:
        if session.in_flight >= MAX_IN_FLIGHT:
            raise HTTPException(429, "The page has too many requests on their way at once")
        session.in_flight += 1
    try:
        async with _upstream_client().stream(method, url, headers=request_headers(body.headers, session.scheme),
                                             content=content or None) as response:
            received, size = [], 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > MAX_RESPONSE:
                    return _plain(502, f"The app's answer is over {MAX_RESPONSE // 1_000_000} MB, more than the tester takes")
                received.append(chunk)
            headers = [[name, value] for name, value in response.headers.multi_items() if name.lower() not in DROPPED_RESPONSE]
            status = response.status_code
    except httpx.TimeoutException:
        return _plain(504, f"The app didn't answer within {int(UPSTREAM_TIMEOUT.read)} seconds")
    except httpx.HTTPError as e:
        return _plain(502, f"The app isn't answering ({type(e).__name__})")
    finally:
        with _lock:
            session.in_flight -= 1
    if body.target == "api" and method == "POST" and path.split("?")[0] == SIGNUP_PATH and 200 <= status < 300 and not session.scratch:
        _note_signup(session, content)
    return _answer(status, headers, b"".join(received))


def _block(session: Session, line: str):
    with _lock:
        if line not in session.blocked and len(session.blocked) < 50:
            session.blocked.append(line)


def _close_code(code: int | None) -> int:
    """A code that may be sent on: 1005, 1006 and the like only describe a close"""
    return code if code in (1000, 1001, 1003, 1007, 1008, 1009, 1011) or (code is not None and 3000 <= code <= 4999) else 1000


@router.websocket("/socket")
async def socket(websocket: WebSocket, target: str = "", path: str = ""):
    """A WebSocket of the tester's page, relayed to that chat's app. Messages from the page change things as
    a POST does, so they're held back until the person allows writes (`blocked`, as for requests)."""
    try:
        session = _session_for(websocket.headers)
        if target not in ("front", "api"):
            raise HTTPException(400, "No such target")
        path = clean_path(path)
        if time.monotonic() - session.checked >= CHECK_SECONDS:
            session = await asyncio.to_thread(_checked, session)
    except HTTPException:
        # Before it's accepted, a close is a refusal (403)
        await websocket.close(code=1008)
        return
    base = session.upstream if target == "front" else session.api_upstream
    where = "the API " if target == "api" else ""
    with _lock:
        full = session.sockets >= MAX_SOCKETS
        if not full:
            session.sockets += 1
    if full or not base.startswith(("http://", "https://")):
        await websocket.close(code=1008)
        if not full:
            with _lock:
                session.sockets -= 1
        return
    try:
        address = "ws" + base[4:] + path
        # Only ever the app, as for requests
        if httpx.URL(address).host != httpx.URL(base).host or httpx.URL(address).port != httpx.URL(base).port:
            await websocket.close(code=1008)
            return
        headers = [("X-Forwarded-Proto", session.scheme)]
        if cookie := _without_labb_cookies(websocket.headers.get("x-page-cookie", "")):
            headers.append(("Cookie", cookie))
        origin = websocket.headers.get("x-page-origin", "")
        if origin in (f"{session.scheme}://app.labb.test:{session.port}", f"{session.scheme}://app.labb.test:{session.api_port}"):
            headers.append(("Origin", origin))
        await websocket.accept()
        try:
            app = await connect_socket(address, additional_headers=headers, proxy=None, open_timeout=10, max_size=SOCKET_MESSAGE,
                                       user_agent_header=None)
        except Exception as e:
            await websocket.close(code=1011, reason=f"The app didn't take the WebSocket ({type(e).__name__})"[:120])
            return
        await _relay(websocket, app, session, f"WebSocket message to {where}{path.split('?')[0]}")
    finally:
        with _lock:
            session.sockets -= 1


async def _relay(websocket: WebSocket, app, session: Session, what: str):
    async def page_to_app():
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                return
            data = message.get("text") if message.get("text") is not None else message.get("bytes")
            if data is None:
                continue
            if len(data) > SOCKET_MESSAGE or not _alive(session) or not _spend(session):
                return
            if not _may_write(session):
                _block(session, what)
                continue
            await app.send(data)

    async def app_to_page():
        async for data in app:
            if not _alive(session):
                return
            if isinstance(data, str):
                await websocket.send_text(data)
            else:
                await websocket.send_bytes(data)

    async def watch():
        # A session that ends (closed, run out, the app gone) ends its sockets too
        while True:
            await asyncio.sleep(1)
            if not _alive(session):
                return
            if time.monotonic() - session.checked >= CHECK_SECONDS:
                try:
                    await asyncio.to_thread(_checked, session)
                except HTTPException:
                    return

    tasks = [asyncio.create_task(page_to_app()), asyncio.create_task(app_to_page()), asyncio.create_task(watch())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await app.close()
        try:
            await websocket.close(code=_close_code(app.close_code), reason=(app.close_reason or "")[:120])
        except Exception:
            pass


def _note_signup(session: Session, content: bytes):
    try:
        email = str(json.loads(content).get("email") or "")[:200]
    except (ValueError, AttributeError):
        return
    if email:
        with _lock:
            if email not in session.accounts and len(session.accounts) < 100:
                session.accounts.append(email)


# --- The live view -----------------------------------------------------------------------------


@router.get("/view/{thread_id}/frame")
def view_frame(thread_id: str, user: dict = Depends(current_user)):
    try:
        response = _tester().get("/view/frame", params={"user": user["id"], "thread": thread_id},
                                 headers={"Authorization": f"Bearer {tester_token()}"}) if TESTER_URL else None
    except httpx.HTTPError:
        response = None
    if response is None or response.status_code != 200:
        raise HTTPException(404, "No app tester page is open in this chat")
    return Response(response.content, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


class ViewInput(BaseModel):
    event: dict


@router.post("/view/{thread_id}/input")
def view_input(thread_id: str, body: ViewInput, user: dict = Depends(current_user)):
    """What the person did in the tester's live view, taking over: to their own chat's tester only. Its
    requests go through the proxy like the model's, so on the real app a change still waits for the yes."""
    if not TESTER_URL:
        raise HTTPException(404, "This server has no app tester")
    try:
        response = _tester().post("/view/input", json={"user": user["id"], "thread": thread_id, "event": body.event},
                                  headers={"Authorization": f"Bearer {tester_token()}"})
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Couldn't reach the app tester: {e}")
    if response.status_code != 200:
        try:
            detail = response.json().get("detail")
        except ValueError:
            detail = None
        raise HTTPException(400 if response.status_code < 500 else 502, str(detail or "The app tester didn't take that"))
    return {"ok": True}


@router.get("/view/{thread_id}/state")
def view_state(thread_id: str, user: dict = Depends(current_user)):
    try:
        response = _tester().get("/view/state", params={"user": user["id"], "thread": thread_id},
                                 headers={"Authorization": f"Bearer {tester_token()}"}) if TESTER_URL else None
    except httpx.HTTPError:
        response = None
    if response is None or response.status_code != 200:
        return {"tabs": [], "width": 0, "height": 0}
    return response.json()


# --- For the tools (tools/app_tester.py) -------------------------------------------------------


class Backend:
    TesterError = TesterError

    @staticmethod
    def enabled() -> bool:
        return enabled()

    @staticmethod
    def start(user_id: str, app_id: str, thread_id: str, scheme: str, copy: bool = True) -> Session:
        return start(user_id, app_id, thread_id, scheme, copy)

    @staticmethod
    def end(user_id: str, thread_id: str) -> Session | None:
        return end(user_id, thread_id)

    @staticmethod
    def act(user_id: str, thread_id: str, action: str, args: dict) -> dict:
        return act(user_id, thread_id, action, args)

    @staticmethod
    def take_blocked(user_id: str, thread_id: str) -> tuple[list[str], str]:
        return take_blocked(user_id, thread_id)

    @staticmethod
    def set_writes(user_id: str, thread_id: str, allowed: bool):
        set_writes(user_id, thread_id, allowed)

    @staticmethod
    def page_note(config) -> str:
        """Waits for the page's build; why it failed, if it did (the last good page is what's served then)"""
        from labb.server.app_tools import app_toolset
        configurable = (config or {}).get("configurable") or {}
        app_id, user_id = configurable["app"]["id"], configurable["user_id"]
        backend = app_toolset.backend
        page = backend._page(app_id, user_id, wait=True)
        if page and page.get("page") and page.get("ok") is False:
            return backend._page_failed(app_id, user_id, page.get("error") or "") + "\n\nWhat's served now:\n"
        return ""


def _connect():
    from labb.tools import app_tester as tester_toolset
    tester_toolset.backend = Backend()


_connect()
