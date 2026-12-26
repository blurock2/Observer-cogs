from __future__ import annotations

import ast
import asyncio
import importlib
import json
import logging
import os
import sqlite3
import sys
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

from activity_server import ActivityServer
from cogs.config import (
    BOT_OWNER_ID,
    OBSERVER_SUPPORT_GUILD_ID,
    RESTRICTED_BOT_ID,
    is_bot_owner,
)
from cogs.setup_ui import DB_PATH, SetupConfigStore
from database import cleanup_old_backups, migrate_legacy_databases
from error_handling import (
    handle_event_error,
    handle_interaction_error,
    handle_prefix_error,
)
from error_reporting import ErrorReporter
from logging_config import configure_logging

load_dotenv()
configure_logging()
logger = logging.getLogger("observer.bot")
migrate_legacy_databases(
    Path(__file__).resolve().parent / "data" / "bot.db"
)
cleanup_old_backups()


# ============================================================ Intents

intents = discord.Intents.default()
intents.message_content = True
intents.dm_messages = True
intents.messages = True
intents.reactions = True
intents.guilds = True
intents.members = True
intents.voice_states = True
intents.presences = True


# ============================================================ Bot

class RestrictedCommandTree(app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.client.command_access_allowed(interaction.user, interaction.guild):
            return True

        if not interaction.response.is_done():
            await interaction.response.send_message(
                "This bot's commands are limited to configured staff and tester roles.",
                ephemeral=True,
            )
        return False


class MyBot(commands.Bot):
    EXTENSIONS = (
        "cogs.setup_ui",
        "cogs.auto_responder",
        "cogs.todo",
        "cogs.afk",
        "cogs.welcomer",
        "cogs.autoroles",
        "cogs.Bookmarks",
        "cogs.temproles",
        "cogs.audit_log",
        "cogs.acc_link",
        "cogs.reaction_roles",
        "cogs.message_quoter",
        "cogs.utilities",
        "cogs.report_msg",
        "cogs.server_stats",
        "cogs.temporary_voice",
        "cogs.rules",
        "cogs.tickets",
        "cogs.reminder",
        "cogs.message_relay",
        "cogs.moderation",
        "cogs.cases",
        "cogs.anti_scam",
        "cogs.tags",
        "cogs.mentions",
        "cogs.member_commands",
        "cogs.help",
        "cogs.leveling",
        "cogs.weather",
        "cogs.steam_free",
        "cogs.spotify_show",
        "cogs.app_bridge",
        "cogs.supporter_roles",
    )

    def __init__(self) -> None:
        super().__init__(
            command_prefix="!",
            intents=intents,
            help_command=None,
            member_cache_flags=discord.MemberCacheFlags.all(),
            owner_id=BOT_OWNER_ID,
            tree_cls=RestrictedCommandTree,
        )
        self.setup_store = SetupConfigStore(DB_PATH)
        self.error_reporter = ErrorReporter(self, OBSERVER_SUPPORT_GUILD_ID)
        self.activity_server = ActivityServer(self)

        # These are defaults inherited by commands which do not explicitly
        # define their own allowed contexts.
        self.tree.allowed_contexts = app_commands.AppCommandContext(
            guild=True,
            dm_channel=True,
            private_channel=True,
        )

        # Allow both server-installed and user-installed commands.
        self.tree.allowed_installs = app_commands.AppInstallationType(
            guild=True,
            user=True,
        )

    def command_access_allowed(self, user, guild: discord.Guild | None) -> bool:
        if self.user is None or self.user.id != RESTRICTED_BOT_ID:
            return True
        if is_bot_owner(user):
            return True
        if guild is None:
            return False
        restricted_access = self.setup_store.get(
            guild.id, "bot", "restricted_access", default=True
        )
        if isinstance(restricted_access, str):
            restricted_access = restricted_access.strip().lower() not in {
                "false", "0", "no", "off", ""
            }
        if not restricted_access:
            return True

        role_ids: set[int] = set()
        for key in ("staff_role", "tester_role"):
            value = self.setup_store.get(guild.id, "bot", key)
            try:
                if isinstance(value, str):
                    value = value.strip().removeprefix("<@&").removesuffix(">")
                role_ids.add(int(value))
            except (TypeError, ValueError):
                continue
        return any(role.id in role_ids for role in getattr(user, "roles", []))

    async def on_error(self, event_method: str, *args, **kwargs) -> None:
        # discord.py calls this with the original event arguments while the
        # listener exception is still active; the default handler loses that context.
        handle_event_error(self, event_method, *args, **kwargs)

    async def close(self) -> None:
        await self.activity_server.close()
        await self.error_reporter.close()
        await super().close()

    async def process_commands(self, message: discord.Message) -> None:
        context = await self.get_context(message)

        if context.command is None:
            return

        if not self.command_access_allowed(context.author, context.guild):
            await context.send(
                embed=discord.Embed(
                    description=(
                        "⚠️ This bot's commands are limited to configured "
                        "staff and tester roles."
                    ),
                    color=0x96EDF1,
                )
            )
            return

        await self.invoke(context)

    async def setup_hook(self) -> None:
        """
        Load all cogs and synchronize the Observer command namespace.
        """

        self.error_reporter.start()

        await self.activity_server.start()

        for extension in self.EXTENSIONS:
            try:
                await self.load_extension(extension)
                logger.info("Loaded extension: %s", extension)

            except Exception:
                logger.exception("Failed to load extension %s", extension)

        try:
            synced_commands = await self.tree.sync()
            logger.info(
                "Synchronized %d Observer application command(s).",
                len(synced_commands),
            )
        except discord.HTTPException:
            logger.exception("Failed to synchronize Observer application commands")


bot = MyBot()


def _check_local_files_and_database() -> list[tuple[str, str, bool]]:
    """Run read-only local diagnostics without blocking Discord's event loop."""
    project_root = Path(__file__).resolve().parent
    skipped_directories = {".git", "__pycache__", "data", "logs", "tmp", "node_modules", "dist"}
    python_files = [
        path for path in project_root.rglob("*.py")
        if not any(
            part in skipped_directories or part.startswith(".venv")
            for part in path.relative_to(project_root).parts
        )
    ]
    syntax_errors: list[str] = []
    for path in python_files:
        try:
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, UnicodeError, SyntaxError) as error:
            relative = path.relative_to(project_root)
            line = getattr(error, "lineno", None)
            location = f":{line}" if line else ""
            syntax_errors.append(f"{relative}{location}: {type(error).__name__}")

    if syntax_errors:
        files_summary = f"[WARN] {len(syntax_errors)} issue(s) in {len(python_files)} Python files\n" + "\n".join(syntax_errors[:3])
        files_ok = False
    else:
        files_summary = f"[OK] {len(python_files)} Python files parse cleanly"
        files_ok = True

    data_dir = project_root / "data"
    json_files = sorted(data_dir.glob("*.json")) if data_dir.is_dir() else []
    json_errors: list[str] = []
    for path in json_files:
        try:
            with path.open("r", encoding="utf-8") as source:
                json.load(source)
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            json_errors.append(f"{path.name}: {type(error).__name__}")
    if json_errors:
        files_summary += f"\n[WARN] {len(json_errors)} invalid data JSON file(s): " + ", ".join(json_errors[:3])
        files_ok = False
    else:
        files_summary += f"\n[OK] {len(json_files)} data JSON files parse cleanly"

    database_path = project_root / "data" / "bot.db"
    if not database_path.is_file():
        database_summary = f"[ERROR] Missing `{database_path.relative_to(project_root)}`"
        database_ok = False
    else:
        try:
            database_uri = database_path.resolve().as_uri() + "?mode=ro"
            connection = sqlite3.connect(database_uri, uri=True, timeout=5)
            try:
                result = connection.execute("PRAGMA quick_check(1)").fetchone()
            finally:
                connection.close()
            if result and result[0] == "ok":
                database_summary = f"[OK] `{database_path.relative_to(project_root)}` passed SQLite quick_check"
                database_ok = True
            else:
                database_summary = f"[ERROR] SQLite quick_check: {result[0] if result else 'no result'}"
                database_ok = False
        except (OSError, sqlite3.Error) as error:
            database_summary = f"[ERROR] SQLite check failed: {type(error).__name__}: {error}"
            database_ok = False

    return [
        ("Files", files_summary, files_ok),
        ("Database", database_summary, database_ok),
    ]


async def _make_status_embed() -> discord.Embed:
    local_checks = await asyncio.to_thread(_check_local_files_and_database)
    missing_extensions = sorted(set(bot.EXTENSIONS) - set(bot.extensions))
    gateway_ok = bot.is_ready() and not bot.is_closed()
    latency_ms = bot.latency * 1000 if gateway_ok else None
    gateway_summary = (
        f"[OK] Connected · {latency_ms:.0f} ms heartbeat · {len(bot.guilds)} servers"
        if gateway_ok and latency_ms is not None and latency_ms < 1000
        else f"[WARN] Connected · {latency_ms:.0f} ms heartbeat · {len(bot.guilds)} servers"
        if gateway_ok and latency_ms is not None
        else "[ERROR] Not connected or not ready"
    )

    if missing_extensions:
        extension_summary = f"[WARN] {len(bot.extensions)}/{len(bot.EXTENSIONS)} loaded\nMissing: " + ", ".join(missing_extensions[:5])
        extensions_ok = False
    else:
        extension_summary = f"[OK] {len(bot.extensions)}/{len(bot.EXTENSIONS)} configured extensions loaded"
        extensions_ok = True

    activity = bot.activity_server
    if not activity.client_id or not activity.client_secret:
        activity_summary = "[INFO] Disabled; Discord OAuth credentials are not configured"
        activity_ok = True
    elif activity.runner is not None and activity.site is not None:
        activity_summary = "[OK] Listening"
        activity_ok = True
    else:
        activity_summary = "[ERROR] Configured but not running"
        activity_ok = False

    reporter = bot.error_reporter
    if not reporter.support_guild_id:
        reporter_summary = "[INFO] Disabled; no Observer Support guild configured"
        reporter_ok = True
    elif reporter.task is not None and not reporter.task.done():
        reporter_summary = f"[OK] Running · {reporter.queue.qsize()} queued report(s)"
        reporter_ok = True
    else:
        reporter_summary = "[ERROR] Configured but not running"
        reporter_ok = False

    checks = [
        ("Discord connection", gateway_summary, gateway_ok and latency_ms is not None and latency_ms < 1000),
        ("Extensions", extension_summary, extensions_ok),
        *local_checks,
        ("Activity server", activity_summary, activity_ok),
        ("Error reporter", reporter_summary, reporter_ok),
    ]
    has_issues = any(not ok for _, _, ok in checks)
    embed = discord.Embed(
        title="Observer status",
        description="[WARN] Issues found" if has_issues else "[OK] Checks look good",
        color=0xE67E22 if has_issues else 0x2ECC71,
    )
    for name, value, _ in checks:
        embed.add_field(name=name, value=value[:1024], inline=False)
    embed.set_footer(text="Bot status")
    return embed


# ============================================================ Prefix command: reload cogs

async def require_bot_mention(ctx: commands.Context) -> bool:
    """Require owner commands to explicitly mention this bot."""
    mentioned_bots = [user for user in ctx.message.mentions if user.bot]
    if bot.user is not None and any(user.id != bot.user.id for user in mentioned_bots):
        return False

    if bot.user is not None and any(user.id == bot.user.id for user in mentioned_bots):
        return True

    await ctx.send("Mention me to run this owner command.")
    return False


@bot.command(name="status")
@commands.is_owner()
async def status_prefix(ctx: commands.Context) -> None:
    """Run local and live connection diagnostics for the bot owner."""
    if not await require_bot_mention(ctx):
        return
    await ctx.send(embed=await _make_status_embed())


@bot.tree.command(name="status", description="Run Observer diagnostics (bot owner only).")
@app_commands.check(lambda interaction: is_bot_owner(interaction.user))
async def status_slash(interaction: discord.Interaction) -> None:
    """Run diagnostics and show the result privately to the bot owner."""
    await interaction.response.send_message(embed=await _make_status_embed(), ephemeral=True)

@bot.command(name="reload_cogs")
@commands.is_owner()
async def reload_cogs(ctx: commands.Context) -> None:
    """
    Reload all configured extensions and globally sync commands afterward.

    Extensions that are configured but not currently loaded (e.g. they
    failed to load at startup because of a missing dependency) are
    loaded fresh instead of being skipped, so fixing the underlying
    problem and running !test_reload_cogs is enough to bring them up
    without a full bot restart.
    """

    if not await require_bot_mention(ctx):
        return

    importlib.invalidate_caches()

    # Extensions import shared code with ``from ... import ...``. Reload these
    # non-extension modules before refreshing cogs so their current definitions
    # are available to every extension during this pass.
    config_module = sys.modules.get("cogs.config")
    if config_module is not None:
        try:
            importlib.reload(config_module)
        except Exception as error:
            logger.exception("Failed to reload shared bot configuration")
            await ctx.send(
                "❌ `cogs.config` failed to reload: "
                f"`{type(error).__name__}: {error}`"
            )
            return

    database_module = sys.modules.get("database")
    if database_module is not None:
        try:
            importlib.reload(database_module)
        except Exception as error:
            logger.exception("Failed to reload shared database module")
            await ctx.send(
                "❌ `database` failed to reload: "
                f"`{type(error).__name__}: {error}`"
            )
            return

    stats_module = sys.modules.get("cogs.mod_stats")
    if stats_module is not None:
        try:
            importlib.reload(stats_module)
        except Exception as error:
            logger.exception("Failed to reload shared moderation stats module")
            await ctx.send(
                "❌ `cogs.mod_stats` failed to reload: "
                f"`{type(error).__name__}: {error}`"
            )
            return

    extensions = tuple(
        dict.fromkeys(
            (
                *bot.EXTENSIONS,
                *bot.extensions.keys(),
            )
        )
    )

    if not extensions:
        await ctx.send("❌ No cogs are configured or currently loaded.")
        return

    results: list[str] = []

    for extension in extensions:
        if extension not in bot.extensions:
            try:
                await bot.load_extension(extension)

                results.append(f"✅ `{extension}` loaded (was not loaded).")
                logger.info("Loaded extension during reload: %s", extension)

            except Exception as error:
                results.append(
                    f"❌ `{extension}` failed to load: "
                    f"`{type(error).__name__}: {error}`"
                )

                logger.exception("Failed to load extension %s", extension)

            continue

        module = sys.modules.get(extension)
        module_path = getattr(module, "__file__", "unknown file")

        try:
            await bot.reload_extension(extension)

            results.append(f"✅ `{extension}` reloaded.")
            logger.info("Reloaded extension %s from %s", extension, module_path)

        except Exception as error:
            results.append(
                f"❌ `{extension}` failed to reload: "
                f"`{type(error).__name__}: {error}`"
            )

            logger.exception("Failed to reload extension %s", extension)

    response = "\n".join(results)

    try:
        synced_commands = await bot.tree.sync()
        response += f"\n✅ Synchronized {len(synced_commands)} application command(s)."
        logger.info("Synchronized %d application command(s) after cog reload", len(synced_commands))
    except Exception as error:
        response += f"\n❌ Application command sync failed: `{type(error).__name__}: {error}`"
        logger.exception("Failed to synchronize application commands after cog reload")

    if len(response) <= 2000:
        await ctx.send(response)
    else:
        for start in range(0, len(response), 1900):
            await ctx.send(response[start:start + 1900])


@bot.command(name="sync_commands")
@commands.is_owner()
async def sync_commands(ctx: commands.Context) -> None:
    """Explicitly synchronize global application commands after changes."""
    if not await require_bot_mention(ctx):
        return

    try:
        synced_commands = await bot.tree.sync()
        await ctx.send(
            f"🔄 Globally synced {len(synced_commands)} application command(s)."
        )
        logger.info("Globally synced %d application command(s)", len(synced_commands))
    except Exception as error:
        logger.exception("Failed to synchronize application commands")
        await ctx.send(
            "❌ Slash commands did not sync: "
            f"`{type(error).__name__}: {error}`"
        )


# ============================================================ Prefix command: restart

@bot.command(name="restart")
@commands.is_owner()
async def restart_bot(ctx: commands.Context) -> None:
    """Notify configured channels and restart the bot."""
    if not await require_bot_mention(ctx):
        return

    from cogs.setup_ui import DB_PATH, SetupConfigStore

    store = SetupConfigStore(DB_PATH)
    notified = 0
    failed = 0

    for guild in bot.guilds:
        log_channel_id = store.get(
            guild.id,
            "bot",
            "log_channel",
        )

        if not log_channel_id:
            continue

        channel = guild.get_channel(int(log_channel_id))

        if not isinstance(channel, discord.TextChannel):
            continue

        try:
            await channel.send(
                "🔄 Bot is restarting… Please wait a moment."
            )
            notified += 1

        except discord.HTTPException:
            failed += 1

    await ctx.send(
        f"Sent restart notice to {notified} log channel(s) "
        f"({failed} failed). Restarting now…"
    )

    await asyncio.sleep(1.5)

    os.execv(
        sys.executable,
        [sys.executable, *sys.argv],
    )


# ============================================================ Prefix command: inspect commands

@bot.command(name="debug_commands")
@commands.is_owner()
async def debug_commands(ctx: commands.Context) -> None:
    """Display locally registered application commands."""
    if not await require_bot_mention(ctx):
        return

    local_commands = bot.tree.walk_commands()
    lines = [
        f"Tree default contexts: {bot.tree.allowed_contexts}",
        f"Tree default installs: {bot.tree.allowed_installs}",
        "",
        "Local commands:",
    ]

    for command in local_commands:
        lines.append(
            f"- /{command.qualified_name} "
            f"guild_ids={getattr(command, 'guild_ids', None)}"
        )

    try:
        global_commands = await bot.tree.fetch_commands()

        lines.extend(
            (
                "",
                "Commands fetched from Discord:",
            )
        )

        for command in global_commands:
            lines.append(
                f"- /{command.name} "
                f"id={command.id} "
                f"guild_id={command.guild_id}"
            )

    except discord.HTTPException as error:
        lines.extend(
            (
                "",
                f"Could not fetch global commands: {error}",
            )
        )

    response = "\n".join(lines)

    if len(response) <= 2000:
        await ctx.send(response)
    else:
        for start in range(0, len(response), 1900):
            await ctx.send(response[start:start + 1900])


# ============================================================ Events

@bot.event
async def on_ready() -> None:
    if bot.user is not None:
        logger.info("Logged in as %s (%s)", bot.user, bot.user.id)

    logger.info("Connected to %d guild(s)", len(bot.guilds))


@bot.event
async def on_command_error(
    ctx: commands.Context,
    error: commands.CommandError,
) -> None:
    await handle_prefix_error(ctx, error)


@bot.tree.error
async def on_app_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError,
) -> None:
    await handle_interaction_error(interaction, error)


# ============================================================ Main

async def main() -> None:
    token = os.getenv("DISCORD_TOKEN")

    if not token:
        raise RuntimeError("DISCORD_TOKEN is not set.")

    try:
        async with bot:
            await bot.start(token)

    except asyncio.CancelledError:
        logger.info("Bot shutdown requested")

    finally:
        if not bot.is_closed():
            await bot.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())

    except KeyboardInterrupt:
        logger.info("Bot stopped cleanly")

