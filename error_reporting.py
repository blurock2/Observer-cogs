"""Send sanitized, bounded batches of runtime errors to Observer Support."""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import uuid4

import discord

logger = logging.getLogger("observer.error_reporting")


def new_error_id() -> str:
    return f"OBS-{uuid4().hex[:12].upper()}"


class ErrorIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "error_id"):
            record.error_id = new_error_id() if record.levelno >= logging.WARNING else "-"
        return True


def safe_name(value: str | None, limit: int = 60) -> str:
    # Only code identifiers, never exception text or log message contents.
    return re.sub(r"[^a-zA-Z0-9_. /-]", "", value or "")[:limit] or "unknown"


def safe_label(value: str | None, limit: int = 60) -> str:
    # Names are display context only; strip markdown/control characters.
    return re.sub(r"[\r\n\x00-\x1f`*_~|<>]", "", value or "").strip()[:limit] or "unknown"


def _record_id(record: logging.LogRecord, field: str, *aliases: str) -> int | None:
    """Use explicit metadata first, then recover numeric IDs from ordinary log fields."""
    for attribute in (f"error_{field}_id", f"{field}_id", *aliases):
        value = getattr(record, attribute, None)
        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError):
                pass

    # Many existing background logs include guild=123/channel=456 without
    # structured extras. Extract only numeric IDs; never include the message text.
    try:
        message = record.getMessage()
    except Exception:
        return None
    names = (field, f"{field}_id")
    if field == "guild":
        names = (*names, "server", "server_id")
    for name in names:
        match = re.search(rf"(?<![a-zA-Z0-9_]){re.escape(name)}(?:\s*=|\s*:\s*|\s+)(\d+)",
                          message, re.IGNORECASE)
        if match:
            return int(match.group(1))
    return None


@dataclass(frozen=True)
class ErrorReport:
    error_id: str
    source: str
    exception: str
    location: str
    guild_id: int | None
    user_id: int | None
    occurred_at: int
    level: int = logging.ERROR
    channel_id: int | None = None
    event_name: str | None = None
    guild_name: str | None = None
    channel_name: str | None = None

    @classmethod
    def from_record(cls, record: logging.LogRecord) -> ErrorReport:
        ErrorIdFilter().filter(record)
        exception = "Runtime error"
        location = safe_name(record.funcName)
        if record.exc_info and record.exc_info[1] is not None:
            exception = safe_name(type(record.exc_info[1]).__name__, 40)
            tb = record.exc_info[2]
            fallback_location = location
            app_location = None
            while tb is not None:
                frame = tb.tb_frame
                filename = frame.f_code.co_filename.replace("\\", "/")
                fallback_location = f"{safe_name(frame.f_code.co_name, 40)}:{tb.tb_lineno}"
                # Prefer the bot's own frame over discord.py/stdlib internals.
                if ("/site-packages/" not in filename
                        and "/dist-packages/" not in filename
                        and "/lib/python" not in filename
                        and "/lib64/python" not in filename):
                    app_location = (
                        f"{safe_name(filename.rsplit('/', 1)[-1], 40)}:"
                        f"{safe_name(frame.f_code.co_name, 30)}:{tb.tb_lineno}"
                    )
                tb = tb.tb_next
            location = app_location or fallback_location
        source = safe_name(getattr(record, "error_source", record.name))
        event_name = getattr(record, "error_event_name", None) or record.funcName or source
        return cls(record.error_id, source,
                   exception, location, _record_id(record, "guild", "error_guild_id"),
                   _record_id(record, "user", "error_user_id"), int(record.created), record.levelno,
                   _record_id(record, "channel", "error_channel_id"),
                   safe_label(event_name),
                   getattr(record, "error_guild_name", None),
                   getattr(record, "error_channel_name", None))

    @property
    def severity(self) -> str:
        if self.level >= logging.CRITICAL:
            return "Full break error"
        if self.level >= logging.ERROR:
            return "Minor error"
        return "Warning"

    def line(self) -> str:
        server = (f"{safe_label(self.guild_name)} ({self.guild_id})"
                  if self.guild_id is not None else "DM/unknown")
        user = str(self.user_id) if self.user_id is not None else "unknown"
        channel = (f"#{safe_label(self.channel_name)} (<#{self.channel_id}>)"
                   if self.channel_id is not None and self.channel_name
                   else f"<#{self.channel_id}>" if self.channel_id is not None
                   else "not applicable" if self.event_name and self.event_name.startswith("on_")
                   else "unknown")
        event = safe_label(self.event_name or self.source)
        context = f"server={server} • channel={channel} • user={user} • event={event}"
        return (f"**{self.severity}** • **`{self.error_id}`** • <t:{self.occurred_at}:T>\n"
                f"`{self.source}` • `{self.exception}` • `{self.location}`\n"
                f"{context}")


class DiscordErrorHandler(logging.Handler):
    def __init__(self, reporter: ErrorReporter):
        super().__init__(logging.WARNING)
        self.reporter = reporter
        self.addFilter(ErrorIdFilter())

    def emit(self, record: logging.LogRecord) -> None:
        # Reporting failures stay in the local logs; they cannot report themselves.
        if record.name == logger.name or record.name.startswith(logger.name + "."):
            return
        try:
            report = ErrorReport.from_record(record)
            self.reporter.loop.call_soon_threadsafe(self.reporter.enqueue, report)
        except Exception:
            self.handleError(record)


class ErrorReporter:
    BATCH_SIZE = 15
    INTERVAL = 5.0

    def __init__(self, bot, support_guild_id: int):
        self.bot = bot
        self.support_guild_id = support_guild_id
        self.queue: asyncio.Queue[ErrorReport] = asyncio.Queue(maxsize=200)
        self.handler: DiscordErrorHandler | None = None
        self.task: asyncio.Task | None = None
        self.loop = None
        self.dropped = 0

    def start(self) -> None:
        if not self.support_guild_id or self.task is not None:
            return
        self.loop = asyncio.get_running_loop()
        self.handler = DiscordErrorHandler(self)
        logging.getLogger().addHandler(self.handler)
        self.task = asyncio.create_task(self.run(), name="observer-error-reporter")

    def enqueue(self, report: ErrorReport) -> None:
        try:
            self.queue.put_nowait(report)
        except asyncio.QueueFull:
            self.dropped += 1
            if self.dropped == 1:
                logger.warning("Error reporting queue full; further errors remain in VPS logs")

    async def send_batch(self, reports: list[ErrorReport]) -> None:
        try:
            channel_id = self.bot.setup_store.get(self.support_guild_id, "bot", "error_channel")
            if not channel_id:
                return
            guild = self.bot.get_guild(self.support_guild_id)
            if guild is None:
                return
            channel = guild.get_channel(int(channel_id))
            if channel is None:
                channel = await guild.fetch_channel(int(channel_id))
            if not isinstance(channel, discord.TextChannel) or channel.guild.id != self.support_guild_id:
                return
            footer = "Match an error ID with the VPS logs. Full traces and message contents stay private."
            for is_error, title, color in (
                (False, "Observer warning reports", 0xF1C40F),
                (True, "Observer error reports", 0xED4245),
            ):
                selected = [report for report in reports
                            if (report.level >= logging.ERROR) == is_error]
                for start in range(0, len(selected), self.BATCH_SIZE):
                    batch = selected[start:start + self.BATCH_SIZE]
                    embed = discord.Embed(
                        title=title,
                        description="\n\n".join(report.line() for report in batch),
                        color=color,
                        timestamp=datetime.now(timezone.utc),
                    )
                    batch_footer = footer
                    if self.dropped:
                        batch_footer += f" {self.dropped} overflow reports stayed in VPS logs."
                    embed.set_footer(text=batch_footer)
                    await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            self.dropped = 0
        except Exception:
            logger.exception("Could not send error reports to Observer Support; IDs remain in VPS logs")

    async def run(self) -> None:
        await self.bot.wait_until_ready()
        while True:
            reports = [await self.queue.get()]
            # Batch repeats/bursts into at most one message every five seconds.
            await asyncio.sleep(self.INTERVAL)
            while len(reports) < self.BATCH_SIZE and not self.queue.empty():
                reports.append(self.queue.get_nowait())
            await self.send_batch(reports)

    async def close(self) -> None:
        if self.handler is not None:
            logging.getLogger().removeHandler(self.handler)
            self.handler.close()
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
            self.task = None
