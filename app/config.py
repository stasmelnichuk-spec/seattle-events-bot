"""Settings from environment variables and the YAML files in /config."""
import hashlib
import os
import shutil
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

TZ = ZoneInfo("America/Los_Angeles")

DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
CONFIG_DIR = Path(os.getenv("CONFIG_DIR", "/config"))
DEFAULT_CONFIG_DIR = Path(os.getenv("DEFAULT_CONFIG_DIR", "/app/default-config"))
DB_PATH = DATA_DIR / "events.db"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
ADMIN_ID = _env_int("ADMIN_ID", 0)
ALLOWED_USER_IDS = {
    int(x) for x in os.getenv("ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x.isdigit()
} | ({ADMIN_ID} if ADMIN_ID else set())

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-haiku-5-5")

APIFY_TOKEN = os.getenv("APIFY_TOKEN", "")
APIFY_INSTAGRAM_ACTOR = os.getenv("APIFY_INSTAGRAM_ACTOR", "apify/instagram-scraper")
APIFY_FACEBOOK_EVENTS_ACTOR = os.getenv("APIFY_FACEBOOK_EVENTS_ACTOR", "apify/facebook-events-scraper")
APIFY_FACEBOOK_POSTS_ACTOR = os.getenv("APIFY_FACEBOOK_POSTS_ACTOR", "apify/facebook-posts-scraper")
SOCIAL_POSTS_PER_ACCOUNT = _env_int("SOCIAL_POSTS_PER_ACCOUNT", 4)

TICKETMASTER_KEY = os.getenv("TICKETMASTER_KEY", "")

COLLECT_EVERY_HOURS = _env_int("COLLECT_EVERY_HOURS", 4)
# On-demand mode: when you ask for events, sources older than this are checked first
REFRESH_AFTER_HOURS = _env_int("REFRESH_AFTER_HOURS", 12)
# Automatic background checks every N hours; 0 = off (only check when you ask)
AUTO_COLLECT_HOURS = _env_int("AUTO_COLLECT_HOURS", 0)
# Free sources (calendar feeds, Squarespace) are refreshed in the background every N hours; 0 = off
FREE_REFRESH_HOURS = _env_int("FREE_REFRESH_HOURS", 6)
APIFY_EVERY_HOURS = _env_int("APIFY_EVERY_HOURS", 12)
FACEBOOK_EVENTS_EVERY_HOURS = _env_int("FACEBOOK_EVENTS_EVERY_HOURS", 48)
DEFAULT_DIGEST_HOUR = _env_int("DEFAULT_DIGEST_HOUR", 8)

SOURCE_TYPES = ["ical", "squarespace", "recurring", "webpage", "rss", "ticketmaster",
                "instagram", "facebook_events", "facebook_posts"]
APIFY_TYPES = {"instagram", "facebook_events", "facebook_posts"}

CATEGORIES = {
    "music": "Live music",
    "nightlife": "Nightlife & DJs",
    "theater": "Theater & dance",
    "comedy": "Comedy",
    "art": "Art & galleries",
    "film": "Film",
    "books": "Books & talks",
    "food": "Food & drink",
    "markets": "Markets & pop-ups",
    "community": "Community & meetups",
    "family": "Kids & family",
    "outdoors": "Outdoors & fitness",
    "classes": "Classes & workshops",
    "sports": "Sports",
    "festivals": "Festivals",
}


def _ensure_config_files() -> None:
    """Copy the default sources.yaml/zones.yaml into /config on first run."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    for name in ("sources.yaml", "zones.yaml"):
        target = CONFIG_DIR / name
        default = DEFAULT_CONFIG_DIR / name
        if not target.exists() and default.exists():
            shutil.copy(default, target)


def load_zones() -> dict:
    _ensure_config_files()
    with open(CONFIG_DIR / "zones.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)["zones"]


def load_yaml_sources() -> list[dict]:
    _ensure_config_files()
    path = CONFIG_DIR / "sources.yaml"
    if not path.exists():
        return []
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    out = []
    for s in data.get("sources") or []:
        if s.get("enabled", True) is False or s.get("type") not in SOURCE_TYPES:
            continue
        s = dict(s)
        key = f"{s['type']}|{s.get('url', '')}|{s.get('name', '')}"
        s["id"] = "y" + hashlib.sha1(key.encode()).hexdigest()[:8]
        s.setdefault("name", s.get("url", s["type"]))
        out.append(s)
    return out


BIG_PER_DAY = _env_int("BIG_PER_DAY", 5)  # max events per day shown from big calendars


def big_source_names() -> set[str]:
    """Names of sources marked big: true in sources.yaml (UW, Library, ...)."""
    return {s["name"] for s in load_yaml_sources() if s.get("big")}
