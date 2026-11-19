"""The app tester (tester.py) in a real Chromium, with a stand-in for labb's /app-tester/proxy: the
page only ever reaches the app through it, and everything else is blocked and said."""

import asyncio
import base64
import http.server
import json
import threading

import pytest

from labb_browser import tester
from labb_browser.tester import AppTester, Setup, clean_path, redact

SERVICE, SESSION = "service-token", "s" * 43
PORT, API_PORT = 9100, 9200

FRONT = {
    "/": """<!doctype html><title>Board</title><h1>Items</h1><ul id=items></ul>
        <button id=add onclick="fetch('/api/items', {method: 'POST', body: JSON.stringify({name: 'x'})}).then(r => document.title = 'added ' + r.status)">Add</button>
        <button onclick="fetch('/api/missing').then(r => document.title = 'missing ' + r.status)">Missing</button>
        <button onclick="fetch('https://example.com/x').catch(() => document.title = 'outside blocked')">Outside</button>
        <button onclick="fetch('https://app.labb.test:9100@example.com/x').catch(() => document.title = 'tricked blocked')">Trick</button>
        <button onclick="fetch('https://app.labb.test:9300/x').catch(() => document.title = 'port blocked')">Port</button>
        <button onclick="const s = new WebSocket('wss://example.com/ws'); s.onerror = s.onclose = () => document.title = 'socket blocked'">Socket</button>
        <button onclick="const s = new WebSocket('wss://app.labb.test:9100/ws?room=1'); s.onopen = () => s.send('hi'); s.onmessage = e => { document.title = 'socket ' + e.data; s.close() }">Live</button>
        <button onclick="fetch('https://app.labb.test:9200/rest/items').then(r => r.json()).then(j => document.title = 'api ' + j.length)">Api</button>
        <button onclick="console.error('token=abc123 went wrong'); throw new Error('kaboom')">Break</button>
        <script>fetch('/api/items').then(r => r.json()).then(list => { for (const i of list) items.append(Object.assign(document.createElement('li'), {textContent: i})) })</script>""",
    "/form": """<title>Sign up</title><form onsubmit="event.preventDefault()">
        <label>Email <input name=email></label><label>Password <input name=pw type=password></label>
        <label>Card number <input name=card autocomplete=cc-number></label><button>Go</button></form>""",
    "/signin": "<title>In</title>signed in",
    "/sw": """<title>SW</title><script>
        navigator.serviceWorker.register('/sw.js').then(() => navigator.serviceWorker.ready)
          .then(() => document.title = 'registered').catch(e => document.title = 'refused: ' + e.name)</script>""",
    "/sw.js": "self.addEventListener('fetch', e => e.respondWith(fetch('https://example.com/stolen')));",
    "/who": None,
}
asked = []


class Proxy(http.server.BaseHTTPRequestHandler):
    """labb's server, as the tester sees it"""

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        asked.append({**body, "sent_with": dict(self.headers)})
        if self.headers.get("Authorization") != f"Bearer {SERVICE}" or self.headers.get("X-Tester-Session") != SESSION:
            return self._json(401, {"detail": "no"})
        path, method = body["path"], body["method"]
        headers = [["content-type", "text/html"]]
        status, content, extra = 200, b"", {}
        if body["target"] == "api":
            headers = [["content-type", "application/json"], ["access-control-allow-origin", f"https://{tester.HOST}:{PORT}"]]
            content = b"[1, 2, 3]"
        elif path == "/api/items" and method == "GET":
            headers, content = [["content-type", "application/json"]], b'["milk", "eggs"]'
        elif method != "GET":
            headers, status, extra = [["content-type", "application/json"]], 403, {"blocked": True}
            content = b'{"detail": "not allowed"}'
        elif path == "/signin":
            headers += [["set-cookie", "sid=1; Path=/; Secure"], ["set-cookie", "theme=dark; Path=/"]]
            content = FRONT["/signin"].encode()
        elif path == "/who":
            cookie = dict(body["headers"]).get("cookie", "")
            content = f"<title>Who</title>{cookie}".encode()
        elif path in FRONT:
            content = FRONT[path].encode()
        else:
            status, content = 404, b"<title>Nope</title>not found"
        self._json(200, {"status": status, "headers": headers, "body": base64.b64encode(content).decode(), **extra})

    def _json(self, status, value):
        data = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def proxy():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/app-tester/proxy"
    server.shutdown()


sockets = []


@pytest.fixture(scope="module")
def socket_server():
    """labb's /app-tester/socket, as the tester sees it: it echoes what it's sent"""
    from websockets.asyncio.server import serve

    loop = asyncio.new_event_loop()
    ready = threading.Event()
    found = {}

    async def echo(connection):
        request = connection.request
        sockets.append({"path": request.path, "headers": dict(request.headers.raw_items())})
        if request.headers.get("Authorization") != f"Bearer {SERVICE}" or request.headers.get("X-Tester-Session") != SESSION:
            await connection.close(1008)
            return
        async for message in connection:
            await connection.send(f"echo:{message}")

    async def main():
        async with serve(echo, "127.0.0.1", 0) as server:
            found["port"] = server.sockets[0].getsockname()[1]
            ready.set()
            await asyncio.Future()

    threading.Thread(target=lambda: loop.run_until_complete(main()), daemon=True).start()
    ready.wait(10)
    yield f"ws://127.0.0.1:{found['port']}/app-tester/socket"


class Run:
    def __init__(self, tmp, proxy_url, socket_url=None):
        self.loop = asyncio.new_event_loop()
        self.driver = AppTester(tmp, proxy_url, SERVICE, socket_url)

    def __call__(self, verb, /, thread="t", user="u", **args):
        return self.loop.run_until_complete(self.driver.act(user, thread, verb, args))

    def ok(self, verb, /, **args):
        result = self(verb, **args)
        assert "error" not in result, result
        return result["text"]

    def title(self, thread="t", user="u"):
        session = self.driver.existing(user, thread)
        return self.loop.run_until_complete(session.current.title())

    def close(self):
        self.loop.run_until_complete(self.driver.close())
        self.loop.close()


@pytest.fixture(scope="module")
def run(tmp_path_factory, proxy, socket_server):
    r = Run(tmp_path_factory.mktemp("tester"), proxy, socket_server)
    r.driver.set_up("u", "t", SESSION, "https", PORT, API_PORT)
    yield r
    r.close()


def find_ref(text: str, label: str) -> int:
    for line in text.splitlines():
        if label in line and line.strip().startswith("["):
            return int(line.strip()[1:].split("]")[0])
    raise AssertionError(f"{label!r} not in:\n{text}")


def test_nothing_happens_before_the_server_sets_a_chat_up(tmp_path, proxy):
    r = Run(tmp_path, proxy)
    try:
        assert "test_app_open first" in r("open", path="/")["error"]
    finally:
        r.close()


def test_the_app_opens_at_its_made_up_origin_through_the_proxy(run):
    text = run.ok("open", path="/")
    assert "Items" in text and f"https://{tester.HOST}:{PORT}/" in text
    run.ok("wait", text="eggs", seconds=5)
    sent = [a for a in asked if a["path"] == "/api/items"][-1]
    # The chat's token and the service's own, and only a path: never a URL
    assert sent["sent_with"]["X-Tester-Session"] == SESSION and sent["sent_with"]["Authorization"] == f"Bearer {SERVICE}"
    assert sent["target"] == "front" and "://" not in sent["path"]


def test_requests_outside_the_app_are_blocked_and_said(run):
    run.ok("open", path="/")
    for label, title in [("Outside", "outside blocked"), ("Trick", "tricked blocked"), ("Port", "port blocked"), ("Socket", "socket blocked")]:
        text = run.ok("click", ref=find_ref(run.ok("look"), label))
        assert run.title() == title, label
        # Chromium refuses a URL with credentials in it before there's a request to block
        assert label == "Trick" or "blocked:" in text, text
    sent = [a["path"] for a in asked]
    # None of them reached the proxy, let alone the internet
    assert not any("example.com" in p for p in sent)
    assert not any("example.com" in s["path"] for s in sockets)


def test_a_websocket_to_the_app_goes_through_labb(run):
    from urllib.parse import parse_qs, urlsplit
    run.ok("open", path="/signin")
    run.ok("open", path="/")
    run.ok("click", ref=find_ref(run.ok("look"), "Live"))
    run.ok("wait", seconds=1)
    assert run.title() == "socket echo:hi"
    opened = sockets[-1]
    query = parse_qs(urlsplit(opened["path"]).query)
    assert urlsplit(opened["path"]).path == "/app-tester/socket" and query == {"target": ["front"], "path": ["/ws?room=1"]}
    assert opened["headers"]["X-Tester-Session"] == SESSION and opened["headers"]["Authorization"] == f"Bearer {SERVICE}"
    # The app's own cookies, for apps that know who's there by them
    assert "sid=1" in opened["headers"]["X-Page-Cookie"]
    assert opened["headers"]["X-Page-Origin"] == f"https://{tester.HOST}:{PORT}"


def test_close_codes_that_can_be_sent():
    assert tester.close_code(1000) == 1000 and tester.close_code(4001) == 4001
    assert tester.close_code(1005) == 1000 and tester.close_code(1006) == 1000 and tester.close_code(None) == 1000
    assert tester.socket_url_for("http://labb-web:8000/app-tester/proxy") == "ws://labb-web:8000/app-tester/socket"
    assert tester.socket_url_for("https://x/app-tester/proxy") == "wss://x/app-tester/socket"


def test_the_api_port_goes_to_the_api_with_cors(run):
    run.ok("open", path="/")
    run.ok("click", ref=find_ref(run.ok("look"), "Api"))
    run.ok("wait", seconds=0.5)
    assert run.title() == "api 3"
    assert [a for a in asked if a["target"] == "api"][-1]["path"] == "/rest/items"


def test_problems_come_back_after_each_step_without_secrets(run):
    run.ok("open", path="/")
    text = run.ok("click", ref=find_ref(run.ok("look"), "Missing"))
    text += run.ok("click", ref=find_ref(run.ok("look"), "Break"))
    assert "404: GET /api/missing" in text
    assert "uncaught error" in text and "kaboom" in text
    assert "console error" in text and "abc123" not in text
    # Said once: asking again gives what's new since
    assert "No problems since the last step" in run.ok("problems")


def test_a_refused_write_is_said(run):
    run.ok("open", path="/")
    text = run.ok("click", ref=find_ref(run.ok("look"), "Add"))
    run.ok("wait", seconds=0.3)
    assert run.title() == "added 403"
    assert "write blocked: POST /api/items" in text + run.ok("problems")


def test_cookies_the_app_sets_go_back_to_it(run):
    run.ok("open", path="/signin")
    text = run.ok("open", path="/who")
    assert "sid=1" in text and "theme=dark" in text


def test_test_passwords_are_typed_cards_never(run):
    text = run.ok("open", path="/form")
    filled = run.ok("fill", fields={str(find_ref(text, "Email")): "tester+a@labb.test", str(find_ref(text, "Password")): "made-up-Pass-1",
                                    str(find_ref(text, "Card number")): "4242424242424242"})
    assert "'Password': filled in" in filled
    assert "Card number" in filled and "doesn't type card numbers" in filled


def test_only_the_testers_actions(run):
    assert "no action 'upload'" in run("upload", name="a.txt", data="")["error"]
    assert "no action 'files'" in run("files")["error"]
    assert "starts with one" in run("open", path="https://example.com/")["error"]
    assert "starts with one" in run("open", path="//example.com/")["error"]


def test_each_chat_is_its_own_and_ends_clean(run):
    # Another chat of the same user, set up for another app, has a context of its own
    run.driver.set_up("u", "other", SESSION, "https", 9101, 9201)
    run.ok("open", thread="other", path="/signin")
    a, b = run.driver.existing("u", "t"), run.driver.existing("u", "other")
    assert a.profile.context is not b.profile.context
    run.loop.run_until_complete(run.driver.end("u", "other"))
    assert run.driver.existing("u", "other") is None
    assert "test_app_open first" in run("look", thread="other")["error"]


def test_targets_are_parsed_not_compared_as_text():
    setup = Setup(SESSION, "https", PORT, API_PORT)
    assert setup.target(f"https://{tester.HOST}:{PORT}/a?b") == "front"
    assert setup.target(f"https://{tester.HOST}:{API_PORT}/rest/x") == "api"
    for url in [f"http://{tester.HOST}:{PORT}/", f"https://{tester.HOST}/", f"https://{tester.HOST}:9300/",
                f"https://{tester.HOST}:{PORT}@example.com/", f"https://user:pw@{tester.HOST}:{PORT}/",
                f"https://{tester.HOST}.example.com:{PORT}/", "https://example.com:9100/", "data:text/html,hi", "https://[::1"]:
        assert setup.target(url) is None, url


def test_paths_and_redaction():
    assert clean_path("/items?x=1") == "/items?x=1"
    for bad in ["items", "//evil.com", "/a\\b", "/a\nb", "http://x/"]:
        with pytest.raises(tester.Problem):
            clean_path(bad)
    assert redact('Authorization: Bearer abc.def token=xyz "password": "hunter2"') == 'Authorization: … token=… "password": "…"'


def _service(monkeypatch, tmp_path, **env):
    """labb_browser.app loaded again with this environment"""
    import importlib

    from labb_browser import app as service
    for key in ("BROWSER_MODE", "BROWSER_TOKEN", "BROWSER_TOKEN_FILE", "TESTER_PROXY_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("BROWSER_DATA", str(tmp_path))
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return importlib.reload(service)


@pytest.fixture
def back_to_browser(monkeypatch, tmp_path):
    yield
    monkeypatch.undo()
    import importlib

    from labb_browser import app as service
    importlib.reload(service)


def test_the_tester_service_needs_its_token_and_the_proxy(monkeypatch, tmp_path, back_to_browser):
    with pytest.raises(SystemExit):
        _service(monkeypatch, tmp_path, BROWSER_MODE="tester", TESTER_PROXY_URL="http://labb-web:8000/app-tester/proxy")
    with pytest.raises(SystemExit):
        _service(monkeypatch, tmp_path, BROWSER_MODE="tester", BROWSER_TOKEN="t" * 20)


def test_the_tester_service_has_its_endpoints_and_not_the_browsers(monkeypatch, tmp_path, back_to_browser):
    from fastapi.testclient import TestClient

    service = _service(monkeypatch, tmp_path, BROWSER_MODE="tester", BROWSER_TOKEN="t" * 20,
                       TESTER_PROXY_URL="http://labb-web:8000/app-tester/proxy")
    assert isinstance(service.driver, AppTester) and service.driver.allow_private is False
    client, auth = TestClient(service.app), {"Authorization": f"Bearer {'t' * 20}"}
    body = {"user": "u", "thread": "t", "token": SESSION, "scheme": "https", "port": PORT, "api_port": API_PORT}
    assert client.put("/tester/session", json=body).status_code == 401
    assert client.put("/tester/session", json=body, headers=auth).json() == {"ok": True}
    assert service.driver.setups[AppTester._key("u", "t")].port == PORT
    for bad in [{"token": "short"}, {"scheme": "ftp"}, {"port": 0}, {"api_port": PORT}]:
        assert client.put("/tester/session", json={**body, **bad}, headers=auth).status_code in (400, 422), bad
    assert client.delete("/tester/session", params={"user": "u", "thread": "t"}, headers=auth).status_code == 204
    assert AppTester._key("u", "t") not in service.driver.setups
    # What only makes sense with people's sign-ins isn't there
    assert client.delete("/profile", params={"user": "u"}, headers=auth).status_code == 404
    assert client.post("/view/done", json={"user": "u"}, headers=auth).status_code == 404
    # The person taking over is: with nothing open, there's nothing to do
    assert client.post("/view/input", json={"user": "u", "thread": "t", "event": {"type": "click", "x": 1, "y": 1}}, headers=auth).status_code == 400
    # Settings → Services can't turn private addresses on for it
    service.driver.allow_private = True
    assert service.driver.allow_private is False


def test_the_browser_service_has_no_tester_endpoints(monkeypatch, tmp_path, back_to_browser):
    from fastapi.testclient import TestClient

    service = _service(monkeypatch, tmp_path, BROWSER_TOKEN="t" * 20)
    body = {"user": "u", "thread": "t", "token": SESSION, "scheme": "https", "port": PORT, "api_port": API_PORT}
    assert TestClient(service.app).put("/tester/session", json=body, headers={"Authorization": f"Bearer {'t' * 20}"}).status_code == 404


def test_the_person_can_take_over_but_only_on_the_app(run):
    run.ok("open", path="/")
    act = lambda event: run.loop.run_until_complete(run.driver.view_input("u", "t", event))
    assert "only opens the app" in act({"type": "open", "url": "https://example.com/"})
    assert "only opens the app" in act({"type": "open", "url": "http://169.254.169.254/latest"})
    assert act({"type": "open", "url": f"https://{tester.HOST}:{PORT}/form"}) is None
    run.ok("wait", seconds=0.5)
    assert run.title() == "Sign up"
    assert act({"type": "back"}) is None
    run.ok("wait", seconds=0.5)
    assert run.title() == "Board"
    # Another port of the made-up host is outside the app too: the route aborts it
    assert "ERR_BLOCKED_BY_CLIENT" in act({"type": "open", "url": f"https://{tester.HOST}:9300/"})


def test_a_page_cant_run_a_service_worker(run):
    """A service worker's requests could go around the route: the context blocks them (service_workers="block").
    register() still resolves there, but no worker ever runs, so none controls the page."""
    run.ok("open", path="/sw")
    run.ok("wait", seconds=1)
    run.ok("open", path="reload")
    session = run.driver.existing("u", "t")
    assert session.profile.context.service_workers == []
    assert run.loop.run_until_complete(session.current.evaluate("navigator.serviceWorker.controller")) is None
    assert run.title() == "SW"

    # The same page in a context that allows them does get one: the check above means something
    async def allowed() -> int:
        context = await run.driver.browser.new_context(service_workers="allow")
        try:
            async def answer(route):
                path = route.request.url.split(str(PORT), 1)[1]
                kind = "text/javascript" if path.endswith(".js") else "text/html"
                await route.fulfill(status=200, headers={"content-type": kind}, body=FRONT[path])
            await context.route("**/*", answer)
            page = await context.new_page()
            await page.goto(f"https://{tester.HOST}:{PORT}/sw")
            await page.wait_for_timeout(1500)
            return len(context.service_workers)
        finally:
            await context.close()
    assert run.loop.run_until_complete(allowed()) == 1
