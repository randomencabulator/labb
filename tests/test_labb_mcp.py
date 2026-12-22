"""labb's MCP server `/mcp` (server/labb_mcp.py) and its OAuth sign-in (server/oauth.py, oauth_routes.py)"""

import json
import os
import secrets
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from conftest import ai
from labb.server import app as server
from labb.server import oauth
from test_server_mcp import connected  # noqa: F401  (the notes MCP server, whose add_note asks first)

BASE = "https://labb.test"
CLAUDE = "https://claude.ai/api/mcp/auth_callback"


@pytest.fixture(autouse=True)
def public_url():
    """By hand, not with monkeypatch: an autouse one would undo the tests' own patches after their fixtures' teardowns"""
    before = os.environ.get("LABB_PUBLIC_URL")
    os.environ["LABB_PUBLIC_URL"] = BASE
    yield
    if before is None:
        os.environ.pop("LABB_PUBLIC_URL", None)
    else:
        os.environ["LABB_PUBLIC_URL"] = before


def page(username: str, password: str) -> TestClient:
    """Logged in to the web page with the session cookie"""
    browser = TestClient(server.app)
    assert browser.post("/auth/login", json={"username": username, "password": password}, headers={"X-Labb": "1"}).status_code == 200
    return browser


def challenge(verifier: str) -> str:
    return oauth.challenge_of(verifier)


def signed_in(username="admin", password="admin-password", redirect=CLAUDE) -> dict:
    """A client registered, approved on the page, and its code traded: its tokens and client id"""
    anyone = TestClient(server.app)
    registered = anyone.post("/oauth/register", json={"client_name": "Claude", "redirect_uris": [redirect]})
    assert registered.status_code == 201, registered.text
    client_id = registered.json()["client_id"]
    verifier = secrets.token_urlsafe(48)
    started = anyone.get("/oauth/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": redirect, "code_challenge": challenge(verifier),
        "code_challenge_method": "S256", "state": "s1", "scope": "labb offline_access", "resource": f"{BASE}/mcp"},
        follow_redirects=False)
    assert started.status_code == 302
    request_id = parse_qs(urlsplit(started.headers["location"]).query)["connect"][0]
    browser = page(username, password)
    assert browser.get(f"/oauth/requests/{request_id}").json()["client_name"] == "Claude"
    back = browser.post(f"/oauth/requests/{request_id}", json={"approve": True}, headers={"X-Labb": "1"}).json()["redirect"]
    sent = parse_qs(urlsplit(back).query)
    assert back.startswith(redirect) and sent["state"] == ["s1"]
    tokens = anyone.post("/oauth/token", data={"grant_type": "authorization_code", "code": sent["code"][0], "client_id": client_id,
                                               "redirect_uri": redirect, "code_verifier": verifier})
    assert tokens.status_code == 200, tokens.text
    return {**tokens.json(), "client_id": client_id, "code": sent["code"][0], "verifier": verifier}


def mcp(token: str, method: str, params: dict | None = None):
    return TestClient(server.app).post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                                       headers={"Authorization": f"Bearer {token}"})


def tool(token: str, name: str, args: dict) -> dict:
    answer = mcp(token, "tools/call", {"name": name, "arguments": args})
    assert answer.status_code == 200, answer.text
    return answer.json()["result"]


def text(result: dict) -> str:
    return result["content"][0]["text"]


def test_clients_find_where_to_sign_in():
    anyone = TestClient(server.app)
    refused = anyone.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert refused.status_code == 401
    assert f'resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp"' in refused.headers["www-authenticate"]
    resource = anyone.get("/.well-known/oauth-protected-resource/mcp").json()
    assert resource["resource"] == f"{BASE}/mcp" and resource["authorization_servers"] == [BASE]
    metadata = anyone.get("/.well-known/oauth-authorization-server").json()
    assert metadata["issuer"] == BASE and metadata["code_challenge_methods_supported"] == ["S256"]
    assert metadata["registration_endpoint"] == f"{BASE}/oauth/register"
    assert metadata["token_endpoint_auth_methods_supported"] == ["none"]


def test_only_claude_and_loopback_can_be_sent_back_to():
    anyone = TestClient(server.app)
    assert anyone.post("/oauth/register", json={"redirect_uris": ["https://evil.example/cb"]}).json()["error"] == "invalid_redirect_uri"
    assert anyone.post("/oauth/register", json={"redirect_uris": ["http://localhost:53682/callback"]}).status_code == 201
    # A loopback client comes back on whatever port it listens on this time
    assert oauth.redirect_matches("http://localhost:61000/callback", ["http://localhost:53682/callback"])
    assert not oauth.redirect_matches("http://localhost:61000/other", ["http://localhost:53682/callback"])
    client_id = anyone.post("/oauth/register", json={"redirect_uris": [CLAUDE]}).json()["client_id"]
    elsewhere = anyone.get("/oauth/authorize", params={"client_id": client_id, "redirect_uri": "https://evil.example/cb",
                                                       "response_type": "code"}, follow_redirects=False)
    assert elsewhere.status_code == 400 and "evil" not in elsewhere.headers.get("location", "")
    without_pkce = anyone.get("/oauth/authorize", params={"client_id": client_id, "redirect_uri": CLAUDE, "response_type": "code"},
                              follow_redirects=False)
    assert parse_qs(urlsplit(without_pkce.headers["location"]).query)["error"] == ["invalid_request"]


def test_signing_in_and_using_labb(accounts):
    tokens = signed_in()
    assert tokens["access_token"].startswith("lbo_") and tokens["refresh_token"].startswith("lbr_")
    started = mcp(tokens["access_token"], "initialize", {"protocolVersion": "2025-06-18"}).json()["result"]
    assert started["serverInfo"]["name"] == "labb" and started["protocolVersion"] == "2025-06-18"
    listed = {t["name"]: t for t in mcp(tokens["access_token"], "tools/list").json()["result"]["tools"]}
    assert listed["labb_get"]["annotations"]["readOnlyHint"] and listed["labb_delete"]["annotations"]["destructiveHint"]

    found = text(tool(tokens["access_token"], "find_labb_routes", {"query": "memories"}))
    assert "/memories" in found and "/keys" not in found
    made = tool(tokens["access_token"], "labb_send", {"method": "POST", "path": "/memories", "body": {"text": "Likes tea"}})
    assert not made["isError"], text(made)
    assert "Likes tea" in text(tool(tokens["access_token"], "labb_get", {"path": "/memories"}))
    # As the admin: an admin's routes too
    assert not tool(tokens["access_token"], "labb_get", {"path": "/admin/users"})["isError"]
    # Never what makes keys or signs in
    for path in ("/keys", "/auth/status", "/oauth/grants", "/mcp", "/admin/keys", "/apps/../keys", "/app-auth/start", "/__labb/login"):
        refused = tool(tokens["access_token"], "labb_get", {"path": path})
        assert refused["isError"], path


def test_a_members_token_is_a_member(accounts):
    tokens = signed_in("bob", "bob-password")
    refused = tool(tokens["access_token"], "labb_get", {"path": "/admin/users"})
    assert refused["isError"] and text(refused).startswith("403")


def test_codes_and_tokens_work_once_and_only_here(accounts):
    tokens = signed_in()
    anyone = TestClient(server.app)
    again = anyone.post("/oauth/token", data={"grant_type": "authorization_code", "code": tokens["code"], "client_id": tokens["client_id"],
                                              "redirect_uri": CLAUDE, "code_verifier": tokens["verifier"]})
    assert again.json()["error"] == "invalid_grant"
    # Not an API key, and not anywhere but /mcp
    assert TestClient(server.app).get("/threads", headers={"Authorization": f"Bearer {tokens['access_token']}"}).status_code == 401
    assert mcp(accounts["admin"][1], "tools/list").status_code == 401
    # A token for another resource isn't one for this server
    assert oauth.user_for_access(tokens["access_token"], "https://other.test/mcp") is None


def test_a_wrong_verifier_gets_nothing(accounts):
    anyone = TestClient(server.app)
    client_id = anyone.post("/oauth/register", json={"redirect_uris": [CLAUDE]}).json()["client_id"]
    verifier = secrets.token_urlsafe(48)
    started = anyone.get("/oauth/authorize", params={"response_type": "code", "client_id": client_id, "redirect_uri": CLAUDE,
                                                     "code_challenge": challenge(verifier), "code_challenge_method": "S256"},
                         follow_redirects=False)
    request_id = parse_qs(urlsplit(started.headers["location"]).query)["connect"][0]
    # An API key can't approve it: that takes the page
    keyed = TestClient(server.app, headers={"Authorization": f"Bearer {accounts['admin'][1]}"})
    assert keyed.post(f"/oauth/requests/{request_id}", json={"approve": True}).status_code == 403
    back = page("admin", "admin-password").post(f"/oauth/requests/{request_id}", json={"approve": True}, headers={"X-Labb": "1"}).json()
    code = parse_qs(urlsplit(back["redirect"]).query)["code"][0]
    wrong = anyone.post("/oauth/token", data={"grant_type": "authorization_code", "code": code, "client_id": client_id,
                                              "redirect_uri": CLAUDE, "code_verifier": secrets.token_urlsafe(48)})
    assert wrong.json()["error"] == "invalid_grant"


def test_denying_sends_the_no_back(accounts):
    anyone = TestClient(server.app)
    client_id = anyone.post("/oauth/register", json={"redirect_uris": [CLAUDE]}).json()["client_id"]
    started = anyone.get("/oauth/authorize", params={"response_type": "code", "client_id": client_id, "redirect_uri": CLAUDE, "state": "x",
                                                     "code_challenge": challenge("v" * 50), "code_challenge_method": "S256"},
                         follow_redirects=False)
    request_id = parse_qs(urlsplit(started.headers["location"]).query)["connect"][0]
    back = page("admin", "admin-password").post(f"/oauth/requests/{request_id}", json={"approve": False}, headers={"X-Labb": "1"}).json()
    assert parse_qs(urlsplit(back["redirect"]).query) == {"error": ["access_denied"], "error_description": ["The user didn't allow it"],
                                                          "state": ["x"]}


def test_refreshing_replaces_the_token_and_a_copy_ends_the_sign_in(accounts, monkeypatch):
    tokens = signed_in()
    anyone = TestClient(server.app)

    def refresh(token):
        return anyone.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": token, "client_id": tokens["client_id"]})

    newer = refresh(tokens["refresh_token"]).json()
    assert newer["access_token"] != tokens["access_token"] and newer["refresh_token"] != tokens["refresh_token"]
    assert mcp(newer["access_token"], "tools/list").status_code == 200
    # The old one again, after the grace a retry gets: a copy, so the whole sign-in ends
    monkeypatch.setattr(oauth, "REUSE_GRACE_SECONDS", -1)
    assert refresh(tokens["refresh_token"]).json()["error"] == "invalid_grant"
    assert mcp(newer["access_token"], "tools/list").status_code == 401
    assert refresh(newer["refresh_token"]).json()["error"] == "invalid_grant"


def test_disconnecting_in_settings(accounts):
    tokens = signed_in()
    browser = page("admin", "admin-password")
    grant = next(g for g in browser.get("/oauth/grants").json() if g["revoked_at"] is None)
    assert browser.delete(f"/oauth/grants/{grant['id']}", headers={"X-Labb": "1"}).status_code == 204
    assert mcp(tokens["access_token"], "tools/list").status_code == 401


def test_chatting_with_labbs_agent(accounts, fake_model):
    tokens = signed_in()
    fake_model(ai("Hello from labb"))
    answered = json.loads(text(tool(tokens["access_token"], "chat_with_labb", {"message": "hi", "wait_seconds": 20})))
    assert answered["status"] == "done" and answered["reply"] == "Hello from labb" and answered["thread_id"]
    # It's one of your chats, like the page's
    listed = text(tool(tokens["access_token"], "labb_get", {"path": "/threads"}))
    assert answered["thread_id"] in listed
    after = json.loads(text(tool(tokens["access_token"], "wait_for_labb", {"thread_id": answered["thread_id"]})))
    assert after["status"] == "done"


def test_a_reply_waiting_for_approval_goes_on_once_answered(connected, accounts, fake_model, monkeypatch):  # noqa: F811
    from labb import runner
    monkeypatch.setattr(runner, "name_chat", lambda thread_id, config: None)
    tokens = signed_in()
    fake_model(ai(tool_calls=[("mcp__notes__add_note", {"text": "bread"})]), ai("Added bread to your notes."))
    asked = json.loads(text(tool(tokens["access_token"], "chat_with_labb", {"message": "note bread", "wait_seconds": 20})))
    assert asked["status"] == "waiting_for_approval" and "bread" in asked["approval"]["detail"]
    # The wait again, from the reply's start: still the same question
    again = json.loads(text(tool(tokens["access_token"], "wait_for_labb", {"thread_id": asked["thread_id"], "wait_seconds": 5})))
    assert again["approval"]["approval_id"] == asked["approval"]["approval_id"]
    done = json.loads(text(tool(tokens["access_token"], "answer_labb_approval", {
        "thread_id": asked["thread_id"], "approval_id": asked["approval"]["approval_id"], "allow": True, "wait_seconds": 20})))
    assert done["status"] == "done" and done["reply"] == "Added bread to your notes."
    assert "mcp__notes__add_note" in done["tools_used"]


def test_the_mcp_sdks_own_client_signs_in_and_calls_a_tool(accounts):
    """As a real client does it: discovery from the 401, registering, PKCE, the page, the code"""
    import asyncio
    import httpx
    from mcp import ClientSession
    from mcp.client.auth import OAuthClientProvider
    from mcp.client.streamable_http import streamablehttp_client
    from mcp.shared.auth import OAuthClientMetadata

    class Memory:
        tokens = client = None

        async def get_tokens(self):
            return self.tokens

        async def set_tokens(self, tokens):
            self.tokens = tokens

        async def get_client_info(self):
            return self.client

        async def set_client_info(self, info):
            self.client = info

    browser = page("admin", "admin-password")
    came_back: dict = {}

    async def redirect_handler(url: str):
        sent = TestClient(server.app).get(url, follow_redirects=False)
        request_id = parse_qs(urlsplit(sent.headers["location"]).query)["connect"][0]
        back = browser.post(f"/oauth/requests/{request_id}", json={"approve": True}, headers={"X-Labb": "1"}).json()["redirect"]
        came_back.update({key: values[0] for key, values in parse_qs(urlsplit(back).query).items()})

    async def callback_handler():
        return came_back["code"], came_back.get("state")

    auth = OAuthClientProvider(f"{BASE}/mcp", OAuthClientMetadata(client_name="SDK test", redirect_uris=[CLAUDE]),
                               Memory(), redirect_handler, callback_handler)

    def factory(headers=None, timeout=None, auth=None):
        return httpx.AsyncClient(transport=httpx.ASGITransport(server.app), headers=headers, timeout=timeout, auth=auth)

    async def use():
        async with streamablehttp_client(f"{BASE}/mcp", auth=auth, httpx_client_factory=factory) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                names = {t.name for t in (await session.list_tools()).tools}
                result = await session.call_tool("labb_get", {"path": "/version"})
                return names, result

    names, result = asyncio.run(use())
    assert {"labb_get", "chat_with_labb"} <= names
    assert not result.isError and result.content[0].text


def test_a_slow_route_goes_on_after_the_tool_stops_waiting(monkeypatch):
    """A build takes minutes: the tool answers once it's waited long enough, and the build isn't cut off
    (on one event loop, as the server's: the test client ends its loop after each request)"""
    import asyncio
    from labb.server import labb_mcp
    finished = []

    async def slow_app(scope, receive, send):
        await asyncio.sleep(1)
        finished.append(scope[labb_mcp.MCP_USER]["id"])
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b"{}"})

    monkeypatch.setattr(labb_mcp, "CALL_SECONDS", 0.3)

    async def use():
        text_, failed = await labb_mcp.call_route({"app": slow_app, "user": {"id": "u1"}}, "POST", "/apps/x/build", None)
        assert "still going on" in text_ and not failed and not finished
        await asyncio.sleep(1.5)

    asyncio.run(use())
    assert finished == ["u1"]
