"""Fetch raw items from each source type, then let Claude extract events."""
import asyncio
import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse

import feedparser
import httpx
import icalendar
import recurring_ical_events
from bs4 import BeautifulSoup

from . import config, db, direct
from .extract import ZONES as _ZONES, extract_events


def extract_zones() -> dict:
    return _ZONES

log = logging.getLogger(__name__)

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) SeattleEventsBot/1.0 (personal use)"}


def _key(*parts: str) -> str:
    return hashlib.sha1("|".join(parts).encode()).hexdigest()


def all_sources() -> list[dict]:
    return config.load_yaml_sources() + db.db_sources()


def _is_due(src: dict, force: bool, min_hours: float = 0) -> bool:
    if force:
        return True
    last = db.source_last_run(src["id"])
    if not last:
        return True
    if src["type"] == "facebook_events":
        hours = config.FACEBOOK_EVENTS_EVERY_HOURS
    elif src["type"] in config.APIFY_TYPES:
        hours = config.APIFY_EVERY_HOURS
    else:
        hours = config.COLLECT_EVERY_HOURS
    hours = max(hours, min_hours)
    return datetime.now(config.TZ) - last >= timedelta(hours=hours) - timedelta(minutes=10)


def any_due(min_hours: float = 0) -> bool:
    """True if at least one source hasn't been checked recently enough."""
    return any(_is_due(s, False, min_hours) for s in all_sources())


def is_running() -> bool:
    return _lock.locked()


async def _save(events: list[dict], source_name: str) -> int:
    today = datetime.now(config.TZ).strftime("%Y-%m-%d")
    return sum(db.add_event(e, source_name) for e in events
               if e["start"][:10] >= today and not direct.is_noise(e))


async def _process(src: dict, key: str, text: str, image_urls: list[str] | None = None) -> int:
    """Send one raw item to Claude unless this exact content was already processed."""
    if db.is_seen(key):
        return 0
    events = await extract_events(text, source_name=src["name"], default_zone=src.get("zone", "downtown"),
                                  image_urls=image_urls)
    db.mark_seen(key)
    return await _save(events, src["name"])


async def _get(url: str, **kw) -> httpx.Response:
    async with httpx.AsyncClient(timeout=45, follow_redirects=True, headers=UA) as h:
        r = await h.get(url, **kw)
        r.raise_for_status()
        return r


async def _in_batches(src: dict, lines: list[str], header: str, size: int = 25) -> int:
    added = 0
    for i in range(0, len(lines), size):
        chunk = "\n".join(lines[i:i + size])
        added += await _process(src, _key(src["id"], chunk), f"{header}:\n{chunk}")
    return added


# -------------------------------------------------------------- per type

def _local_iso(dt) -> tuple[str, bool]:
    """iCal DTSTART/DTEND value -> ('YYYY-MM-DDTHH:MM' or 'YYYY-MM-DD', all_day)."""
    if isinstance(dt, datetime):
        if dt.tzinfo:
            dt = dt.astimezone(config.TZ)
        return dt.strftime("%Y-%m-%dT%H:%M"), False
    return dt.strftime("%Y-%m-%d"), True


def _ical_categories(v) -> str:
    if v is None:
        return ""
    out = []
    for c in (v if isinstance(v, list) else [v]):
        out += [str(x) for x in getattr(c, "cats", [c])]
    return ",".join(out)


def _save_direct(events: list[dict | None], src: dict) -> int:
    today = datetime.now(config.TZ).strftime("%Y-%m-%d")
    return sum(db.add_event(e, src["name"]) for e in events
               if e and e["start"][:10] >= today and not direct.is_noise(e))


async def collect_ical(src: dict) -> int:
    r = await _get(src["url"])
    cal = icalendar.Calendar.from_ical(r.content)
    now = datetime.now(config.TZ)
    days = int(src.get("days_ahead", 60))
    occurrences = recurring_ical_events.of(cal).between(now - timedelta(hours=6), now + timedelta(days=days))

    if src.get("use_claude"):  # optional: let Claude read the feed instead
        lines = []
        for ev in occurrences:
            start, _ = _local_iso(ev.get("DTSTART").dt)
            lines.append(f"- {ev.get('SUMMARY', '')} | start: {start} | location: {ev.get('LOCATION', '')} | "
                         f"url: {ev.get('URL', '')} | {str(ev.get('DESCRIPTION', ''))[:400]}")
        return await _in_batches(src, lines, "Calendar feed entries")

    zones = extract_zones()
    events = []
    for ev in occurrences:
        start, all_day = _local_iso(ev.get("DTSTART").dt)
        end = _local_iso(ev.get("DTEND").dt)[0] if ev.get("DTEND") else ""
        cats = _ical_categories(ev.get("CATEGORIES"))
        events.append(direct.make_event(
            title=str(ev.get("SUMMARY", "")), start=start, end=end, all_day=all_day,
            location=str(ev.get("LOCATION", "")), url=str(ev.get("URL", "")),
            description=str(ev.get("DESCRIPTION", "")), feed_categories=cats or "",
            src=src, zones=zones))
    return _save_direct(events, src)


async def collect_squarespace(src: dict) -> int:
    """Squarespace events pages return structured JSON with ?format=json."""
    url = src["url"].split("?")[0]
    r = await _get(url, params={"format": "json"})
    data = r.json()
    items = data.get("upcoming") or data.get("items") or []
    parsed = urlparse(url)
    base = f"{parsed.scheme}://{parsed.netloc}"
    zones = extract_zones()
    events = []
    for it in items:
        if not it.get("startDate"):
            continue
        start = datetime.fromtimestamp(it["startDate"] / 1000, config.TZ)
        end = datetime.fromtimestamp(it["endDate"] / 1000, config.TZ) if it.get("endDate") else None
        loc = it.get("location") or {}
        place = ", ".join(x for x in [loc.get("addressTitle"), loc.get("addressLine1"), loc.get("addressLine2")] if x)
        events.append(direct.make_event(
            title=it.get("title", ""), start=start.strftime("%Y-%m-%dT%H:%M"),
            end=end.strftime("%Y-%m-%dT%H:%M") if end else "",
            location=place or src.get("venue", ""), url=f"{base}{it.get('fullUrl', '')}",
            description=it.get("excerpt") or "", feed_categories=",".join(it.get("categories") or []),
            src=src, zones=zones))
    return _save_direct(events, src)


async def collect_webpage(src: dict) -> int:
    r = await _get(src["url"])
    soup = BeautifulSoup(r.text, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "header", "footer", "nav"]):
        tag.decompose()
    for a in soup.find_all("a", href=True):  # keep link targets: often ticket/info links
        a.replace_with(f"{a.get_text(' ', strip=True)} ({urljoin(src['url'], a['href'])})")
    text = "\n".join(line for line in (l.strip() for l in soup.get_text("\n").splitlines()) if line)
    if len(text) < 200:
        raise RuntimeError("page has almost no text (probably built with JavaScript); look for an iCal feed")
    return await _process(src, _key(src["id"], text), f"Web page {src['url']}:\n{text}")


WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "last": -1}


def _recurring_dates(rule: str, days_ahead: int = 60) -> list:
    """'every wednesday' or 'last friday' / 'first saturday' (monthly) -> upcoming dates."""
    words = rule.lower().split()
    if len(words) != 2 or words[1] not in WEEKDAYS:
        raise RuntimeError(f"can't understand rule '{rule}' (use e.g. 'every wednesday' or 'last friday')")
    which, wd = words[0], WEEKDAYS.index(words[1])
    today = datetime.now(config.TZ).date()
    out = []
    for i in range(days_ahead + 1):
        d = today + timedelta(days=i)
        if d.weekday() != wd:
            continue
        if which == "every":
            out.append(d)
        elif which in ORDINALS:
            n = ORDINALS[which]
            if n > 0 and (d.day - 1) // 7 + 1 == n:
                out.append(d)
            elif n == -1 and (d + timedelta(days=7)).month != d.month:
                out.append(d)
        else:
            raise RuntimeError(f"can't understand rule '{rule}'")
    return out


async def collect_recurring(src: dict) -> int:
    """Fixed schedule written in sources.yaml (e.g. Critical Mass, last Friday of the month). No web, no Claude."""
    zones = extract_zones()
    events = []
    months = set(src.get("months") or [])
    for d in _recurring_dates(src["rule"], int(src.get("days_ahead", 60))):
        if months and d.month not in months:
            continue
        t = src.get("time", "")
        events.append(direct.make_event(
            title=src.get("title") or src["name"], start=f"{d.isoformat()}T{t}" if t else d.isoformat(),
            all_day=not t, location=src.get("venue", ""), url=src.get("url", ""),
            description=src.get("description", ""), src=src, zones=zones))
    return _save_direct(events, src)


async def collect_rss(src: dict) -> int:
    r = await _get(src["url"])
    feed = feedparser.parse(r.content)
    added = 0
    for entry in feed.entries[:20]:
        text = (f"{entry.get('title', '')}\nPublished: {entry.get('published', '')}\n{entry.get('link', '')}\n"
                f"{BeautifulSoup(entry.get('summary', ''), 'html.parser').get_text(' ')}")
        added += await _process(src, _key(src["id"], entry.get("id") or entry.get("link") or text), text)
    return added


async def collect_ticketmaster(src: dict) -> int:
    if not config.TICKETMASTER_KEY:
        raise RuntimeError("TICKETMASTER_KEY not set")
    now = datetime.now(timezone.utc)
    params = {
        "apikey": config.TICKETMASTER_KEY, "latlong": "47.6062,-122.3321", "radius": "20", "unit": "miles",
        "startDateTime": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "endDateTime": (now + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "size": "100", "sort": "date,asc",
    }
    r = await _get("https://app.ticketmaster.com/discovery/v2/events.json", params=params)
    lines = []
    for e in r.json().get("_embedded", {}).get("events", []):
        venue = (e.get("_embedded", {}).get("venues") or [{}])[0]
        start = e.get("dates", {}).get("start", {})
        lines.append(
            f"- {e.get('name')} | {start.get('localDate')} {start.get('localTime', '')} | "
            f"{venue.get('name', '')}, {venue.get('address', {}).get('line1', '')}, "
            f"{venue.get('city', {}).get('name', '')} | "
            f"{(e.get('classifications') or [{}])[0].get('segment', {}).get('name', '')} | {e.get('url', '')}"
        )
    return await _in_batches(src, lines, "Ticketmaster listings", size=30)


# ----------------------------------------------------------------- apify

async def run_apify(actor: str, run_input: dict) -> list[dict]:
    if not config.APIFY_TOKEN:
        raise RuntimeError("APIFY_TOKEN not set")
    base = "https://api.apify.com/v2"
    auth = {"token": config.APIFY_TOKEN}
    async with httpx.AsyncClient(timeout=90) as h:
        r = await h.post(f"{base}/acts/{actor.replace('/', '~')}/runs", params=auth, json=run_input)
        r.raise_for_status()
        run = r.json()["data"]
        for _ in range(20):  # wait up to ~20 minutes
            if run["status"] not in ("READY", "RUNNING"):
                break
            r = await h.get(f"{base}/actor-runs/{run['id']}", params={**auth, "waitForFinish": 60})
            r.raise_for_status()
            run = r.json()["data"]
        if run["status"] != "SUCCEEDED":
            raise RuntimeError(f"Apify run {run['status']} ({actor})")
        r = await h.get(f"{base}/datasets/{run['defaultDatasetId']}/items",
                        params={**auth, "clean": "true", "format": "json"})
        r.raise_for_status()
        return r.json()


def _first_image(item: dict) -> list[str]:
    for k in ("displayUrl", "imageUrl", "image", "thumbnailUrl", "thumbnail", "coverPhoto"):
        v = item.get(k)
        if isinstance(v, str) and v.startswith("http"):
            return [v]
        if isinstance(v, dict) and str(v.get("url", "")).startswith("http"):
            return [v["url"]]
    imgs = item.get("images") or item.get("media") or []
    if imgs and isinstance(imgs, list):
        first = imgs[0]
        if isinstance(first, str):
            return [first]
        if isinstance(first, dict):
            for k in ("url", "thumbnail", "photo_image"):
                if str(first.get(k, "")).startswith("http"):
                    return [first[k]]
    return []


def _item_text(item: dict) -> str:
    """Compact JSON of the useful fields; Claude reads whatever the actor returns."""
    drop = {"images", "media", "latestComments", "childPosts", "musicInfo", "owner", "comments", "reactions"}
    slim = {k: v for k, v in item.items() if k not in drop and v not in (None, "", [], {})}
    return json.dumps(slim, ensure_ascii=False, default=str)[:8000]


def _item_id(item: dict) -> str:
    for k in ("id", "shortCode", "postId", "url", "postUrl"):
        if item.get(k):
            return str(item[k])
    return _key(_item_text(item))


def _handle(url: str) -> str:
    """'https://www.instagram.com/some_cafe/' -> 'some_cafe'"""
    parts = [p for p in urlparse(url).path.split("/") if p and p not in ("events", "pg", "profile.php")]
    return parts[0].lower() if parts else ""


async def collect_social(src_list: list[dict], kind: str) -> dict[str, int]:
    """One Apify run for all sources of a kind (cheaper than one run per account)."""
    by_url = {s["url"].rstrip("/"): s for s in src_list}
    n = config.SOCIAL_POSTS_PER_ACCOUNT
    if kind == "instagram":
        actor = config.APIFY_INSTAGRAM_ACTOR
        run_input = {"directUrls": list(by_url), "resultsType": "posts", "resultsLimit": n,
                     "onlyPostsNewerThan": "7 days", "addParentData": False}
    elif kind == "facebook_events":
        actor = config.APIFY_FACEBOOK_EVENTS_ACTOR
        run_input = {"startUrls": [{"url": u} for u in by_url], "maxEvents": 10 * len(by_url)}
    else:
        actor = config.APIFY_FACEBOOK_POSTS_ACTOR
        run_input = {"startUrls": [{"url": u} for u in by_url], "resultsLimit": n}

    items = await run_apify(actor, run_input)
    results = {s["id"]: 0 for s in src_list}
    handles = {_handle(u): s for u, s in by_url.items()}
    for item in items:
        owner = str(item.get("ownerUsername") or item.get("username") or "").lower()
        if owner in handles:
            src = handles[owner]
        else:  # fall back to finding the handle anywhere in the item
            blob = json.dumps(item, default=str).lower()
            src = next((s for h, s in handles.items() if h and h in blob), src_list[0])
        images = _first_image(item) if kind != "facebook_events" else []
        try:
            results[src["id"]] += await _process(src, _key(kind, _item_id(item)),
                                                 f"{kind} item:\n{_item_text(item)}", images)
        except Exception as e:  # noqa: BLE001
            log.warning("item from %s failed: %s", src["name"], e)
    return results


COLLECTORS = {
    "ical": collect_ical,
    "recurring": collect_recurring,
    "squarespace": collect_squarespace,
    "webpage": collect_webpage,
    "rss": collect_rss,
    "ticketmaster": collect_ticketmaster,
}

_lock = asyncio.Lock()


def is_free(src: dict) -> bool:
    """Sources read without Claude (no tokens)."""
    return src["type"] in ("ical", "squarespace", "recurring") and not src.get("use_claude")


async def collect_all(force: bool = False, min_hours: float = 0, only_free: bool = False) -> str:
    """Check every source that is due. Returns a short report."""
    if _lock.locked():
        return "A check is already in progress."
    async with _lock:
        return await _collect_all(force, min_hours, only_free)


async def _collect_all(force: bool, min_hours: float = 0, only_free: bool = False) -> str:
    report = []
    sources = [s for s in all_sources() if _is_due(s, force, min_hours) and (is_free(s) or not only_free)]

    for src in [s for s in sources if s["type"] in COLLECTORS]:
        try:
            n = await COLLECTORS[src["type"]](src)
            db.set_source_run(src["id"], f"ok, {n} new")
            report.append(f"{src['name']}: {n} new")
        except Exception as e:  # noqa: BLE001
            log.warning("source %s failed: %s", src["name"], e)
            db.set_source_run(src["id"], f"error: {str(e)[:150]}")
            report.append(f"{src['name']}: ERROR {str(e)[:100]}")

    for kind in sorted(config.APIFY_TYPES):
        group = [s for s in sources if s["type"] == kind and s.get("url")]
        if not group:
            continue
        try:
            results = await collect_social(group, kind)
            for s in group:
                db.set_source_run(s["id"], f"ok, {results[s['id']]} new")
            report.append(f"{kind} ({len(group)} accounts): {sum(results.values())} new")
        except Exception as e:  # noqa: BLE001
            log.warning("%s batch failed: %s", kind, e)
            for s in group:
                db.set_source_run(s["id"], f"error: {str(e)[:150]}")
            report.append(f"{kind}: ERROR {str(e)[:100]}")

    db.prune_old_events()
    return "\n".join(report) or "Nothing was due."
