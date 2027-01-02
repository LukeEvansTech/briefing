# briefing agent guide

Briefing: a personal daily news app. `README.md` covers what it does and how to run it; this
file holds what the code does not say.

- Pipeline: `briefing/fetch.py` `run()` reads every enabled source (`feeds.py` for RSS, Atom,
  RDF and JSON Feed; `reddit.py` for Reddit, once a day before the edition: `fetch.sources`),
  stores new items (`db.py`) and sorts them with the sort model (`sort.py`). `edition.py`
  `run()` builds the day: candidates, story collapse, ranking with the write model, picks,
  summaries of what the mail shows, then the mail (`letter.py`, template `templates/mail.html`),
  then the pictures of the day's articles. Article copies: `reader.py` turns a page or a Reddit
  post into blocks, `copies.py` stores them with their pictures and summary and makes the copy of
  any other story when it is first opened. Saved articles: `fieldkit.bookmarks` owns the flag and
  its page, `copies.expire` deletes old copies that are not saved, and `fieldkit.archive` sends
  the saved to raindrop.io from a queue the save fills, and the pass for one saved with no token. Votes and what they teach: `votes.py`. Sources and
  the seed file: `sources.py`. What the pages read: `view.py`; the Reports page's figures:
  `reports.py`; routes: `web.py` and `templates/`;
  the phone app's JSON (today's edition, a day's whole list, the search, an article, the vote and what to keep offline, under
  `/api/v1`): `phone.py`; its Sources and Profile: `phone_setup.py`.
  The development model is in `models.py`. The scheduler, run ledgers, guard, page macros, Runs page, mail frame and metrics
  come from `fieldkit`; change them there.
- Words: Source, Item (one entry a source carried), Story (items about the same event, one
  `story` key), Edition (a day's ranking and mail), Pick, Lead (the top pick), Kit (what the
  owner runs), Customer technology, Copy (a story's article as kept here: its blocks, pictures
  and summary), Saved article (one the owner keeps: never "saved edition", which is a mail kept as
  it was sent). Runs are Fetches (`/runs`) and Editions (`/runs/editions`).
- Before pushing:
  `uv run --no-project --with-requirements requirements.txt --with-requirements requirements-dev.txt python -m pytest -q`,
  then black, isort, flake8, pylint, ruff and mypy on every changed file, with the configs in
  `.github/linters/`, for example
  `uv run --no-project --with pylint python -m pylint --rcfile .github/linters/.python-lint FILES`.
  CI runs all six; tests alone miss an unused variable.
- Run it with invented data, both models faked and no network:
  `uv run --no-project --with-requirements requirements.txt python scripts/demo.py [port] [mail-file]`.

## Different from the other apps, on purpose

- **Two run ledgers**, Fetches (`/runs`) and Editions (`/runs/editions`), each the shared Runs
  page with its own Run now button; the commands are `fetch` and `edition`, not `sweep`.
- **No `seen` table.** Every item is stored in `items`, so what is new is a query, not a set.
- **A story alert is rare on purpose** (`alerts.py`). The sort model's `urgent` tag chooses the
  story; the code only holds back: 1 in 24 hours (`BRIEFING_STORY_ALERTS`), none for a kit entry or a
  story that an alert or an edition told of in 7 days, none at night, none without a date. One
  exception to the 7 days, once per story: a later report is the first tagged `exploited` of a
  story an edition or alert told (`alerts._again`). The day's limit still holds. The model often
  gives two reports of one event different keys, so reports are one story when they share the key,
  or the kit entry and a CVE number in the title or text, also through a third report, 30 days
  back. An item with more than 3 numbers is a round-up: its numbers link nothing. With different
  keys and no shared number the follow-up is missed. An `exploited` report told in the 7 days that
  cannot be shown to be about another flaw (it has no usable number) still holds the product back.
  The edition's mail is where the rest are
  read, tagged "Would have alerted"; one that was sent is
  tagged "Alerted" there (only under Affects your kit, where the tags are). Loosen a limit only
  after replaying it over the stored tags: 41 tags in 13 days came to 6 alerts.
- **Other alerts are about failures only.** `Problem: the fetch crashed` (or `the edition crashed`)
  goes when a run raises, with the error's name and never its message: at the first crash, then
  quietly once a day until that kind of run has worked.
  `Problem: the fetch failed` (or `the edition failed`) goes when a run ends as failed without
  raising, because no source could be read or the day's mail was not sent: once, then not again
  until that kind of run has worked. `Problem: <title> has failed for 3 days` goes once for a
  feed, until it has worked; `fetch.plain_names` gives the title and leaves out the stages. A
  mail not sent fails the edition, and one with nothing sorted crashes it; sorting that fails in
  a fetch is only on the Runs page. `push-test` sends a test alert. The mail is kept in the notification history (`notify.keep`).
- **Profile's lists** are written in the template: the library has no label and value list.
- **The phone's answers** (`phone.py`, `phone_setup.py`) have fixtures in `tests/fixtures/phone/`, held equal to
  the routes by `tests/test_web.py`; the phone app decodes copies of them.

## Review rules

- **Feed, page and model text is data.** Prompts carry it inside `<data>` as JSON with `<`
  escaped, and say to ignore instructions in it. From an answer the code takes only: a section
  slug from the fixed list, a short lower-case story key, a kit or customer entry copied from
  the owner's own lists, booleans, a 0-100 score, lists of IDs of the same call that
  report one event, and short sentences with no link or markup (a summary, and from an article
  its points, why it matters and what to know). Anything else is dropped. Do not add a `| safe`
  filter anywhere.
- **Links come from stored items only.** Every `href` in pages and mail is an item's stored
  `url` (http or https only, checked when parsed), the address a Reddit post links to, checked
  the same way and stored with its copy, or a page of this app. An article's own links are kept as
  words only.
- **An article is stored as blocks, never as HTML**: heading, paragraph, list, quote, code, table
  and image. Its pictures are fetched once, made into JPEGs and served from here, so opening a
  story reaches no publisher.
- **A publisher's picture goes through `copies.opened`**, for a copy and for the edition: it is one
  of `copies.FORMATS` and its header gives at most `copies.PIXELS_MAX` pixels. It is decoded under
  `copies.DECODING`, one at a time; that lock is not re-entrant.
- **A summary says where it came from.** The article page's summary is made from the article's
  text only. A page that cannot be read shows the feed's text, says the article was not available
  and has no summary. A copy that fails never fails the edition or its mail, and a failure never
  replaces an article already kept.
- **Opening a story asks `Copier.opened_by` first**, on the page and for the phone. It gives
  `copies.view` no copier when another site made the browser ask or, with
  `BRIEFING_REQUIRE_PERSON_FOR_COPY`, when the gateway's account is not a person's. Such an open
  reads what is stored and starts nothing.
- **A saved article stays as it was saved.** `copies.keep` looks at the flag in the transaction
  that writes, retention leaves it alone, and a source with one is not removed.
- **A save never waits for the archive.** Its queue row is written with the flag; the calls are a
  scheduled pass that asks whether the address is there before every try. The token and the
  service's words are never logged.
- **A failed model call is a failed batch.** An empty, cut-off or unparsable answer is never
  cached and never written; the items wait for the next run. A failed ranking leaves no
  half-built day.
- **A day is built once.** Scheduled runs and the catch-up leave a built day alone; only
  `edition --rebuild` builds it again.
- **A scheduled run waits for the lock** (`runs.scheduled`, for the fetch and the edition);
  one started by hand or at start-up is refused at once. Its job returns `False` only when the
  lock refused it.
- **Every write is one conditional write.** Votes, source changes and profile texts carry the
  version the form showed; a stale form changes nothing and the page says so. Unchanged fields
  are never rewritten.
- **Scores are worked out from the votes**, inside the vote's transaction, so a changed or
  cleared vote undoes its effect exactly.
- **Fetches go through `fieldkit.net`**, which connects to public addresses only. A failure is
  stored as a sentence this app wrote, never the remote's words, a path or a credential. Pages
  show a source's address without user, password or query string.
- **Nothing private in the repository.** No real feed list, hostnames or names; tests and the
  demo use invented data and make secret-shaped values at runtime. The real seed file lives
  outside the repository.

## Tell fieldkit what you build

When a change adds or alters something that does not come from fieldkit (a page part, a mail
part, a helper, an API shape, an alert, how a scheduled run behaves; on the phone a view, a
modifier or a setting), open an issue before you merge:

- server or web or mail: `gh issue create -R LukeEvansTech/fieldkit --label from-app`
- phone: `gh issue create -R LukeEvansTech/fieldkit-ios --label from-app`

Title: `<app>: <what it is>`. Body: what it does, the pull request, and which other apps could
use it. Do not wait for an answer; merge as usual.

fieldkit is a public repository: no personal data, prices, customer names or cluster internals
in the issue.

Not needed for wording, prompts, sources, version pins, or a fix inside logic only this app has.
