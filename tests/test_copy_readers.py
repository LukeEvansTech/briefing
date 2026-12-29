"""Who may start a copy by opening a story, on the page and for the phone. Everybody else reads
what is stored. Every account here is invented."""

import pytest
from briefing import copies
from briefing.feeds import Page
from briefing.web import create_app
from fastapi.testclient import TestClient
from fieldkit import people

from . import data
from .conftest import HOST

FEED = "What the feed said."
WORDS = "An invented sentence about an invented network with nothing in it to act on. " * 8
SAID = {"points": ["It is invented."], "matters": "It does not.", "know": ""}
PERSON = "0a1b2c3d-0000-4000-8000-000000000001"
PROGRAM = f"client-{PERSON}"
ROUTES = ("/items/{}", "/api/v1/items/{}/article")
CROSSED = ("sec-fetch-site", "cross-site")
PRESSED = [
    CROSSED,
    ("sec-fetch-mode", "navigate"),
    ("sec-fetch-dest", "document"),
    ("sec-fetch-user", "?1"),
]


def account(*values):
    return [(people.ACCOUNT, value) for value in values]


READ_ONLY = {
    "missing": [],
    "blank": account(""),
    "space": account(" "),
    "program": account(PROGRAM),
    "named program": account("client-example"),
    "word": account("someone"),
    "short": account(PERSON[:-1]),
    "upper case": account(PERSON.upper()),
    "no hyphens": account(PERSON.replace("-", "")),
    "braces": account(f"{{{PERSON}}}"),
    "urn": account(f"urn:uuid:{PERSON}"),
    "space before": account(f" {PERSON}"),
    "space after": account(f"{PERSON} "),
    "combined": account(f"{PERSON}, {PERSON}"),
    "sent twice": account(PERSON, PERSON),
    "with a program": account(PERSON, PROGRAM),
    "with a blank": account(PERSON, ""),
    "other headers": [
        (people.EMAIL, "someone@example.test"),
        ("authorization", f"Bearer {PERSON}"),
        ("cookie", f"account={PERSON}"),
        ("x-forwarded-user", PERSON),
    ],
    "person, another site": [*account(PERSON), CROSSED],
    "program, a pressed link": [*account(PROGRAM), *PRESSED],
}


@pytest.fixture
def started(monkeypatch):
    """The stories whose copy was asked for. Nothing is made."""
    asked = []
    monkeypatch.setattr(copies.Copier, "open", lambda _self, item: not asked.append(item["id"]))
    return asked


@pytest.fixture
def gated(settings, db):
    s = settings(BRIEFING_PUBLIC_URL=f"https://{HOST}", BRIEFING_REQUIRE_PERSON_FOR_COPY="on")
    return TestClient(create_app(s, db), base_url=f"https://{HOST}")


def story(db):
    (item_id,) = data.items(db, data.source(db), data.entries(1, text=FEED))
    return item_id


def store(db, item_id, state):
    """Leave the story with no copy, or with one that opening it would go on with."""
    words = {"type": "paragraph", "text": WORDS}
    picture = {"type": "image", "url": "https://news.example/a.jpg", "alt": "", "caption": ""}
    if state == "no summary":
        copies.keep(db, item_id, Page.of(WORDS, blocks=[words]), False, None)
    elif state == "no pictures":
        copies.keep(db, item_id, Page.of(WORDS, blocks=[words, picture]), False, SAID)
    elif state == "failed":
        copies.keep(db, item_id, Page.of("", missing="the site could not be reached"), True, None)
    assert copies.due(db, item_id)


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("headers", READ_ONLY.values(), ids=READ_ONLY)
def test_an_open_that_may_only_read_starts_no_copy(gated, db, started, route, headers):
    item_id = story(db)
    got = gated.get(route.format(item_id), headers=headers)
    assert got.status_code == 200 and FEED in got.text
    assert not started and db.get(copies.OPENED, None) is None


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("state", ["none", "no summary", "no pictures", "failed"])
def test_a_program_reads_what_is_stored_and_a_person_starts_the_rest(
    gated, db, started, route, state
):
    item_id = story(db)
    store(db, item_id, state)
    before = [tuple(row) for row in db.all("SELECT * FROM article_copies")]
    got = gated.get(route.format(item_id), headers=account(PROGRAM))
    assert got.status_code == 200
    assert (WORDS.strip() if state.startswith("no ") else FEED) in got.text
    assert not started and [tuple(row) for row in db.all("SELECT * FROM article_copies")] == before
    assert gated.get(route.format(item_id), headers=account(PERSON)).status_code == 200
    assert started == [item_id]


def test_the_answer_has_the_same_shape_for_a_program(gated, db, started):
    path = ROUTES[1].format(story(db))
    program = gated.get(path, headers=account(PROGRAM)).json()
    person = gated.get(path, headers=account(PERSON)).json()
    assert started and program.keys() == person.keys()
    assert program["waiting"] is None and person["waiting"] == "Fetching the article"


@pytest.mark.parametrize("route", ROUTES)
def test_a_person_who_pressed_a_link_elsewhere_starts_a_copy(gated, db, started, route):
    item_id = story(db)
    assert gated.get(route.format(item_id), headers=[*account(PERSON), *PRESSED]).is_success
    assert started == [item_id]


@pytest.mark.parametrize("route", ROUTES)
def test_with_the_setting_off_only_another_site_is_held_back(made, started, route):
    client, db, s = made
    path = route.format(story(db))
    assert s.person_for_copy is False
    assert client.get(path, headers=[CROSSED]).is_success and not started
    for headers in ([], account(PROGRAM), account(PERSON)):
        assert client.get(path, headers=headers).is_success
    assert len(started) == 3
