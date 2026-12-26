from __future__ import annotations

from pathlib import Path
from typing import ClassVar

from database import sqlite_transaction

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DB_PATH = PROJECT_ROOT / "data" / "bot.db"


class ModerationStatsStore:
    VALID_ACTIONS: ClassVar[set[str]] = {
        "reports_claimed",
        "kicks",
        "bans",
        "timeouts",
    }

    def __init__(self, db_path: str | Path = DB_PATH):
        self.db_path = str(db_path)
        self._init_table()

    def _connect(self):
        return sqlite_transaction(self.db_path)

    def _init_table(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS moderation_stats (
                    guild_id INTEGER NOT NULL,
                    moderator_id INTEGER NOT NULL,
                    reports_claimed INTEGER NOT NULL DEFAULT 0,
                    kicks INTEGER NOT NULL DEFAULT 0,
                    bans INTEGER NOT NULL DEFAULT 0,
                    timeouts INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (guild_id, moderator_id)
                )
                """
            )

    def increment(
        self,
        guild_id: int,
        moderator_id: int,
        action: str,
    ) -> None:
        if action not in self.VALID_ACTIONS:
            raise ValueError(f"Unknown moderation stat action: {action}")

        with self._connect() as conn:
            conn.execute(
                f"""
                INSERT INTO moderation_stats (guild_id, moderator_id, {action})
                VALUES (?, ?, 1)
                ON CONFLICT(guild_id, moderator_id)
                DO UPDATE SET {action} = {action} + 1
                """,
                (guild_id, moderator_id),
            )

    def get(self, guild_id: int, moderator_id: int) -> dict[str, int]:
        defaults = {
            "reports_claimed": 0,
            "kicks": 0,
            "bans": 0,
            "timeouts": 0,
            "appeals_accepted": 0,
            "appeals_rejected": 0,
        }

        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT reports_claimed, kicks, bans, timeouts
                FROM moderation_stats
                WHERE guild_id = ? AND moderator_id = ?
                """,
                (guild_id, moderator_id),
            ).fetchone()
            has_appeals = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                "AND name = 'moderation_ban_appeals'"
            ).fetchone()
            appeal_row = (
                conn.execute(
                    "SELECT "
                    "SUM(CASE WHEN status = 'accepted' THEN 1 ELSE 0 END) AS accepted, "
                    "SUM(CASE WHEN status = 'rejected' THEN 1 ELSE 0 END) AS rejected "
                    "FROM moderation_ban_appeals "
                    "WHERE guild_id = ? AND reviewed_by = ?",
                    (guild_id, moderator_id),
                ).fetchone()
                if has_appeals
                else {"accepted": 0, "rejected": 0}
            )

        if row is None:
            row_stats = defaults.copy()
        else:
            row_stats = {
                "reports_claimed": int(row["reports_claimed"]),
                "kicks": int(row["kicks"]),
                "bans": int(row["bans"]),
                "timeouts": int(row["timeouts"]),
                "appeals_accepted": 0,
                "appeals_rejected": 0,
            }

        row_stats["appeals_accepted"] = int(appeal_row["accepted"] or 0)
        row_stats["appeals_rejected"] = int(appeal_row["rejected"] or 0)
        return row_stats
