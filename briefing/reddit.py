"""Reddit through its OAuth API: a refresh-token grant, then the top posts of the day.

``Reddit(..., transport=...)`` takes the function that makes the HTTP call, so a test can stand
in for Reddit without a network. Errors never carry a credential or Reddit's own words.
"""

from __future__ import annotations

import re
import time
from typing import Any, Callable

from fieldkit import net

from .feeds import Entry, FeedError, plain, squash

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


def listing(out: Any) -> list[Entry]:
    """A listing's posts. Anything that is not a listing raises: an error body is not an empty
    subreddit."""
    data = out.get("data") if isinstance(out, dict) else None
    children = data.get("children") if isinstance(data, dict) else None
    if not isinstance(children, list):
        raise FeedError("Reddit: not a listing")
    entries = []
    for c in children:
        d = c.get("data") if isinstance(c, dict) else None
        if not isinstance(d, dict) or c.get("kind") != "t3":
            continue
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
                published=(
                    time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(float(created)))
                    if isinstance(created, (int, float))
                    else None
                ),
            )
        )
    return entries
