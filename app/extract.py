"""Claude turns raw text / flyer images into structured events."""
import base64
import logging
from datetime import datetime

import anthropic
import httpx

from . import config

log = logging.getLogger(__name__)

_client: anthropic.AsyncAnthropic | None = None


def client() -> anthropic.AsyncAnthropic:
    global _client
    if _client is None:
        _client = anthropic.AsyncAnthropic(api_key=config.ANTHROPIC_API_KEY)
    return _client


ZONES = config.load_zones()

EVENT_TOOL = {
    "name": "save_events",
    "description": "Save the upcoming events found in the content. Call with an empty list if there are none.",
    "input_schema": {
        "type": "object",
        "properties": {
            "events": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "description": "Short event name"},
                        "start": {"type": "string", "description": "Local Seattle time, ISO 8601 without offset: YYYY-MM-DDTHH:MM, or YYYY-MM-DD if no time"},
                        "end": {"type": "string", "description": "Same format as start, if known"},
                        "all_day": {"type": "boolean"},
                        "venue": {"type": "string"},
                        "address": {"type": "string"},
                        "zone": {"type": "string", "enum": list(ZONES.keys())},
                        "categories": {
                            "type": "array",
                            "items": {"type": "string", "enum": list(config.CATEGORIES.keys())},
                            "description": "1-3 categories",
                        },
                        "price": {"type": "string", "description": "e.g. Free, $15, $10-25, or empty if unknown"},
                        "url": {"type": "string", "description": "Ticket or info link if present"},
                        "summary": {"type": "string", "description": "One sentence, max 160 characters"},
                    },
                    "required": ["title", "start", "zone", "categories"],
                },
            }
        },
        "required": ["events"],
    },
}


def _system_prompt() -> str:
    now = datetime.now(config.TZ)
    zone_lines = "\n".join(f"- {k}: {v['hint']}" for k, v in ZONES.items())
    return f"""You extract local events in the Seattle area from web pages, calendar feeds and social media posts.
Today is {now:%A, %B %d, %Y}; the time zone is America/Los_Angeles.

Rules:
- Only include events happening today or later, in the Seattle area or online. Skip past events.
- A post that is not announcing a specific event (menu photo, promo, general news) yields no events.
- If a year is missing, use the next upcoming date. Resolve "this Saturday", "tomorrow" etc. relative to the post date if given, else today.
- Recurring events ("trivia every Tuesday"): list at most the next 3 occurrences within 3 weeks.
- Read flyer images carefully: the date, time and place are often only in the image.
- Pick the zone from the venue or address. If unclear, use the source's default zone.
- Zones:
{zone_lines}
- Do not invent details. Leave unknown fields empty.
Always answer by calling the save_events tool."""


async def _image_block(url: str) -> dict | None:
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as h:
            r = await h.get(url)
            r.raise_for_status()
        media = r.headers.get("content-type", "image/jpeg").split(";")[0]
        if media not in ("image/jpeg", "image/png", "image/gif", "image/webp") or len(r.content) > 4_500_000:
            return None
        return {"type": "image", "source": {"type": "base64", "media_type": media,
                                             "data": base64.b64encode(r.content).decode()}}
    except Exception as e:  # noqa: BLE001
        log.info("image download failed %s: %s", url, e)
        return None


async def extract_events(text: str, *, source_name: str, default_zone: str,
                         image_urls: list[str] | None = None,
                         image_bytes: list[tuple[bytes, str]] | None = None) -> list[dict]:
    content: list[dict] = []
    for url in (image_urls or [])[:3]:
        block = await _image_block(url)
        if block:
            content.append(block)
    for data, media in (image_bytes or [])[:3]:
        content.append({"type": "image", "source": {"type": "base64", "media_type": media,
                                                     "data": base64.b64encode(data).decode()}})
    content.append({
        "type": "text",
        "text": f"Source: {source_name}\nDefault zone for this source: {default_zone}\n\n"
                f"<content>\n{text[:60000]}\n</content>",
    })

    try:
        resp = await client().messages.create(
            model=config.CLAUDE_MODEL,
            max_tokens=4000,
            system=_system_prompt(),
            tools=[EVENT_TOOL],
            tool_choice={"type": "tool", "name": "save_events"},
            messages=[{"role": "user", "content": content}],
        )
    except anthropic.APIError as e:
        log.warning("Claude error for %s: %s", source_name, e)
        raise

    if resp.stop_reason == "refusal":
        log.info("Claude declined content from %s", source_name)
        return []
    for block in resp.content:
        if block.type == "tool_use" and block.name == "save_events":
            events = block.input.get("events") or []
            return [_clean(e, default_zone) for e in events if e.get("title") and e.get("start")]
    return []


def _clean(e: dict, default_zone: str) -> dict:
    start = e["start"].strip()
    if len(start) == 10:  # date only
        e["all_day"] = True
    e["start"] = start[:16]
    if e.get("end"):
        e["end"] = e["end"].strip()[:16]
    if e.get("zone") not in ZONES:
        e["zone"] = default_zone if default_zone in ZONES else next(iter(ZONES))
    e["categories"] = [c for c in (e.get("categories") or []) if c in config.CATEGORIES][:3]
    for k in ("venue", "address", "price", "url", "summary"):
        if e.get(k):
            e[k] = str(e[k]).strip()[:300]
    return e
