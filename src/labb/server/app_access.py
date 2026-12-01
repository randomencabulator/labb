"""Who may open an app: anyone (the default), anyone with an account on this labb, or only its owner.
Instead of an app making its own sign-in, it can sit behind labb's.

This works where apps have a name each (APP_PUBLIC_URL=https://{app}.example.com), through the app
router (app-router/Caddyfile), which asks `GET /app-auth/check` about every request first:

- An app anyone may open: yes, at once.
- Otherwise the request needs the app's own sign-in cookie (`labb_app`, set on the app's name only).
  Opening a page without one goes to labb (`/app-auth/start`, on labb's own address, where labb's
  cookie is), which logs in if need be, checks who may open the app, and sends the browser back to
  the app's `/__labb/login` with a one-time code. The router passes that path to labb rather than
  to the app; labb swaps the code for the cookie and goes on to the page that was asked for.
- Other requests without it (fetch(), images…) are answered 401.

labb's own cookie never goes to an app's name, and the router takes `labb_app` out of what it passes
to the app, so an app never sees a session it could use. What it gets is who it is: the router puts
the `X-Labb-User` (username) and `X-Labb-User-Id` headers on each request (taking any the browser
sent out first), and `/__labb/me` answers the same to the app's pages, as JSON.

An app's sign-in lasts as long as the labb session it came from: logging out of labb signs out of
its apps too, and a change of who may open an app counts at once (within CACHE_SECONDS).
"""

import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel

from labb.chats import conn, lock
from labb.server import auth
from labb.server.apps import APP_ID, APP_PUBLIC_URL, checked, forward
from labb.server.auth_routes import authenticate, current_user, session_token

MODES = {
    "anyone": "Anyone with the link",
    "labb": "Anyone with an account on this labb",
    "owner": "Only you",
}
COOKIE = "labb_app"
# The one-time code from labb to the app's name is good this long
CODE_SECONDS = 60
# How long the router's answers are kept (a change of who may open it counts this soon)
CACHE_SECONDS = 10
# labb's own address, for the browser: LABB_PUBLIC_URL, else the one the owner's browser had
PUBLIC_URL = os.getenv("LABB_PUBLIC_URL", "").strip().rstrip("/")
ORIGIN = re.compile(r"https?://[A-Za-z0-9.-]+(:\d{1,5})?|https?://\[[0-9A-Fa-f:.]+\](:\d{1,5})?")

with lock, conn:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS app_access (app_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, mode TEXT NOT NULL, "
        "labb_url TEXT NOT NULL DEFAULT '', changed_at TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS app_logins (code_hash TEXT PRIMARY KEY, app_id TEXT NOT NULL, session_hash TEXT NOT NULL, "
        "next TEXT NOT NULL, expires_at TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS app_sessions (token_hash TEXT PRIMARY KEY, app_id TEXT NOT NULL, session_hash TEXT NOT NULL, "
        "created_at TEXT NOT NULL)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS app_sessions_by_app ON app_sessions (app_id)")

_cache_lock = threading.Lock()
# app id → (mode, owner, labb url, when)
_rules: dict[str, tuple[str, str, str, float]] = {}
# (app id, cookie's hash) → (user or None, when)
_seen: dict[tuple[str, str], tuple[dict | None, float]] = {}


def available() -> bool:
    """Only where apps have a name each: on a port of labb's own name, labb's cookie is the app's too"""
    return "{app}" in APP_PUBLIC_URL


def rule(app_id: str) -> tuple[str, str, str]:
    """Who may open it (mode), its owner and labb's address for it"""
    with _cache_lock:
        if (found := _rules.get(app_id)) and time.monotonic() - found[3] < CACHE_SECONDS:
            return found[:3]
    with lock:
        row = conn.execute("SELECT mode, owner_id, labb_url FROM app_access WHERE app_id = ?", (app_id,)).fetchone()
    found = (row[0], row[1], row[2]) if row else ("anyone", "", "")
    with _cache_lock:
        _rules[app_id] = (*found, time.monotonic())
    return found


def mode_of(app_id: str) -> str:
    return rule(app_id)[0]


def set_mode(app_id: str, owner_id: str, mode: str, labb_url: str = ""):
    with lock, conn:
        if mode == "anyone":
            conn.execute("DELETE FROM app_access WHERE app_id = ?", (app_id,))
            conn.execute("DELETE FROM app_sessions WHERE app_id = ?", (app_id,))
        else:
            conn.execute(
                "INSERT INTO app_access (app_id, owner_id, mode, labb_url, changed_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (app_id) DO UPDATE SET owner_id = excluded.owner_id, mode = excluded.mode, "
                "labb_url = CASE WHEN excluded.labb_url = '' THEN app_access.labb_url ELSE excluded.labb_url END, "
                "changed_at = excluded.changed_at",
                (app_id, owner_id, mode, labb_url, auth.stamp(auth.now())),
            )
    forget(app_id)


def forget(app_id: str):
    with _cache_lock:
        _rules.pop(app_id, None)
        for key in [key for key in _seen if key[0] == app_id]:
            del _seen[key]


def app_deleted(app_id: str):
    set_mode(app_id, "", "anyone")


def may_open(mode: str, owner_id: str, user: dict | None) -> bool:
    if mode == "anyone":
        return True
    if not user or user.get("disabled"):
        return False
    return mode == "labb" or user["id"] == owner_id


def labb_url(stored: str) -> str:
    return PUBLIC_URL or stored


def app_url(app_id: str) -> str:
    return APP_PUBLIC_URL.replace("{app}", app_id)


def safe_next(path: str | None) -> str:
    """Only a path on the same name: never another site to be sent on to"""
    if not path or not path.startswith("/") or path.startswith("//") or "\\" in path or any(ord(c) < 32 for c in path):
        return "/"
    return path


def _user_for_cookie(app_id: str, token: str) -> dict | None:
    """Whose sign-in this is, while the labb session it came from lasts"""
    key = (app_id, auth.digest(token))
    with _cache_lock:
        if (found := _seen.get(key)) and time.monotonic() - found[1] < CACHE_SECONDS:
            return found[0]
    with lock:
        row = conn.execute(
            "SELECT w.user_id, w.expires_at FROM app_sessions s JOIN web_sessions w ON w.token_hash = s.session_hash "
            "WHERE s.token_hash = ? AND s.app_id = ?", (key[1], app_id),
        ).fetchone()
    user = None
    if row and datetime.fromisoformat(row[1]) >= auth.now():
        found_user = auth.get_user(row[0])
        user = found_user if found_user and not found_user["disabled"] else None
    with _cache_lock:
        if len(_seen) > 10_000:
            _seen.clear()
        _seen[key] = (user, time.monotonic())
    return user


def is_navigation(request: Request) -> bool:
    if mode := request.headers.get("sec-fetch-mode"):
        return mode == "navigate"
    return request.headers.get("x-forwarded-method", "GET") == "GET" and "text/html" in request.headers.get("accept", "")


def page(title: str, text: str, status: int, link: tuple[str, str] | None = None) -> HTMLResponse:
    """A plain page for the browser, on the app's name or labb's"""
    esc = lambda s: s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    more = f'<p><a href="{esc(link[0])}">{esc(link[1])}</a></p>' if link else ""
    return HTMLResponse(
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>{esc(title)}</title><style>body{{font:16px/1.5 system-ui,sans-serif;max-width:32rem;margin:15vh auto;"
        f"padding:0 1.5rem;color:#222}}@media(prefers-color-scheme:dark){{body{{background:#111;color:#ddd}}a{{color:#8bf}}}}</style>"
        f"<h1 style='font-size:1.3rem'>{esc(title)}</h1><p>{esc(text)}</p>{more}",
        status_code=status, headers={"Cache-Control": "no-store"},
    )


router = APIRouter()


# --- The owner's setting, on the app's page ----------------------------------------------------

class AccessChange(BaseModel):
    mode: Literal["anyone", "labb", "owner"]
    # labb's address as the owner's browser has it, where people who open the app are sent to log in
    origin: str = ""


def access_state(app_id: str) -> dict:
    return {
        "mode": mode_of(app_id),
        "modes": [{"name": name, "label": label} for name, label in MODES.items()],
        "available": available(),
    }


@router.get("/apps/{app_id}/access")
async def get_access(app_id: str, user: dict = Depends(current_user)):
    await forward("GET", f"/apps/{checked(app_id)}", params={"owner": user["id"]})
    return access_state(app_id)


@router.put("/apps/{app_id}/access")
async def put_access(app_id: str, body: AccessChange, user: dict = Depends(current_user)):
    await forward("GET", f"/apps/{checked(app_id)}", params={"owner": user["id"]})
    if body.mode != "anyone" and not available():
        raise HTTPException(409, "labb's sign-in needs apps at a name each (APP_PUBLIC_URL=https://{app}.example.com, "
                                 "with the app router): see the guide, Apps")
    origin = body.origin.strip().rstrip("/")
    if origin and not ORIGIN.fullmatch(origin):
        raise HTTPException(422, "origin is labb's address, like https://labb.example.com")
    if body.mode != "anyone" and not (PUBLIC_URL or origin or rule(app_id)[2]):
        raise HTTPException(422, "labb's address is needed (origin), or set LABB_PUBLIC_URL")
    set_mode(app_id, user["id"], body.mode, origin)
    return access_state(app_id)


# --- The app router's question, about every request to an app ----------------------------------

@router.get("/app-auth/check", include_in_schema=False)
def check(request: Request, app: str = ""):
    """200 to let it through (with who it is), else what the browser gets instead"""
    if not APP_ID.fullmatch(app):
        return Response("No such app", 404)
    mode, owner, stored_url = rule(app)
    if mode == "anyone":
        return Response(status_code=200)
    token = request.cookies.get(COOKIE)
    user = _user_for_cookie(app, token) if token else None
    if user and may_open(mode, owner, user):
        return Response(status_code=200, headers={"X-Labb-User": user["username"], "X-Labb-User-Id": user["id"]})
    if user:
        return page("Not yours to open", f"You're logged in to labb as {user['username']}, and only this app's owner "
                    "may open it.", 403)
    where = labb_url(stored_url)
    if not is_navigation(request) or not where:
        return JSONResponse({"detail": "Log in to labb to use this app"}, 401, headers={"Cache-Control": "no-store"})
    next_path = safe_next(request.headers.get("x-forwarded-uri"))
    return RedirectResponse(f"{where}/app-auth/start?app={app}&next={quote(next_path, safe='')}", 302,
                            headers={"Cache-Control": "no-store"})


# --- On labb's own address: who it is, and the way back to the app ------------------------------

@router.get("/app-auth/start", include_in_schema=False)
def start(request: Request, app: str = "", next: str = "/"):
    if not APP_ID.fullmatch(app) or not available():
        return page("No such app", "There's no app at this address.", 404)
    mode, owner, _ = rule(app)
    next_path = safe_next(next)
    if mode == "anyone":
        return RedirectResponse(f"{app_url(app)}{next_path}", 302)
    user = authenticate(request)
    token = session_token(request)
    if not user or not token:
        # The login page, which comes back here once logged in
        back = f"/app-auth/start?app={app}&next={quote(next_path, safe='')}"
        return RedirectResponse(f"/?then={quote(back, safe='')}", 302, headers={"Cache-Control": "no-store"})
    if not may_open(mode, owner, user):
        return page("Not yours to open", f"You're logged in to labb as {user['username']}, and only this app's owner "
                    "may open it.", 403, ("/", "Back to labb"))
    code = secrets.token_urlsafe(32)
    with lock, conn:
        conn.execute("DELETE FROM app_logins WHERE expires_at < ?", (auth.stamp(auth.now()),))
        conn.execute(
            "INSERT INTO app_logins (code_hash, app_id, session_hash, next, expires_at) VALUES (?, ?, ?, ?, ?)",
            (auth.digest(code), app, auth.digest(token), next_path,
             auth.stamp(auth.now() + timedelta(seconds=CODE_SECONDS))),
        )
    return RedirectResponse(f"{app_url(app)}/__labb/login?code={quote(code, safe='')}", 302,
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


def app_of(request: Request) -> str:
    """The app whose name the browser asked at: the router says (X-Labb-App), and it's the host's first label"""
    app = request.headers.get("x-labb-app", "")
    host = request.headers.get("host", "")
    if not APP_ID.fullmatch(app) or not host.startswith(f"{app}."):
        raise HTTPException(404, "Not found")
    return app


@router.get("/__labb/login", include_in_schema=False)
def app_login(request: Request, code: str = ""):
    """On the app's name (through the router): the code from labb, for the app's own cookie"""
    app = app_of(request)
    with lock, conn:
        row = conn.execute("SELECT app_id, session_hash, next, expires_at FROM app_logins WHERE code_hash = ?",
                           (auth.digest(code),)).fetchone()
        conn.execute("DELETE FROM app_logins WHERE code_hash = ?", (auth.digest(code),))
    if not row or row[0] != app or datetime.fromisoformat(row[3]) < auth.now():
        return page("That sign-in link has run out", "Open the app again to sign in.", 400, ("/", "Open the app"))
    token = secrets.token_urlsafe(32)
    with lock, conn:
        conn.execute("DELETE FROM app_sessions WHERE session_hash NOT IN (SELECT token_hash FROM web_sessions)")
        conn.execute("INSERT INTO app_sessions (token_hash, app_id, session_hash, created_at) VALUES (?, ?, ?, ?)",
                     (auth.digest(token), app, row[1], auth.stamp(auth.now())))
    response = RedirectResponse(safe_next(row[2]), 302, headers={"Cache-Control": "no-store"})
    response.set_cookie(COOKIE, token, httponly=True, samesite="lax", secure=APP_PUBLIC_URL.startswith("https:"), path="/",
                        max_age=auth.session_days() * 24 * 3600)
    return response


@router.get("/__labb/me", include_in_schema=False)
def app_me(request: Request):
    """For the app's pages: who's signed in (null when anyone may open it and nobody is)"""
    app = app_of(request)
    token = request.cookies.get(COOKIE)
    user = _user_for_cookie(app, token) if token else None
    return {"user": {"id": user["id"], "username": user["username"]} if user else None, "access": mode_of(app)}


@router.get("/__labb/logout", include_in_schema=False)
def app_logout(request: Request):
    """Signs out of this app only (labb's session goes on): the next page asks labb again"""
    app = app_of(request)
    if token := request.cookies.get(COOKIE):
        with lock, conn:
            conn.execute("DELETE FROM app_sessions WHERE token_hash = ? AND app_id = ?", (auth.digest(token), app))
        forget(app)
    if mode_of(app) == "anyone":
        response = RedirectResponse("/", 302)
    else:
        response = page("Signed out", "You're signed out of this app. labb keeps you logged in, so opening it again "
                        "signs you in again; log out of labb to sign out of everything.", 200, ("/", "Open the app"))
    response.delete_cookie(COOKIE, path="/")
    return response
