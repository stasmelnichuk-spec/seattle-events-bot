"""Telegram bot: a button menu to browse Seattle events, pick areas and interests, get a daily digest."""
import html
import logging
from datetime import datetime, timedelta

from telegram import (BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions,
                      Update)
from telegram.constants import ParseMode
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

from . import collectors, config, db, direct
from .extract import ZONES, extract_events

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)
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
            if update.callback_query:
                await update.callback_query.answer()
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


def btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text, callback_data=data)


BACK = InlineKeyboardMarkup([[btn("⬅️ Menu", "m:menu")]])


# ------------------------------------------------------------- the menu

def main_menu(admin: bool) -> InlineKeyboardMarkup:
    rows = [
        [btn("📅 Today", "m:today"), btn("🌅 Tomorrow", "m:tomorrow")],
        [btn("🎉 This weekend", "m:weekend"), btn("🗓 Next 7 days", "m:week")],
        [btn("📆 Pick a date", "m:pick"), btn("🔍 Search", "m:search")],
        [btn("📍 My areas", "m:zones"), btn("❤️ My interests", "m:interests")],
        [btn("⏰ Morning message", "m:digest"), btn("➕ Add an event", "m:add")],
    ]
    if admin:
        rows.append([btn("🛠 Sources", "m:sources"), btn("🔄 Check now", "m:collect"),
                     btn("📊 Stats", "m:stats")])
    return InlineKeyboardMarkup(rows)


def menu_text(u: dict) -> str:
    z = ", ".join(ZONES[k]["name"].split(" /")[0] for k in u["zones"] if k in ZONES) or "all of Seattle"
    i = ", ".join(config.CATEGORIES[k] for k in u["interests"] if k in config.CATEGORIES) or "everything"
    return ("🏙 <b>Seattle Events</b>\n\n"
            f"📍 Areas: {html.escape(z)}\n❤️ Interests: {html.escape(i)}\n\n"
            "What would you like to see?")


async def show_menu(chat_id: int, context: ContextTypes.DEFAULT_TYPE, admin: bool, edit_query=None):
    u = db.get_user(chat_id)
    if edit_query:
        await edit_query.edit_message_text(menu_text(u), parse_mode=ParseMode.HTML,
                                           reply_markup=main_menu(admin))
    else:
        await context.bot.send_message(chat_id, menu_text(u), parse_mode=ParseMode.HTML,
                                       reply_markup=main_menu(admin))


# ------------------------------------------------------------ event lists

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
    """Group by day; on each day local spots first, then big calendars (capped); split into Telegram-sized messages."""
    if not rows:
        return [f"<b>{html.escape(header)}</b>\n\nNothing found for your areas and interests. "
                "Try 📍 My areas or ❤️ My interests in the menu."]
    big = config.big_source_names()
    days: dict[str, list] = {}
    for r in rows:
        days.setdefault(r["start"][:10], []).append(r)

    blocks = []
    for day, items in days.items():
        local = [r for r in items if r["source"] not in big]
        large = [r for r in items if r["source"] in big]
        lines = [f"<u>{datetime.fromisoformat(day).strftime('%A, %b %-d')}</u>"]
        lines += [fmt_event(r) for r in local]
        if large:
            shown = large[:config.BIG_PER_DAY]
            if local:
                lines.append("<i>From big calendars:</i>")
            lines += [fmt_event(r) for r in shown]
            hidden = len(large) - len(shown)
            if hidden > 0:
                names = sorted({r["source"] for r in large[len(shown):]})
                lines.append(f"   <i>+{hidden} more from {html.escape(', '.join(names))} — "
                             "try 🔍 Search or narrow ❤️ My interests</i>")
        blocks.append("\n".join(lines))

    chunks, cur = [], f"<b>{html.escape(header)}</b>"
    for block in blocks:
        while len(block) > 3800:  # a single very long day: split by lines
            cut = block.rfind("\n", 0, 3800)
            piece, block = block[:cut], block[cut + 1:]
            chunks.append(cur)
            cur = piece
        if len(cur) + len(block) + 2 > 3800:
            chunks.append(cur)
            cur = block
        else:
            cur += "\n\n" + block
    chunks.append(cur)
    return chunks


def date_range(kind: str) -> tuple[str, str, str]:
    t = today()
    if kind == "today":
        a = b = t
        label = "Today"
    elif kind == "tomorrow":
        a = b = t + timedelta(days=1)
        label = "Tomorrow"
    elif kind == "weekend":
        a = t + timedelta(days=4 - t.weekday()) if t.weekday() < 4 else t
        b = t + timedelta(days=6 - t.weekday())
        label = "This weekend"
    else:
        a, b = t, t + timedelta(days=7)
        label = "Next 7 days"
    return a.strftime("%Y-%m-%d"), b.strftime("%Y-%m-%d"), label


async def send_events(chat_id: int, context, date_from: str, date_to: str, header: str,
                      text: str | None = None, with_menu_button: bool = True):
    if collectors.is_running():
        await context.bot.send_message(chat_id, "🔄 I'm already checking for new events, one moment…")
    elif collectors.any_due(config.REFRESH_AFTER_HOURS):
        await context.bot.send_message(chat_id, "🔄 Checking for new events first, this takes about a minute…")
        try:
            log.info("on-demand check:\n%s", await collectors.collect_all(min_hours=config.REFRESH_AFTER_HOURS))
        except Exception:  # noqa: BLE001
            log.exception("on-demand check failed")
    u = db.get_user(chat_id)
    rows = db.query_events(date_from, date_to, u["zones"], u["interests"], text=text, limit=400)
    chunks = fmt_list(rows, header)
    for n, chunk in enumerate(chunks):
        last = n == len(chunks) - 1
        await context.bot.send_message(chat_id, chunk, parse_mode=ParseMode.HTML,
                                       link_preview_options=NO_PREVIEW,
                                       reply_markup=BACK if (last and with_menu_button) else None)


# ------------------------------------------------------------ date picker

PICK_DAYS = 14          # days shown per page
PICK_MAX_AHEAD = 84     # how far ahead you can page (12 weeks)


def date_picker(offset: int) -> InlineKeyboardMarkup:
    start = today() + timedelta(days=offset)
    days = [start + timedelta(days=i) for i in range(PICK_DAYS)]
    rows, row = [], []
    for d in days:
        label = "Today" if d.date() == today().date() else d.strftime("%a %b %-d")
        row.append(btn(label, f"p:{d.strftime('%Y-%m-%d')}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    nav = []
    if offset > 0:
        nav.append(btn("◀️ Earlier", f"pk:{max(0, offset - PICK_DAYS)}"))
    if offset + PICK_DAYS < PICK_MAX_AHEAD:
        nav.append(btn("Later ▶️", f"pk:{offset + PICK_DAYS}"))
    rows.append(nav + [btn("⬅️ Menu", "m:menu")] if nav else [btn("⬅️ Menu", "m:menu")])
    return InlineKeyboardMarkup(rows)


PICK_TEXT = "📆 <b>Pick a date</b>\n\nTap a day to see its events:"


# ------------------------------------------------------ settings screens

def zones_keyboard(u: dict) -> InlineKeyboardMarkup:
    rows = [[btn(("✅ " if k in u["zones"] else "▫️ ") + v["name"], f"z:{k}")] for k, v in ZONES.items()]
    rows.append([btn("All of Seattle", "z:*"), btn("✔️ Done", "m:menu")])
    return InlineKeyboardMarkup(rows)


def interests_keyboard(u: dict) -> InlineKeyboardMarkup:
    items = list(config.CATEGORIES.items())
    rows = [[btn(("✅ " if k in u["interests"] else "▫️ ") + v, f"c:{k}") for k, v in items[i:i + 2]]
            for i in range(0, len(items), 2)]
    rows.append([btn("Everything", "c:*"), btn("✔️ Done", "m:menu")])
    return InlineKeyboardMarkup(rows)


def digest_text(u: dict) -> str:
    state = f"ON, every day at {u['digest_hour']}:00" if u["digest_on"] else "OFF"
    return f"⏰ <b>Morning message</b>\n\nEvery morning I can send you today's events.\nNow: <b>{state}</b>"


def digest_keyboard(u: dict) -> InlineKeyboardMarkup:
    hours = [btn(("✅ " if u["digest_on"] and u["digest_hour"] == h else "") + f"{h}:00", f"d:{h}")
             for h in (7, 8, 9, 10)]
    toggle = btn("🔕 Turn off", "d:off") if u["digest_on"] else btn("🔔 Turn on", "d:on")
    return InlineKeyboardMarkup([hours, [toggle, btn("⬅️ Menu", "m:menu")]])


# ------------------------------------------------------------ commands

@guard
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("await_search", None)
    await show_menu(update.effective_chat.id, context, is_admin(update))


def _dates_cmd(kind: str):
    @guard
    async def handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
        a, b, label = date_range(kind)
        await send_events(update.effective_chat.id, context, a, b, label)
    return handler


@guard
async def cmd_date(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(PICK_TEXT, parse_mode=ParseMode.HTML, reply_markup=date_picker(0))


@guard
async def cmd_search(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = " ".join(context.args).strip()
    if not text:
        context.user_data["await_search"] = True
        await update.message.reply_text("🔍 Type a word to search for (like jazz, comedy, market):")
        return
    await do_search(update.effective_chat.id, context, text)


async def do_search(chat_id: int, context, text: str):
    t = today()
    await send_events(chat_id, context, t.strftime("%Y-%m-%d"), (t + timedelta(days=60)).strftime("%Y-%m-%d"),
                      f"Search: {text}", text=text)


@guard
async def zones(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = db.get_user(update.effective_chat.id)
    await update.message.reply_text("📍 Tap the areas you care about (none selected = all of Seattle):",
                                    reply_markup=zones_keyboard(u))


@guard
async def interests(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = db.get_user(update.effective_chat.id)
    await update.message.reply_text("❤️ Tap your interests (none selected = everything):",
                                    reply_markup=interests_keyboard(u))


@guard
async def cmd_digest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = db.get_user(update.effective_chat.id)
    if context.args and context.args[0].isdigit() and 0 <= int(context.args[0]) <= 23:
        u["digest_hour"], u["digest_on"] = int(context.args[0]), 1
        db.save_user(u)
    await update.message.reply_text(digest_text(u), parse_mode=ParseMode.HTML, reply_markup=digest_keyboard(u))


ADD_HELP = ("➕ <b>Add an event</b>\n\nSend me a <b>photo of a flyer</b>, a screenshot of a post, "
            "or paste the text of an event announcement. I'll read it and add the event.")


# ---------------------------------------------------------------- buttons

@guard
async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    chat_id = q.message.chat.id
    admin = is_admin(update)
    kind, _, key = q.data.partition(":")
    u = db.get_user(chat_id)

    if kind == "m":
        context.user_data.pop("await_search", None)
        if key == "menu":
            await show_menu(chat_id, context, admin, edit_query=q)
        elif key in ("today", "tomorrow", "weekend", "week"):
            a, b, label = date_range(key)
            await send_events(chat_id, context, a, b, label)
        elif key == "pick":
            await q.edit_message_text(PICK_TEXT, parse_mode=ParseMode.HTML, reply_markup=date_picker(0))
        elif key == "search":
            context.user_data["await_search"] = True
            await context.bot.send_message(chat_id, "🔍 Type a word to search for (like jazz, comedy, market):")
        elif key == "zones":
            await q.edit_message_text("📍 Tap the areas you care about (none selected = all of Seattle):",
                                      reply_markup=zones_keyboard(u))
        elif key == "interests":
            await q.edit_message_text("❤️ Tap your interests (none selected = everything):",
                                      reply_markup=interests_keyboard(u))
        elif key == "digest":
            await q.edit_message_text(digest_text(u), parse_mode=ParseMode.HTML, reply_markup=digest_keyboard(u))
        elif key == "add":
            await q.edit_message_text(ADD_HELP, parse_mode=ParseMode.HTML, reply_markup=BACK)
        elif key in ("sources", "collect", "stats") and admin:
            await ADMIN_ACTIONS[key](chat_id, context)
        return

    if kind == "pk" and key.isdigit():
        offset = min(int(key), PICK_MAX_AHEAD)
        await q.edit_message_reply_markup(reply_markup=date_picker(offset))
        return

    if kind == "p":
        try:
            day = datetime.strptime(key, "%Y-%m-%d")
        except ValueError:
            return
        await send_events(chat_id, context, key, key, day.strftime("%A, %B %-d"))
        return

    if kind in ("z", "c"):
        field = "zones" if kind == "z" else "interests"
        if key == "*":
            u[field] = []
        elif key in u[field]:
            u[field].remove(key)
        else:
            u[field].append(key)
        db.save_user(u)
        await q.edit_message_reply_markup(reply_markup=zones_keyboard(u) if kind == "z" else interests_keyboard(u))
        return

    if kind == "d":
        if key == "off":
            u["digest_on"] = 0
        elif key == "on":
            u["digest_on"] = 1
        elif key.isdigit():
            u["digest_hour"], u["digest_on"] = int(key), 1
        db.save_user(u)
        await q.edit_message_text(digest_text(u), parse_mode=ParseMode.HTML, reply_markup=digest_keyboard(u))


# --------------------------------------------- typed text and photos

@guard
async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    text = msg.caption or msg.text or ""

    if context.user_data.pop("await_search", False) and msg.text:
        await do_search(msg.chat.id, context, msg.text.strip()[:60])
        return

    images = []
    if msg.photo:
        f = await msg.photo[-1].get_file()
        images.append((bytes(await f.download_as_bytearray()), "image/jpeg"))
    if not images and len(text) < 15:
        await msg.reply_text("Tap a button below, or send me a flyer photo to add an event.",
                             reply_markup=main_menu(is_admin(update)))
        return
    await msg.chat.send_action("typing")
    try:
        events = await extract_events(text or "(see image)", source_name="Sent to bot",
                                      default_zone="downtown", image_bytes=images)
    except Exception as e:  # noqa: BLE001
        await msg.reply_text(f"Couldn't read that: {e}", reply_markup=BACK)
        return
    added = [e for e in events if db.add_event(e, "Sent to bot")]
    if not events:
        await msg.reply_text("I didn't find an upcoming event in that.", reply_markup=BACK)
    elif not added:
        await msg.reply_text("Already have that one 👍", reply_markup=BACK)
    else:
        lines = [f"• {html.escape(e['title'])} — {e['start'].replace('T', ' ')}" for e in added]
        await msg.reply_text("Added:\n" + "\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=BACK)


# ---------------------------------------------------------------- admin

async def admin_sources(chat_id: int, context):
    lines = []
    for s in collectors.all_sources():
        status = db.source_status(s["id"]) or "not checked yet"
        num = f"#{s['id'][1:]} " if s["id"].startswith("d") else ""
        lines.append(f"{num}{s['name']} [{s['type']}, {s.get('zone', '-')}]: {status}")
    text = ("🛠 Sources:\n\n" + "\n".join(lines)) if lines else "No sources yet."
    parts = [text[i:i + 3800] for i in range(0, len(text), 3800)]
    for n, part in enumerate(parts):
        await context.bot.send_message(chat_id, part, link_preview_options=NO_PREVIEW,
                                       reply_markup=BACK if n == len(parts) - 1 else None)


async def admin_collect(chat_id: int, context):
    await context.bot.send_message(chat_id, "🔄 Checking all places now, this can take a few minutes…")
    report = await collectors.collect_all(force=True)
    await context.bot.send_message(chat_id, f"Done.\n{report}\n\nUpcoming events stored: {db.count_events()}",
                                   link_preview_options=NO_PREVIEW, reply_markup=BACK)


async def admin_stats(chat_id: int, context):
    await context.bot.send_message(chat_id, f"📊 Upcoming events stored: {db.count_events()}\n"
                                            f"Users: {len(db.all_users())}\nModel: {config.CLAUDE_MODEL}",
                                   reply_markup=BACK)


ADMIN_ACTIONS = {"sources": admin_sources, "collect": admin_collect, "stats": admin_stats}


def _admin_cmd(fn):
    @guard
    @admin_only
    async def handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
        await fn(update.effective_chat.id, context)
    return handler


@guard
@admin_only
async def cmd_addsource(update: Update, context: ContextTypes.DEFAULT_TYPE):
    a = context.args
    if len(a) < 3 or a[0] not in config.SOURCE_TYPES or a[2] not in ZONES:
        await update.message.reply_text(
            "Usage: /addsource <type> <url> <zone> <name>\n"
            f"types: {', '.join(config.SOURCE_TYPES)}\nzones: {', '.join(ZONES)}\n\n"
            "Example: /addsource webpage https://www.someplace.com/events fremont_wall Some Place",
            link_preview_options=NO_PREVIEW)
        return
    name = " ".join(a[3:]) or a[1]
    num = db.add_source(name, a[0], a[1], a[2])
    await update.message.reply_text(f"Added source #{num}: {name}. It will be checked on the next run "
                                    "(or tap 🔄 Check now in the menu).", reply_markup=BACK)


@guard
@admin_only
async def cmd_removesource(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args or not context.args[0].lstrip("#").isdigit():
        await update.message.reply_text("Usage: /removesource 3  (the number from 🛠 Sources)")
        return
    ok = db.remove_source(int(context.args[0].lstrip("#")))
    await update.message.reply_text("Removed." if ok else "No such source.", reply_markup=BACK)


# ----------------------------------------------------------------- jobs

async def job_collect(context: ContextTypes.DEFAULT_TYPE):
    try:
        log.info("collect run:\n%s", await collectors.collect_all())
    except Exception:  # noqa: BLE001
        log.exception("collect run failed")


async def job_free_refresh(context: ContextTypes.DEFAULT_TYPE):
    """Refresh free sources (calendar feeds) in the background. Uses no Claude tokens."""
    try:
        log.info("free refresh:\n%s", await collectors.collect_all(min_hours=config.FREE_REFRESH_HOURS, only_free=True))
    except Exception:  # noqa: BLE001
        log.exception("free refresh failed")


async def job_digest(context: ContextTypes.DEFAULT_TYPE):
    now = today()
    d = now.strftime("%Y-%m-%d")
    for u in db.all_users():
        if not u["digest_on"] or u.get("last_digest") == d or now.hour != (u["digest_hour"] or 8):
            continue
        if u["chat_id"] not in config.ALLOWED_USER_IDS:
            continue
        try:
            await send_events(u["chat_id"], context, d, d, f"☀️ Good morning! Today in Seattle ({now:%a %b %-d})")
            u["last_digest"] = d
            db.save_user(u)
        except Exception:  # noqa: BLE001
            log.exception("digest failed for %s", u["chat_id"])


async def post_init(app: Application):
    me = await app.bot.get_me()
    log.info("Connected to Telegram as @%s (%s)", me.username, me.first_name)
    try:
        await app.bot.send_message(config.ADMIN_ID, "✅ I'm online! Tap /start to open the menu.")
        log.info("Sent 'I'm online' message to owner %s", config.ADMIN_ID)
    except Exception as e:  # noqa: BLE001
        log.warning("Could not message owner %s: %s (check ADMIN_ID, and press Start in the bot chat once)",
                    config.ADMIN_ID, e)
    await app.bot.set_my_commands([
        BotCommand("menu", "Open the menu"),
        BotCommand("today", "Events today"),
        BotCommand("weekend", "This weekend"),
        BotCommand("week", "Next 7 days"),
        BotCommand("date", "Pick a date"),
        BotCommand("search", "Search by word"),
    ])


def main():
    if not (config.TELEGRAM_BOT_TOKEN and config.ADMIN_ID and config.ANTHROPIC_API_KEY):
        raise SystemExit("Set TELEGRAM_BOT_TOKEN, ADMIN_ID and ANTHROPIC_API_KEY in the settings file")
    db.conn()
    removed = db.purge(direct.is_noise)
    if removed:
        log.info("Removed %d stored events that the noise filter skips", removed)
    app = Application.builder().token(config.TELEGRAM_BOT_TOKEN).post_init(post_init).build()

    handlers = [("start", start), ("menu", start), ("help", start),
                ("today", _dates_cmd("today")), ("tomorrow", _dates_cmd("tomorrow")),
                ("weekend", _dates_cmd("weekend")), ("week", _dates_cmd("week")),
                ("date", cmd_date), ("search", cmd_search), ("zones", zones), ("interests", interests), ("digest", cmd_digest),
                ("sources", _admin_cmd(admin_sources)), ("collect", _admin_cmd(admin_collect)),
                ("stats", _admin_cmd(admin_stats)),
                ("addsource", cmd_addsource), ("removesource", cmd_removesource)]
    for name, fn in handlers:
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler((filters.PHOTO | filters.TEXT) & ~filters.COMMAND, on_message))

    # Places are checked when you ask for events. Optional background checks:
    if config.AUTO_COLLECT_HOURS > 0:
        app.job_queue.run_repeating(job_collect, interval=config.AUTO_COLLECT_HOURS * 3600, first=30)
    if config.FREE_REFRESH_HOURS > 0:
        app.job_queue.run_repeating(job_free_refresh, interval=3600, first=20)
    app.job_queue.run_repeating(job_digest, interval=600, first=60)

    log.info("Bot started")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
