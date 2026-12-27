"""Feeds, pages and pictures read from a real server on this machine: a redirect's own body is left
unread, and one time limit covers the whole of a download."""

import io
import ipaddress
import json
import socket
import socketserver
import threading
import time
import urllib.error

import pytest
from briefing import copies, feeds, reader

from . import data
from .test_feed_limits import FEED

LONG = 2 * feeds.FEED_MAX  # bytes of the body a redirect carries
LIMIT = 0.5  # seconds a download may take in the tests of the time limit
OUTER = 5.0  # seconds after which the server ends a slow answer, so that no test hangs
OK = b"HTTP/1.1 200 OK\r\n"
# What is sent at once; a byte every 20 ms follows
SLOW = {
    "/slow-header": OK + b"X-Long: ",
    "/slow-chunk": OK + b"Transfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n5;note=",
}


class Site(socketserver.ThreadingTCPServer):
    """What the tests ask, and how much of a redirect's body the server could hand over."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), Answer)
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        self.whole = {"/feed": data.RSS, "/page": data.ARTICLE, "/picture": data.picture()}
        self.asked: list[tuple[str, dict[str, str]]] = []
        self.sent = 0  # bytes of a redirect's body the system took from the server
        self.moved = threading.Event()  # the redirect's connection has ended
        self.done = threading.Event()


class Answer(socketserver.StreamRequestHandler):
    server: Site

    def handle(self) -> None:
        path = self.rfile.readline().split()[1].decode()
        headers: dict[str, str] = {}
        while (line := self.rfile.readline()) not in (b"\r\n", b""):
            name, _, value = line.decode().partition(":")
            headers[name.lower()] = value.strip()
        self.server.asked.append((path, headers))
        try:
            self.answer(path, headers)
        except OSError:
            pass  # the reader has gone, as it should

    def answer(self, path: str, headers: dict[str, str]) -> None:
        if path in SLOW:
            self.wfile.write(SLOW[path])
            end = time.monotonic() + OUTER
            while time.monotonic() < end and not self.server.done.wait(0.02):
                self.wfile.write(b"x")
        elif path.startswith("/moved/"):
            self.redirect(path.removeprefix("/moved"))
        elif path == "/inside":
            port = self.server.server_address[1]
            self.wfile.write(
                b"HTTP/1.1 302 Found\r\nContent-Length: 0\r\n"
                + f"Location: http://127.0.0.2:{port}/feed\r\n\r\n".encode()
            )
        elif headers.get("if-none-match") == '"v1"':
            self.wfile.write(b"HTTP/1.1 304 Not Modified\r\n\r\n")
        else:
            body = self.server.whole[path]
            self.wfile.write(OK + f"Content-Length: {len(body)}\r\n\r\n".encode() + body)

    def redirect(self, to: str) -> None:
        # a small buffer, so that little is counted that nobody read
        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65_536)
        head = f"HTTP/1.1 302 Found\r\nLocation: {to}\r\nContent-Length: {LONG}\r\n\r\n"
        try:
            self.wfile.write(head.encode())
            while self.server.sent < LONG:
                self.server.sent += self.connection.send(b"x" * 65_536)
        finally:
            self.server.moved.set()


@pytest.fixture(name="site")
def _site(monkeypatch):
    """The server, whose address alone counts as public: fieldkit's own check still runs."""
    monkeypatch.setattr(
        ipaddress.IPv4Address, "is_global", property(lambda a: str(a) == "127.0.0.1")
    )
    with Site() as srv:
        threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
        yield srv
        srv.done.set()
        srv.shutdown()


def article_picture(db, url: str) -> int:
    """How many pictures a copy with the one at ``url`` has once they are fetched."""
    (item_id,) = data.items(db, data.source(db), data.entries(1))
    block = {"type": "image", "url": url, "alt": "", "caption": ""}
    copies.keep(db, item_id, feeds.Page.of("Invented words.", blocks=[block]), False, None)
    copies.pictures(db, item_id)
    row = db.one("SELECT blocks FROM article_copies WHERE item_id = ?", item_id)
    return sum(1 for b in json.loads(row["blocks"]) if b.get("name"))


@pytest.mark.parametrize("close_error", [False, True])
def test_unused_http_errors_are_closed_while_still_referenced(db, monkeypatch, close_error):
    errors = []

    class Body(io.BytesIO):
        def close(self):
            super().close()
            if close_error:
                raise OSError("response closed")

    def failed(*_args, **_kw):
        error = urllib.error.HTTPError(FEED, status, "status", {}, Body())
        errors.append(error)
        raise error

    monkeypatch.setattr(feeds.net, "open_public", failed)
    status = 304
    assert feeds.fetch(FEED).body is None
    status = 404
    for read in (feeds.fetch, reader.read_page):
        with pytest.raises(feeds.FeedError, match="HTTP 404"):
            read(FEED)
    assert feeds.picture([FEED]) == b""
    assert article_picture(db, FEED) == 0
    assert len(errors) == 5 and all(error.fp.closed for error in errors)


def given_up(read, *args) -> None:
    """``read`` ends with a time-out, well before the server ends its answer."""
    start = time.monotonic()
    with pytest.raises(feeds.FeedError, match="TimeoutError"):
        read(*args)
    assert time.monotonic() - start < OUTER / 2


def left_unread(site: Site, path: str) -> None:
    """The reader went on to ``path`` and let go of the redirect before its body was sent."""
    assert [asked for asked, _ in site.asked] == [f"/moved{path}", path]
    assert site.moved.wait(OUTER)
    assert site.sent < feeds.FEED_MAX < LONG


def test_the_body_of_a_feeds_redirect_is_not_read(site):
    got = feeds.fetch(f"{site.url}/moved/feed")
    assert got.body == data.RSS and got.url == f"{site.url}/feed"
    left_unread(site, "/feed")


def test_the_body_of_a_pages_redirect_is_not_read(site):
    assert not reader.read_page(f"{site.url}/moved/page").missing
    left_unread(site, "/page")


def test_the_body_of_a_pictures_redirect_is_not_read(site):
    assert feeds.picture([f"{site.url}/moved/picture"]) == site.whole["/picture"]
    left_unread(site, "/picture")


def test_the_body_of_an_article_pictures_redirect_is_not_read(site, db):
    assert article_picture(db, f"{site.url}/moved/picture") == 1
    left_unread(site, "/picture")


@pytest.mark.parametrize("path", SLOW)
def test_a_feeds_time_limit_covers_more_than_its_body(site, monkeypatch, path):
    monkeypatch.setattr(feeds, "SECONDS", LIMIT)
    given_up(feeds.fetch, site.url + path)


def test_a_pages_time_limit_covers_its_headers(site, monkeypatch):
    monkeypatch.setattr(reader, "SECONDS", LIMIT)
    given_up(reader.read_page, f"{site.url}/slow-header")


def test_a_pictures_time_limit_covers_its_headers(site, monkeypatch, db):
    monkeypatch.setattr(feeds, "SECONDS", LIMIT)
    start = time.monotonic()
    assert feeds.picture([f"{site.url}/slow-header", f"{site.url}/picture"])  # the next is tried
    assert article_picture(db, f"{site.url}/slow-header") == 0
    assert time.monotonic() - start < OUTER / 2


def test_a_feed_is_asked_for_with_its_validators_and_no_referer(site):
    got = feeds.fetch(f"{site.url}/feed", '"v1"', "Wed, 09 Dec 2026 08:00:00 GMT")
    assert got.body is None and got.etag == '"v1"'
    ((_, headers),) = site.asked
    assert headers["if-modified-since"] == "Wed, 09 Dec 2026 08:00:00 GMT"
    assert headers["accept"].startswith("application/rss+xml") and "referer" not in headers


def test_a_validator_that_cannot_be_sent_is_left_out(site):
    assert feeds.fetch(f"{site.url}/feed", '"v1\x01"', "Wed\r\n 09").body == data.RSS
    ((_, headers),) = site.asked
    assert "if-none-match" not in headers and "if-modified-since" not in headers


def test_a_feed_is_not_followed_to_an_address_that_is_not_public(site):
    with pytest.raises(feeds.FeedError, match="not a public address"):
        feeds.fetch(f"{site.url}/inside")
    assert [asked for asked, _ in site.asked] == ["/inside"]
