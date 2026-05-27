"""
bot.py — Telegram Referral Reward Bot
======================================
Features
────────
• Referral system with self-referral & double-join protection
• OTP panel reward redemption with Telegram File ID resend
• Full admin panel (inline keyboards, no chat commands needed)
• Support ticket system with admin reply flow
• Force-subscribe channels (multi-channel support)
• Daily bonus, leaderboard, claim history, claim cooldown
• Maintenance mode, broadcast, ban/unban, points management
• Auto-reconnect on DB failure; FloodWait-safe broadcast
• Works on both Replit and Railway without modification

Environment variables required
────────────────────────────────
  BOT_TOKEN         — from @BotFather
  ADMIN_ID          — your Telegram numeric user ID
  NEON_DATABASE_URL — Neon PostgreSQL connection string
      (or DATABASE_URL as fallback)

Railway start command
──────────────────────
  python bot.py        (run from the telegram-bot/ directory)
  or:
  cd telegram-bot && python bot.py
"""

import asyncio
import logging
import os
import sys
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv

load_dotenv()  # loads .env when running locally; no-op on Railway/Replit

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import database as db

# ─────────────────────────────────────────────────────────────
# Config
# ─────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger("bot")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
ADMIN_ID  = int(os.environ.get("ADMIN_ID", "0"))
DB_URL    = (
    os.environ.get("NEON_DATABASE_URL")
    or os.environ.get("DATABASE_URL", "")
)

if not BOT_TOKEN:
    sys.exit("ERROR: BOT_TOKEN is not set.")
if not ADMIN_ID:
    sys.exit("ERROR: ADMIN_ID is not set.")
if not DB_URL:
    sys.exit("ERROR: NEON_DATABASE_URL (or DATABASE_URL) is not set.")

# Globals — set in main()
bot: Bot         = None
pool             = None
BOT_USERNAME: str = ""   # cached once at startup; avoids repeated API calls

# ─────────────────────────────────────────────────────────────
# FSM States
# ─────────────────────────────────────────────────────────────

class AddRewardFSM(StatesGroup):
    name     = State()
    points   = State()
    file     = State()
    password = State()

class EditRewardFSM(StatesGroup):
    value       = State()
    upload_file = State()

class BroadcastFSM(StatesGroup):
    message = State()

class AddChannelFSM(StatesGroup):
    channel = State()

class ReplyTicketFSM(StatesGroup):
    reply = State()

class AddPointsFSM(StatesGroup):
    user_id = State()
    points  = State()

class BanUserFSM(StatesGroup):
    user_id = State()

class EditSettingFSM(StatesGroup):
    value = State()

class SupportFSM(StatesGroup):
    message = State()

# ─────────────────────────────────────────────────────────────
# Keyboard helpers
# ─────────────────────────────────────────────────────────────

def ikb(*rows) -> InlineKeyboardMarkup:
    """Build InlineKeyboardMarkup from rows of InlineKeyboardButton lists."""
    return InlineKeyboardMarkup(inline_keyboard=list(rows))


def b(text: str, data: str = None, url: str = None) -> InlineKeyboardButton:
    """Shorthand for InlineKeyboardButton."""
    if url:
        return InlineKeyboardButton(text=text, url=url)
    return InlineKeyboardButton(text=text, callback_data=data)


def main_menu_kb(admin: bool = False) -> InlineKeyboardMarkup:
    rows = [
        [b("👤 My Profile", "profile"),     b("🎁 Rewards",       "rewards")],
        [b("🔗 Referral Link", "referral"), b("🏆 Leaderboard",   "leaderboard")],
        [b("🎰 Daily Bonus", "daily_bonus"),b("📋 Claim History", "claim_history")],
        [b("📞 Support", "support")],
    ]
    if admin:
        rows.append([b("⚙️ Admin Panel", "admin")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def back_main() -> InlineKeyboardMarkup:
    return ikb([b("🏠 Main Menu", "menu")])


def admin_kb() -> InlineKeyboardMarkup:
    return ikb(
        [b("🎁 Rewards",   "admin_rewards"),   b("👥 Users",    "admin_users")],
        [b("📢 Broadcast", "admin_broadcast"), b("📊 Stats",    "admin_stats")],
        [b("📞 Tickets",   "admin_tickets"),   b("📡 Channels", "admin_channels")],
        [b("⚙️ Settings",  "admin_settings"),  b("📝 Logs",     "admin_logs")],
        [b("🏠 Main Menu", "menu")],
    )


def admin_rewards_kb(rewards: list) -> InlineKeyboardMarkup:
    rows = []
    for r in rewards:
        s = "✅" if r["is_active"] else "❌"
        rows.append([b(f"{s} {r['name']} — {r['points_cost']} pts", f"adm_reward:{r['id']}")])
    rows.append([b("➕ Add Reward", "adm_add_reward")])
    rows.append([b("◀️ Back", "admin")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_reward_edit_kb(rid: int) -> InlineKeyboardMarkup:
    return ikb(
        [b("✏️ Name",    f"adm_rew_name:{rid}"),    b("💎 Points",   f"adm_rew_points:{rid}")],
        [b("📁 File",    f"adm_rew_file:{rid}"),    b("🔑 Password", f"adm_rew_pass:{rid}")],
        [b("🗑️ Delete",  f"adm_rew_del:{rid}")],
        [b("◀️ Rewards", "admin_rewards")],
    )


def admin_settings_kb() -> InlineKeyboardMarkup:
    return ikb(
        [b("👋 Welcome Message",      "set_welcome_message")],
        [b("🔧 Toggle Maintenance",   "set_toggle_maintenance")],
        [b("📝 Maintenance Message",  "set_maintenance_message")],
        [b("🔗 Referral Points",      "set_referral_points")],
        [b("🎰 Daily Bonus Points",   "set_daily_bonus_points")],
        [b("⏱️ Claim Cooldown (hrs)", "set_claim_cooldown_hours")],
        [b("◀️ Back", "admin")],
    )


def confirm_claim_kb(reward_id: int) -> InlineKeyboardMarkup:
    return ikb(
        [b("✅ Confirm Claim", f"do_claim:{reward_id}"), b("❌ Cancel", "rewards")],
    )


def ticket_admin_kb(ticket_id: int) -> InlineKeyboardMarkup:
    return ikb(
        [b("💬 Reply", f"tkt_reply:{ticket_id}"), b("✅ Close", f"tkt_close:{ticket_id}")],
        [b("◀️ All Tickets", "admin_tickets")],
    )


def force_sub_kb(channels: list) -> InlineKeyboardMarkup:
    rows = []
    for ch in channels:
        name  = ch.get("channel_name") or ch.get("channel_username") or "Channel"
        uname = (ch.get("channel_username") or "").lstrip("@")
        url   = f"https://t.me/{uname}" if uname else \
                f"https://t.me/c/{str(ch['channel_id']).lstrip('-100')}"
        rows.append([b(f"📢 Join {name}", url=url)])
    rows.append([b("✅ I've Joined All", "check_sub")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ─────────────────────────────────────────────────────────────
# Utility helpers
# ─────────────────────────────────────────────────────────────

def is_admin(user_id: int) -> bool:
    return user_id == ADMIN_ID


def fmt_dt(dt) -> str:
    if not dt:
        return "N/A"
    try:
        return dt.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return str(dt)


async def safe_edit(msg: Message, text: str, markup=None) -> None:
    """Edit a message, silently ignoring 'not modified' errors."""
    try:
        await msg.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
    except TelegramBadRequest as e:
        err = str(e).lower()
        if "message is not modified" not in err and "message to edit not found" not in err:
            logger.debug("safe_edit failed: %s", e)


async def check_force_subscribe(user_id: int) -> list:
    """Return list of force-subscribe channels the user has NOT joined."""
    channels = await db.get_force_channels(pool)
    not_joined = []
    for ch in channels:
        try:
            member = await bot.get_chat_member(chat_id=ch["channel_id"], user_id=user_id)
            if member.status in ("left", "kicked"):
                not_joined.append(ch)
        except Exception:
            # If we can't check (bot not admin etc.), skip silently
            pass
    return not_joined


async def guard(cb: CallbackQuery) -> bool:
    """Reject non-admin callbacks. Returns True if the caller is admin."""
    if not is_admin(cb.from_user.id):
        await cb.answer("❌ Unauthorized!", show_alert=True)
        return False
    return True


# ─────────────────────────────────────────────────────────────
# Router
# ─────────────────────────────────────────────────────────────

router = Router()


# ══════════════════════════════════════════════════════════════
# /start
# ══════════════════════════════════════════════════════════════

@router.message(CommandStart())
async def cmd_start(msg: Message, state: FSMContext) -> None:
    await state.clear()
    u         = msg.from_user
    user_id   = u.id
    username  = u.username or ""
    full_name = u.full_name or u.first_name or "User"

    # Parse optional referral code: /start ref_<id>
    referrer_id = None
    parts = (msg.text or "").split(maxsplit=1)
    if len(parts) > 1 and parts[1].startswith("ref_"):
        try:
            referrer_id = int(parts[1][4:])
        except ValueError:
            pass

    user_data, is_new = await db.get_or_create_user(
        pool, user_id, username, full_name, referrer_id
    )

    if user_data.get("is_banned"):
        await msg.answer("🚫 You have been banned from this bot.")
        return

    # Force-subscribe check
    not_joined = await check_force_subscribe(user_id)
    if not_joined:
        await msg.answer(
            "📢 <b>Please join our channels to use this bot:</b>",
            reply_markup=force_sub_kb(not_joined),
        )
        return

    # Maintenance check (admin always bypasses)
    if not is_admin(user_id):
        if await db.get_setting(pool, "maintenance_mode", "false") == "true":
            m = await db.get_setting(pool, "maintenance_message", "🔧 Under maintenance.")
            await msg.answer(m)
            return

    adm = is_admin(user_id)

    if is_new and referrer_id:
        ref_pts = await db.get_setting(pool, "referral_points", "2")
        await msg.answer(
            f"🎉 <b>Welcome!</b>\n\n"
            f"You joined via a referral link.\n"
            f"Your friend earned <b>{ref_pts} points</b>! 🎁\n\n"
            f"Share your own link to start earning too!",
            reply_markup=main_menu_kb(adm),
        )
    else:
        welcome = await db.get_setting(
            pool, "welcome_message", "👋 <b>Welcome!</b>"
        )
        await msg.answer(welcome, reply_markup=main_menu_kb(adm))


# ── Force-subscribe verification ──────────────────────────────

@router.callback_query(F.data == "check_sub")
async def check_sub_cb(cb: CallbackQuery) -> None:
    not_joined = await check_force_subscribe(cb.from_user.id)
    if not_joined:
        await cb.answer("❌ You haven't joined all channels yet!", show_alert=True)
        try:
            await cb.message.edit_reply_markup(reply_markup=force_sub_kb(not_joined))
        except TelegramBadRequest:
            pass
        return

    await cb.answer("✅ Verified! Welcome!", show_alert=True)
    adm     = is_admin(cb.from_user.id)
    welcome = await db.get_setting(pool, "welcome_message", "👋 <b>Welcome!</b>")
    await safe_edit(cb.message, welcome, main_menu_kb(adm))


# ══════════════════════════════════════════════════════════════
# Main Menu
# ══════════════════════════════════════════════════════════════

@router.callback_query(F.data == "menu")
async def menu_cb(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await cb.answer()
    user = await db.get_user(pool, cb.from_user.id)
    if user and user.get("is_banned"):
        await cb.answer("🚫 You are banned!", show_alert=True)
        return
    await safe_edit(
        cb.message, "🏠 <b>Main Menu</b>\n\nChoose an option:",
        main_menu_kb(is_admin(cb.from_user.id))
    )


# ══════════════════════════════════════════════════════════════
# Profile
# ══════════════════════════════════════════════════════════════

@router.callback_query(F.data == "profile")
async def profile_cb(cb: CallbackQuery) -> None:
    await cb.answer()
    user = await db.get_user(pool, cb.from_user.id)
    if not user:
        await cb.answer("User not found.", show_alert=True)
        return

    ref_count = await db.get_referral_count(pool, cb.from_user.id)
    claims    = await db.get_user_claims(pool, cb.from_user.id, limit=3)
    ref_link  = f"https://t.me/{BOT_USERNAME}?start=ref_{cb.from_user.id}"

    text = (
        f"👤 <b>Your Profile</b>\n\n"
        f"🆔 ID: <code>{user['user_id']}</code>\n"
        f"💎 Points: <b>{user['points']}</b>\n"
        f"🔗 Referrals: <b>{ref_count}</b>\n"
        f"📅 Joined: {fmt_dt(user['joined_at'])}\n\n"
    )
    if claims:
        text += "📋 <b>Recent Claims:</b>\n"
        for c in claims:
            text += f"  • {c['reward_name']} — {fmt_dt(c['claimed_at'])}\n"
    else:
        text += "<i>No claims yet. Redeem a reward!</i>"

    await safe_edit(cb.message, text, back_main())


# ══════════════════════════════════════════════════════════════
# Referral
# ══════════════════════════════════════════════════════════════

@router.callback_query(F.data == "referral")
async def referral_cb(cb: CallbackQuery) -> None:
    await cb.answer()
    user_id  = cb.from_user.id
    ref_link = f"https://t.me/{BOT_USERNAME}?start=ref_{user_id}"
    stats    = await db.get_referral_stats(pool, user_id)
    ref_pts  = await db.get_setting(pool, "referral_points", "2")

    text = (
        f"🔗 <b>Your Referral Link</b>\n\n"
        f"<code>{ref_link}</code>\n\n"
        f"💎 Earn <b>{ref_pts} points</b> per successful referral\n"
        f"👥 Total Referrals: <b>{stats['total']}</b>\n\n"
    )
    if stats["recent"]:
        text += "👤 <b>Recent Referrals:</b>\n"
        for r in stats["recent"][:5]:
            name = r["full_name"] or "Unknown"
            date = r["joined_at"].strftime("%m/%d") if r.get("joined_at") else ""
            text += f"  • {name} ({date})\n"
    else:
        text += "📢 <i>No referrals yet. Share your link to start earning!</i>"

    share_url = f"https://t.me/share/url?url={ref_link}&text=Join+and+earn+rewards!"
    await safe_edit(cb.message, text, ikb(
        [b("📤 Share Link", url=share_url)],
        [b("🏠 Main Menu", "menu")],
    ))


# ══════════════════════════════════════════════════════════════
# Rewards & Claiming
# ══════════════════════════════════════════════════════════════

@router.callback_query(F.data == "rewards")
async def rewards_cb(cb: CallbackQuery) -> None:
    await cb.answer()
    user    = await db.get_user(pool, cb.from_user.id)
    rewards = await db.get_all_rewards(pool)
    pts     = user["points"] if user else 0

    if not rewards:
        await safe_edit(
            cb.message,
            "🎁 <b>No rewards available yet.</b>\n\nCheck back later!",
            back_main(),
        )
        return

    rows = []
    for r in rewards:
        ok   = "✅" if pts >= r["points_cost"] else "❌"
        warn = "" if r.get("file_id") else " ⚠️"
        rows.append([b(
            f"{ok} 🎁 Claim {r['name']} ({r['points_cost']} pts){warn}",
            f"claim_reward:{r['id']}"
        )])
    rows.append([b("🏠 Main Menu", "menu")])

    await safe_edit(
        cb.message,
        f"🎁 <b>Available Rewards</b>\n\n"
        f"💎 Your Points: <b>{pts}</b>\n\n"
        f"✅ = enough points  ❌ = need more  ⚠️ = file pending",
        InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.callback_query(F.data.startswith("claim_reward:"))
async def claim_reward_cb(cb: CallbackQuery) -> None:
    await cb.answer()
    reward_id = int(cb.data.split(":")[1])
    user      = await db.get_user(pool, cb.from_user.id)
    reward    = await db.get_reward(pool, reward_id)

    if not reward or not reward["is_active"]:
        await cb.answer("❌ Reward not available!", show_alert=True)
        return
    if not reward.get("file_id"):
        await cb.answer("⚠️ No file uploaded for this reward yet!", show_alert=True)
        return

    # Cooldown check
    cooldown = int(await db.get_setting(pool, "claim_cooldown_hours", "0"))
    if cooldown > 0:
        last = await db.get_last_claim_time(pool, cb.from_user.id)
        if last:
            if last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
            next_ok = last + timedelta(hours=cooldown)
            now     = datetime.now(timezone.utc)
            if now < next_ok:
                rem = next_ok - now
                h   = int(rem.total_seconds() // 3600)
                m   = int((rem.total_seconds() % 3600) // 60)
                await cb.answer(
                    f"⏱️ Cooldown active!\nNext claim in {h}h {m}m",
                    show_alert=True,
                )
                return

    pts   = user["points"] if user else 0
    after = pts - reward["points_cost"]

    await safe_edit(
        cb.message,
        f"🎁 <b>Confirm Claim</b>\n\n"
        f"📦 Reward: <b>{reward['name']}</b>\n"
        f"💎 Cost: <b>{reward['points_cost']} points</b>\n"
        f"💰 Your Balance: <b>{pts}</b>\n"
        f"💰 After Claim: <b>{after}</b>\n\n"
        f"Confirm this redemption?",
        confirm_claim_kb(reward_id),
    )


@router.callback_query(F.data.startswith("do_claim:"))
async def do_claim_cb(cb: CallbackQuery) -> None:
    reward_id = int(cb.data.split(":")[1])
    user_id   = cb.from_user.id
    user      = await db.get_user(pool, user_id)
    reward    = await db.get_reward(pool, reward_id)

    if not reward or not reward["is_active"]:
        await cb.answer("❌ Reward no longer available!", show_alert=True)
        return
    if not reward.get("file_id"):
        await cb.answer("⚠️ File not ready yet — contact support.", show_alert=True)
        return
    if not user or user["points"] < reward["points_cost"]:
        have = user["points"] if user else 0
        await cb.answer(
            f"❌ Not enough points!\nNeed {reward['points_cost']}, have {have}",
            show_alert=True,
        )
        return

    # Atomically deduct points
    ok = await db.deduct_points(pool, user_id, reward["points_cost"])
    if not ok:
        await cb.answer("❌ Could not deduct points. Please try again.", show_alert=True)
        return

    await db.add_claim(pool, user_id, reward_id, reward["points_cost"])
    passwd = reward.get("password") or "No password required"

    await cb.answer("✅ Claimed!", show_alert=False)
    await safe_edit(
        cb.message,
        f"✅ <b>Claim Successful!</b>\n\n"
        f"📦 Reward: <b>{reward['name']}</b>\n"
        f"🔑 Password: <code>{passwd}</code>\n\n"
        f"<i>Your file has been sent below. Use the password to open it.</i>",
        ikb(
            [b("🎁 More Rewards", "rewards")],
            [b("🏠 Main Menu", "menu")],
        ),
    )

    # Deliver the file
    try:
        await bot.send_document(
            chat_id=user_id,
            document=reward["file_id"],
            caption=(
                f"📦 <b>{reward['name']}</b>\n"
                f"🔑 Password: <code>{passwd}</code>\n\n"
                f"<i>Use this password to open your panel.</i>"
            ),
        )
    except Exception as e:
        logger.error("File delivery failed for user %d: %s", user_id, e)
        try:
            await bot.send_message(
                user_id,
                "⚠️ File delivery failed. Please contact support and mention your claim.",
            )
        except Exception:
            pass


# ── Claim history ──────────────────────────────────────────────

@router.callback_query(F.data == "claim_history")
async def claim_history_cb(cb: CallbackQuery) -> None:
    await cb.answer()
    claims = await db.get_user_claims(pool, cb.from_user.id, limit=15)
    if not claims:
        await safe_edit(
            cb.message,
            "📋 <b>Claim History</b>\n\nNo claims yet. Redeem a reward to see history!",
            back_main(),
        )
        return

    text = "📋 <b>Your Claim History</b>\n\n"
    for c in claims:
        text += f"• <b>{c['reward_name']}</b> — {c['points_spent']} pts — {fmt_dt(c['claimed_at'])}\n"

    await safe_edit(cb.message, text, back_main())


# ══════════════════════════════════════════════════════════════
# Daily Bonus
# ══════════════════════════════════════════════════════════════

@router.callback_query(F.data == "daily_bonus")
async def daily_bonus_cb(cb: CallbackQuery) -> None:
    await cb.answer()
    user_id   = cb.from_user.id
    daily_pts = int(await db.get_setting(pool, "daily_bonus_points", "1"))
    last      = await db.get_last_daily_bonus(pool, user_id)
    now       = datetime.now(timezone.utc)

    if last:
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        next_claim = last + timedelta(hours=24)
        if now < next_claim:
            rem = next_claim - now
            h   = int(rem.total_seconds() // 3600)
            m   = int((rem.total_seconds() % 3600) // 60)
            await safe_edit(
                cb.message,
                f"🎰 <b>Daily Bonus</b>\n\n"
                f"⏰ Already claimed today!\n"
                f"⏳ Next bonus available in: <b>{h}h {m}m</b>",
                back_main(),
            )
            return

    await db.claim_daily_bonus(pool, user_id)
    await db.add_points(pool, user_id, daily_pts)
    user = await db.get_user(pool, user_id)

    await safe_edit(
        cb.message,
        f"🎰 <b>Daily Bonus Claimed!</b>\n\n"
        f"🎁 +{daily_pts} points added!\n"
        f"💰 New Balance: <b>{user['points']}</b>\n\n"
        f"<i>Come back in 24 hours for more!</i>",
        back_main(),
    )


# ══════════════════════════════════════════════════════════════
# Leaderboard
# ══════════════════════════════════════════════════════════════

@router.callback_query(F.data == "leaderboard")
async def leaderboard_cb(cb: CallbackQuery) -> None:
    await cb.answer()
    leaders = await db.get_leaderboard(pool, 10)
    medals  = ["🥇", "🥈", "🥉"] + ["🏅"] * 7
    text    = "🏆 <b>Leaderboard — Top 10</b>\n\n"

    for i, u in enumerate(leaders):
        medal = medals[i] if i < len(medals) else "🔸"
        name  = u["full_name"] or "Unknown"
        text += f"{medal} <b>{name}</b> — {u['points']} pts ({u['referrals']} refs)\n"

    if not leaders:
        text += "<i>No users yet!</i>"

    await safe_edit(cb.message, text, back_main())


# ══════════════════════════════════════════════════════════════
# Support Ticket System
# ══════════════════════════════════════════════════════════════

@router.callback_query(F.data == "support")
async def support_cb(cb: CallbackQuery) -> None:
    await cb.answer()
    active = await db.get_user_active_ticket(pool, cb.from_user.id)
    if active:
        await safe_edit(
            cb.message,
            f"📞 <b>Support</b>\n\n"
            f"You have open Ticket <b>#{active['id']}</b>.\n"
            f"Our team will respond soon!\n\n"
            f"<i>You can add more info to your ticket by pressing the button below.</i>",
            ikb(
                [b("➕ Add Message", "open_ticket")],
                [b("🏠 Main Menu", "menu")],
            ),
        )
    else:
        await safe_edit(
            cb.message,
            "📞 <b>Support</b>\n\n"
            "Need help? Create a ticket and our team will reply!\n\n"
            "<i>Describe your issue clearly so we can help you faster.</i>",
            ikb(
                [b("📝 Create Ticket", "open_ticket")],
                [b("🏠 Main Menu", "menu")],
            ),
        )


@router.callback_query(F.data == "open_ticket")
async def open_ticket_cb(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    await state.set_state(SupportFSM.message)
    await safe_edit(
        cb.message,
        "📝 <b>Send Your Message</b>\n\n"
        "Type your issue or question and send it as a message:",
        ikb([b("❌ Cancel", "support")]),
    )


@router.message(SupportFSM.message)
async def support_msg_handler(msg: Message, state: FSMContext) -> None:
    await state.clear()
    user_id = msg.from_user.id

    if not msg.text:
        await msg.answer("❌ Please send a text message for your support ticket.")
        return

    active = await db.get_user_active_ticket(pool, user_id)
    if active:
        await db.add_ticket_message(pool, active["id"], user_id, msg.text)
        ticket_id = active["id"]
    else:
        ticket    = await db.create_ticket(pool, user_id, msg.text)
        ticket_id = ticket["id"]

    await msg.answer(
        f"✅ <b>Message Sent!</b>\n\n"
        f"Ticket <b>#{ticket_id}</b> has been updated.\n"
        f"We'll reply as soon as possible!",
        reply_markup=back_main(),
    )

    # Notify admin
    user  = await db.get_user(pool, user_id)
    name  = (user["full_name"] if user else "Unknown") or "Unknown"
    uname = f" @{user['username']}" if user and user.get("username") else ""
    try:
        await bot.send_message(
            ADMIN_ID,
            f"📞 <b>New Support Message</b>\n\n"
            f"Ticket: <b>#{ticket_id}</b>\n"
            f"From: {name}{uname} (<code>{user_id}</code>)\n\n"
            f"📩 {msg.text}",
            reply_markup=ikb(
                [b("💬 Reply", f"tkt_reply:{ticket_id}"),
                 b("✅ Close",  f"tkt_close:{ticket_id}")],
                [b("📋 All Tickets", "admin_tickets")],
            ),
        )
    except Exception as e:
        logger.error("Admin notify failed: %s", e)


# ══════════════════════════════════════════════════════════════
# Admin Panel
# ══════════════════════════════════════════════════════════════

@router.callback_query(F.data == "admin")
async def admin_cb(cb: CallbackQuery, state: FSMContext) -> None:
    if not await guard(cb):
        return
    await state.clear()
    await cb.answer()
    stats = await db.get_stats(pool)
    await safe_edit(
        cb.message,
        f"⚙️ <b>Admin Panel</b>\n\n"
        f"👥 Users: <b>{stats['total_users']}</b>\n"
        f"🎯 Claims: <b>{stats['total_claims']}</b>\n"
        f"🔗 Referrals: <b>{stats['total_referrals']}</b>\n"
        f"📞 Open Tickets: <b>{stats['active_tickets']}</b>",
        admin_kb(),
    )


# ── Admin: Rewards ─────────────────────────────────────────────

@router.callback_query(F.data == "admin_rewards")
async def admin_rewards_cb(cb: CallbackQuery, state: FSMContext) -> None:
    if not await guard(cb):
        return
    await state.clear()
    await cb.answer()
    rewards = await db.get_all_rewards_admin(pool)
    await safe_edit(
        cb.message,
        f"🎁 <b>Manage Rewards</b>\n\n{len(rewards)} reward(s) total:",
        admin_rewards_kb(rewards),
    )


@router.callback_query(F.data.startswith("adm_reward:"))
async def admin_reward_detail(cb: CallbackQuery) -> None:
    if not await guard(cb):
        return
    await cb.answer()
    rid = int(cb.data.split(":")[1])
    r   = await db.get_reward(pool, rid)
    if not r:
        await cb.answer("Reward not found!", show_alert=True)
        return
    file_s  = "✅ Uploaded" if r.get("file_id") else "❌ Not uploaded"
    status  = "Active ✅" if r["is_active"] else "Inactive ❌"
    await safe_edit(
        cb.message,
        f"🎁 <b>{r['name']}</b>\n\n"
        f"💎 Points Cost: <b>{r['points_cost']}</b>\n"
        f"🔑 Password: <code>{r.get('password') or 'None'}</code>\n"
        f"📁 File: {file_s}\n"
        f"📊 Total Claims: <b>{r['claims_count']}</b>\n"
        f"⚡ Status: {status}",
        admin_reward_edit_kb(rid),
    )


@router.callback_query(F.data == "adm_add_reward")
async def adm_add_reward_start(cb: CallbackQuery, state: FSMContext) -> None:
    if not await guard(cb):
        return
    await cb.answer()
    await state.set_state(AddRewardFSM.name)
    await safe_edit(
        cb.message,
        "➕ <b>Add Reward — Step 1/4</b>\n\n"
        "Enter the reward name:\n<i>e.g. 10 Number OTP Panel</i>",
        ikb([b("❌ Cancel", "admin_rewards")]),
    )


@router.message(AddRewardFSM.name)
async def add_reward_name(msg: Message, state: FSMContext) -> None:
    if not is_admin(msg.from_user.id):
        return
    await state.update_data(name=msg.text.strip())
    await state.set_state(AddRewardFSM.points)
    await msg.answer(
        f"✅ Name: <b>{msg.text.strip()}</b>\n\n"
        f"<b>Step 2/4</b> — Enter points cost (number only):"
    )


@router.message(AddRewardFSM.points)
async def add_reward_points(msg: Message, state: FSMContext) -> None:
    if not is_admin(msg.from_user.id):
        return
    try:
        pts = int(msg.text.strip())
        if pts <= 0:
            raise ValueError
    except ValueError:
        await msg.answer("❌ Please enter a valid positive integer!")
        return
    await state.update_data(points=pts)
    await state.set_state(AddRewardFSM.file)
    await msg.answer(
        f"✅ Points: <b>{pts}</b>\n\n"
        f"<b>Step 3/4</b> — Upload the reward file (document/zip).\n"
        f"Type <code>skip</code> to add the file later."
    )


@router.message(AddRewardFSM.file)
async def add_reward_file(msg: Message, state: FSMContext) -> None:
    if not is_admin(msg.from_user.id):
        return
    if msg.document:
        await state.update_data(file_id=msg.document.file_id)
    elif msg.text and msg.text.strip().lower() == "skip":
        await state.update_data(file_id=None)
    else:
        await msg.answer("❌ Send a document file or type <code>skip</code>.")
        return
    await state.set_state(AddRewardFSM.password)
    await msg.answer(
        "<b>Step 4/4</b> — Enter the panel password.\n"
        "Type <code>none</code> if no password is needed."
    )


@router.message(AddRewardFSM.password)
async def add_reward_password(msg: Message, state: FSMContext) -> None:
    if not is_admin(msg.from_user.id):
        return
    passwd = None if msg.text.strip().lower() == "none" else msg.text.strip()
    data   = await state.get_data()
    await state.clear()

    reward = await db.create_reward(
        pool,
        name=data["name"],
        points_cost=data["points"],
        file_id=data.get("file_id"),
        password=passwd,
    )
    await db.add_admin_log(pool, ADMIN_ID, f"Created reward: {data['name']}")
    await msg.answer(
        f"✅ <b>Reward Created!</b>\n\n"
        f"📦 {reward['name']}\n"
        f"💎 {reward['points_cost']} pts\n"
        f"🔑 Password: <code>{passwd or 'None'}</code>\n"
        f"📁 File: {'Uploaded ✅' if reward.get('file_id') else 'Pending ⚠️'}",
        reply_markup=ikb(
            [b("🎁 View Rewards", "admin_rewards")],
            [b("⚙️ Admin Panel",  "admin")],
        ),
    )


# ── Edit reward ────────────────────────────────────────────────

# Handles: adm_rew_name:<id>, adm_rew_points:<id>, adm_rew_file:<id>, adm_rew_pass:<id>
@router.callback_query(F.data.regexp(r"^adm_rew_(name|points|file|pass):\d+$"))
async def edit_reward_field(cb: CallbackQuery, state: FSMContext) -> None:
    if not await guard(cb):
        return
    await cb.answer()
    raw   = cb.data.split(":")
    field = raw[0].replace("adm_rew_", "")   # name | points | file | pass
    rid   = int(raw[1])
    await state.update_data(reward_id=rid, field=field)

    if field == "file":
        await state.set_state(EditRewardFSM.upload_file)
        await safe_edit(
            cb.message,
            "📁 Send the new reward file (document):",
            ikb([b("❌ Cancel", f"adm_reward:{rid}")]),
        )
    else:
        await state.set_state(EditRewardFSM.value)
        labels = {"name": "reward name", "points": "points cost", "pass": "password"}
        await safe_edit(
            cb.message,
            f"✏️ Enter new <b>{labels.get(field, field)}</b>:",
            ikb([b("❌ Cancel", f"adm_reward:{rid}")]),
        )


@router.message(EditRewardFSM.value)
async def edit_reward_value(msg: Message, state: FSMContext) -> None:
    if not is_admin(msg.from_user.id):
        return
    data  = await state.get_data()
    rid   = data["reward_id"]
    field = data["field"]
    val   = msg.text.strip()

    if field == "points":
        try:
            val = int(val)
        except ValueError:
            await msg.answer("❌ Enter a valid integer!")
            return
        db_field = "points_cost"
    elif field == "pass":
        db_field = "password"
        val = None if val.lower() == "none" else val
    else:
        db_field = field

    await db.update_reward(pool, rid, **{db_field: val})
    await state.clear()
    await db.add_admin_log(pool, ADMIN_ID, f"Edited reward #{rid}: {field}")
    await msg.answer(
        "✅ Reward updated successfully!",
        reply_markup=ikb(
            [b("◀️ Back to Reward", f"adm_reward:{rid}")],
            [b("🎁 All Rewards", "admin_rewards")],
        ),
    )


@router.message(EditRewardFSM.upload_file)
async def edit_reward_file(msg: Message, state: FSMContext) -> None:
    if not is_admin(msg.from_user.id):
        return
    if not msg.document:
        await msg.answer("❌ Please send a document file!")
        return
    data = await state.get_data()
    rid  = data["reward_id"]
    await db.update_reward(pool, rid, file_id=msg.document.file_id)
    await state.clear()
    await db.add_admin_log(pool, ADMIN_ID, f"Updated file for reward #{rid}")
    await msg.answer(
        "✅ File updated successfully!",
        reply_markup=ikb([b("◀️ Back to Reward", f"adm_reward:{rid}")]),
    )


@router.callback_query(F.data.startswith("adm_rew_del:"))
async def delete_reward_cb(cb: CallbackQuery) -> None:
    if not await guard(cb):
        return
    rid = int(cb.data.split(":")[1])
    await db.delete_reward(pool, rid)
    await db.add_admin_log(pool, ADMIN_ID, f"Deleted reward #{rid}")
    await cb.answer("✅ Reward deleted!", show_alert=True)
    rewards = await db.get_all_rewards_admin(pool)
    await safe_edit(
        cb.message,
        f"🎁 <b>Manage Rewards</b>\n\n{len(rewards)} reward(s) total:",
        admin_rewards_kb(rewards),
    )


# ── Admin: Statistics ──────────────────────────────────────────

@router.callback_query(F.data == "admin_stats")
async def admin_stats_cb(cb: CallbackQuery) -> None:
    if not await guard(cb):
        return
    await cb.answer()
    stats   = await db.get_stats(pool)
    rewards = await db.get_all_rewards_admin(pool)
    active  = [r for r in rewards if r["is_active"]]
    text = (
        f"📊 <b>Bot Statistics</b>\n\n"
        f"👥 Total Users: <b>{stats['total_users']}</b>\n"
        f"🎯 Total Claims: <b>{stats['total_claims']}</b>\n"
        f"🔗 Total Referrals: <b>{stats['total_referrals']}</b>\n"
        f"📞 Open Tickets: <b>{stats['active_tickets']}</b>\n"
        f"🎁 Active Rewards: <b>{len(active)}</b>\n\n"
    )
    if rewards:
        text += "<b>Claims per reward:</b>\n"
        for r in rewards:
            text += f"  • {r['name']}: <b>{r['claims_count']}</b>\n"
    await safe_edit(cb.message, text, ikb([b("◀️ Back", "admin")]))


# ── Admin: Broadcast ───────────────────────────────────────────

@router.callback_query(F.data == "admin_broadcast")
async def admin_broadcast_start(cb: CallbackQuery, state: FSMContext) -> None:
    if not await guard(cb):
        return
    await cb.answer()
    await state.set_state(BroadcastFSM.message)
    await safe_edit(
        cb.message,
        "📢 <b>Broadcast</b>\n\n"
        "Send your broadcast message (text, photo, video, or document).\n"
        "It will be delivered to <b>ALL</b> users.",
        ikb([b("❌ Cancel", "admin")]),
    )


@router.message(BroadcastFSM.message)
async def admin_broadcast_send(msg: Message, state: FSMContext) -> None:
    if not is_admin(msg.from_user.id):
        return
    await state.clear()

    user_ids = await db.get_all_user_ids(pool)
    total    = len(user_ids)
    sent = failed = 0

    status_msg = await msg.answer(f"📤 Sending to {total} users… 0%")

    for i, uid in enumerate(user_ids):
        try:
            if msg.text:
                await bot.send_message(uid, msg.html_text, parse_mode=ParseMode.HTML)
            elif msg.photo:
                await bot.send_photo(uid, msg.photo[-1].file_id,
                                     caption=msg.caption or "", parse_mode=ParseMode.HTML)
            elif msg.video:
                await bot.send_video(uid, msg.video.file_id,
                                     caption=msg.caption or "", parse_mode=ParseMode.HTML)
            elif msg.document:
                await bot.send_document(uid, msg.document.file_id,
                                        caption=msg.caption or "", parse_mode=ParseMode.HTML)
            elif msg.animation:
                await bot.send_animation(uid, msg.animation.file_id,
                                         caption=msg.caption or "", parse_mode=ParseMode.HTML)
            sent += 1
            await asyncio.sleep(0.05)   # ~20 msg/sec — safely under Telegram's 30/sec limit

        except TelegramRetryAfter as e:
            # FloodWait: pause and retry once
            logger.warning("FloodWait %ds during broadcast", e.retry_after)
            await asyncio.sleep(e.retry_after + 1)
            try:
                await bot.send_message(uid, msg.text or "")
                sent += 1
            except Exception:
                failed += 1

        except TelegramForbiddenError:
            failed += 1   # User blocked the bot

        except Exception as e:
            failed += 1
            logger.debug("Broadcast fail uid=%d: %s", uid, e)

        # Progress update every 50 users
        if (i + 1) % 50 == 0:
            pct = int((i + 1) / total * 100)
            try:
                await status_msg.edit_text(f"📤 Sending… {pct}% ({sent} sent, {failed} failed)")
            except Exception:
                pass

    await db.add_admin_log(pool, ADMIN_ID, f"Broadcast: {sent} sent, {failed} failed")
    try:
        await status_msg.edit_text(
            f"✅ <b>Broadcast Complete</b>\n\n✅ Sent: {sent}\n❌ Failed: {failed}",
            reply_markup=ikb([b("◀️ Admin Panel", "admin")]),
        )
    except Exception:
        await msg.answer(
            f"✅ <b>Broadcast Complete</b>\n\n✅ Sent: {sent}\n❌ Failed: {failed}",
            reply_markup=ikb([b("◀️ Admin Panel", "admin")]),
        )


# ── Admin: User Management ─────────────────────────────────────

@router.callback_query(F.data == "admin_users")
async def admin_users_cb(cb: CallbackQuery, state: FSMContext) -> None:
    if not await guard(cb):
        return
    await state.clear()
    await cb.answer()
    await safe_edit(
        cb.message, "👥 <b>User Management</b>",
        ikb(
            [b("➕ Add/Deduct Points", "adm_add_points"), b("🚫 Ban User",   "adm_ban")],
            [b("✅ Unban User",        "adm_unban")],
            [b("◀️ Back",              "admin")],
        ),
    )


@router.callback_query(F.data == "adm_add_points")
async def adm_points_start(cb: CallbackQuery, state: FSMContext) -> None:
    if not await guard(cb):
        return
    await cb.answer()
    await state.set_state(AddPointsFSM.user_id)
    await safe_edit(
        cb.message,
        "➕ <b>Add / Deduct Points</b>\n\nEnter the <b>User ID</b>:",
        ikb([b("❌ Cancel", "admin_users")]),
    )


@router.message(AddPointsFSM.user_id)
async def adm_points_uid(msg: Message, state: FSMContext) -> None:
    if not is_admin(msg.from_user.id):
        return
    try:
        uid  = int(msg.text.strip())
        user = await db.get_user(pool, uid)
        if not user:
            await msg.answer("❌ User not found. Check the ID and try again.")
            return
        await state.update_data(target_uid=uid, target_name=user["full_name"] or "N/A")
        await state.set_state(AddPointsFSM.points)
        await msg.answer(
            f"👤 User: <b>{user['full_name']}</b>\n"
            f"💰 Current Balance: <b>{user['points']} pts</b>\n\n"
            f"Enter the amount to add (use negative to deduct):"
        )
    except ValueError:
        await msg.answer("❌ Enter a valid numeric user ID.")


@router.message(AddPointsFSM.points)
async def adm_points_exec(msg: Message, state: FSMContext) -> None:
    if not is_admin(msg.from_user.id):
        return
    try:
        pts = int(msg.text.strip())
    except ValueError:
        await msg.answer("❌ Enter a valid integer (positive or negative).")
        return
    data = await state.get_data()
    await state.clear()
    uid  = data["target_uid"]
    await db.add_points(pool, uid, pts)
    user = await db.get_user(pool, uid)
    await db.add_admin_log(pool, ADMIN_ID, f"Points {pts:+d} to user {uid}")
    await msg.answer(
        f"✅ <b>Done!</b>\n\n"
        f"👤 User: <b>{data['target_name']}</b>\n"
        f"💎 Change: <b>{pts:+d} pts</b>\n"
        f"💰 New Balance: <b>{user['points']}</b>",
        reply_markup=ikb([b("◀️ Users", "admin_users")]),
    )
    # Notify user
    try:
        verb = "added to" if pts >= 0 else "deducted from"
        await bot.send_message(
            uid,
            f"💎 <b>Points Update</b>\n\n"
            f"{abs(pts)} points {verb} your account.\n"
            f"New Balance: <b>{user['points']} pts</b>",
        )
    except Exception:
        pass


@router.callback_query(F.data.in_({"adm_ban", "adm_unban"}))
async def adm_ban_start(cb: CallbackQuery, state: FSMContext) -> None:
    if not await guard(cb):
        return
    await cb.answer()
    action = "ban" if cb.data == "adm_ban" else "unban"
    await state.set_state(BanUserFSM.user_id)
    await state.update_data(action=action)
    emoji = "🚫" if action == "ban" else "✅"
    await safe_edit(
        cb.message,
        f"{emoji} <b>{'Ban' if action=='ban' else 'Unban'} User</b>\n\nEnter the User ID:",
        ikb([b("❌ Cancel", "admin_users")]),
    )


@router.message(BanUserFSM.user_id)
async def adm_ban_exec(msg: Message, state: FSMContext) -> None:
    if not is_admin(msg.from_user.id):
        return
    try:
        uid = int(msg.text.strip())
    except ValueError:
        await msg.answer("❌ Enter a valid numeric user ID.")
        return
    data   = await state.get_data()
    action = data.get("action", "ban")
    await state.clear()
    if action == "ban":
        await db.ban_user(pool, uid)
        await db.add_admin_log(pool, ADMIN_ID, f"Banned user {uid}")
        await msg.answer(
            f"🚫 User <code>{uid}</code> has been banned.",
            reply_markup=ikb([b("◀️ Users", "admin_users")]),
        )
    else:
        await db.unban_user(pool, uid)
        await db.add_admin_log(pool, ADMIN_ID, f"Unbanned user {uid}")
        await msg.answer(
            f"✅ User <code>{uid}</code> has been unbanned.",
            reply_markup=ikb([b("◀️ Users", "admin_users")]),
        )


# ── Admin: Force Subscribe Channels ───────────────────────────

@router.callback_query(F.data == "admin_channels")
async def admin_channels_cb(cb: CallbackQuery, state: FSMContext) -> None:
    if not await guard(cb):
        return
    await state.clear()
    await cb.answer()
    channels = await db.get_force_channels(pool)
    text     = f"📡 <b>Force Subscribe Channels</b>\n\n{len(channels)} channel(s) configured:\n\n"
    rows     = []
    for ch in channels:
        name = ch.get("channel_name") or ch.get("channel_username") or str(ch["channel_id"])
        text += f"• {name}\n"
        rows.append([b(f"🗑️ Remove {name}", f"rm_channel:{ch['channel_id']}")])
    rows.append([b("➕ Add Channel", "add_channel")])
    rows.append([b("◀️ Back", "admin")])
    await safe_edit(cb.message, text, InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data == "add_channel")
async def add_channel_start(cb: CallbackQuery, state: FSMContext) -> None:
    if not await guard(cb):
        return
    await cb.answer()
    await state.set_state(AddChannelFSM.channel)
    await safe_edit(
        cb.message,
        "📡 <b>Add Force-Subscribe Channel</b>\n\n"
        "• <b>Forward</b> a message from the channel, OR\n"
        "• Enter the <b>@username</b>\n\n"
        "⚠️ The bot must be an <b>admin</b> of the channel!",
        ikb([b("❌ Cancel", "admin_channels")]),
    )


@router.message(AddChannelFSM.channel)
async def add_channel_process(msg: Message, state: FSMContext) -> None:
    if not is_admin(msg.from_user.id):
        return
    if msg.forward_from_chat:
        chat  = msg.forward_from_chat
        cid   = chat.id
        uname = chat.username or ""
        name  = chat.title or ""
    elif msg.text:
        try:
            chat  = await bot.get_chat(msg.text.strip())
            cid   = chat.id
            uname = chat.username or ""
            name  = chat.title or ""
        except Exception:
            await msg.answer(
                "❌ Channel not found or bot is not a member.\n"
                "Make sure the bot is admin in the channel and try again."
            )
            return
    else:
        await msg.answer("❌ Please forward a message from the channel or enter @username.")
        return

    await db.add_force_channel(pool, cid, uname, name)
    await state.clear()
    await db.add_admin_log(pool, ADMIN_ID, f"Added force channel: {name}")
    await msg.answer(
        f"✅ Channel <b>{name}</b> added to force subscribe!",
        reply_markup=ikb([b("◀️ Channels", "admin_channels")]),
    )


@router.callback_query(F.data.startswith("rm_channel:"))
async def remove_channel_cb(cb: CallbackQuery) -> None:
    if not await guard(cb):
        return
    cid = int(cb.data.split(":")[1])
    await db.remove_force_channel(pool, cid)
    await db.add_admin_log(pool, ADMIN_ID, f"Removed force channel {cid}")
    await cb.answer("✅ Channel removed!", show_alert=True)
    # Refresh list
    channels = await db.get_force_channels(pool)
    text     = f"📡 <b>Force Subscribe Channels</b>\n\n{len(channels)} channel(s) configured:\n\n"
    rows     = []
    for ch in channels:
        name = ch.get("channel_name") or ch.get("channel_username") or str(ch["channel_id"])
        text += f"• {name}\n"
        rows.append([b(f"🗑️ Remove {name}", f"rm_channel:{ch['channel_id']}")])
    rows.append([b("➕ Add Channel", "add_channel")])
    rows.append([b("◀️ Back", "admin")])
    await safe_edit(cb.message, text, InlineKeyboardMarkup(inline_keyboard=rows))


# ── Admin: Settings ────────────────────────────────────────────

@router.callback_query(F.data == "admin_settings")
async def admin_settings_cb(cb: CallbackQuery, state: FSMContext) -> None:
    if not await guard(cb):
        return
    await state.clear()
    await cb.answer()
    m_mode  = await db.get_setting(pool, "maintenance_mode", "false")
    ref_pts = await db.get_setting(pool, "referral_points", "2")
    day_pts = await db.get_setting(pool, "daily_bonus_points", "1")
    cool    = await db.get_setting(pool, "claim_cooldown_hours", "0")
    await safe_edit(
        cb.message,
        f"⚙️ <b>Settings</b>\n\n"
        f"🔧 Maintenance: <b>{'ON 🔴' if m_mode == 'true' else 'OFF 🟢'}</b>\n"
        f"🔗 Referral Points: <b>{ref_pts}</b>\n"
        f"🎰 Daily Bonus Points: <b>{day_pts}</b>\n"
        f"⏱️ Claim Cooldown: <b>{cool}h</b>",
        admin_settings_kb(),
    )


@router.callback_query(F.data == "set_toggle_maintenance")
async def toggle_maintenance(cb: CallbackQuery) -> None:
    if not await guard(cb):
        return
    cur = await db.get_setting(pool, "maintenance_mode", "false")
    new = "false" if cur == "true" else "true"
    await db.set_setting(pool, "maintenance_mode", new)
    await db.add_admin_log(pool, ADMIN_ID, f"Maintenance toggled → {new}")
    await cb.answer(f"Maintenance: {'ON' if new == 'true' else 'OFF'}", show_alert=True)
    # Refresh settings page
    ref_pts = await db.get_setting(pool, "referral_points", "2")
    day_pts = await db.get_setting(pool, "daily_bonus_points", "1")
    cool    = await db.get_setting(pool, "claim_cooldown_hours", "0")
    await safe_edit(
        cb.message,
        f"⚙️ <b>Settings</b>\n\n"
        f"🔧 Maintenance: <b>{'ON 🔴' if new == 'true' else 'OFF 🟢'}</b>\n"
        f"🔗 Referral Points: <b>{ref_pts}</b>\n"
        f"🎰 Daily Bonus Points: <b>{day_pts}</b>\n"
        f"⏱️ Claim Cooldown: <b>{cool}h</b>",
        admin_settings_kb(),
    )


# Generic handler for all other settings (must be registered AFTER toggle_maintenance)
@router.callback_query(F.data.startswith("set_"))
async def edit_setting_start(cb: CallbackQuery, state: FSMContext) -> None:
    if not await guard(cb):
        return
    key = cb.data[4:]  # strip "set_" prefix
    if key == "toggle_maintenance":
        return  # already handled above

    labels = {
        "welcome_message":      "Welcome Message",
        "maintenance_message":  "Maintenance Message",
        "referral_points":      "Referral Points (number)",
        "daily_bonus_points":   "Daily Bonus Points (number)",
        "claim_cooldown_hours": "Claim Cooldown in Hours (0 = disabled)",
    }
    current = await db.get_setting(pool, key, "")
    await cb.answer()
    await state.set_state(EditSettingFSM.value)
    await state.update_data(setting_key=key)
    await safe_edit(
        cb.message,
        f"✏️ <b>Edit {labels.get(key, key)}</b>\n\n"
        f"Current value:\n<code>{current or '(empty)'}</code>\n\n"
        f"Send the new value:",
        ikb([b("❌ Cancel", "admin_settings")]),
    )


@router.message(EditSettingFSM.value)
async def save_setting(msg: Message, state: FSMContext) -> None:
    if not is_admin(msg.from_user.id):
        return
    data = await state.get_data()
    key  = data["setting_key"]
    await state.clear()
    await db.set_setting(pool, key, msg.text.strip())
    await db.add_admin_log(pool, ADMIN_ID, f"Setting updated: {key}")
    await msg.answer(
        "✅ Setting saved!",
        reply_markup=ikb([b("◀️ Back to Settings", "admin_settings")]),
    )


# ── Admin: Support Tickets ─────────────────────────────────────

@router.callback_query(F.data == "admin_tickets")
async def admin_tickets_cb(cb: CallbackQuery) -> None:
    if not await guard(cb):
        return
    await cb.answer()
    tickets = await db.get_open_tickets(pool)
    if not tickets:
        await safe_edit(
            cb.message,
            "📞 <b>Support Tickets</b>\n\n🎉 No open tickets!",
            ikb([b("◀️ Back", "admin")]),
        )
        return
    rows = []
    for t in tickets[:15]:
        name    = (t["full_name"] or "Unknown")[:15]
        preview = (t.get("last_message") or "")[:28]
        rows.append([b(f"#{t['id']} {name}: {preview}…", f"tkt_view:{t['id']}")])
    rows.append([b("◀️ Back", "admin")])
    await safe_edit(
        cb.message,
        f"📞 <b>Open Support Tickets</b> ({len(tickets)})\n\nSelect a ticket to view:",
        InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.callback_query(F.data.startswith("tkt_view:"))
async def view_ticket_cb(cb: CallbackQuery) -> None:
    if not await guard(cb):
        return
    await cb.answer()
    tid    = int(cb.data.split(":")[1])
    ticket = await db.get_ticket(pool, tid)
    msgs   = await db.get_ticket_messages(pool, tid)
    if not ticket:
        await cb.answer("Ticket not found!", show_alert=True)
        return

    text = (
        f"📞 <b>Ticket #{tid}</b>\n"
        f"👤 {ticket['full_name']} (<code>{ticket['user_id']}</code>)\n"
        f"📅 {fmt_dt(ticket['created_at'])}\n\n"
        f"<b>Conversation:</b>\n\n"
    )
    for m in msgs[-10:]:   # last 10 messages
        who  = "⚙️ Admin" if m["is_admin"] else "👤 User"
        t    = m["sent_at"].strftime("%H:%M") if m.get("sent_at") else ""
        text += f"<b>{who}</b> [{t}]:\n{m['message']}\n\n"

    await safe_edit(cb.message, text[:4000], ticket_admin_kb(tid))


@router.callback_query(F.data.startswith("tkt_reply:"))
async def ticket_reply_start(cb: CallbackQuery, state: FSMContext) -> None:
    if not await guard(cb):
        return
    await cb.answer()
    tid = int(cb.data.split(":")[1])
    await state.set_state(ReplyTicketFSM.reply)
    await state.update_data(ticket_id=tid)
    await safe_edit(
        cb.message,
        f"💬 <b>Reply to Ticket #{tid}</b>\n\nType your reply:",
        ikb([b("❌ Cancel", f"tkt_view:{tid}")]),
    )


@router.message(ReplyTicketFSM.reply)
async def ticket_reply_send(msg: Message, state: FSMContext) -> None:
    if not is_admin(msg.from_user.id):
        return
    if not msg.text:
        await msg.answer("❌ Please send a text reply.")
        return
    data = await state.get_data()
    tid  = data["ticket_id"]
    await state.clear()

    ticket = await db.get_ticket(pool, tid)
    if not ticket:
        await msg.answer("❌ Ticket not found!")
        return

    await db.add_ticket_message(pool, tid, ADMIN_ID, msg.text, is_admin=True)
    await msg.answer(
        f"✅ Reply sent to Ticket #{tid}",
        reply_markup=ikb([b("📋 All Tickets", "admin_tickets")]),
    )

    # Forward reply to user
    try:
        await bot.send_message(
            ticket["user_id"],
            f"💬 <b>Support Reply — Ticket #{tid}</b>\n\n"
            f"{msg.text}\n\n"
            f"<i>To reply, tap Support in the main menu.</i>",
            reply_markup=ikb([b("📞 Support", "support")]),
        )
    except Exception as e:
        logger.error("Ticket reply delivery failed: %s", e)


@router.callback_query(F.data.startswith("tkt_close:"))
async def ticket_close_cb(cb: CallbackQuery) -> None:
    if not await guard(cb):
        return
    tid    = int(cb.data.split(":")[1])
    ticket = await db.get_ticket(pool, tid)
    await db.close_ticket(pool, tid)
    await db.add_admin_log(pool, ADMIN_ID, f"Closed ticket #{tid}")
    await cb.answer(f"✅ Ticket #{tid} closed!", show_alert=True)

    if ticket:
        try:
            await bot.send_message(
                ticket["user_id"],
                f"✅ <b>Ticket #{tid} Resolved</b>\n\n"
                f"Your support ticket has been closed by an admin. Thanks for reaching out!",
            )
        except Exception:
            pass

    # Refresh ticket list
    tickets = await db.get_open_tickets(pool)
    if not tickets:
        await safe_edit(
            cb.message,
            "📞 <b>Support Tickets</b>\n\n🎉 No open tickets!",
            ikb([b("◀️ Back", "admin")]),
        )
        return
    rows = []
    for t in tickets[:15]:
        name    = (t["full_name"] or "Unknown")[:15]
        preview = (t.get("last_message") or "")[:28]
        rows.append([b(f"#{t['id']} {name}: {preview}…", f"tkt_view:{t['id']}")])
    rows.append([b("◀️ Back", "admin")])
    await safe_edit(
        cb.message,
        f"📞 <b>Open Support Tickets</b> ({len(tickets)})",
        InlineKeyboardMarkup(inline_keyboard=rows),
    )


# ── Admin: Logs ────────────────────────────────────────────────

@router.callback_query(F.data == "admin_logs")
async def admin_logs_cb(cb: CallbackQuery) -> None:
    if not await guard(cb):
        return
    await cb.answer()
    logs = await db.get_admin_logs(pool, 25)
    text = "📝 <b>Recent Admin Logs</b>\n\n"
    for log in logs:
        t     = log["created_at"].strftime("%m/%d %H:%M") if log.get("created_at") else ""
        text += f"<code>[{t}]</code> {log['action']}\n"
    if not logs:
        text += "<i>No logs yet.</i>"
    await safe_edit(cb.message, text[:4000], ikb([b("◀️ Back", "admin")]))


# ══════════════════════════════════════════════════════════════
# Fallback — catches any message not handled by FSM or commands
# ══════════════════════════════════════════════════════════════

@router.message()
async def fallback(msg: Message) -> None:
    user = await db.get_user(pool, msg.from_user.id)
    if user and user.get("is_banned"):
        await msg.answer("🚫 You have been banned from this bot.")
        return
    await msg.answer(
        "Please use the menu buttons to navigate.",
        reply_markup=main_menu_kb(is_admin(msg.from_user.id)),
    )


# ══════════════════════════════════════════════════════════════
# Main
# ══════════════════════════════════════════════════════════════

async def main() -> None:
    global bot, pool, BOT_USERNAME

    logger.info("Starting bot…")

    bot  = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    pool = await db.create_pool(DB_URL)
    await db.init_db(pool)

    # Cache bot username once — avoids repeated API calls on every profile/referral view
    me           = await bot.get_me()
    BOT_USERNAME = me.username or ""
    logger.info("Bot: @%s (id=%d)", BOT_USERNAME, me.id)

    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    await bot.set_my_commands([
        BotCommand(command="start", description="Start / Main Menu"),
    ])

    # Clean shutdown: close DB pool when bot stops
    async def on_shutdown(dispatcher: Dispatcher) -> None:
        logger.info("Shutting down — closing DB pool…")
        await pool.close()

    dp.shutdown.register(on_shutdown)

    logger.info("Polling…")
    await dp.start_polling(
        bot,
        allowed_updates=["message", "callback_query"],
        drop_pending_updates=True,   # ignore messages sent while bot was offline
    )


if __name__ == "__main__":
    asyncio.run(main())
