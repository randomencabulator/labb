"""Where Chromium's connections go out: a forward proxy in this process that only Chromium uses
(Driver launches it with this as its proxy, loopback included). With an HTTP proxy, Chromium doesn't
look names up itself: this does, once, checks that every address is public (unless private ones are
allowed: `allow_private`, asked on every connection, so Settings → Services applies at once), and
connects to the address it checked. That closes what the route's check can't: a name that answers a
public address to that check and a private one when Chromium looks it up again (DNS rebinding).

It speaks just enough HTTP: CONNECT for https and WebSockets (a tunnel to the checked address), and
plain http one request per connection (`Connection: close`), passed on as it came but for the hop's
own headers."""

import asyncio
import ipaddress
import socket
from collections.abc import Callable
from urllib.parse import urlsplit

from labb_browser import urls

MAX_HEAD = 64 * 1024
HEAD_SECONDS = 30
CONNECT_SECONDS = 15
CHUNK = 64 * 1024
# The hop's own: not passed on
HOP = {"proxy-connection", "proxy-authorization", "connection", "keep-alive", "te", "trailer", "upgrade"}


class Blocked(Exception):
    """An address the browser doesn't go to"""


def split_host_port(target: str, default: int) -> tuple[str, int]:
    """ "example.com:443", "[::1]:8080" or "example.com" """
    parts = urlsplit(f"//{target}")
    if not parts.hostname:
        raise Blocked("no host")
    return parts.hostname, parts.port or default


class Egress:
    def __init__(self, allow_private: Callable[[], bool]):
        self.allow_private = allow_private
        self.server: asyncio.Server | None = None
        self.port = 0

    async def start(self) -> int:
        if self.server is None:
            self.server = await asyncio.start_server(self._client, "127.0.0.1", 0, limit=MAX_HEAD)
            self.port = self.server.sockets[0].getsockname()[1]
        return self.port

    async def close(self):
        if self.server is not None:
            self.server.close()
            self.server = None

    async def resolve(self, host: str, port: int) -> list[str]:
        """The host's addresses (itself, for an address)"""
        try:
            return [str(ipaddress.ip_address(host))]
        except ValueError:
            pass
        found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        return list(dict.fromkeys(info[4][0] for info in found))

    async def checked(self, host: str, port: int) -> str:
        """The address to connect to: one that was checked, so the name can't answer differently in between"""
        try:
            addresses = await self.resolve(host, port)
        except OSError:
            raise Blocked(f"{host} isn't found")
        if not addresses:
            raise Blocked(f"{host} isn't found")
        if not self.allow_private() and any(urls._private(a) for a in addresses):
            raise Blocked(f"{host} is a private or local address")
        return addresses[0]

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        upstream_writer = None
        try:
            try:
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_SECONDS)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
                return
            lines = head.decode("latin-1").split("\r\n")
            try:
                method, target, version = lines[0].split(" ")
            except ValueError:
                return await self._refuse(writer, 400, "Bad request")
            try:
                if method == "CONNECT":
                    host, port = split_host_port(target, 443)
                else:
                    parts = urlsplit(target)
                    if parts.scheme != "http" or not parts.hostname:
                        return await self._refuse(writer, 400, "Only http goes through here; https uses CONNECT")
                    host, port = parts.hostname, parts.port or 80
                address = await self.checked(host, port)
            except Blocked as e:
                return await self._refuse(writer, 403, f"Blocked: {e}")
            try:
                upstream_reader, upstream_writer = await asyncio.wait_for(asyncio.open_connection(address, port), CONNECT_SECONDS)
            except (OSError, asyncio.TimeoutError) as e:
                return await self._refuse(writer, 502, f"Couldn't reach {host}: {type(e).__name__}")
            if method == "CONNECT":
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
            else:
                path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
                kept = [line for line in lines[1:] if line and line.split(":", 1)[0].strip().lower() not in HOP]
                upstream_writer.write("\r\n".join([f"{method} {path} {version}", *kept, "Connection: close", "", ""]).encode("latin-1"))
                await upstream_writer.drain()
            # Until either side is done: Chromium keeps its side open after a response, which says it's over by closing
            pipes = [asyncio.create_task(self._pipe(reader, upstream_writer)), asyncio.create_task(self._pipe(upstream_reader, writer))]
            try:
                await asyncio.wait(pipes, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for pipe in pipes:
                    pipe.cancel()
        except Exception:
            pass
        finally:
            for w in (upstream_writer, writer):
                if w is not None:
                    try:
                        w.close()
                    except Exception:
                        pass

    @staticmethod
    async def _pipe(source: asyncio.StreamReader, target: asyncio.StreamWriter):
        try:
            while data := await source.read(CHUNK):
                target.write(data)
                await target.drain()
        except Exception:
            pass
        finally:
            try:
                if target.can_write_eof():
                    target.write_eof()
            except Exception:
                pass

    @staticmethod
    async def _refuse(writer: asyncio.StreamWriter, status: int, text: str):
        body = text.encode()
        reason = {400: "Bad Request", 403: "Forbidden", 502: "Bad Gateway"}[status]
        writer.write(f"HTTP/1.1 {status} {reason}\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: {len(body)}\r\n"
                     f"Connection: close\r\n\r\n".encode() + body)
        try:
            await writer.drain()
        except Exception:
            pass
