"""Turn structured calendar data into events WITHOUT Claude (zero tokens).

Used for calendar feeds (iCal) and Squarespace JSON: the date, time, title, place and
link are already there. Only the neighborhood (zone) and event type (categories) have
to be worked out, which is done here with simple rules:

  zone:        ZIP code in the address -> zone, then neighborhood names, else the
               source's default zone
  categories:  the feed's own categories + keywords in the title/description,
               else the source's default categories (from sources.yaml)
"""
import html
import re

from . import config

# Seattle-area ZIP codes -> zone keys in zones.yaml
ZIP_ZONES = {
    "downtown": "98101 98104 98121 98154 98164 98174 98161 98181 98191",
    "capitol_hill": "98102",
    "central": "98112 98122 98144",
    "slu_queen_anne": "98109 98119",
    "ballard": "98107 98117 98199",
    "fremont_wall": "98103",
    "udistrict": "98105 98115 98195",
    "north": "98125 98133 98155 98177",
    "south": "98108 98134",
    "rainier": "98118 98178",
    "west_seattle": "98106 98116 98126 98136 98146",
    "eastside": "98004 98005 98006 98007 98008 98011 98021 98027 98029 98033 98034 98039 98040 98052 98053 98074 98075",
    "south_king": "98030 98031 98032 98042 98055 98056 98057 98058 98059 98148 98166 98168 98188 98198",
}
ZIP_TO_ZONE = {z: zone for zone, zips in ZIP_ZONES.items() for z in zips.split()}

ONLINE_WORDS = re.compile(r"\b(online|virtual|zoom|livestream|webinar)\b", re.I)

# Keyword rules for event types (first match order doesn't matter; up to 3 are kept)
CATEGORY_WORDS = {
    "music": r"concert|jazz|live music|band|orchestra|symphony|choir|recital|quartet|songwriter|album release",
    "nightlife": r"\bdj\b|dance party|club night|karaoke|\bdrag\b",
    "theater": r"theat(er|re)|\bplay\b|musical|ballet|opera|dance performance|choreograph",
    "comedy": r"comedy|comedian|stand-?up|improv",
    "art": r"\bart\b|artwalk|art attack|gallery|exhibit|exhibition|art walk|museum|painting|sculpture|craft",
    "film": r"\bfilm|screening|movie|cinema|documentary",
    "books": r"\bauthor|\bbook|reading\b|poetry|poet|lecture|\btalk\b|panel|conversation with|seminar|library",
    "food": r"\bfood|tasting|wine|beer|brewery|cider|dinner|brunch|coffee|cooking",
    "markets": r"market|pop-?up|\bsale\b|bazaar|\bfair\b|swap|flea",
    "community": r"meetup|meet-?up|networking|volunteer|community|social|mixer|hackathon|club meeting",
    "family": r"\bkids?\b|family|children|storytime|story time|toddler|baby|babies|\bteens?\b|preschool",
    "outdoors": r"\bride\b|\bbike|cycling|hike|hiking|(?<!art )\bwalk\b|\brun\b|garden|\bpark\b|nature|kayak|bird",
    "classes": r"\bclass\b|workshop|lesson|training|course|how to|tutorial|study hall",
    "sports": r"\bgame\b|\bvs\.?\b|match|tournament|league|soccer|basketball|baseball|hockey",
    "festivals": r"festival|\bfest\b|celebration|parade",
}
CATEGORY_RE = {k: re.compile(v, re.I) for k, v in CATEGORY_WORDS.items()}

# Events nobody browsing for "something to do" wants: kids' programs, academic/admin items,
# help desks, closed meetings. Matched against the title (and a few against the description).
NOISE_TITLE = re.compile(
    r"story ?time|toddler|\bbab(y|ies)\b|preschool|lapsit|tummy time|rhyme|sing-?along|play and learn|"
    r"homework help|\bteen (zone|time)|kids? (club|craft)|"
    r"seminar|colloquium|dissertation|defen[sc]e\b|thesis|qualifying exam|final exam|office hours|"
    r"faculty|committee|board (meeting|of)|staff meeting|council meeting|town hall meeting|"
    r"orientation|info(rmation)? session|webinar|training\b|certificat|"
    r"\besl\b|english conversation|talk time|citizenship|tax (help|prep)|computer help|tech help|"
    r"job (help|search)|resume|one-on-one|by appointment|"
    r"\bclosed\b|cancel+ed|postponed|members only|private event|rental|"
    r"deadline|registration (opens|closes|deadline)|last day|no classes|holiday closure|"
    r"blood drive|food bank|support group",
    re.I)
MAX_EVENT_DAYS = 3  # longer than this = an ongoing exhibit or season, not an event


def is_noise(ev: dict) -> bool:
    title = ev.get("title") or ""
    if NOISE_TITLE.search(title):
        return True
    start, end = (ev.get("start") or "")[:10], (ev.get("end") or "")[:10]
    if start and end and len(end) == 10:
        try:
            from datetime import date
            if (date.fromisoformat(end) - date.fromisoformat(start)).days > MAX_EVENT_DAYS:
                return True
        except ValueError:
            pass
    return False


PRICE_RE = re.compile(r"\bfree\b|\$\s?\d+(?:\.\d\d)?(?:\s?[-–]\s?\$?\d+(?:\.\d\d)?)?", re.I)


def clean_text(s) -> str:
    s = html.unescape(str(s or ""))
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def guess_zone(location: str, title: str, default_zone: str, zones: dict) -> str:
    text = f"{location} {title}"
    for z in re.findall(r"\b(98\d{3})\b", location or ""):
        if z in ZIP_TO_ZONE and ZIP_TO_ZONE[z] in zones:
            return ZIP_TO_ZONE[z]
    low = (location or "").lower()
    if low:
        # neighborhood names from zones.yaml hints, e.g. "Ballard", "Fremont"
        for key, z in zones.items():
            for hint in z.get("hint", "").split(","):
                hint = hint.strip().lower()
                if len(hint) > 3 and re.search(r"\b" + re.escape(hint) + r"\b", low):
                    return key
    if ONLINE_WORDS.search(text) and "online" in zones and not re.search(r"\d{5}", location or ""):
        return "online"
    return default_zone if default_zone in zones else next(iter(zones))


def guess_categories(title: str, description: str, feed_categories: str, defaults: list[str]) -> list[str]:
    text = f"{title} {feed_categories} {description[:400]}"
    found = [k for k, rx in CATEGORY_RE.items() if rx.search(text)]
    # words in the title are the strongest signal: put those first
    found.sort(key=lambda k: 0 if CATEGORY_RE[k].search(title) else 1)
    if not found:  # fall back to the source's usual type only when the event itself says nothing
        found = [d for d in defaults if d in config.CATEGORIES]
    return found[:3]


def guess_price(text: str) -> str:
    m = PRICE_RE.search(text or "")
    if not m:
        return ""
    return "Free" if m.group(0).lower() == "free" else m.group(0).replace(" ", "")


def make_event(*, title: str, start: str, end: str = "", all_day: bool = False, location: str = "",
               url: str = "", description: str = "", feed_categories: str = "",
               src: dict, zones: dict) -> dict | None:
    title = clean_text(title)[:200]
    if not title or not start:
        return None
    description = clean_text(description)
    location = clean_text(location)
    venue, _, address = location.partition(",")
    summary = description[:160].rsplit(" ", 1)[0] + "…" if len(description) > 160 else description
    defaults = src.get("categories") or []
    if isinstance(defaults, str):
        defaults = [c.strip() for c in defaults.split(",")]
    return {
        "title": title,
        "start": start[:16],
        "end": (end or "")[:16] or None,
        "all_day": all_day,
        # single-venue sources (Town Hall, a jazz club) can name the venue and pin the area
        "venue": (src.get("venue_name") or venue.strip())[:120] or None,
        "address": address.strip()[:200] or None,
        "zone": src["zone"] if src.get("zone_lock") and src.get("zone") in zones
        else guess_zone(location, title, src.get("zone", "downtown"), zones),
        # hand-written schedules (art walks, Critical Mass) say exactly what they are
        "categories": [d for d in defaults if d in config.CATEGORIES][:3]
        if src.get("type") == "recurring" and defaults
        else guess_categories(title, description, clean_text(feed_categories), defaults),
        "price": guess_price(f"{title} {description}") or None,
        "url": (url or "").strip()[:300] or None,
        "summary": summary or None,
    }
