"""Chromium's way out (egress.py): each name is looked up once, there, and connected to as checked, so a
name that answers the route's check with a public address and Chromium with a private one (DNS
rebinding) still doesn't get through."""

import asyncio
import http.server
import threading

import pytest

from labb_browser import urls
from labb_browser.driver import Driver
from labb_browser.egress import Egress

got = []


class Site(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        got.append((self.path, self.headers.get("Host")))
        body = b"<title>Inside</title>the router's admin page"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def site():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_port
    server.shutdown()


@pytest.fixture
def rebinding(monkeypatch):
    """rebind.test: public to the route's check, 127.0.0.1 where Chromium's connection goes out"""
    real = urls.is_private
    monkeypatch.setattr(urls, "is_private", lambda url: False if "rebind.test" in url else real(url))

    original = Egress.resolve

    async def resolve(self, host, port):
        return ["127.0.0.1"] if host == "rebind.test" else await original(self, host, port)
    monkeypatch.setattr(Egress, "resolve", resolve)


def act(driver, loop, verb, **args):
    return loop.run_until_complete(driver.act("u", "t", verb, args))


def test_a_rebinding_name_is_stopped_where_chromium_goes_out(tmp_path, site, rebinding):
    loop, driver = asyncio.new_event_loop(), Driver(tmp_path, allow_private=False)
    got.clear()
    try:
        result = act(driver, loop, "open", url=f"http://rebind.test:{site}/admin")
        assert got == []
        text = result.get("text", "") + result.get("error", "")
        assert "Blocked: rebind.test is a private or local address" in text or "private or local" in text
    finally:
        loop.run_until_complete(driver.close())
        loop.close()


def test_with_private_addresses_allowed_the_name_reaches_the_address_it_was_checked_as(tmp_path, site, rebinding):
    loop, driver = asyncio.new_event_loop(), Driver(tmp_path, allow_private=True)
    got.clear()
    try:
        text = act(driver, loop, "open", url=f"http://rebind.test:{site}/admin")["text"]
        assert "the router's admin page" in text
        # Asked of the site by name, at the address the way out looked up
        assert got[0] == ("/admin", f"rebind.test:{site}")
        # Settings → Services turning private addresses off applies at once, to the next connection
        driver.allow_private = False
        got.clear()
        act(driver, loop, "open", url=f"http://rebind.test:{site}/again")
        assert got == []
    finally:
        loop.run_until_complete(driver.close())
        loop.close()


def test_chromium_goes_out_only_through_it(tmp_path, site, monkeypatch):
    asked = []
    real = Egress.checked

    async def checked(self, host, port):
        asked.append((host, port))
        return await real(self, host, port)
    monkeypatch.setattr(Egress, "checked", checked)
    loop, driver = asyncio.new_event_loop(), Driver(tmp_path, allow_private=True)
    try:
        act(driver, loop, "open", url=f"http://127.0.0.1:{site}/x")
        # Loopback too: Chromium would leave it out of a proxy by default
        assert ("127.0.0.1", site) in asked
    finally:
        loop.run_until_complete(driver.close())
        loop.close()


def test_the_terminals_browser_has_no_way_out_of_its_own(tmp_path):
    assert Driver(tmp_path, allow_private=True, egress=False).egress is None


async def _ask(port: int, head: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(head)
    await writer.drain()
    answer = await asyncio.wait_for(reader.read(4096), 5)
    writer.close()
    return answer


def test_connect_is_checked_and_tunnels_to_the_checked_address():
    async def main():
        allowed = {"on": False}
        egress = Egress(lambda: allowed["on"])

        async def resolve(host, port):
            return {"rebind.test": ["10.1.2.3"], "mixed.test": ["93.184.216.34", "192.168.1.1"], "local.test": ["127.0.0.1"]}.get(host, ["127.0.0.1"])
        egress.resolve = resolve
        port = await egress.start()

        async def echo(reader, writer):
            writer.write(b"tunnelled:" + await reader.read(100))
            await writer.drain()
            writer.close()
        target = await asyncio.start_server(echo, "127.0.0.1", 0)
        target_port = target.sockets[0].getsockname()[1]
        try:
            for name in ["rebind.test:443", "mixed.test:443", "[::1]:443", "127.0.0.1:22", "169.254.169.254:80"]:
                answer = await _ask(port, f"CONNECT {name} HTTP/1.1\r\nHost: {name}\r\n\r\n".encode())
                assert answer.startswith(b"HTTP/1.1 403"), (name, answer)
            # A plain http request to a private name is refused the same way
            answer = await _ask(port, b"GET http://rebind.test/ HTTP/1.1\r\nHost: rebind.test\r\n\r\n")
            assert answer.startswith(b"HTTP/1.1 403")
            # Not a request for a proxy: refused
            assert (await _ask(port, b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")).startswith(b"HTTP/1.1 400")
            allowed["on"] = True
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(f"CONNECT local.test:{target_port} HTTP/1.1\r\n\r\n".encode())
            await writer.drain()
            assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200")
            writer.write(b"hi")
            await writer.drain()
            assert await asyncio.wait_for(reader.read(100), 5) == b"tunnelled:hi"
            writer.close()
        finally:
            target.close()
            await egress.close()
    asyncio.run(main())
