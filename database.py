"""
database.py — Telegram Referral Reward Bot
PostgreSQL (Neon) via asyncpg.
All tables are created here; call init_db() once at startup.
"""

import asyncio
import asyncpg
import logging
import urllib.parse
from datetime import datetime
from typing import List, Optional

logger = logging.getLogger(__name__)


# ═══════════════════════════════════════════════════════════════
# Connection helpers
# ═══════════════════════════════════════════════════════════════

def _clean_url(url: str) -> str:
    """Remove params asyncpg doesn't understand (sslmode, channel_binding)."""
    p = urllib.parse.urlparse(url)
    q = dict(urllib.parse.parse_qsl(p.query))
    q.pop("sslmode", None)
    q.pop("channel_binding", None)
    return urllib.parse.urlunparse(p._replace(query=urllib.parse.urlencode(q)))


async def create_pool(database_url: str) -> asyncpg.Pool:
    """
    Create an asyncpg connection pool with retry logic.
    Retries 5 times with exponential back-off — survives Railway cold starts
    and Neon's occasional wake-up delays.
    """
    clean = _clean_url(database_url)
    last_err = None
    for attempt in range(5):
        try:
            pool = await asyncpg.create_pool(
                clean,
                ssl="require",
                min_size=1,
                max_size=10,
                command_timeout=60,
                # Drop idle connections after 5 min so Neon doesn't terminate them
                max_inactive_connection_lifetime=300.0,
            )
            logger.info("DB pool created.")
            return pool
        except Exception as exc:
            last_err = exc
            wait = 2 ** attempt          # 1 2 4 8 16 s
            logger.warning("DB pool attempt %d failed (%s). Retrying in %ds…",
                           attempt + 1, exc, wait)
            await asyncio.sleep(wait)
    raise RuntimeError(f"Could not connect to database after 5 attempts: {last_err}")


async def init_db(pool: asyncpg.Pool) -> None:
    """Create all tables and seed default settings. Safe to call on every startup."""
    async with pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id     BIGINT       PRIMARY KEY,
                username    TEXT,
                full_name   TEXT,
                points      INTEGER      NOT NULL DEFAULT 0,
                referrer_id BIGINT       REFERENCES users(user_id) ON DELETE SET NULL,
                is_banned   BOOLEAN      NOT NULL DEFAULT FALSE,
                joined_at   TIMESTAMPTZ  DEFAULT NOW(),
                last_active TIMESTAMPTZ  DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS rewards (
                id           SERIAL       PRIMARY KEY,
                name         TEXT         NOT NULL,
                description  TEXT,
                points_cost  INTEGER      NOT NULL,
                file_id      TEXT,
                password     TEXT,
                is_active    BOOLEAN      NOT NULL DEFAULT TRUE,
                claims_count INTEGER      NOT NULL DEFAULT 0,
                created_at   TIMESTAMPTZ  DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS claims (
                id           SERIAL       PRIMARY KEY,
                user_id      BIGINT       REFERENCES users(user_id)   ON DELETE CASCADE,
                reward_id    INTEGER      REFERENCES rewards(id)       ON DELETE SET NULL,
                points_spent INTEGER,
                claimed_at   TIMESTAMPTZ  DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS support_tickets (
                id         SERIAL       PRIMARY KEY,
                user_id    BIGINT       REFERENCES users(user_id) ON DELETE CASCADE,
                status     TEXT         NOT NULL DEFAULT 'open',
                created_at TIMESTAMPTZ  DEFAULT NOW(),
                updated_at TIMESTAMPTZ  DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS ticket_messages (
                id        SERIAL       PRIMARY KEY,
                ticket_id INTEGER      REFERENCES support_tickets(id) ON DELETE CASCADE,
                sender_id BIGINT,
                is_admin  BOOLEAN      NOT NULL DEFAULT FALSE,
                message   TEXT,
                sent_at   TIMESTAMPTZ  DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS settings (
                key        TEXT  PRIMARY KEY,
                value      TEXT,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS force_channels (
                id               SERIAL      PRIMARY KEY,
                channel_id       BIGINT      UNIQUE,
                channel_username TEXT,
                channel_name     TEXT,
                added_at         TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS daily_bonus (
                user_id      BIGINT      PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
                last_claimed TIMESTAMPTZ
            );

            CREATE TABLE IF NOT EXISTS admin_logs (
                id         SERIAL      PRIMARY KEY,
                admin_id   BIGINT,
                action     TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW()
            );
        """)

        # Seed default settings — ON CONFLICT DO NOTHING keeps existing values
        defaults = {
            "welcome_message": (
                "👋 <b>Welcome to the Referral Reward Bot!</b>\n\n"
                "🔗 Invite friends → earn points → redeem OTP panels!\n\n"
                "Use the menu below to get started. 👇"
            ),
            "maintenance_mode":    "false",
            "maintenance_message": "🔧 Bot is under maintenance. Please check back soon!",
            "referral_points":     "2",
            "daily_bonus_points":  "1",
            "claim_cooldown_hours": "0",
        }
        for key, value in defaults.items():
            await conn.execute(
                "INSERT INTO settings(key, value) VALUES($1,$2) ON CONFLICT(key) DO NOTHING",
                key, value,
            )
    logger.info("Database initialised.")


# ═══════════════════════════════════════════════════════════════
# USERS
# ═══════════════════════════════════════════════════════════════

async def get_or_create_user(
    pool, user_id: int, username: str, full_name: str, referrer_id: int = None
) -> tuple:
    """Return (user_dict, is_new). Atomically awards referrer on first join."""
    async with pool.acquire() as conn:
        existing = await conn.fetchrow("SELECT * FROM users WHERE user_id=$1", user_id)
        if existing:
            await conn.execute(
                "UPDATE users SET username=$2, full_name=$3, last_active=NOW() WHERE user_id=$1",
                user_id, username, full_name,
            )
            return dict(existing), False

        # Validate referrer: must exist and not be self
        valid_ref = None
        if referrer_id and referrer_id != user_id:
            ref = await conn.fetchrow("SELECT user_id FROM users WHERE user_id=$1", referrer_id)
            if ref:
                valid_ref = referrer_id

        user = await conn.fetchrow(
            "INSERT INTO users(user_id,username,full_name,referrer_id) VALUES($1,$2,$3,$4) RETURNING *",
            user_id, username, full_name, valid_ref,
        )

        if valid_ref:
            row = await conn.fetchrow("SELECT value FROM settings WHERE key='referral_points'")
            pts = int(row["value"]) if row else 2
            await conn.execute(
                "UPDATE users SET points=points+$2 WHERE user_id=$1", valid_ref, pts
            )

        return dict(user), True


async def get_user(pool, user_id: int) -> Optional[dict]:
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM users WHERE user_id=$1", user_id)
        return dict(row) if row else None


async def add_points(pool, user_id: int, points: int) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE users SET points=points+$2 WHERE user_id=$1", user_id, points
        )


async def deduct_points(pool, user_id: int, points: int) -> bool:
    """Atomically deduct points only if balance is sufficient. Returns True on success."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "UPDATE users SET points=points-$2 WHERE user_id=$1 AND points>=$2 RETURNING user_id",
            user_id, points,
        )
        return row is not None


async def ban_user(pool, user_id: int) -> None:
    async with pool.acquire() as conn:
        await conn.execute("UPDATE users SET is_banned=TRUE WHERE user_id=$1", user_id)


async def unban_user(pool, user_id: int) -> None:
    async with pool.acquire() as conn:
        await conn.execute("UPDATE users SET is_banned=FALSE WHERE user_id=$1", user_id)


async def get_all_user_ids(pool) -> List[int]:
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT user_id FROM users WHERE is_banned=FALSE")
        return [r["user_id"] for r in rows]


async def get_referral_count(pool, user_id: int) -> int:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT COUNT(*) AS cnt FROM users WHERE referrer_id=$1", user_id
        )
        return int(row["cnt"])


async def get_referral_stats(pool, user_id: int) -> dict:
    async with pool.acquire() as conn:
        total  = await conn.fetchrow("SELECT COUNT(*) AS cnt FROM users WHERE referrer_id=$1", user_id)
        recent = await conn.fetch(
            "SELECT full_name, username, joined_at FROM users WHERE referrer_id=$1 ORDER BY joined_at DESC LIMIT 10",
            user_id,
        )
        return {"total": int(total["cnt"]), "recent": [dict(r) for r in recent]}


async def get_leaderboard(pool, limit: int = 10) -> List[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT u.user_id, u.full_name, u.username, u.points,
                      (SELECT COUNT(*) FROM users u2 WHERE u2.referrer_id=u.user_id) AS referrals
               FROM users u WHERE u.is_banned=FALSE
               ORDER BY u.points DESC LIMIT $1""",
            limit,
        )
        return [dict(r) for r in rows]


# ═══════════════════════════════════════════════════════════════
# REWARDS
# ═══════════════════════════════════════════════════════════════

async def get_all_rewards(pool) -> List[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM rewards WHERE is_active=TRUE ORDER BY points_cost ASC"
        )
        return [dict(r) for r in rows]


async def get_all_rewards_admin(pool) -> List[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM rewards ORDER BY points_cost ASC")
        return [dict(r) for r in rows]


async def get_reward(pool, reward_id: int) -> Optional[dict]:
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM rewards WHERE id=$1", reward_id)
        return dict(row) if row else None


async def create_reward(
    pool, name: str, points_cost: int,
    file_id: str = None, password: str = None, description: str = None,
) -> dict:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "INSERT INTO rewards(name,points_cost,file_id,password,description) VALUES($1,$2,$3,$4,$5) RETURNING *",
            name, points_cost, file_id, password, description,
        )
        return dict(row)


async def update_reward(pool, reward_id: int, **kwargs) -> None:
    if not kwargs:
        return
    async with pool.acquire() as conn:
        sets = ", ".join(f"{k}=${i+2}" for i, k in enumerate(kwargs))
        await conn.execute(
            f"UPDATE rewards SET {sets} WHERE id=$1",
            reward_id, *kwargs.values(),
        )


async def delete_reward(pool, reward_id: int) -> None:
    """Soft-delete: marks reward inactive so existing claim history is preserved."""
    async with pool.acquire() as conn:
        await conn.execute("UPDATE rewards SET is_active=FALSE WHERE id=$1", reward_id)


# ═══════════════════════════════════════════════════════════════
# CLAIMS
# ═══════════════════════════════════════════════════════════════

async def add_claim(pool, user_id: int, reward_id: int, points_spent: int) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO claims(user_id,reward_id,points_spent) VALUES($1,$2,$3)",
            user_id, reward_id, points_spent,
        )
        await conn.execute(
            "UPDATE rewards SET claims_count=claims_count+1 WHERE id=$1", reward_id
        )


async def get_user_claims(pool, user_id: int, limit: int = 15) -> List[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT c.*, COALESCE(r.name,'Deleted Reward') AS reward_name
               FROM claims c LEFT JOIN rewards r ON c.reward_id=r.id
               WHERE c.user_id=$1 ORDER BY c.claimed_at DESC LIMIT $2""",
            user_id, limit,
        )
        return [dict(r) for r in rows]


async def get_last_claim_time(pool, user_id: int) -> Optional[datetime]:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT claimed_at FROM claims WHERE user_id=$1 ORDER BY claimed_at DESC LIMIT 1",
            user_id,
        )
        return row["claimed_at"] if row else None


# ═══════════════════════════════════════════════════════════════
# SETTINGS
# ═══════════════════════════════════════════════════════════════

async def get_setting(pool, key: str, default: str = None) -> Optional[str]:
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT value FROM settings WHERE key=$1", key)
        return row["value"] if row else default


async def set_setting(pool, key: str, value: str) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO settings(key,value,updated_at) VALUES($1,$2,NOW()) "
            "ON CONFLICT(key) DO UPDATE SET value=$2, updated_at=NOW()",
            key, value,
        )


# ═══════════════════════════════════════════════════════════════
# FORCE SUBSCRIBE CHANNELS
# ═══════════════════════════════════════════════════════════════

async def get_force_channels(pool) -> List[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM force_channels ORDER BY added_at")
        return [dict(r) for r in rows]


async def add_force_channel(pool, channel_id: int, channel_username: str, channel_name: str) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO force_channels(channel_id,channel_username,channel_name) VALUES($1,$2,$3) "
            "ON CONFLICT(channel_id) DO UPDATE SET channel_username=$2, channel_name=$3",
            channel_id, channel_username, channel_name,
        )


async def remove_force_channel(pool, channel_id: int) -> None:
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM force_channels WHERE channel_id=$1", channel_id)


# ═══════════════════════════════════════════════════════════════
# SUPPORT TICKETS
# ═══════════════════════════════════════════════════════════════

async def create_ticket(pool, user_id: int, message: str) -> dict:
    async with pool.acquire() as conn:
        ticket = await conn.fetchrow(
            "INSERT INTO support_tickets(user_id) VALUES($1) RETURNING *", user_id
        )
        await conn.execute(
            "INSERT INTO ticket_messages(ticket_id,sender_id,is_admin,message) VALUES($1,$2,FALSE,$3)",
            ticket["id"], user_id, message,
        )
        return dict(ticket)


async def get_open_tickets(pool) -> List[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT t.*, u.full_name, u.username,
                      (SELECT message FROM ticket_messages WHERE ticket_id=t.id
                       ORDER BY sent_at DESC LIMIT 1) AS last_message
               FROM support_tickets t JOIN users u ON t.user_id=u.user_id
               WHERE t.status='open' ORDER BY t.updated_at DESC""",
        )
        return [dict(r) for r in rows]


async def get_ticket(pool, ticket_id: int) -> Optional[dict]:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT t.*, u.full_name, u.username
               FROM support_tickets t JOIN users u ON t.user_id=u.user_id
               WHERE t.id=$1""",
            ticket_id,
        )
        return dict(row) if row else None


async def get_ticket_messages(pool, ticket_id: int) -> List[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM ticket_messages WHERE ticket_id=$1 ORDER BY sent_at ASC", ticket_id
        )
        return [dict(r) for r in rows]


async def add_ticket_message(
    pool, ticket_id: int, sender_id: int, message: str, is_admin: bool = False
) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO ticket_messages(ticket_id,sender_id,is_admin,message) VALUES($1,$2,$3,$4)",
            ticket_id, sender_id, is_admin, message,
        )
        await conn.execute(
            "UPDATE support_tickets SET updated_at=NOW() WHERE id=$1", ticket_id
        )


async def close_ticket(pool, ticket_id: int) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE support_tickets SET status='closed', updated_at=NOW() WHERE id=$1", ticket_id
        )


async def get_user_active_ticket(pool, user_id: int) -> Optional[dict]:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM support_tickets WHERE user_id=$1 AND status='open' "
            "ORDER BY created_at DESC LIMIT 1",
            user_id,
        )
        return dict(row) if row else None


# ═══════════════════════════════════════════════════════════════
# DAILY BONUS
# ═══════════════════════════════════════════════════════════════

async def get_last_daily_bonus(pool, user_id: int) -> Optional[datetime]:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT last_claimed FROM daily_bonus WHERE user_id=$1", user_id
        )
        return row["last_claimed"] if row else None


async def claim_daily_bonus(pool, user_id: int) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_bonus(user_id,last_claimed) VALUES($1,NOW()) "
            "ON CONFLICT(user_id) DO UPDATE SET last_claimed=NOW()",
            user_id,
        )


# ═══════════════════════════════════════════════════════════════
# STATS & ADMIN LOGS
# ═══════════════════════════════════════════════════════════════

async def get_stats(pool) -> dict:
    async with pool.acquire() as conn:
        users   = (await conn.fetchrow("SELECT COUNT(*) AS c FROM users"))["c"]
        claims  = (await conn.fetchrow("SELECT COUNT(*) AS c FROM claims"))["c"]
        refs    = (await conn.fetchrow("SELECT COUNT(*) AS c FROM users WHERE referrer_id IS NOT NULL"))["c"]
        tickets = (await conn.fetchrow("SELECT COUNT(*) AS c FROM support_tickets WHERE status='open'"))["c"]
        return {
            "total_users":    int(users),
            "total_claims":   int(claims),
            "total_referrals": int(refs),
            "active_tickets": int(tickets),
        }


async def add_admin_log(pool, admin_id: int, action: str) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO admin_logs(admin_id,action) VALUES($1,$2)", admin_id, action
        )


async def get_admin_logs(pool, limit: int = 25) -> List[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM admin_logs ORDER BY created_at DESC LIMIT $1", limit
        )
        return [dict(r) for r in rows]
