"""The app tester's server side (server/app_tester.py) and its tools (tools/app_tester.py), against a
stand-in spawner, tester service and app: what the page sends reaches only that chat's app, only as
allowed."""

import base64
import hashlib
import json

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from labb.server import app_tester, app_tools, apps, limits
from labb.tools import app_tester as tools
from labb.tools import offered_for

APP, OTHER_APP = "0123456789ab", "ba9876543210"
ME, SOMEONE = "user-1", "user-2"
SERVICE = "tester-service-token"


@pytest.fixture
def world(monkeypatch):
    """The spawner (ME owns APP and OTHER_APP), the tester service and the app: what each was asked"""
    state = {"status": "running", "owned": {APP, OTHER_APP}, "spawner": [], "tester": [], "app": [], "app_answer": None,
             "act": {"text": "Opened /\n\nPage: Board"},
             "scratch_made": 0, "scratch_gone": []}

    def spawner(request: httpx.Request) -> httpx.Response:
        state["spawner"].append(request)
        parts = request.url.path.strip("/").split("/")
        app_id = parts[1]
        if request.url.params.get("owner") != ME or app_id not in state["owned"]:
            return httpx.Response(404, json={"detail": "No such app"})
        app = {"id": app_id, "name": "Board", "status": state["status"], "detail": "", "legacy": False, "port": 9100,
               "upstream": f"http://labb-app-{app_id}:8080", "api_port": 9200, "api_upstream": f"http://labb-app-{app_id}-api:8080"}
        if len(parts) == 2:
            return httpx.Response(200, json=app)
        if parts[2] == "start":
            state["status"] = "running"
            return httpx.Response(200, json={**app, "status": "running"})
        if parts[2] == "scratch":
            if request.method == "DELETE":
                state["scratch_gone"].append(parts[3])
                return httpx.Response(204)
            if state.get("scratch_fails"):
                return httpx.Response(409, json={"detail": state["scratch_fails"]})
            state["scratch_made"] += 1
            copy_id = f"c{state['scratch_made']:011d}"
            return httpx.Response(200, json={"id": copy_id, "build": 1, "upstream": f"http://labb-app-{copy_id}:8080",
                                             "api_upstream": f"http://labb-app-{copy_id}-api:8080", "database": True, "api": True,
                                             "left_out": ["API_KEY"]})
        if parts[2] == "page":
            return httpx.Response(200, json=state.get("page") or {"page": True, "build": 1, "ok": True, "error": None})
        return httpx.Response(404)

    def tester(request: httpx.Request) -> httpx.Response:
        state["tester"].append(request)
        if request.headers.get("authorization") != f"Bearer {SERVICE}":
            return httpx.Response(401)
        if request.url.path == "/act":
            return httpx.Response(200, json=state["act"])
        if request.url.path == "/view/input":
            state.setdefault("inputs", []).append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})
        if request.url.path == "/view/frame":
            return httpx.Response(200, content=b"jpeg", headers={"content-type": "image/jpeg"})
        return httpx.Response(200 if request.method == "PUT" else 204, json={"ok": True} if request.method == "PUT" else None)

    def app(request: httpx.Request) -> httpx.Response:
        state["app"].append(request)
        if state["app_answer"]:
            return state["app_answer"](request)
        return httpx.Response(200, text="<h1>Board</h1>", headers={"content-type": "text/html"})

    spawner_client = httpx.Client(transport=httpx.MockTransport(spawner))
    monkeypatch.setattr(apps, "SPAWNER_URL", "http://spawner:4100")
    monkeypatch.setattr(apps, "SPAWNER_TOKEN", "secret")
    monkeypatch.setattr(app_tools.httpx, "request", spawner_client.request)
    monkeypatch.setattr(app_tester, "TESTER_URL", "http://app-tester:3100")
    monkeypatch.setattr(app_tester, "TESTER_TOKEN", SERVICE)
    tester_client = httpx.Client(transport=httpx.MockTransport(tester), base_url="http://app-tester:3100")
    app_client = httpx.AsyncClient(transport=httpx.MockTransport(app), follow_redirects=False)
    monkeypatch.setattr(app_tester, "_tester", lambda: tester_client)
    monkeypatch.setattr(app_tester, "_upstream_client", lambda: app_client)
    monkeypatch.setattr(app_tester, "_sessions", {})
    monkeypatch.setattr(app_tester, "_chats", {})
    monkeypatch.setattr(limits, "_saved", {})
    # Closing other sessions happens in a thread of its own: here, at once
    monkeypatch.setattr(app_tester, "_later", lambda target, *args: target(*args))
    return state


def opened(world, thread="app-0123456789ab", app=APP, user=ME, copy=False) -> str:
    """A session's token, as the tester was given it: on the app itself unless `copy`"""
    app_tester.start(user, app, thread, "https", copy)
    return json.loads(world["tester"][-1].content)["token"]


@pytest.fixture
def proxy():
    app = FastAPI()
    app.include_router(app_tester.router)
    return TestClient(app)


def send(proxy, token, path="/", method="GET", target="front", headers=(), body=b"", service=SERVICE):
    return proxy.post("/app-tester/proxy", json={"target": target, "method": method, "path": path, "headers": [list(h) for h in headers],
                                                 "body": base64.b64encode(body).decode()},
                      headers={"Authorization": f"Bearer {service}", "X-Tester-Session": token})


def body_of(answer: dict) -> bytes:
    return base64.b64decode(answer["body"])


# --- Sessions -----------------------------------------------------------------------------------


def test_opening_tells_the_tester_where_the_app_is_and_keeps_only_a_hash(world):
    token = opened(world)
    put = world["tester"][-1]
    assert put.method == "PUT" and put.url.path == "/tester/session"
    assert json.loads(put.content) == {"user": ME, "thread": "app-0123456789ab", "token": token, "scheme": "https", "port": 9100, "api_port": 9200}
    session = app_tester.current(ME, "app-0123456789ab")
    assert session.token_hash == hashlib.sha256(token.encode()).hexdigest()
    assert token not in json.dumps(vars(session), default=str)


def test_opening_a_stopped_app_starts_it(world):
    world["status"] = "exited"
    opened(world)
    assert any(r.url.path.endswith("/start") for r in world["spawner"])


def test_someone_elses_app_doesnt_open(world):
    with pytest.raises(app_tester.TesterError, match="No such app"):
        app_tester.start(SOMEONE, APP, "app-0123456789ab", "https")


def test_one_tester_per_app_and_a_few_per_person(world, monkeypatch):
    first = opened(world, thread="app-0123456789ab")
    second = opened(world, thread="app-0123456789ab--s2")
    # The app's other chat gave it up, and the tester was told to close its tabs
    assert app_tester.current(ME, "app-0123456789ab") is None
    assert any(r.method == "DELETE" and r.url.params["thread"] == "app-0123456789ab" for r in world["tester"])
    assert first != second
    opened(world, thread="app-ba9876543210", app=OTHER_APP)
    monkeypatch.setattr(limits, "_saved", {"tester_per_person": 2})
    world["owned"].add("cccccccccccc")
    with pytest.raises(app_tester.TesterError, match="2 app testers open"):
        app_tester.start(ME, "cccccccccccc", "app-cccccccccccc", "https")
    # Refusing it changed nothing
    assert app_tester.current(ME, "app-0123456789ab--s2") and app_tester.current(ME, "app-ba9876543210")
    monkeypatch.setattr(limits, "_saved", {"tester_per_person": 5, "tester_total": 2})
    with pytest.raises(app_tester.TesterError, match="as many app testers"):
        app_tester.start(ME, "cccccccccccc", "app-cccccccccccc", "https")


def test_opening_again_in_a_chat_keeps_its_answer_but_not_its_token(world, proxy):
    old = opened(world)
    app_tester.set_writes(ME, "app-0123456789ab", True)
    new = opened(world)
    assert send(proxy, old).status_code == 401
    assert app_tester.current(ME, "app-0123456789ab").writes == "allowed"
    assert send(proxy, new).status_code == 200


def test_closing_ends_the_token(world, proxy):
    token = opened(world)
    app_tester.end(ME, "app-0123456789ab")
    assert send(proxy, token).status_code == 401
    assert world["tester"][-1].method == "DELETE"


def test_an_unused_session_runs_out(world, proxy, monkeypatch):
    token = opened(world)
    now = app_tester.time.monotonic()
    monkeypatch.setattr(app_tester.time, "monotonic", lambda: now + app_tester.SESSION_SECONDS + 1)
    assert send(proxy, token).status_code == 401


# --- The proxy -----------------------------------------------------------------------------------


def test_only_the_tester_service_with_a_session_gets_through(world, proxy):
    token = opened(world)
    assert send(proxy, token, service="wrong").status_code == 401
    assert send(proxy, "not-a-session").status_code == 401
    assert send(proxy, "").status_code == 401
    answer = send(proxy, token).json()
    assert answer["status"] == 200 and body_of(answer) == b"<h1>Board</h1>"


def test_without_a_service_token_nothing_gets_through(world, proxy, monkeypatch):
    token = opened(world)
    monkeypatch.setattr(app_tester, "TESTER_TOKEN", "")
    assert send(proxy, token, service="").status_code == 401


def test_only_paths_of_the_app(world, proxy):
    token = opened(world)
    for path in ["http://evil.example/", "//evil.example/x", "/a b", "/a\\b", "/a\nb", "x"]:
        assert send(proxy, token, path=path).status_code in (400, 422), path
    assert send(proxy, token, method="TRACE").status_code == 400
    send(proxy, token, path="/@evil.example/x?y=1")
    asked = world["app"][-1].url
    assert asked.host == f"labb-app-{APP}" and asked.port == 8080 and asked.path == "/@evil.example/x"


def test_the_api_port_goes_to_the_api(world, proxy):
    token = opened(world)
    send(proxy, token, path="/rest/items", target="api")
    assert world["app"][-1].url.host == f"labb-app-{APP}-api"


def test_redirects_go_back_to_the_page_unfollowed(world, proxy):
    token = opened(world)
    world["app_answer"] = lambda r: httpx.Response(302, headers={"location": "http://169.254.169.254/latest"})
    answer = send(proxy, token, path="/go").json()
    assert answer["status"] == 302 and ["location", "http://169.254.169.254/latest"] in answer["headers"]
    assert len(world["app"]) == 1


def test_labbs_cookies_and_who_is_asking_stay_out(world, proxy):
    token = opened(world)
    send(proxy, token, headers=[("Cookie", "labb_session=a; sid=1; __Host-labb_session=b"), ("X-Forwarded-For", "6.6.6.6"),
                                ("Host", "evil"), ("Authorization", "Bearer app-jwt"), ("Accept", "text/html")])
    sent = world["app"][-1].headers
    assert sent["cookie"] == "sid=1"
    assert "x-forwarded-for" not in sent and sent["host"] == f"labb-app-{APP}:8080"
    assert sent["authorization"] == "Bearer app-jwt" and sent["x-forwarded-proto"] == "https"
    send(proxy, token, headers=[("Cookie", "labb_session=a")])
    assert "cookie" not in world["app"][-1].headers


def test_writes_wait_for_the_users_yes(world, proxy):
    token = opened(world)
    for method in ("GET", "HEAD", "OPTIONS"):
        assert send(proxy, token, method=method).json()["status"] == 200
    answer = send(proxy, token, path="/api/items?x=1", method="POST", body=b'{"name": "x"}').json()
    assert answer["status"] == 403 and answer["blocked"] is True
    assert all(r.method != "POST" for r in world["app"])
    assert app_tester.take_blocked(ME, "app-0123456789ab") == (["POST /api/items"], "ask")
    assert app_tester.take_blocked(ME, "app-0123456789ab") == ([], "ask")
    app_tester.set_writes(ME, "app-0123456789ab", True)
    assert send(proxy, token, path="/api/items", method="DELETE").json()["status"] == 200
    assert world["app"][-1].method == "DELETE"


def test_a_deleted_app_stops_at_once(world, proxy, monkeypatch):
    token = opened(world)
    monkeypatch.setattr(app_tester, "CHECK_SECONDS", 0)
    world["owned"].discard(APP)
    assert send(proxy, token).status_code == 403
    assert app_tester.current(ME, "app-0123456789ab") is None
    assert send(proxy, token).status_code == 401


def test_too_big_too_slow_and_too_many(world, proxy, monkeypatch):
    token = opened(world)
    monkeypatch.setattr(app_tester, "MAX_RESPONSE", 10)
    world["app_answer"] = lambda r: httpx.Response(200, content=b"x" * 11)
    assert send(proxy, token).json()["status"] == 502

    def slow(request):
        raise httpx.ReadTimeout("slow", request=request)
    world["app_answer"] = slow
    assert send(proxy, token).json()["status"] == 504
    world["app_answer"] = None
    monkeypatch.setattr(limits, "_saved", {"tester_requests_per_minute": 10})
    codes = [send(proxy, token).status_code for _ in range(12)]
    assert 429 in codes


def test_compressed_answers_are_passed_on_plain(world, proxy):
    import gzip
    token = opened(world)
    world["app_answer"] = lambda r: httpx.Response(200, content=gzip.compress(b"hello"), headers={"content-encoding": "gzip"})
    answer = send(proxy, token).json()
    assert body_of(answer) == b"hello" and not any(name.lower() == "content-encoding" for name, _ in answer["headers"])


def test_test_users_it_signs_up_are_remembered(world, proxy):
    token = opened(world)
    app_tester.set_writes(ME, "app-0123456789ab", True)
    send(proxy, token, path="/auth/signup", method="POST", target="api", body=b'{"email": "tester+a@labb.test", "password": "x"}')
    assert app_tester.current(ME, "app-0123456789ab").accounts == ["tester+a@labb.test"]


# --- The tools -----------------------------------------------------------------------------------


def config(approve=None, **more):
    configurable = {"user_id": ME, "thread_id": "app-0123456789ab", "app": {"id": APP, "name": "Board"}, "app_tester": {"scheme": "https"}}
    if approve:
        configurable["approve"] = approve
    return {"configurable": {**configurable, **more}}


def test_offered_only_in_an_apps_chat_with_someone_there():
    assert "app_tester" in offered_for(config())
    without = offered_for({"configurable": {"user_id": ME, "app": {"id": APP, "name": "Board"}}})
    assert "app_tester" not in without
    elsewhere = offered_for({"configurable": {"user_id": ME, "app_tester": {"scheme": "https"}}})
    assert elsewhere is None or "app_tester" not in elsewhere
    agent = offered_for(config(agent={"id": "a", "toolsets": ["app_tester"]}))
    assert agent is None or "app_tester" not in agent


def test_the_tools_refuse_outside_an_apps_chat(world):
    for cfg in [{"configurable": {"user_id": ME, "thread_id": "x"}}, config(app_tester=None), config(agent={"id": "a"})]:
        assert tools.test_app_open.invoke({"path": "/"}, cfg).startswith("Error: the app tester only works")
        assert tools.test_app_click.invoke({"ref": 1}, cfg).startswith("Error: the app tester only works")


def test_open_then_act(world):
    text = tools.test_app_open.invoke({"path": "/", "real_data": True}, config())
    assert text == "[The app itself, with its real data: changing it asks the user.]\nOpened /\n\nPage: Board"
    act = json.loads(world["tester"][-1].content)
    assert act == {"user": ME, "thread": "app-0123456789ab", "action": "open", "args": {"path": "/"}}


def test_a_failed_page_build_is_said_and_the_last_good_one_opened(world):
    world["page"] = {"page": True, "build": 2, "ok": False, "error": "src/App.jsx: Unexpected token"}
    text = tools.test_app_open.invoke({"path": "/"}, config())
    assert "didn't build" in text and "Unexpected token" in text and text.endswith("Page: Board")


def test_writes_are_asked_once_per_session(world, proxy):
    asked = []

    def approve(detail, needed, always_ask, title="", view=None, handover=False):
        asked.append((detail, title, view))
        return "yes"

    tools.test_app_open.invoke({"path": "/", "real_data": True}, config(approve))
    token = app_tester.current(ME, "app-0123456789ab")
    tester_token = json.loads([r for r in world["tester"] if r.method == "PUT"][-1].content)["token"]
    send(proxy, tester_token, path="/api/items", method="POST")
    text = tools.test_app_click.invoke({"ref": 3}, config(approve))
    assert len(asked) == 1 and "POST /api/items" in asked[0][0] and asked[0][2] == "tester:app-0123456789ab"
    assert "do it again" in text and token.writes == "allowed"
    assert send(proxy, tester_token, path="/api/items", method="POST").json()["status"] == 200
    tools.test_app_click.invoke({"ref": 3}, config(approve))
    assert len(asked) == 1


def test_a_no_keeps_writes_blocked_without_asking_again(world, proxy):
    answers = []

    def approve(*args, **kwargs):
        answers.append(1)
        return ("no", "not my real data")

    tools.test_app_open.invoke({"path": "/", "real_data": True}, config(approve))
    tester_token = json.loads([r for r in world["tester"] if r.method == "PUT"][-1].content)["token"]
    send(proxy, tester_token, path="/api/items", method="POST")
    text = tools.test_app_click.invoke({"ref": 3}, config(approve))
    assert "didn't allow" in text and "not my real data" in text
    send(proxy, tester_token, path="/api/items", method="PATCH")
    text = tools.test_app_click.invoke({"ref": 3}, config(approve))
    assert len(answers) == 1 and "didn't allow changing" in text and "PATCH /api/items" in text


def test_without_anyone_to_ask_writes_stay_blocked(world, proxy):
    tools.test_app_open.invoke({"path": "/", "real_data": True}, config())
    tester_token = json.loads([r for r in world["tester"] if r.method == "PUT"][-1].content)["token"]
    send(proxy, tester_token, path="/api/items", method="POST")
    assert "isn't possible here" in tools.test_app_click.invoke({"ref": 3}, config())


def test_closing_lists_the_test_users(world, proxy):
    tools.test_app_open.invoke({"path": "/", "real_data": True}, config())
    app_tester.current(ME, "app-0123456789ab").accounts.append("tester+a@labb.test")
    assert "tester+a@labb.test" in tools.test_app_close.invoke({}, config())
    assert tools.test_app_click.invoke({"ref": 1}, config()) == "Error: the app tester isn't open in this chat: use test_app_open first"


def test_a_screenshot_goes_to_the_next_model_call(world):
    from langchain_core.messages import ToolMessage

    from labb.tools import browser
    tools.test_app_open.invoke({"path": "/"}, config())
    world["act"] = {"text": "Page: Board", "image": "aW1hZ2U="}
    text = tools.test_app_look.invoke({"screenshot": True}, config())
    assert text.endswith(browser.SCREENSHOT_NEXT)
    message = ToolMessage(text, tool_call_id="1", name="test_app_look")
    assert browser.screenshot_for([message], config()) == "aW1hZ2U="


# --- The live view -------------------------------------------------------------------------------


def test_the_live_view_is_the_users_own(world, client, accounts):
    response = client.get("/app-tester/view/app-0123456789ab/frame")
    assert response.status_code == 200 and response.content == b"jpeg"
    asked = world["tester"][-1]
    assert asked.url.params["user"] == accounts["admin"][0]["id"] and asked.url.params["thread"] == "app-0123456789ab"
    from fastapi.testclient import TestClient as Plain
    from labb.server import app as server
    assert Plain(server.app).get("/app-tester/view/app-0123456789ab/frame").status_code == 401


# --- All of it, for real: Chromium, the proxy over HTTP, an app server ---------------------------


def test_the_tester_and_the_proxy_together(world, monkeypatch, tmp_path):
    """The tester service's driver in a real Chromium sends the page's requests to the real proxy, which
    sends them to a real app server: the two halves agree, and a write waits for the yes"""
    pytest.importorskip("playwright")
    import asyncio
    import http.server
    import socket
    import threading

    import uvicorn

    from labb_browser.tester import AppTester

    got = []

    class App(http.server.BaseHTTPRequestHandler):
        def _send(self, status, body, kind="text/html", extra=()):
            data = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            for name, value in extra:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            got.append(("GET", self.path, self.headers.get("Cookie")))
            if self.path == "/api/items":
                return self._send(200, '["milk"]', "application/json", [("Set-Cookie", "seen=1; Path=/")])
            self._send(200, """<title>Board</title><ul id=l></ul><button onclick="fetch('/api/items', {method: 'POST'})
                .then(r => document.title = 'post ' + r.status)">Add</button>
                <script>fetch('/api/items').then(r => r.json()).then(x => l.textContent = x.join())</script>""")

        def do_POST(self):
            got.append(("POST", self.path, self.headers.get("Cookie")))
            self._send(201, "{}", "application/json")

        def log_message(self, *args):
            pass

    upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), App)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    upstream_url = f"http://127.0.0.1:{upstream.server_port}"
    # The stand-in spawner says the app is at that server, and the proxy talks to it for real
    monkeypatch.setattr(app_tester, "_upstream_client", lambda: httpx.AsyncClient(follow_redirects=False, trust_env=False))
    real_start = app_tester.start

    def start(*args):
        session = real_start(*args)
        session.upstream = upstream_url
        session.checked = float("inf")
        return session
    monkeypatch.setattr(app_tester, "start", start)

    proxy_app = FastAPI()
    proxy_app.include_router(app_tester.router)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(proxy_app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        pass

    loop = asyncio.new_event_loop()
    driver = AppTester(tmp_path, f"http://127.0.0.1:{port}/app-tester/proxy", SERVICE)

    def act(config_, action, args):
        return loop.run_until_complete(driver.act(ME, "app-0123456789ab", action, args))

    def put(**body):
        driver.set_up(body["user"], body["thread"], body["token"], body["scheme"], body["port"], body["api_port"])

    class Tester:
        """The tester service's endpoints, straight to the driver"""
        def request(self, method, path, json=None, params=None, headers=None):
            if path == "/tester/session" and method == "PUT":
                put(**json)
            elif path == "/act":
                return httpx.Response(200, json=act(None, json["action"], json["args"]))
            return httpx.Response(200, json={"ok": True})
    monkeypatch.setattr(app_tester, "_tester", lambda: Tester())

    asked = []

    def approve(detail, *args, **kwargs):
        asked.append(detail)
        return "yes"

    try:
        text = tools.test_app_open.invoke({"path": "/", "real_data": True}, config(approve))
        assert "Board" in text and "milk" in tools.test_app_wait.invoke({"text": "milk", "seconds": 5}, config(approve))
        ref = int(text.split("button \"Add\"")[0].rsplit("[", 1)[1].split("]")[0])
        first = tools.test_app_click.invoke({"ref": ref}, config(approve))
        assert len(asked) == 1 and "POST /api/items" in asked[0] and "do it again" in first
        assert ("POST", "/api/items", "seen=1") not in got
        tools.test_app_click.invoke({"ref": ref}, config(approve))
        tools.test_app_wait.invoke({"seconds": 0.5}, config(approve))
        # Through after the yes, with the cookie the app set
        assert ("POST", "/api/items", "seen=1") in got
        assert "post 201" in tools.test_app_look.invoke({}, config(approve))
    finally:
        loop.run_until_complete(driver.close())
        loop.close()
        server.should_exit = True
        upstream.shutdown()


def test_a_page_has_only_so_many_requests_on_their_way(world, proxy, monkeypatch):
    token = opened(world)
    session = app_tester.current(ME, "app-0123456789ab")
    session.in_flight = app_tester.MAX_IN_FLIGHT
    assert send(proxy, token).status_code == 429
    session.in_flight = 0
    assert send(proxy, token).json()["status"] == 200
    # Counted down again whatever happened
    world["app_answer"] = lambda r: (_ for _ in ()).throw(httpx.ConnectError("down", request=r))
    assert send(proxy, token).json()["status"] == 502
    assert session.in_flight == 0


def test_deleting_the_chat_or_the_app_ends_its_tester_at_once(world, proxy):
    token = opened(world, thread="app-0123456789ab")
    app_tester.chat_deleted(ME, "app-0123456789ab")
    assert send(proxy, token).status_code == 401
    assert world["tester"][-1].method == "DELETE" and world["tester"][-1].url.params["thread"] == "app-0123456789ab"
    # A chat without a tester asks nothing of the tester service
    asked = len(world["tester"])
    app_tester.chat_deleted(ME, "some-other-chat")
    assert len(world["tester"]) == asked
    token = opened(world, thread="app-0123456789ab--s2")
    other = opened(world, thread="app-ba9876543210", app=OTHER_APP)
    app_tester.app_deleted(APP)
    assert send(proxy, token).status_code == 401
    # Only that app's
    assert send(proxy, other).status_code == 200


def test_the_routes_that_delete_end_the_tester(world, client, accounts, monkeypatch):
    ended = []
    monkeypatch.setattr(app_tester, "chat_deleted", lambda user, thread: ended.append(("chat", user, thread)))
    monkeypatch.setattr(app_tester, "app_deleted", lambda app: ended.append(("app", app)))
    from labb import chats
    me = accounts["admin"][0]["id"]
    chats.touch("app-test-chat", "hi", user_id=me)
    assert client.delete("/threads/app-test-chat").status_code == 204
    assert ("chat", me, "app-test-chat") in ended
    from labb.server import apps_routes

    async def forward(*args, **kwargs):
        return httpx.Response(204)
    monkeypatch.setattr(apps_routes, "forward", forward)
    assert client.delete(f"/apps/{APP}").status_code == 204
    assert ("app", APP) in ended


# --- WebSockets ----------------------------------------------------------------------------------


@pytest.fixture
def echo_app():
    """An app with a WebSocket that echoes, and says which cookie and origin it got"""
    import asyncio
    import threading

    from websockets.asyncio.server import serve

    loop = asyncio.new_event_loop()
    ready, found = threading.Event(), {"seen": []}

    async def echo(connection):
        found["seen"].append({"path": connection.request.path, "headers": dict(connection.request.headers.raw_items())})
        async for message in connection:
            await connection.send(f"echo:{message}")

    async def main():
        async with serve(echo, "127.0.0.1", 0) as server:
            found["url"] = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            ready.set()
            await asyncio.Future()

    threading.Thread(target=lambda: loop.run_until_complete(main()), daemon=True).start()
    ready.wait(10)
    return found


def socket_session(world, echo_app):
    token = opened(world)
    session = app_tester.current(ME, "app-0123456789ab")
    session.upstream, session.checked = echo_app["url"], float("inf")
    return token, session


def connect(proxy, token, path="/ws", target="front", service=SERVICE, **headers):
    return proxy.websocket_connect(f"/app-tester/socket?target={target}&path={path}",
                                   headers={"Authorization": f"Bearer {service}", "X-Tester-Session": token, **headers})


def test_a_websocket_is_refused_without_both_tokens_or_with_a_bad_path(world, proxy, echo_app):
    from starlette.websockets import WebSocketDisconnect
    token, _ = socket_session(world, echo_app)
    for kwargs in [{"service": "wrong"}, {"token": "nope"}, {"path": "//evil.example/"}, {"target": "elsewhere"}]:
        with pytest.raises(WebSocketDisconnect):
            with connect(proxy, kwargs.pop("token", token), **kwargs):
                pass
    assert echo_app["seen"] == []


def test_websocket_messages_wait_for_the_users_yes(world, proxy, echo_app):
    token, session = socket_session(world, echo_app)
    with connect(proxy, token, path="/ws?room=1", **{"X-Page-Cookie": "sid=1; labb_session=x", "X-Page-Origin": "https://app.labb.test:9100"}) as ws:
        ws.send_text("hi")
        # Held back: nothing reached the app's socket, and the tools will ask
        import time
        time.sleep(0.3)
        assert app_tester.take_blocked(ME, "app-0123456789ab") == (["WebSocket message to /ws"], "ask")
        app_tester.set_writes(ME, "app-0123456789ab", True)
        ws.send_text("again")
        assert ws.receive_text() == "echo:again"
    seen = echo_app["seen"][-1]
    assert seen["path"] == "/ws?room=1"
    assert seen["headers"]["Cookie"] == "sid=1" and seen["headers"]["Origin"] == "https://app.labb.test:9100"
    assert session.sockets == 0


def test_an_origin_that_isnt_the_apps_isnt_passed_on(world, proxy, echo_app):
    token, _ = socket_session(world, echo_app)
    app_tester.set_writes(ME, "app-0123456789ab", True)
    with connect(proxy, token, **{"X-Page-Origin": "https://evil.example"}) as ws:
        ws.send_text("x")
        ws.receive_text()
    assert "Origin" not in echo_app["seen"][-1]["headers"]


def test_only_so_many_websockets_and_they_end_with_the_session(world, proxy, echo_app):
    from starlette.websockets import WebSocketDisconnect
    token, session = socket_session(world, echo_app)
    session.sockets = app_tester.MAX_SOCKETS
    with pytest.raises(WebSocketDisconnect):
        with connect(proxy, token):
            pass
    session.sockets = 0
    app_tester.set_writes(ME, "app-0123456789ab", True)
    with connect(proxy, token) as ws:
        ws.send_text("a")
        assert ws.receive_text() == "echo:a"
        app_tester.end(ME, "app-0123456789ab")
        with pytest.raises(WebSocketDisconnect):
            ws.receive_text()


def test_a_pages_websocket_end_to_end(world, monkeypatch, tmp_path):
    """Chromium's WebSocket, through the tester's relay and the server's, to an app's: held until the yes"""
    pytest.importorskip("playwright")
    import asyncio
    import socket
    import threading

    import uvicorn
    from websockets.asyncio.server import serve
    from websockets.datastructures import Headers
    from websockets.http11 import Response

    from labb_browser.tester import AppTester

    page = (b"<title>Live</title><button onclick=\"s.send('hi')\">Send</button><script>"
            b"const s = new WebSocket(`wss://${location.host}/ws`); s.onmessage = e => document.title = e.data;</script>")
    app_loop, ready, app_url = asyncio.new_event_loop(), threading.Event(), {}

    def http(connection, request):
        if request.headers.get("Upgrade", "").lower() != "websocket":
            return Response(200, "OK", Headers([("Content-Type", "text/html"), ("Content-Length", str(len(page)))]), page)

    async def echo(connection):
        async for message in connection:
            await connection.send(f"echo:{message}")

    async def app_main():
        async with serve(echo, "127.0.0.1", 0, process_request=http) as server:
            app_url["url"] = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            ready.set()
            await asyncio.Future()

    threading.Thread(target=lambda: app_loop.run_until_complete(app_main()), daemon=True).start()
    ready.wait(10)
    monkeypatch.setattr(app_tester, "_upstream_client", lambda: httpx.AsyncClient(follow_redirects=False, trust_env=False))
    real_start = app_tester.start

    def start(*args):
        session = real_start(*args)
        session.upstream, session.checked = app_url["url"], float("inf")
        return session
    monkeypatch.setattr(app_tester, "start", start)

    proxy_app = FastAPI()
    proxy_app.include_router(app_tester.router)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(proxy_app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        pass

    loop = asyncio.new_event_loop()
    driver = AppTester(tmp_path, f"http://127.0.0.1:{port}/app-tester/proxy", SERVICE)

    class Tester:
        def request(self, method, path, json=None, params=None, headers=None):
            if path == "/tester/session" and method == "PUT":
                driver.set_up(json["user"], json["thread"], json["token"], json["scheme"], json["port"], json["api_port"])
            elif path == "/act":
                return httpx.Response(200, json=loop.run_until_complete(driver.act(ME, "app-0123456789ab", json["action"], json["args"])))
            return httpx.Response(200, json={"ok": True})
    monkeypatch.setattr(app_tester, "_tester", lambda: Tester())
    asked = []

    def approve(detail, *args, **kwargs):
        asked.append(detail)
        return "yes"

    try:
        text = tools.test_app_open.invoke({"path": "/", "real_data": True}, config(approve))
        ref = int(text.split('button "Send"')[0].rsplit("[", 1)[1].split("]")[0])
        tools.test_app_click.invoke({"ref": ref}, config(approve))
        # The first message waited for the yes; the one after it went through
        assert len(asked) == 1 and "WebSocket message to /ws" in asked[0]
        tools.test_app_click.invoke({"ref": ref}, config(approve))
        assert "Page: echo:hi" in tools.test_app_wait.invoke({"text": "echo:hi", "seconds": 5}, config(approve))
    finally:
        loop.run_until_complete(driver.close())
        loop.close()
        server.should_exit = True


# --- Scratch copies ------------------------------------------------------------------------------


def test_by_default_it_tests_a_copy_where_writes_need_no_yes(world, proxy):
    asked = []
    text = tools.test_app_open.invoke({"path": "/"}, config(lambda *a, **k: asked.append(a) or "yes"))
    assert text.startswith("[A copy of the app with empty data") and "without API_KEY" in text
    session = app_tester.current(ME, "app-0123456789ab")
    assert session.scratch == "c00000000001" and session.upstream == "http://labb-app-c00000000001:8080"
    token = json.loads([r for r in world["tester"] if r.method == "PUT"][-1].content)["token"]
    assert send(proxy, token, path="/api/items", method="POST").json()["status"] == 200
    assert world["app"][-1].url.host == "labb-app-c00000000001" and world["app"][-1].method == "POST"
    assert send(proxy, token, path="/rest/items", target="api").json()["status"] == 200
    assert world["app"][-1].url.host == "labb-app-c00000000001-api"
    # Its users go with it: nothing to tell the person about
    send(proxy, token, path="/auth/signup", method="POST", target="api", body=b'{"email": "tester+a@labb.test"}')
    assert session.accounts == []
    tools.test_app_click.invoke({"ref": 1}, config(lambda *a, **k: asked.append(a) or "yes"))
    assert asked == []


def test_a_copy_keeps_its_own_address_when_looked_up_again(world, proxy, monkeypatch):
    token = opened(world, copy=True)
    monkeypatch.setattr(app_tester, "CHECK_SECONDS", 0)
    send(proxy, token)
    assert world["app"][-1].url.host == "labb-app-c00000000001"


def test_a_copy_goes_with_its_session(world):
    opened(world, copy=True)
    app_tester.end(ME, "app-0123456789ab")
    assert world["scratch_gone"] == ["c00000000001"]
    opened(world, copy=True)
    app_tester.chat_deleted(ME, "app-0123456789ab")
    assert world["scratch_gone"][-1] == "c00000000002"


def test_switching_to_real_data_removes_the_copy(world, proxy):
    opened(world, copy=True)
    token = opened(world, copy=False)
    assert world["scratch_gone"] == ["c00000000001"]
    assert app_tester.current(ME, "app-0123456789ab").scratch == ""
    assert send(proxy, token, method="POST").json()["blocked"] is True


def test_a_copy_another_chat_hands_over_isnt_removed(world, monkeypatch):
    opened(world, thread="app-0123456789ab", copy=True)
    # The spawner gives the app's other chat the copy it has (the same build)
    world["scratch_made"] -= 1
    opened(world, thread="app-0123456789ab--s2", copy=True)
    assert app_tester.current(ME, "app-0123456789ab--s2").scratch == "c00000000001"
    assert app_tester.current(ME, "app-0123456789ab") is None
    assert world["scratch_gone"] == []


def test_when_theres_no_copy_it_says_what_to_do(world):
    world["scratch_fails"] = "The app's migration 0002_bad.sql: relation \"nope\" does not exist failed on an empty database"
    text = tools.test_app_open.invoke({"path": "/"}, config())
    assert "couldn't make a copy" in text and "0002_bad.sql" in text and "real_data=true" in text
    assert app_tester.current(ME, "app-0123456789ab") is None


def test_taking_over_goes_to_the_users_own_tester(world, client, accounts):
    event = {"type": "click", "x": 10, "y": 20}
    assert client.post("/app-tester/view/app-0123456789ab/input", json={"event": event}).json() == {"ok": True}
    assert world["inputs"][-1] == {"user": accounts["admin"][0]["id"], "thread": "app-0123456789ab", "event": event}
    from fastapi.testclient import TestClient as Plain
    from labb.server import app as server
    assert Plain(server.app).post("/app-tester/view/app-0123456789ab/input", json={"event": event}).status_code == 401
