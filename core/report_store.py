"""Queries for staff reports; use the existing application pool."""
import json
from contextlib import asynccontextmanager

from core import database


@asynccontextmanager
async def locked_reports(guild_id):
    pool = database.bot_pool
    if pool is None:
        raise RuntimeError('DB unavailable')
    async with pool.acquire(timeout=10) as conn:
        locked = await conn.fetchval(
            "SELECT pg_try_advisory_lock(hashtextextended('staff_reports:' || $1::text, 0))",
            str(guild_id),
        )
        if not locked:
            raise RuntimeError('Report operation already running')
        try:
            yield conn
        finally:
            await conn.execute(
                "SELECT pg_advisory_unlock(hashtextextended('staff_reports:' || $1::text, 0))",
                str(guild_id),
            )


async def save_report(guild_id, user, area, week, submitted_at, payload):
    async with locked_reports(guild_id) as conn:
        row_id = await conn.fetchval("""
            INSERT INTO weekly_staff_reports
                (guild_id, user_id, username, display_name, area, week_start, submitted_at, payload)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8::jsonb)
            ON CONFLICT (guild_id, user_id, area, week_start) DO NOTHING
            RETURNING id
        """, guild_id, user.id, user.name, user.display_name, area, week,
            submitted_at, json.dumps(payload, ensure_ascii=False))
        return row_id is not None


async def purge_reports(guild_id):
    async with locked_reports(guild_id) as conn:
        await conn.execute('DELETE FROM weekly_staff_reports WHERE guild_id=$1', guild_id)


async def get_export_rows(conn, guild_id, first_week, last_week, cutoff):
    records = await conn.fetch("""
        SELECT * FROM weekly_staff_reports
        WHERE guild_id=$1 AND week_start BETWEEN $2 AND $3 AND submitted_at < $4
        ORDER BY display_name, user_id, submitted_at
    """, guild_id, first_week, last_week, cutoff)
    rows = []
    for record in records:
        row = dict(record)
        row['payload'] = json.loads(row['payload'])
        rows.append(row)
    return rows
