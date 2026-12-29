"""Settings from the environment. Every value has a default that works on a laptop."""

from __future__ import annotations

from dataclasses import dataclass, field

from fieldkit import net
from fieldkit.config import Common, env_bool, env_int, env_str

# The fixed sections, in mail order: (slug, label). A model's answer is held to these slugs.
SECTIONS = [
    ("security", "Security"),
    ("microsoft", "Microsoft 365, Intune and Azure"),
    ("ai", "AI and coding agents"),
    ("selfhosted", "Self-hosted, Kubernetes and homelab"),
    ("hardware", "Hardware, networking and Apple"),
    ("home", "Home Assistant and 3D printing"),
    ("screen", "Film, TV and anime"),
    ("collecting", "Collecting"),
    ("retro", "Retro gaming"),
    ("other", "Everything else"),
]
SLUGS = [s for s, _ in SECTIONS]
LABELS = dict(SECTIONS)
# Every section with a story scored at least FLOOR_BAR gets its best FLOOR stories among the
# picks before the rest fill by score, so the day is never only work news.
FLOOR = 2
FLOOR_BAR = 40


MAX_AGE_DAYS = 3  # an entry published longer ago than this is never stored


@dataclass
class Settings:  # pylint: disable=too-many-instance-attributes
    common: Common
    fetch_schedule: str
    edition_schedule: str
    scheduler: bool
    model_sort: str
    model_write: str
    picks: int
    per_section: int
    sort_max: int
    max_age_days: int = MAX_AGE_DAYS
    story_alerts: int = 1  # the most stories alerted on in any 24 hours; 0 for none
    allowed_hosts: str = ""
    person_for_copy: bool = False  # only a signed-in person's open starts a copy
    reddit_id: str = ""
    reddit_secret: str = field(default="", repr=False)
    reddit_refresh: str = field(default="", repr=False)
    archive_token: str = field(default="", repr=False)  # opens a whole account: never log it
    fake_llm: bool = False  # a test double answers every model call; never in production

    @property
    def reddit_on(self) -> bool:
        return bool(self.reddit_id and self.reddit_secret and self.reddit_refresh)

    @property
    def llm_on(self) -> bool:
        return self.fake_llm or self.common.llm_url.startswith(("https://", "http://"))


def load() -> Settings:
    common = Common.load("BRIEFING", db_path=env_str("BRIEFING_DB") or None)
    if common.db_file is not None:
        common.data_dir.mkdir(parents=True, exist_ok=True)
    fake = env_bool("BRIEFING_FAKE_LLM", False)
    if fake and not common.version.endswith("-dev"):
        raise ValueError("BRIEFING_FAKE_LLM is for development builds only")
    s = Settings(
        common=common,
        fetch_schedule=env_str("BRIEFING_FETCH_SCHEDULE", "7 * * * *"),
        edition_schedule=env_str("BRIEFING_EDITION_SCHEDULE", "15 6 * * *"),
        scheduler=env_bool("BRIEFING_SCHEDULER", True),
        model_sort=env_str("BRIEFING_MODEL_SORT", "self-hosted"),
        model_write=env_str("BRIEFING_MODEL_WRITE", "claude"),
        picks=max(1, env_int("BRIEFING_PICKS", 25)),
        per_section=max(1, env_int("BRIEFING_PER_SECTION", 5)),
        sort_max=max(1, env_int("BRIEFING_SORT_MAX", 600)),
        max_age_days=max(1, env_int("BRIEFING_MAX_AGE_DAYS", MAX_AGE_DAYS)),
        story_alerts=max(0, env_int("BRIEFING_STORY_ALERTS", 1)),
        allowed_hosts=env_str("BRIEFING_ALLOWED_HOSTS"),
        person_for_copy=env_bool("BRIEFING_REQUIRE_PERSON_FOR_COPY", False),
        reddit_id=env_str("REDDIT_CLIENT_ID"),
        reddit_secret=env_str("REDDIT_CLIENT_SECRET"),
        reddit_refresh=env_str("REDDIT_REFRESH_TOKEN"),
        archive_token=env_str("BRIEFING_ARCHIVE_TOKEN"),
        fake_llm=fake,
    )
    net.set_agent(f"briefing/{common.version} (+https://github.com/LukeEvansTech/briefing)")
    return s
