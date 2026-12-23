"""Reddit through its OAuth API: a refresh-token grant, then the top posts of the day.

``Reddit(..., transport=...)`` takes the function that makes the HTTP call, so a test can stand
in for Reddit without a network. Errors never carry a credential or Reddit's own words.
"""

from __future__ import annotations

import json
import re
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, Callable

from fieldkit import net

from .feeds import IMAGE_MAX, Entry, FeedError, plain, squash, web_link

TOKEN_URL = "https://www.reddit.com/api/v1/access_token"  # nosec B105: an endpoint
API = "https://oauth.reddit.com"
NAME = re.compile(r"r/([A-Za-z0-9_]{2,21})")
OAUTH_ERRORS = {
    "invalid_request",
    "invalid_client",
    "invalid_grant",
    "unauthorized_client",
    "unsupported_grant_type",
    "invalid_scope",
}


def subreddit(url: str) -> str:
    """The name in ``r/<name>``; raises FeedError for anything else."""
    m = NAME.fullmatch(url.strip())
    if not m:
        raise FeedError("a Reddit source is written r/<name>")
    return m.group(1)


Transport = Callable[..., Any]


def _request(method: str, url: str, **kwargs: Any) -> Any:
    try:
        return net.request(method, url, **kwargs).json()
    except net.RequestError as e:
        # The text is the method, the host and a reason: no path, no credential.
        raise FeedError(f"Reddit: {e}") from None
    except ValueError:
        raise FeedError("Reddit: the answer was not JSON") from None


class Reddit:
    def __init__(
        self, client_id: str, secret: str, refresh: str, transport: Transport = _request
    ) -> None:
        self._id, self._secret, self._refresh = client_id, secret, refresh
        self._call = transport
        self._token = ""
        self._expires = 0.0

    def token(self) -> str:
        if self._token and time.time() < self._expires - 300:
            return self._token
        out = self._call(
            "POST",
            TOKEN_URL,
            form={"grant_type": "refresh_token", "refresh_token": self._refresh},
            basic=(self._id, self._secret),
            idempotent=True,
        )
        if not isinstance(out, dict) or not isinstance(out.get("access_token"), str):
            code = out.get("error") if isinstance(out, dict) else None
            raise FeedError(
                f"Reddit token refused: {code if code in OAUTH_ERRORS else 'unexpected answer'}"
            )
        self._token = out["access_token"]
        try:
            self._expires = time.time() + float(out.get("expires_in", 3600))
        except (TypeError, ValueError):
            self._expires = time.time() + 3600
        return self._token

    def top(self, name: str, limit: int) -> list[Entry]:
        """The top posts of the day in ``r/<name>``."""
        out = self._call(
            "GET",
            f"{API}/r/{name}/top",
            params={"t": "day", "limit": max(1, min(limit, 100)), "raw_json": 1},
            bearer=self.token(),
        )
        return listing(out)

    def post(self, name: str) -> Post:
        """One post by its full name (``t3_...``), whole."""
        out = self._call(
            "GET", f"{API}/api/info", params={"id": name, "raw_json": 1}, bearer=self.token()
        )
        for d in _posts(out):
            return Post.of(d)
        raise FeedError("Reddit: the post is gone")


WIDE = 640  # the width the mail shows a picture at


def picture(d: dict) -> str:
    """The https address of a post's picture, or '': its preview at the first size at least
    ``WIDE`` across (the full one when none is), else the picture its gallery opens with."""
    found: list[Any] = []
    preview = d.get("preview")
    images = preview.get("images") if isinstance(preview, dict) else None
    first = images[0] if isinstance(images, list) and images else None
    if isinstance(first, dict):
        sizes = first.get("resolutions")
        found += [r for r in sizes if isinstance(r, dict)] if isinstance(sizes, list) else []
        found.append(first.get("source"))
    media = d.get("media_metadata")
    gallery = d.get("gallery_data")
    order = gallery.get("items") if isinstance(gallery, dict) else None
    opener = order[0] if isinstance(order, list) and order else None
    if isinstance(media, dict) and isinstance(opener, dict):  # the author's order, not the dict's
        key = opener.get("media_id")
        m = media.get(key) if isinstance(key, str) else None
        s = m.get("s") if isinstance(m, dict) else None
        found.append({"url": s.get("u"), "width": s.get("x")} if isinstance(s, dict) else None)
    sized = [
        (f["width"] if isinstance(f.get("width"), int) else 0, web_link(f["url"]))
        for f in found
        if isinstance(f, dict) and isinstance(f.get("url"), str)
    ]
    usable = [(w, u) for w, u in sized if u.startswith("https://") and len(u) <= IMAGE_MAX]
    wide = [u for w, u in usable if w >= WIDE]
    return wide[0] if wide else (usable[-1][1] if usable else "")


IMAGE_FILE = re.compile(r"\.(?:jpe?g|png|gifv?|webp|mp4)(?:$|\?)", re.I)
GONE = ("[removed]", "[deleted]")


@dataclass
class Post:
    text: str  # its Markdown, '' when it has none
    link: str  # the page outside Reddit it links to, or ''
    pictures: tuple[str, ...]  # every picture of its gallery, or its one

    @classmethod
    def of(cls, d: dict) -> Post:
        parents = d.get("crosspost_parent_list")
        parent = parents[0] if isinstance(parents, list) and parents else None
        if isinstance(parent, dict) and not d.get("selftext"):
            d = parent  # a crosspost carries the post it repeats
        text = d.get("selftext")
        text = text.strip() if isinstance(text, str) and text.strip() not in GONE else ""
        link = web_link(d.get("url")) if not d.get("is_self") else ""
        host = urllib.parse.urlsplit(link).hostname or ""
        if f".{host}".endswith((".reddit.com", ".redd.it")) or IMAGE_FILE.search(link):
            link = ""  # nothing to read there: the post's own picture shows it
        gallery = _gallery(d)
        one = picture(d) if not gallery and not (link and not text) else ""
        return cls(text, link, tuple(gallery or ([one] if one else [])))


def _gallery(d: dict) -> list[str]:
    """The https addresses of a gallery's pictures, in the author's order."""
    media, data = d.get("media_metadata"), d.get("gallery_data")
    order = data.get("items") if isinstance(data, dict) else None
    out: list[str] = []
    if not isinstance(order, list) or not isinstance(media, dict):
        return out
    for item in order:
        key = item.get("media_id") if isinstance(item, dict) else None
        m = media.get(key) if isinstance(key, str) else None
        s = m.get("s") if isinstance(m, dict) else None
        url = web_link(s.get("u")) if isinstance(s, dict) else ""
        if url.startswith("https://") and len(url) <= IMAGE_MAX:
            out.append(url)
    return out


def _posts(out: Any) -> list[dict]:
    """The posts of a listing. Anything that is not a listing raises: an error body is not an
    empty subreddit."""
    data = out.get("data") if isinstance(out, dict) else None
    children = data.get("children") if isinstance(data, dict) else None
    if not isinstance(children, list):
        raise FeedError("Reddit: not a listing")
    out = json.loads(json.dumps(children, ensure_ascii=False).encode("utf-8", "replace"))
    return [  # without half an emoji, which could be neither stored nor sent
        c["data"]
        for c in out
        if isinstance(c, dict) and c.get("kind") == "t3" and isinstance(c.get("data"), dict)
    ]


def listing(out: Any) -> list[Entry]:
    """A listing's posts, as entries."""
    entries = []
    for d in _posts(out):
        link = d.get("permalink")
        if not isinstance(link, str) or not link.startswith("/r/"):
            continue
        url = "https://www.reddit.com" + link
        body = d.get("selftext") or ""
        if not body and isinstance(d.get("url"), str):
            body = d["url"]  # a link post: its text is where it links
        created = d.get("created_utc")
        entries.append(
            Entry(
                guid=str(d.get("name") or d.get("id") or url)[:100],
                url=url,
                title=squash(str(d.get("title") or ""))[:500] or url,
                text=plain(str(body)),
                author=squash(str(d.get("author") or ""))[:100],
                picture=picture(d),
                published=(
                    time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(float(created)))
                    if isinstance(created, (int, float))
                    else None
                ),
            )
        )
    return entries
