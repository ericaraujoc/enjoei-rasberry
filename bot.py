import asyncio
import logging
import os
import re
import time
import traceback
from datetime import datetime
from functools import wraps

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

import runner
import stores as store_mgr

load_dotenv()

TOKEN = os.environ["TELEGRAM_TOKEN"]
OWNER_ID = int(os.environ["TELEGRAM_USER_ID"])

MAX_CONSECUTIVE_ERRORS = 3

logging.basicConfig(
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# ── Conversation states ───────────────────────────────────────────────────────
ADD_COOKIE, ADD_URL, ADD_NAME, ADD_INTERVAL = range(4)
REN_SELECT, REN_NEW = range(4, 6)
SETINT_SELECT, SETINT_NEW = range(6, 8)
EXC_SELECT, EXC_ID = range(8, 10)


def _extract_product_id(raw: str) -> int | None:
    raw = raw.strip()
    if raw.isdigit():
        return int(raw)
    matches = re.findall(r"(\d{5,})", raw)
    return int(matches[-1]) if matches else None


# ── Auth decorator ────────────────────────────────────────────────────────────
def owner_only(func):
    @wraps(func)
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id != OWNER_ID:
            return
        return await func(update, ctx)
    return wrapper


# ── /start ────────────────────────────────────────────────────────────────────
@owner_only
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "🛒 *Enjoei Megafonar Bot*\n\n"
        "/addcookie — add a store\n"
        "/status — stores & today's stats\n"
        "/rename — rename a store\n"
        "/remove — remove a store\n"
        "/resume — today's summary\n"
        "/setinterval — change a store's run interval\n"
        "/health — scheduler health & error info\n"
        "/kick — force reset all stores (unstuck)\n"
        "/fixme — diagnose & repair everything\n"
        "/exclude — stop boosting a specific ad (e.g. one in modo grátis)\n"
        "/excluded — list/re-enable excluded ads\n"
        "/autoprice — toggle auto-accepting lower-price offers per store",
        parse_mode="Markdown",
    )


# ── /status ───────────────────────────────────────────────────────────────────
@owner_only
async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    stores = store_mgr.all_stores()
    if not stores:
        await update.message.reply_text("No stores yet. Use /addcookie.")
        return

    now = time.time()
    lines = ["📊 *Store Status*\n"]
    for sid, s in stores.items():
        stats = store_mgr.today_stats(sid)
        last = s.get("last_boost")
        last_str = datetime.fromisoformat(last).strftime("%H:%M") if last else "never"
        next_run = s.get("next_run", 0)
        wait_sec = max(0, next_run - now)
        wait_str = f"{int(wait_sec // 60)}m {int(wait_sec % 60)}s" if wait_sec > 0 else "now"
        icon = "🟢" if s["active"] else "🔴"
        cookie_preview = s["cookie"][:20] + "..."
        errors = s.get("consecutive_errors", 0)
        err_str = f" | ⚠️ {errors} errors" if errors > 0 else ""
        lines.append(
            f"{icon} *{s['name']}*\n"
            f"   Interval: every {s.get('interval_minutes', 20)} min | next in: {wait_str}\n"
            f"   Last boost: {last_str}\n"
            f"   Today: {stats['total_boosts']} boosts / {stats['rounds']} rounds{err_str}\n"
            f"   Cookie: `{cookie_preview}`\n"
        )

    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


# ── /resume ───────────────────────────────────────────────────────────────────
@owner_only
async def cmd_resume(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_resume(ctx.bot, update.effective_chat.id)


async def _send_resume(bot, chat_id: int) -> None:
    stores = store_mgr.all_stores()
    if not stores:
        return
    date_str = datetime.now().strftime("%d/%m/%Y")
    lines = [f"📈 *Daily Resume — {date_str}*\n"]
    total = 0
    for sid, s in stores.items():
        stats = store_mgr.today_stats(sid)
        boosts = stats["total_boosts"]
        rounds = stats["rounds"]
        total += boosts
        lines.append(f"• *{s['name']}* (every {s.get('interval_minutes', 20)} min): {boosts} boosts / {rounds} rounds")
    lines.append(f"\n*Total: {total} boosts today*")
    await bot.send_message(chat_id, "\n".join(lines), parse_mode="Markdown")


# ── /health ───────────────────────────────────────────────────────────────────
@owner_only
async def cmd_health(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    heartbeat = store_mgr.get_heartbeat()
    stores = store_mgr.all_stores()

    lines = ["🩺 *Bot Health*\n"]

    if heartbeat:
        hb_time = datetime.fromisoformat(heartbeat)
        age = (datetime.now() - hb_time).total_seconds()
        if age < 60:
            lines.append(f"💓 Heartbeat: {int(age)}s ago — *healthy*")
        elif age < 300:
            lines.append(f"💛 Heartbeat: {int(age // 60)}m ago — *ok*")
        else:
            lines.append(f"🔴 Heartbeat: {int(age // 60)}m ago — *STALE*")
    else:
        lines.append("⚪ Heartbeat: never recorded")

    if stores:
        lines.append("\n*Store Errors:*")
        for sid, s in stores.items():
            errors = s.get("consecutive_errors", 0)
            active = "🟢" if s["active"] else "🔴 PAUSED"
            if errors > 0:
                lines.append(f"  {active} {s['name']}: {errors} consecutive errors")
            else:
                lines.append(f"  {active} {s['name']}: no errors")

    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


# ── /kick ─────────────────────────────────────────────────────────────────────
@owner_only
async def cmd_kick(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    names = store_mgr.kick_all_stores()
    if not names:
        await update.message.reply_text("No stores to kick.")
        return
    store_list = ", ".join(names)
    await update.message.reply_text(
        f"⚡ *Kicked {len(names)} store(s)*: {store_list}\n\n"
        "All stores reactivated, errors cleared, running immediately.",
        parse_mode="Markdown",
    )


# ── /fixme ────────────────────────────────────────────────────────────────────
@owner_only
async def cmd_fixme(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text("🔧 *Phase 1: Quick Reset...*", parse_mode="Markdown")

    # Phase 1: Reset everything
    stores_before = store_mgr.all_stores()
    fixes = []
    for sid, s in stores_before.items():
        if not s["active"]:
            fixes.append(f"  ✅ Reactivated *{s['name']}*")
        if s.get("consecutive_errors", 0) > 0:
            fixes.append(f"  ✅ Cleared {s['consecutive_errors']} errors on *{s['name']}*")

    names = store_mgr.kick_all_stores()

    if fixes:
        await update.message.reply_text(
            "🔧 *Fixes applied:*\n" + "\n".join(fixes),
            parse_mode="Markdown",
        )
    else:
        await update.message.reply_text("✅ No issues found — all stores were healthy.")

    # Phase 2: Test-boost each store
    await update.message.reply_text(
        f"🔧 *Phase 2: Testing {len(names)} store(s)...*\n"
        "This may take a minute.",
        parse_mode="Markdown",
    )

    stores = store_mgr.all_stores()
    results = []
    for sid, s in stores.items():
        try:
            excluded = frozenset(s.get("excluded_products", []))
            accept_discounts = s.get("auto_accept_discount", True)
            count = await runner.executar_megafonar(s["url"], s["cookie"], excluded, accept_discounts)
            if count == -1:
                results.append(f"  🔴 *{s['name']}*: cookie expired — update with /addcookie")
            elif count == 0:
                results.append(f"  🟡 *{s['name']}*: connected but 0 boosts available")
            else:
                store_mgr.record_boost(sid, count)
                interval = s.get("interval_minutes", 20)
                store_mgr.set_next_run(sid, time.time() + interval * 60)
                results.append(f"  🟢 *{s['name']}*: working — {count} boosts done")
        except asyncio.TimeoutError:
            results.append(f"  🔴 *{s['name']}*: timed out (90s) — site may be down")
        except Exception as e:
            results.append(f"  🔴 *{s['name']}*: error — `{e}`")

    await update.message.reply_text(
        "🔧 *Test Results:*\n" + "\n".join(results),
        parse_mode="Markdown",
    )


# ── /addcookie conversation ───────────────────────────────────────────────────

@owner_only
async def cmd_addcookie(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text(
        "1/4 — Paste the `_website_session_7` cookie value:\n_(or /cancel to abort)_",
        parse_mode="Markdown",
    )
    return ADD_COOKIE


async def got_cookie(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    ctx.user_data["cookie"] = update.message.text.strip()
    await update.message.reply_text(
        "2/4 — Run interval in minutes? (e.g. `20`)", parse_mode="Markdown"
    )
    return ADD_INTERVAL


async def got_interval(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    raw = update.message.text.strip()
    if not raw.isdigit() or int(raw) < 5:
        await update.message.reply_text("Please enter a number ≥ 5.")
        return ADD_INTERVAL
    ctx.user_data["interval"] = int(raw)
    await update.message.reply_text(
        "3/4 — Custom name for this store? (e.g. `Loja Érica`)", parse_mode="Markdown"
    )
    return ADD_NAME


async def got_name(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    ctx.user_data["name"] = update.message.text.strip()
    await update.message.reply_text(
        "4/4 — Store handle on Enjoei? (e.g. `@ericshop`)", parse_mode="Markdown"
    )
    return ADD_URL


async def got_url(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    name = ctx.user_data["name"]
    interval = ctx.user_data["interval"]
    store_mgr.add_store(
        name=name,
        url=update.message.text.strip(),
        cookie=ctx.user_data["cookie"],
        interval_minutes=interval,
    )
    await update.message.reply_text(
        f"✅ *{name}* added — runs every *{interval} min*!", parse_mode="Markdown"
    )
    return ConversationHandler.END


async def cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text("Cancelled.")
    return ConversationHandler.END


# ── /rename conversation ──────────────────────────────────────────────────────
@owner_only
async def cmd_rename(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    stores = store_mgr.all_stores()
    if not stores:
        await update.message.reply_text("No stores to rename.")
        return ConversationHandler.END
    keyboard = [
        [InlineKeyboardButton(s["name"], callback_data=sid)]
        for sid, s in stores.items()
    ]
    await update.message.reply_text(
        "Which store to rename?",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
    return REN_SELECT


async def ren_selected(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    ctx.user_data["rename_id"] = q.data
    store = store_mgr.get_store(q.data)
    await q.edit_message_text(
        f"New name for *{store['name']}*:", parse_mode="Markdown"
    )
    return REN_NEW


async def ren_done(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    new_name = update.message.text.strip()
    store_mgr.rename_store(ctx.user_data["rename_id"], new_name)
    await update.message.reply_text(f"✅ Renamed to *{new_name}*.", parse_mode="Markdown")
    return ConversationHandler.END


# ── /setinterval conversation ─────────────────────────────────────────────────
@owner_only
async def cmd_setinterval(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    stores = store_mgr.all_stores()
    if not stores:
        await update.message.reply_text("No stores configured.")
        return ConversationHandler.END
    keyboard = [
        [InlineKeyboardButton(
            f"{s['name']} (now: {s.get('interval_minutes', 20)} min)",
            callback_data=sid,
        )]
        for sid, s in stores.items()
    ]
    await update.message.reply_text(
        "Which store's interval to change?",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
    return SETINT_SELECT


async def setint_selected(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    ctx.user_data["setint_id"] = q.data
    store = store_mgr.get_store(q.data)
    current = store.get("interval_minutes", 20)
    await q.edit_message_text(
        f"*{store['name']}* — current interval: *{current} min*\n\nNew interval (minutes, min 5):",
        parse_mode="Markdown",
    )
    return SETINT_NEW


async def setint_done(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    raw = update.message.text.strip()
    if not raw.isdigit() or int(raw) < 5:
        await update.message.reply_text("Please enter a number ≥ 5.")
        return SETINT_NEW
    minutes = int(raw)
    sid = ctx.user_data["setint_id"]
    store = store_mgr.get_store(sid)
    store_mgr.set_store_interval(sid, minutes)
    await update.message.reply_text(
        f"✅ *{store['name']}* will now run every *{minutes} min*.", parse_mode="Markdown"
    )
    return ConversationHandler.END


# ── /exclude conversation ─────────────────────────────────────────────────────
@owner_only
async def cmd_exclude(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    stores = store_mgr.all_stores()
    if not stores:
        await update.message.reply_text("No stores yet. Use /addcookie.")
        return ConversationHandler.END
    keyboard = [
        [InlineKeyboardButton(s["name"], callback_data=sid)]
        for sid, s in stores.items()
    ]
    await update.message.reply_text(
        "Which store has the ad you want to stop boosting?",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
    return EXC_SELECT


async def exc_selected(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    ctx.user_data["exclude_id"] = q.data
    await q.edit_message_text(
        "Paste the ad's link on Enjoei (or just its numeric ID):\n_(or /cancel to abort)_",
        parse_mode="Markdown",
    )
    return EXC_ID


async def exc_done(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    pid = _extract_product_id(update.message.text)
    if pid is None:
        await update.message.reply_text(
            "Couldn't find a product ID in that. Paste the full ad link (e.g. `.../p/nome-12345678`) "
            "or just the numeric ID.",
            parse_mode="Markdown",
        )
        return EXC_ID
    sid = ctx.user_data["exclude_id"]
    store = store_mgr.get_store(sid)
    store_mgr.exclude_product(sid, pid)
    await update.message.reply_text(
        f"🚫 Product `{pid}` will no longer be boosted for *{store['name']}*.\n"
        "Use /excluded to review or re-enable it later.",
        parse_mode="Markdown",
    )
    return ConversationHandler.END


# ── /excluded ─────────────────────────────────────────────────────────────────
@owner_only
async def cmd_excluded(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    stores = store_mgr.all_stores()
    lines = ["🚫 *Excluded products*\n"]
    buttons = []
    any_excluded = False
    for sid, s in stores.items():
        excluded = s.get("excluded_products", [])
        if not excluded:
            continue
        any_excluded = True
        lines.append(f"*{s['name']}*:")
        for pid in excluded:
            lines.append(f"  • `{pid}`")
            buttons.append(
                [InlineKeyboardButton(f"✅ Re-enable {pid} ({s['name']})", callback_data=f"inc_{sid}_{pid}")]
            )

    if not any_excluded:
        await update.message.reply_text("No products excluded right now.")
        return

    await update.message.reply_text(
        "\n".join(lines) + "\n\nTap to re-enable boosting for an ad:",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def include_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    _, sid, pid = q.data.split("_", 2)
    store_mgr.include_product(sid, int(pid))
    await q.edit_message_text(f"✅ Product `{pid}` can be boosted again.", parse_mode="Markdown")


# ── /autoprice ────────────────────────────────────────────────────────────────
def _autoprice_keyboard(stores: dict) -> InlineKeyboardMarkup:
    buttons = []
    for sid, s in stores.items():
        enabled = s.get("auto_accept_discount", True)
        label = f"{'🟢' if enabled else '⚪'} {s['name']}: {'ON' if enabled else 'OFF'}"
        buttons.append([InlineKeyboardButton(label, callback_data=f"ap_{sid}")])
    return InlineKeyboardMarkup(buttons)


@owner_only
async def cmd_autoprice(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    stores = store_mgr.all_stores()
    if not stores:
        await update.message.reply_text("No stores yet. Use /addcookie.")
        return
    await update.message.reply_text(
        "🏷 *Auto-accept lower-price offers*\n"
        "When ON, the bot accepts Enjoei's suggested price drop to get max exposure.\n\n"
        "Tap a store to toggle:",
        parse_mode="Markdown",
        reply_markup=_autoprice_keyboard(stores),
    )


async def autoprice_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    sid = q.data[3:]  # strip "ap_"
    store = store_mgr.get_store(sid)
    if not store:
        await q.edit_message_text("⚠️ Store not found (removed?).")
        return
    current = store.get("auto_accept_discount", True)
    store_mgr.set_auto_accept_discount(sid, not current)
    await q.edit_message_reply_markup(reply_markup=_autoprice_keyboard(store_mgr.all_stores()))


# ── /remove ───────────────────────────────────────────────────────────────────
@owner_only
async def cmd_remove(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    stores = store_mgr.all_stores()
    if not stores:
        await update.message.reply_text("No stores to remove.")
        return
    keyboard = [
        [InlineKeyboardButton(f"🗑 {s['name']}", callback_data=f"rm_{sid}")]
        for sid, s in stores.items()
    ]
    await update.message.reply_text(
        "Which store to remove?",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def remove_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    sid = q.data[3:]  # strip "rm_"
    store = store_mgr.get_store(sid)
    if not store:
        await q.edit_message_text("⚠️ Store not found (already removed?).")
        return
    store_mgr.remove_store(sid)
    await q.edit_message_text(f"🗑 *{store['name']}* removed.", parse_mode="Markdown")


# ── Scheduler ─────────────────────────────────────────────────────────────────
async def _scheduler(app: Application) -> None:
    resume_sent_today: str | None = None

    while True:
        try:
            now = time.time()
            stores = store_mgr.all_stores()

            for sid, s in stores.items():
                if not s.get("active"):
                    continue
                if now < s.get("next_run", 0):
                    continue

                logger.info(f"Running: {s['name']} (every {s.get('interval_minutes', 20)} min)")
                interval = s.get("interval_minutes", 20)
                try:
                    excluded = frozenset(s.get("excluded_products", []))
                    accept_discounts = s.get("auto_accept_discount", True)
                    count = await runner.executar_megafonar(s["url"], s["cookie"], excluded, accept_discounts)
                    if count == -1:
                        errors = store_mgr.increment_errors(sid)
                        await app.bot.send_message(
                            OWNER_ID,
                            f"⚠️ *{s['name']}*: cookie expired or not logged in."
                            f"\n({errors}/{MAX_CONSECUTIVE_ERRORS} consecutive errors)",
                            parse_mode="Markdown",
                        )
                    else:
                        store_mgr.record_boost(sid, count)
                        store_mgr.set_next_run(sid, now + interval * 60)
                        logger.info(f"{s['name']}: {count} boosts — next in {interval} min")
                        continue
                except asyncio.TimeoutError:
                    errors = store_mgr.increment_errors(sid)
                    logger.error(f"{s['name']}: global timeout (90s)")
                    try:
                        await app.bot.send_message(
                            OWNER_ID,
                            f"⏱ *{s['name']}*: timed out (90s)"
                            f"\n({errors}/{MAX_CONSECUTIVE_ERRORS} consecutive errors)",
                            parse_mode="Markdown",
                        )
                    except Exception:
                        pass
                except Exception as e:
                    errors = store_mgr.increment_errors(sid)
                    logger.error(f"{s['name']} error: {e}")
                    try:
                        await app.bot.send_message(
                            OWNER_ID,
                            f"❌ *{s['name']}*: error — `{e}`"
                            f"\n({errors}/{MAX_CONSECUTIVE_ERRORS} consecutive errors)",
                            parse_mode="Markdown",
                        )
                    except Exception:
                        pass

                store_mgr.set_next_run(sid, now + interval * 60)

                current_errors = store_mgr.get_store(sid).get("consecutive_errors", 0)
                if current_errors >= MAX_CONSECUTIVE_ERRORS:
                    store_mgr.deactivate_store(sid)
                    logger.warning(f"{s['name']}: auto-paused after {MAX_CONSECUTIVE_ERRORS} consecutive errors")
                    try:
                        await app.bot.send_message(
                            OWNER_ID,
                            f"🛑 *{s['name']}* auto-paused after {MAX_CONSECUTIVE_ERRORS} consecutive errors.\n"
                            "Use /kick or /fixme to reactivate.",
                            parse_mode="Markdown",
                        )
                    except Exception:
                        pass

            # Daily resume at 23:55
            dt = datetime.now()
            today = dt.strftime("%Y-%m-%d")
            if dt.hour == 23 and dt.minute >= 55 and resume_sent_today != today:
                await _send_resume(app.bot, OWNER_ID)
                resume_sent_today = today

            store_mgr.update_heartbeat()

        except Exception as e:
            logger.exception("Scheduler crash — auto-recovering in 10s")
            try:
                await app.bot.send_message(
                    OWNER_ID,
                    f"🔄 *Scheduler crashed*: `{e}`\n\nAuto-recovering in 10s...",
                    parse_mode="Markdown",
                )
            except Exception:
                pass
            await asyncio.sleep(10)
            continue

        await asyncio.sleep(30)


async def _post_init(app: Application) -> None:
    asyncio.create_task(_scheduler(app))
    logger.info("Scheduler started")


# ── Global error handler ──────────────────────────────────────────────────────
async def error_handler(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Unhandled exception", exc_info=ctx.error)
    try:
        await ctx.bot.send_message(
            OWNER_ID,
            f"❌ *Unhandled error*: `{ctx.error}`",
            parse_mode="Markdown",
        )
    except Exception:
        pass


# ── Entry point ───────────────────────────────────────────────────────────────
def main() -> None:
    app = Application.builder().token(TOKEN).post_init(_post_init).build()

    add_conv = ConversationHandler(
        entry_points=[CommandHandler("addcookie", cmd_addcookie)],
        states={
            ADD_COOKIE:   [MessageHandler(filters.TEXT & ~filters.COMMAND, got_cookie)],
            ADD_INTERVAL: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_interval)],
            ADD_NAME:     [MessageHandler(filters.TEXT & ~filters.COMMAND, got_name)],
            ADD_URL:      [MessageHandler(filters.TEXT & ~filters.COMMAND, got_url)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    rename_conv = ConversationHandler(
        entry_points=[CommandHandler("rename", cmd_rename)],
        states={
            REN_SELECT: [CallbackQueryHandler(ren_selected)],
            REN_NEW:    [MessageHandler(filters.TEXT & ~filters.COMMAND, ren_done)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    setint_conv = ConversationHandler(
        entry_points=[CommandHandler("setinterval", cmd_setinterval)],
        states={
            SETINT_SELECT: [CallbackQueryHandler(setint_selected)],
            SETINT_NEW:    [MessageHandler(filters.TEXT & ~filters.COMMAND, setint_done)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    exclude_conv = ConversationHandler(
        entry_points=[CommandHandler("exclude", cmd_exclude)],
        states={
            EXC_SELECT: [CallbackQueryHandler(exc_selected)],
            EXC_ID:     [MessageHandler(filters.TEXT & ~filters.COMMAND, exc_done)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(CommandHandler("health", cmd_health))
    app.add_handler(CommandHandler("kick", cmd_kick))
    app.add_handler(CommandHandler("fixme", cmd_fixme))
    app.add_handler(CommandHandler("remove", cmd_remove))
    app.add_handler(CommandHandler("excluded", cmd_excluded))
    app.add_handler(CommandHandler("autoprice", cmd_autoprice))
    app.add_handler(CallbackQueryHandler(remove_cb, pattern=r"^rm_"))
    app.add_handler(CallbackQueryHandler(include_cb, pattern=r"^inc_"))
    app.add_handler(CallbackQueryHandler(autoprice_cb, pattern=r"^ap_"))
    app.add_handler(add_conv)
    app.add_handler(rename_conv)
    app.add_handler(setint_conv)
    app.add_handler(exclude_conv)
    app.add_error_handler(error_handler)

    app.run_polling()


if __name__ == "__main__":
    main()
