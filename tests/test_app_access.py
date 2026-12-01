"""Apps behind labb's sign-in (server/app_access.py): who may open an app, the app router's question
about each request (/app-auth/check), and the hand-off from labb's address to the app's own cookie."""

from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from labb.server import app_access, apps, auth

APP = "0123456789ac"
OTHER = "0123456789ad"
LABB = "https://labb.example.com"
HOST = f"{APP}.example.com"
PAGE = {"Sec-Fetch-Mode": "navigate", "Accept": "text/html"}


@pytest.fixture
def server():
    from labb.server import app as server
    return server


@pytest.fixture
def spawner(monkeypatch, accounts):
    """A stand-in spawner, with the admin's app"""
    owner = accounts["admin"][0]["id"]

    def handle(request: httpx.Request) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")
        if request.url.params.get("owner") != owner or parts[1] != APP:
            return httpx.Response(404, json={"detail": "No such app"})
        return httpx.Response(204 if request.method == "DELETE" else 200, json={"id": APP, "name": "Board", "owner": owner})

    monkeypatch.setattr(apps, "SPAWNER_URL", "http://spawner:4100")
    monkeypatch.setattr(apps, "client", httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    monkeypatch.setattr(app_access, "APP_PUBLIC_URL", "https://{app}.example.com")
    monkeypatch.setattr(app_access, "PUBLIC_URL", "")
    monkeypatch.setattr(app_access, "CACHE_SECONDS", 0)
    app_access.app_deleted(APP)
    yield
    app_access.app_deleted(APP)


def browser(server, user_id: str | None = None) -> TestClient:
    """A browser, logged in to labb as that user (its session cookie), not following redirects"""
    found = TestClient(server.app, follow_redirects=False)
    if user_id:
        found.cookies.set("labb_session", auth.create_session(user_id))
    return found


def router_asks(client: TestClient, uri: str = "/", app: str = APP, cookie: str | None = None, page: bool = True):
    """What the app router sends for a request to the app (forward_auth: a GET, the original's headers)"""
    headers = {"Host": f"{app}.example.com", "X-Forwarded-Uri": uri, "X-Forwarded-Method": "GET", **(PAGE if page else {})}
    if cookie:
        headers["Cookie"] = f"{app_access.COOKIE}={cookie}"
    return client.get(f"/app-auth/check?app={app}", headers=headers)


def sign_in(server, user_id: str, next_path: str = "/") -> tuple[httpx.Response, str]:
    """The whole way, as a browser logged in to labb: start, then the app's /__labb/login; its cookie"""
    labb = browser(server, user_id)
    sent = labb.get(f"/app-auth/start?app={APP}&next={next_path}")
    assert sent.status_code == 302, sent.text
    back = urlsplit(sent.headers["location"])
    assert f"{back.scheme}://{back.netloc}" == f"https://{HOST}" and back.path == "/__labb/login"
    landed = TestClient(server.app, follow_redirects=False).get(
        f"/__labb/login?{back.query}", headers={"Host": HOST, "X-Labb-App": APP})
    return landed, landed.cookies.get(app_access.COOKIE, "")


def test_an_app_anyone_may_open_is_let_through_with_nobody(client, spawner, server):
    state = client.get(f"/apps/{APP}/access").json()
    assert state["mode"] == "anyone" and state["available"] and [m["name"] for m in state["modes"]] == ["anyone", "labb", "owner"]
    allowed = router_asks(browser(server))
    assert allowed.status_code == 200 and "x-labb-user" not in allowed.headers


def test_only_the_owner_sets_it_and_only_with_apps_at_a_name_each(client, spawner, server, accounts, monkeypatch):
    member = TestClient(server.app, headers={"Authorization": f"Bearer {accounts['member'][1]}"})
    assert member.put(f"/apps/{APP}/access", json={"mode": "labb", "origin": LABB}).status_code == 404
    assert client.put(f"/apps/{APP}/access", json={"mode": "labb", "origin": "javascript:alert(1)"}).status_code == 422
    monkeypatch.setattr(app_access, "APP_PUBLIC_URL", "")
    refused = client.put(f"/apps/{APP}/access", json={"mode": "labb", "origin": LABB})
    assert refused.status_code == 409 and "APP_PUBLIC_URL" in refused.json()["detail"]


def test_a_page_of_an_app_behind_labb_goes_to_labb_to_log_in_and_back(client, spawner, server, accounts):
    assert client.put(f"/apps/{APP}/access", json={"mode": "labb", "origin": LABB}).json()["mode"] == "labb"
    anon = browser(server)
    # A page: to labb's address, with where it was going
    sent = router_asks(anon, "/board?week=2")
    assert sent.status_code == 302
    to = urlsplit(sent.headers["location"])
    assert f"{to.scheme}://{to.netloc}{to.path}" == f"{LABB}/app-auth/start"
    assert parse_qs(to.query) == {"app": [APP], "next": ["/board?week=2"]}
    # fetch() and the like: 401
    assert router_asks(anon, "/api/items", page=False).status_code == 401
    # Not logged in to labb either: its login page, which comes back to start
    login = anon.get(f"/app-auth/start?app={APP}&next=%2Fboard")
    assert login.status_code == 302 and unquote(login.headers["location"]).startswith(f"/?then=/app-auth/start?app={APP}")

    member = accounts["member"][0]
    landed, cookie = sign_in(server, member["id"], "%2Fboard%3Fweek%3D2")
    assert landed.status_code == 302 and landed.headers["location"] == "/board?week=2" and cookie
    allowed = router_asks(anon, "/board", cookie=cookie)
    assert allowed.status_code == 200
    assert allowed.headers["x-labb-user"] == "bob" and allowed.headers["x-labb-user-id"] == member["id"]
    me = TestClient(server.app).get("/__labb/me", headers={"Host": HOST, "X-Labb-App": APP, "Cookie": f"labb_app={cookie}"})
    assert me.json() == {"user": {"id": member["id"], "username": "bob"}, "access": "labb"}


def test_only_the_owner_when_its_only_theirs(client, spawner, server, accounts):
    client.put(f"/apps/{APP}/access", json={"mode": "owner", "origin": LABB})
    member, admin = accounts["member"][0], accounts["admin"][0]
    refused = browser(server, member["id"]).get(f"/app-auth/start?app={APP}")
    assert refused.status_code == 403 and "owner" in refused.text
    _, cookie = sign_in(server, admin["id"])
    assert router_asks(browser(server), cookie=cookie).headers["x-labb-user"] == "admin"
    # Signed in while anyone with an account could: that ends when it's only the owner's
    client.put(f"/apps/{APP}/access", json={"mode": "labb"})
    _, bobs = sign_in(server, member["id"])
    assert router_asks(browser(server), cookie=bobs).status_code == 200
    client.put(f"/apps/{APP}/access", json={"mode": "owner"})
    assert router_asks(browser(server), cookie=bobs).status_code == 403
    # Back to anyone: let through, and nobody's named
    client.put(f"/apps/{APP}/access", json={"mode": "anyone"})
    assert "x-labb-user" not in router_asks(browser(server), cookie=cookie).headers


def test_the_code_is_used_once_on_its_own_app_and_the_cookie_is_that_apps(client, spawner, server, accounts):
    client.put(f"/apps/{APP}/access", json={"mode": "labb", "origin": LABB})
    sent = browser(server, accounts["member"][0]["id"]).get(f"/app-auth/start?app={APP}")
    query = urlsplit(sent.headers["location"]).query
    app = TestClient(server.app, follow_redirects=False)
    # On another app's name, or labb's own, it's nothing
    assert app.get(f"/__labb/login?{query}", headers={"Host": f"{OTHER}.example.com", "X-Labb-App": OTHER}).status_code == 400
    assert app.get(f"/__labb/login?{query}", headers={"Host": "labb.example.com", "X-Labb-App": APP}).status_code == 404
    # Taken on another app's name, it's gone: not good on the right one after
    assert app.get(f"/__labb/login?{query}", headers={"Host": HOST, "X-Labb-App": APP}).status_code == 400
    # A cookie of this app's isn't another's
    client.put(f"/apps/{APP}/access", json={"mode": "labb", "origin": LABB})
    _, cookie = sign_in(server, accounts["member"][0]["id"])
    app_access.set_mode(OTHER, accounts["admin"][0]["id"], "labb", LABB)
    try:
        assert router_asks(browser(server), app=OTHER, cookie=cookie).status_code == 302
    finally:
        app_access.app_deleted(OTHER)


def test_logging_out_of_labb_signs_out_of_its_apps(client, spawner, server, accounts):
    client.put(f"/apps/{APP}/access", json={"mode": "labb", "origin": LABB})
    labb = browser(server, accounts["member"][0]["id"])
    code = urlsplit(labb.get(f"/app-auth/start?app={APP}").headers["location"]).query
    cookie = TestClient(server.app, follow_redirects=False).get(
        f"/__labb/login?{code}", headers={"Host": HOST, "X-Labb-App": APP}).cookies[app_access.COOKIE]
    assert router_asks(browser(server), cookie=cookie).status_code == 200
    auth.end_session(labb.cookies["labb_session"])
    assert router_asks(browser(server), cookie=cookie).status_code == 302


def test_where_it_goes_on_to_stays_on_the_apps_name():
    for bad in ("//evil.example", "https://evil.example", "/\\evil.example", "", None, "evil", "/a\nb"):
        assert app_access.safe_next(bad) == "/", bad
    assert app_access.safe_next("/board?week=2#x") == "/board?week=2#x"


def test_removing_the_app_forgets_who_may_open_it(client, spawner, server):
    client.put(f"/apps/{APP}/access", json={"mode": "owner", "origin": LABB})
    assert client.delete(f"/apps/{APP}").status_code == 204
    assert app_access.mode_of(APP) == "anyone"
