"""Telegram bot: pick zones and interests, browse events, get a daily digest."""
import html
import logging
from datetime import datetime, timedelta

from telegram import (BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions,
                      Update)
from telegram.constants import ParseMode
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

from . import collectors, config, db
from .extract import ZONES, extract_events

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


# ------------------------------------------------------------- helpers

def allowed(update: Update) -> bool:
    uid = update.effective_user.id if update.effective_user else 0
    return uid in config.ALLOWED_USER_IDS


def is_admin(update: Update) -> bool:
    return bool(update.effective_user) and update.effective_user.id == config.ADMIN_ID


def guard(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not allowed(update):
            if update.effective_message:
                uid = update.effective_user.id if update.effective_user else "?"
                await update.effective_message.reply_text(
                    f"Sorry, this is a private bot. (Your Telegram ID is {uid}.)")
            return
        return await func(update, context)
    return wrapper


def admin_only(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not is_admin(update):
            await update.effective_message.reply_text("Only the bot owner can do that.")
            return
        return await func(update, context)
    return wrapper


def today() -> datetime:
    return datetime.now(config.TZ)


def fmt_event(r) -> str:
    start = datetime.fromisoformat(r["start"]) if len(r["start"]) > 10 else None
    when = "all day" if r["all_day"] or not start else start.strftime("%-I:%M %p").replace(":00", "")
    title = html.escape(r["title"])
    if r["url"]:
        title = f'<a href="{html.escape(r["url"], quote=True)}">{title}</a>'
    parts = [f"• <b>{when}</b> {title}"]
    place = ", ".join(x for x in [r["venue"], ZONES.get(r["zone"], {}).get("name", "").split(" /")[0]] if x)
    if place:
        parts.append(f"   📍 {html.escape(place)}")
    extra = " · ".join(x for x in [r["price"], r["summary"]] if x)
    if extra:
        parts.append(f"   {html.escape(extra[:180])}")
    return "\n".join(parts)


def fmt_list(rows, header: str) -> list[str]:
    """Group by day and split into Telegram-sized messages."""
    if not rows:
        return [f"<b>{html.escape(header)}</b>\n\nNothing found for your zones and interests. "
                "Try /zones or /interests."]
    chunks, cur, last_day = [], f"<b>{html.escape(header)}</b>", None
    for r in rows:
        day = r["start"][:10]
        block = ""
        if day != last_day:
            block += f"\n\n<u>{datetime.fromisoformat(day).strftime('%A, %b %-d')}</u>"
            last_day = day
        block += "\n" + fmt_event(r)
        if len(cur) + len(block) > 3800:
            chunks.append(cur)
            cur = block.strip()
        else:
            cur += block
    chunks.append(cur)
    return chunks


async def send_events(update_or_chat, context, date_from: str, date_to: str, header: str, text: str | None = None):
    chat_id = update_or_chat if isinstance(update_or_chat, int) else update_or_chat.effective_chat.id
    u = db.get_user(chat_id)
    rows = db.query_events(date_from, date_to, u["zones"], u["interests"], text=text, limit=60)
    for chunk in fmt_list(rows, header):
        await context.bot.send_message(chat_id, chunk, parse_mode=ParseMode.HTML,
                                       link_preview_options=NO_PREVIEW)


# ------------------------------------------------------------ commands

@guard
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    db.get_user(update.effective_chat.id)
    await update.message.reply_text(
        "Hi! I collect Seattle events from big listings and small local pages.\n\n"
        "1. /zones – pick neighborhoods\n2. /interests – pick what you like\n"
        "3. /today /tomorrow /weekend /week – browse\n"
        "/search jazz – find by word\n/digest – morning digest on/off or time (/digest 9)\n\n"
        "Saw a flyer or post? Send me the photo or text and I'll add the event."
        + ("\n\nAdmin: /sources /addsource /removesource /collect /stats" if is_admin(update) else "")
    )


def zones_keyboard(u: dict) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(("✅ " if k in u["zones"] else "▫️ ") + v["name"], callback_data=f"z:{k}")]
            for k, v in ZONES.items()]
    rows.append([InlineKeyboardButton("All of Seattle (clear)", callback_data="z:*"),
                 InlineKeyboardButton("Done", callback_data="done")])
    return InlineKeyboardMarkup(rows)


def interests_keyboard(u: dict) -> InlineKeyboardMarkup:
    items = list(config.CATEGORIES.items())
    rows = []
    for i in range(0, len(items), 2):
        rows.append([InlineKeyboardButton(("✅ " if k in u["interests"] else "▫️ ") + v, callback_data=f"c:{k}")
                     for k, v in items[i:i + 2]])
    rows.append([InlineKeyboardButton("Everything (clear)", callback_data="c:*"),
                 InlineKeyboardButton("Done", callback_data="done")])
    return InlineKeyboardMarkup(rows)


@guard
async def zones(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = db.get_user(update.effective_chat.id)
    await update.message.reply_text("Tap the zones you care about (none selected = all):",
                                    reply_markup=zones_keyboard(u))


@guard
async def interests(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = db.get_user(update.effective_chat.id)
    await update.message.reply_text("Tap your interests (none selected = everything):",
                                    reply_markup=interests_keyboard(u))


@guard
async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    u = db.get_user(q.message.chat.id)
    if q.data == "done":
        z = ", ".join(ZONES[k]["name"] for k in u["zones"] if k in ZONES) or "all of Seattle"
        i = ", ".join(config.CATEGORIES[k] for k in u["interests"] if k in config.CATEGORIES) or "everything"
        await q.edit_message_text(f"Saved.\nZones: {z}\nInterests: {i}\n\nTry /weekend")
        return
    kind, key = q.data.split(":", 1)
    field = "zones" if kind == "z" else "interests"
    if key == "*":
        u[field] = []
    elif key in u[field]:
        u[field].remove(key)
    else:
        u[field].append(key)
    db.save_user(u)
    await q.edit_message_reply_markup(reply_markup=zones_keyboard(u) if kind == "z" else interests_keyboard(u))


@guard
async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    d = today().strftime("%Y-%m-%d")
    await send_events(update, context, d, d, "Today")


@guard
async def cmd_tomorrow(update: Update, context: ContextTypes.DEFAULT_TYPE):
    d = (today() + timedelta(days=1)).strftime("%Y-%m-%d")
    await send_events(update, context, d, d, "Tomorrow")


@guard
async def cmd_weekend(update: Update, context: ContextTypes.DEFAULT_TYPE):
    t = today()
    fri = t + timedelta(days=4 - t.weekday()) if t.weekday() < 4 else t
    sun = t + timedelta(days=6 - t.weekday())
    await send_events(update, context, fri.strftime("%Y-%m-%d"), sun.strftime("%Y-%m-%d"), "This weekend")


@guard
async def cmd_week(update: Update, context: ContextTypes.DEFAULT_TYPE):
    t = today()
    await send_events(update, context, t.strftime("%Y-%m-%d"), (t + timedelta(days=7)).strftime("%Y-%m-%d"),
                      "Next 7 days")


@guard
async def cmd_search(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = " ".join(context.args).strip()
    if not text:
        await update.message.reply_text("Usage: /search jazz")
        return
    t = today()
    await send_events(update, context, t.strftime("%Y-%m-%d"), (t + timedelta(days=60)).strftime("%Y-%m-%d"),
                      f"Search: {text}", text=text)


@guard
async def cmd_digest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = db.get_user(update.effective_chat.id)
    if context.args and context.args[0].isdigit() and 0 <= int(context.args[0]) <= 23:
        u["digest_hour"], u["digest_on"] = int(context.args[0]), 1
    else:
        u["digest_on"] = 0 if u["digest_on"] else 1
    db.save_user(u)
    state = f"ON at {u['digest_hour']}:00" if u["digest_on"] else "OFF"
    await update.message.reply_text(f"Morning digest is {state}. Change time with /digest 9")


# --------------------------------------------- manual add (photo / text)

@guard
async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    text = msg.caption or msg.text or ""
    images = []
    if msg.photo:
        f = await msg.photo[-1].get_file()
        images.append((bytes(await f.download_as_bytearray()), "image/jpeg"))
    if not images and len(text) < 15:
        await msg.reply_text("Send me a flyer photo or paste an event post and I'll add it. /start for help.")
        return
    await msg.chat.send_action("typing")
    try:
        events = await extract_events(text or "(see image)", source_name="Sent to bot",
                                      default_zone="downtown", image_bytes=images)
    except Exception as e:  # noqa: BLE001
        await msg.reply_text(f"Couldn't read that: {e}")
        return
    added = [e for e in events if db.add_event(e, "Sent to bot")]
    if not events:
        await msg.reply_text("I didn't find an upcoming event in that.")
    elif not added:
        await msg.reply_text("Already have that one 👍")
    else:
        lines = [f"• {html.escape(e['title'])} — {e['start'].replace('T', ' ')}" for e in added]
        await msg.reply_text("Added:\n" + "\n".join(lines), parse_mode=ParseMode.HTML)


# ---------------------------------------------------------------- admin

@guard
@admin_only
async def cmd_sources(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lines = []
    for s in collectors.all_sources():
        status = db.source_status(s["id"]) or "not run yet"
        num = f"#{s['id'][1:]} " if s["id"].startswith("d") else ""
        lines.append(f"{num}{s['name']} [{s['type']}, {s.get('zone', '-')}]: {status}")
    text = ("Sources (sources.yaml + added here):\n\n" + "\n".join(lines)) if lines else "No sources yet."
    for i in range(0, len(text), 3800):
        await update.message.reply_text(text[i:i + 3800], link_preview_options=NO_PREVIEW)


@guard
@admin_only
async def cmd_addsource(update: Update, context: ContextTypes.DEFAULT_TYPE):
    a = context.args
    if len(a) < 3 or a[0] not in config.SOURCE_TYPES or a[2] not in ZONES:
        await update.message.reply_text(
            "Usage: /addsource <type> <url> <zone> <name>\n"
            f"types: {', '.join(config.SOURCE_TYPES)}\nzones: {', '.join(ZONES)}\n\n"
            "Example: /addsource instagram https://www.instagram.com/some_cafe/ ballard Some Cafe",
            link_preview_options=NO_PREVIEW)
        return
    name = " ".join(a[3:]) or a[1]
    num = db.add_source(name, a[0], a[1], a[2])
    await update.message.reply_text(f"Added source #{num}: {name}. It will be checked on the next run (or /collect).")


@guard
@admin_only
async def cmd_removesource(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args or not context.args[0].lstrip("#").isdigit():
        await update.message.reply_text("Usage: /removesource 3  (number from /sources; sources.yaml ones are edited in the file)")
        return
    ok = db.remove_source(int(context.args[0].lstrip("#")))
    await update.message.reply_text("Removed." if ok else "No such source.")


@guard
@admin_only
async def cmd_collect(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Collecting from all sources now, this can take a few minutes…")
    report = await collectors.collect_all(force=True)
    await update.message.reply_text(f"Done.\n{report}\n\nUpcoming events stored: {db.count_events()}",
                                    link_preview_options=NO_PREVIEW)


@guard
@admin_only
async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Upcoming events stored: {db.count_events()}\n"
                                    f"Users: {len(db.all_users())}\nModel: {config.CLAUDE_MODEL}")


# ----------------------------------------------------------------- jobs

async def job_collect(context: ContextTypes.DEFAULT_TYPE):
    try:
        log.info("collect run:\n%s", await collectors.collect_all())
    except Exception:  # noqa: BLE001
        log.exception("collect run failed")


async def job_digest(context: ContextTypes.DEFAULT_TYPE):
    now = today()
    d = now.strftime("%Y-%m-%d")
    for u in db.all_users():
        if not u["digest_on"] or u.get("last_digest") == d or now.hour != (u["digest_hour"] or 8):
            continue
        if u["chat_id"] not in config.ALLOWED_USER_IDS:
            continue
        try:
            await send_events(u["chat_id"], context, d, d, f"Good morning! Today in Seattle ({now:%a %b %-d})")
            u["last_digest"] = d
            db.save_user(u)
        except Exception:  # noqa: BLE001
            log.exception("digest failed for %s", u["chat_id"])


async def post_init(app: Application):
    await app.bot.set_my_commands([
        BotCommand("today", "Events today"),
        BotCommand("tomorrow", "Events tomorrow"),
        BotCommand("weekend", "This weekend"),
        BotCommand("week", "Next 7 days"),
        BotCommand("zones", "Pick neighborhoods"),
        BotCommand("interests", "Pick interests"),
        BotCommand("search", "Search by word"),
        BotCommand("digest", "Morning digest on/off or hour"),
        BotCommand("start", "Help"),
    ])


def main():
    if not (config.TELEGRAM_BOT_TOKEN and config.ADMIN_ID and config.ANTHROPIC_API_KEY):
        raise SystemExit("Set TELEGRAM_BOT_TOKEN, ADMIN_ID and ANTHROPIC_API_KEY in the settings file (.env)")
    db.conn()
    app = Application.builder().token(config.TELEGRAM_BOT_TOKEN).post_init(post_init).build()

    for name, fn in [("start", start), ("help", start), ("zones", zones), ("interests", interests),
                     ("today", cmd_today), ("tomorrow", cmd_tomorrow), ("weekend", cmd_weekend),
                     ("week", cmd_week), ("search", cmd_search), ("digest", cmd_digest),
                     ("sources", cmd_sources), ("addsource", cmd_addsource),
                     ("removesource", cmd_removesource), ("collect", cmd_collect), ("stats", cmd_stats)]:
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler((filters.PHOTO | filters.TEXT) & ~filters.COMMAND, on_message))

    # Every hour, check which sources are due (each type has its own interval)
    app.job_queue.run_repeating(job_collect, interval=3600, first=30)
    app.job_queue.run_repeating(job_digest, interval=600, first=60)

    log.info("Bot started")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
