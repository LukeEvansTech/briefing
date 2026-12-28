"""Who gets the email: whoever opted in on the Settings page."""

from briefing import edition, letter
from briefing.web import create_app
from fastapi.testclient import TestClient
from fieldkit import people

from . import data
from .test_delivery import DAY, LATE, mail_settings  # noqa: F401  # pylint: disable=unused-import
from .test_edition import answer, sorted_items

ME = {people.ACCOUNT: "me", people.EMAIL: "to@example.test"}
KIT = {people.ACCOUNT: "kit", people.EMAIL: "kit@example.test"}


def test_the_mail_goes_to_whoever_opted_in(mail_settings, db):  # noqa: F811
    s = mail_settings
    client = TestClient(create_app(s, db), base_url="https://briefing.example")
    page = client.get("/settings", headers=ME).text
    assert "Opt in to newsletter" in page and "Sent to to@example.test." in page
    assert 'href="/settings"' in client.get("/notifications", headers=ME).text
    assert "You get no emails" in client.get("/settings", headers=KIT).text  # not asked for
    sorted_items(db, 2)
    model = data.Model(answer)
    edition.run(db, s, day=DAY, model=model, read=lambda _url: "", mail=False)
    to = []

    def relay(*args):
        to.append(args[3])
        return "failed: SMTPDataError"

    client.put("/api/v1/email", json={"on": True}, headers=KIT)
    letter.deliver(db, s, DAY, send=relay)
    client.post("/settings/newsletter", headers=ME)  # an unticked box sends nothing
    letter.deliver(db, s, DAY, send=relay)
    assert to == ["to@example.test, kit@example.test", "kit@example.test"]
    assert edition.catch_up_due(db, s, LATE)  # refused, so it is tried again
    client.put("/api/v1/email", json={"on": False}, headers=KIT)
    assert not edition.catch_up_due(db, s, LATE)  # nobody is waiting for it now
    assert letter.deliver(db, s, DAY, send=relay) == "off" and len(to) == 2
