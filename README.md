# briefing

Briefing: a personal daily news app. It reads feeds, sorts and ranks what they carry with
language models, sends one mail a day and shows everything on web pages where the owner votes
items up and down.

## What it does

- **Fetch** (hourly): reads every enabled source by conditional GET: RSS 2.0, Atom, RDF and
  JSON Feed, and the top posts of the day from subreddits through Reddit's API (once for each
  edition: by the first fetch in the two hours before it, or by the last fetch before it when
  none falls in those two hours; again only after a failed read). New items are
  stored for good. Every read keeps only entries published in the last `BRIEFING_MAX_AGE_DAYS`
  (older ones are skipped, never stored) and at most 10 new undated entries, in feed order; one
  read stores at most 60 new items. Before storage, a feed with over 10,000 entries is reduced
  to the newest 10,000 by date, then undated entries if room remains. Ties keep feed order.
  The Sources page notes when either the parser or storage leaves entries out at a cap.
  Then the sort model, newest first and at most `BRIEFING_SORT_MAX` items a run, gives each new
  item a section, a story key, the kit entry or customer technology it concerns, whether it
  is urgent and whether its flaw is being exploited.
- **Edition** (daily): takes every sorted item of the last 36 hours not yet in an edition,
  folds reports of one story together, ranks them against the owner's profile and past votes
  with the write model (at most 240 stories, those from the best-scored sources first, 50 a
  call; a call that fails twice is skipped, and its stories and the rest wait for the next
  edition while they are still inside the 36 hours), asks, over all of them in one call, which
  report the same event so each event is shown once with its other sources named (when that call
  fails twice the edition goes out without it and its run reads partial), picks up to 25 (each section's best two
  scored 40 or more first, then the rest by score, at most 5 a section), summarises each
  from its article (or the feed text when the page cannot be read), keeps the picture the
  page names for itself, and mails the day, under one "Open in Briefing" button: the lead story,
  For your customers, Affects your kit, then the picks by section and a count of the rest.
- **Story alerts**: after a fetch, a story about something on the kit list whose flaw is being
  exploited or is rated critical goes out as an alert, to the phone app and any
  `APPRISE_URLS`. At most `BRIEFING_STORY_ALERTS` in 24 hours, only from 07:00 to 22:00, and none
  about a kit entry that an alert or an edition's urgent story named in the last 7 days. A story
  that an edition or an alert already told can alert once more: when a later report is the first to
  say that attackers are using the flaw. The two reports are matched by the model's story key, or by
  a CVE number they share about the same kit entry. An item that names more than 3 CVE numbers is a
  round-up, and its numbers match nothing. Two reports with different keys and no CVE number in
  common are not matched, so such a follow-up can be missed and is then in the next edition only.
- **Article pages**: a story opens here, with a summary (the main points, why it matters, what to
  know), a button to the original, and the article's own text and pictures. The edition keeps a
  copy of every story it shows; any other story's is made when it is first opened. Opening stories
  starts at most 100 copies a day, and none while 12 are being made or waiting: a story with no copy
  then shows its feed's text and says so. Saved stories do not count towards the 100. A Reddit
  story's article is the post itself, or the page it links to when the post is only a link. When a
  page cannot be read (a paywall, a block), the page says so and shows the feed's text. A copy is
  deleted 14 days after it was made. Its pictures are kept when they are
  JPEG, PNG, GIF or WebP with at most 25 million pixels.
- **Saved articles** (`/saved`): Save on an article keeps its copy, as it is at that moment, until
  it is unsaved. With `BRIEFING_ARCHIVE_TOKEN` its address and title also go to raindrop.io, within
  five minutes of the save, or when the service next answers. Unsaving leaves that copy there.
  An article saved while no token is set is sent once there is one.
- **Pages**: Today (the newest edition), Days, a day with every item and filters, Search
  (SQLite full-text search when the build has FTS5, otherwise plain matching), Sources,
  Profile (profile, kit and customer texts, and what the votes taught), Reports (figures
  about what was read: which sources' items become picks, the share of Good votes each week,
  why stories missed, and what the picks, the kit and the customer technology were about) and
  Runs.
- Good or Bad on any item adjusts its source's score and its section's score (each
  within plus or minus 20); the ranking model reads both.

There is no sign-in: the app is meant to sit behind a sign-in gateway. Writes are refused
cross-site and pages are served only under the configured hostnames.

## Run it

```sh
uv run --no-project --with-requirements requirements.txt python -m briefing seed seed.example.json
uv run --no-project --with-requirements requirements.txt python -m briefing serve --port 8080
```

Commands: `serve`, `fetch [--source ID] [--dry-run]`, `sort`,
`edition [--day YYYY-MM-DD] [--rebuild] [--no-mail] [--dry-run]`, `mail --day YYYY-MM-DD`,
`seed FILE [--replace] [--dry-run]`. `seed` matches sources by kind and address, so it is safe
to run again: a source already listed keeps its on/off switch and score, and the profile, kit
and customer texts are written only while empty unless `--replace`.

If the relay rejected every recipient or could not be reached before sending, run
`edition --day YYYY-MM-DD` again. It retries the saved mail without rebuilding. A restart
after the scheduled slot also retries today's rejected mail. For an unconfirmed delivery,
disconnect, timeout or partial refusal, check the relay before using `mail --day YYYY-MM-DD`
to send another copy. A day built with `--no-mail` remains quiet.

To look at the pages with invented data and no network:
`uv run --no-project --with-requirements requirements.txt python scripts/demo.py 8798`.

## Settings

| Variable                                                           | Default         | What                                                                                                         |
| ------------------------------------------------------------------ | --------------- | ------------------------------------------------------------------------------------------------------------ |
| `BRIEFING_DATA`                                                    | `data`          | Folder for the database                                                                                      |
| `BRIEFING_DB`                                                      |                 | The database file itself, instead of one in `BRIEFING_DATA`                                                  |
| `BRIEFING_TZ`                                                      | `Europe/London` | Zone for schedules and times shown                                                                           |
| `BRIEFING_PUBLIC_URL`                                              |                 | The app's address: links in mail, and an allowed host                                                        |
| `BRIEFING_ALLOWED_HOSTS`                                           |                 | More hostnames pages answer under (comma-separated)                                                          |
| `BRIEFING_REQUIRE_PERSON_FOR_COPY`                                 | off             | `on`: only a signed-in person opening a story starts a copy of its article (see below)                       |
| `BRIEFING_FETCH_SCHEDULE`                                          | `7 * * * *`     | When to fetch (cron)                                                                                         |
| `BRIEFING_EDITION_SCHEDULE`                                        | `15 6 * * *`    | When to build the edition (cron)                                                                             |
| `BRIEFING_SCHEDULER`                                               | `on`            | `off` runs no schedule (commands only)                                                                       |
| `BRIEFING_PICKS`                                                   | `25`            | Picks an edition                                                                                             |
| `BRIEFING_PER_SECTION`                                             | `5`             | Picks a section                                                                                              |
| `BRIEFING_SORT_MAX`                                                | `600`           | Items sorted a run; the edition first sorts what is left in its own 36 hours, and says how many it could not |
| `BRIEFING_MAX_AGE_DAYS`                                            | `3`             | Days back an entry may be published and still be stored                                                      |
| `BRIEFING_STORY_ALERTS`                                            | `1`             | The most stories alerted on in any 24 hours; `0` turns them off                                              |
| `BRIEFING_LLM_URL`, `BRIEFING_LLM_KEY`                             |                 | An OpenAI-compatible endpoint and its key                                                                    |
| `BRIEFING_MODEL_SORT`                                              | `self-hosted`   | Model that sorts items                                                                                       |
| `BRIEFING_MODEL_WRITE`                                             | `claude`        | Model that ranks and summarises                                                                              |
| `BRIEFING_SMTP_HOST`, `BRIEFING_SMTP_PORT`                         | `25`            | Mail relay                                                                                                   |
| `BRIEFING_MAIL_FROM`, `BRIEFING_MAIL_TO`                           |                 | Mail sender and first recipient (mail needs the sender and the public URL)                                   |
| `REDDIT_CLIENT_ID`, `REDDIT_CLIENT_SECRET`, `REDDIT_REFRESH_TOKEN` |                 | Reddit API; without them Reddit sources are skipped                                                          |
| `BRIEFING_ARCHIVE_TOKEN`                                           |                 | A raindrop.io token: saved articles are sent there too. It opens the whole account                           |
| `BRIEFING_FAKE_LLM`                                                | off             | Development only: both models answer from the data alone. Refused unless the version ends in `-dev`          |
| `APP_VERSION`                                                      | `0.0.0-dev`     | Set by the image build                                                                                       |

Each person turns the mail on or off with "Opt in to newsletter" on the Settings page, here or in the
phone app. It goes to the address they sign in with. The gateway must send their account in
`X-Signed-In-Account` and that address in `X-Signed-In-Email`, and drop any copy the caller sent.
Everybody starts with it on, from the first time they open the app. An address in `BRIEFING_MAIL_TO` gets
the email even before its owner opens it.
With that setting empty, the email goes to whoever has it on.

Programs that sign in through the gateway can read the articles already copied. To stop them starting
new copies, set `BRIEFING_REQUIRE_PERSON_FOR_COPY=on`. Opening a story, on its page or in the phone
app, then starts or finishes a copy only when `X-Signed-In-Account` is there once and is a lower-case
UUID with hyphens, which is how Pocket ID names a person (a program is `client-` and its client ID).
Any other open shows what is stored, or the feed's text. The gateway must drop any
`X-Signed-In-Account` the caller sent and set it from the `sub` of a token it has checked. Leave the
setting off to run the app by itself with no gateway: nothing sets the header there, so no open would
start a copy. The edition's copies and saved articles are the same either way.

Metrics at `/metrics`: `briefing_last_fetch_success_timestamp_seconds`,
`briefing_last_edition_success_timestamp_seconds`, `briefing_sources_failing`,
`briefing_items_total`, `briefing_archive_oldest_unsent_timestamp_seconds` (when the oldest saved
article still to be sent to the archive was saved, 0 for none), and the `fieldkit_*` ones every app shares, what each model has cost
(`fieldkit_model_spend_usd_total`) among them. `/api/v1/status` and `/api/v1/runs` describe the
fetches.
