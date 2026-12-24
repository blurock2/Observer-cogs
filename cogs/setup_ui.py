from __future__ import annotations

from cogs.config import OBSERVER_SUPPORT_GUILD_ID, PRIORITY_TICKET_ROLE_ID
from error_handling import ErrorHandledModal, ErrorHandledView, ObserverCog, handle_interaction_error

import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar

import discord
from discord import app_commands
from discord.ext import commands

from cogs.config import RESTRICTED_BOT_ID, is_bot_owner
from database import sqlite_transaction


def owner_or_has_permissions(**perms: bool):
    """
    Drop-in replacement for ``@app_commands.checks.has_permissions``
    that always lets the bot owner through. Non-owners must still have
    every listed permission, exactly like the built-in check.
    """
    invalid = set(perms) - set(discord.Permissions.VALID_FLAGS)
    if invalid:
        raise TypeError(f"Invalid permission(s): {', '.join(sorted(invalid))}")

    async def predicate(interaction: discord.Interaction) -> bool:
        # Owner bypasses the permission requirement entirely.
        if is_bot_owner(interaction.user):
            return True

        permissions = interaction.permissions
        missing = [
            perm
            for perm, value in perms.items()
            if getattr(permissions, perm) != value
        ]
        if not missing:
            return True

        raise app_commands.MissingPermissions(missing)

    return app_commands.check(predicate)


def owner_or_has_guild_permissions(**perms: bool):
    """
    Prefix-command equivalent of :func:`owner_or_has_permissions`.
    Drop-in replacement for ``@commands.has_guild_permissions`` that
    always lets the bot owner through.
    """
    invalid = set(perms) - set(discord.Permissions.VALID_FLAGS)
    if invalid:
        raise TypeError(f"Invalid permission(s): {', '.join(sorted(invalid))}")

    async def predicate(ctx: commands.Context) -> bool:
        if is_bot_owner(ctx.author):
            return True

        guild = ctx.guild
        me = guild.me if guild is not None else None

        if guild is None or me is None:
            return False

        permissions = ctx.author.guild_permissions
        missing = [
            perm
            for perm, value in perms.items()
            if getattr(permissions, perm) != value
        ]
        if not missing:
            return True

        raise commands.MissingPermissions(missing)

    return commands.check(predicate)


# ============================================================ Configuration

# Stable, project-root-relative path so the config DB is always in
# <project>/data/bot.db regardless of the current working directory.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DB_PATH = str(PROJECT_ROOT / "data" / "bot.db")

# Dashboard embed color (#96EDF1).
EMBED_COLOR = 0x96EDF1

# Message Quoter constants
MESSAGE_QUOTER_MODULE_KEY = "message_quoter"
MESSAGE_QUOTER_ROLE_PREFIX = "allowed_role_"
MAX_MESSAGE_QUOTER_ROLES = 10
MODERATION_MODULE_KEY = "moderation"
PUNISHMENT_ROLE_PREFIX = "punishment_role_"
MAX_PUNISHMENT_ROLES = 25
STICKY_ROLE_MODULE_KEY = "sticky_roles"
STICKY_ROLE_PREFIX = "role_"
MAX_STICKY_ROLES = 8


# ============================================================ SQLite config store

class SetupConfigStore:
    """
    Thin wrapper around a SQLite table that stores per-guild, per-module
    settings as JSON-encoded values.

    Table: guild_setup_config(guild_id, module, key, value)

    Public API
    -----------
    get(guild_id, module, key, default=None) -> any
        Return a single setting value (or `default`).
    set(guild_id, module, key, value) -> None
        Store a setting value.
    get_module(guild_id, module) -> dict[str, any]
        Return all settings for a module as a dict.
    is_enabled(guild_id, module) -> bool
        Convenience: read the "enabled" toggle for a module.
    enable(guild_id, module) / disable(guild_id, module) -> None
        Convenience: write the "enabled" toggle.
    reset_module(guild_id, module) -> None
        Delete every setting for a module.
    reset_guild(guild_id) -> None
        Delete every setting for a guild.
    """

    _module_cache: ClassVar[dict[tuple[str, int, str], dict]] = {}

    def __init__(self, db_path: str = DB_PATH):
        self.db_path = db_path
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
        self._init()

    def _connect(self):
        return sqlite_transaction(self.db_path)

    def _init(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS guild_setup_config (
                    guild_id  INTEGER NOT NULL,
                    module    TEXT    NOT NULL,
                    key       TEXT    NOT NULL,
                    value     TEXT    NOT NULL,
                    PRIMARY KEY (guild_id, module, key)
                )
                """
            )

    # ============================================================ Core read / write

    def get(self, guild_id: int, module: str, key: str, default=None):
        values = self._module_cache.get((self.db_path, guild_id, module))
        if values is None:
            values = self.get_module(guild_id, module)
        return values.get(key, default)

    def set(self, guild_id: int, module: str, key: str, value) -> None:
        encoded = json.dumps(value)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO guild_setup_config (guild_id, module, key, value)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(guild_id, module, key)
                DO UPDATE SET value = excluded.value
                """,
                (guild_id, module, key, encoded),
            )

        cache_key = (self.db_path, guild_id, module)
        cached = self._module_cache.get(cache_key)
        if cached is not None:
            cached[key] = value

    def delete(self, guild_id: int, module: str, key: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM guild_setup_config WHERE guild_id = ? AND module = ? AND key = ?",
                (guild_id, module, key),
            )

        cached = self._module_cache.get((self.db_path, guild_id, module))
        if cached is not None:
            cached.pop(key, None)

    def get_module(self, guild_id: int, module: str) -> dict:
        cache_key = (self.db_path, guild_id, module)
        cached = self._module_cache.get(cache_key)
        if cached is not None:
            return dict(cached)

        with self._connect() as conn:
            rows = conn.execute(
                "SELECT key, value FROM guild_setup_config "
                "WHERE guild_id = ? AND module = ?",
                (guild_id, module),
            ).fetchall()
        out = {}
        for row in rows:
            try:
                out[row["key"]] = json.loads(row["value"])
            except (json.JSONDecodeError, TypeError):
                continue
        self._module_cache[cache_key] = out
        return dict(out)

    def refresh_module(self, guild_id: int, module: str) -> dict:
        """Reload one module's settings from SQLite, including external writes."""
        self._module_cache.pop((self.db_path, guild_id, module), None)
        return self.get_module(guild_id, module)

    # ============================================================ Enabled toggle helpers

    def is_enabled(self, guild_id: int, module: str) -> bool:
        return bool(self.get(guild_id, module, "enabled", default=False))

    def enable(self, guild_id: int, module: str) -> None:
        self.set(guild_id, module, "enabled", True)

    def disable(self, guild_id: int, module: str) -> None:
        self.set(guild_id, module, "enabled", False)

    def reset_module(self, guild_id: int, module: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM guild_setup_config "
                "WHERE guild_id = ? AND module = ?",
                (guild_id, module),
            )
            self._module_cache.pop((self.db_path, guild_id, module), None)

    def reset_guild(self, guild_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM guild_setup_config WHERE guild_id = ?",
                (guild_id,),
            )
        for cache_key in tuple(self._module_cache):
            if cache_key[0] == self.db_path and cache_key[1] == guild_id:
                self._module_cache.pop(cache_key, None)


# ============================================================ Setting / module specs

# Allowed setting kinds:
#   "toggle"   -> on/off button
#   "text"     -> free-text modal
#   "integer"   -> numeric modal
#   "channel"   -> channel select
#   "role"      -> role select
SETTING_KINDS = {
    "toggle",
    "text",
    "integer",
    "channel",
    "role",
    "ticket_panel",
}
TICKET_PANEL_SETTING = "ticket_panel_editor"
TICKET_PANEL_DEFAULTS = {
    "panel_title": "Support Tickets",
    "panel_description": (
        "Need help?\n"
        "Click the button below to open a private support ticket."
    ),
    "panel_footer": (
        "Please do not open multiple tickets for the same issue."
    ),
    "reason_options": [
        "Observer bug report",
        "Team question",
        "Report a server issue",
    ],
}
MAX_TICKET_REASON_OPTIONS = 24


@dataclass
class SettingSpec:
    """One configurable option inside a module."""

    key: str                 # stored key, e.g. "level_up_channel"
    label: str               # button label, e.g. "Level-up channel"
    kind: str                # one of SETTING_KINDS
    description: str = ""    # shown under the value in the panel
    default: object = None  # default value when never configured


@dataclass
class ModuleSpec:
    """One cog/feature shown in the dashboard dropdown."""

    key: str                          # e.g. "leveling"
    label: str                         # e.g. "Leveling"
    emoji: str                         # e.g. "📈"
    description: str                   # one-line summary
    settings: list[SettingSpec] = field(default_factory=list)


MODULES: list[ModuleSpec] = [
    ModuleSpec(
        key="welcomer",
        label="Welcomer",
        emoji="👋",
        description="Send a customizable welcome embed when a member joins.",
        settings=[
            SettingSpec("enabled", "Enabled", "toggle", default=False,
                        description="Turn welcome messages on or off for this server."),
            SettingSpec("channel", "Welcome channel", "channel",
                        description="Choose any text channel. If left unset, Observer uses the server’s configured welcome/system channel."),
            SettingSpec("message", "Welcome message", "text",
                        default="Welcome to {server} {user}. You are the {number} member to join!",
                        description="Message shown in the embed. Keywords: {user} mentions the joining member; {server} is the server name; {number} is their ordinal member number (1st, 2nd, 3rd, etc.)."),
            SettingSpec("gif_url", "Welcome GIF URL", "text", default="",
                        description="Optional GIF URL or share link from Tenor, Klipy, or Giphy. Observer tries to resolve share pages to direct images and checks whether the image loads."),
        ],
    ),
    ModuleSpec(
        key="afk",
        label="AFK",
        emoji="💤",
        description="Per-server AFK status and optional nickname prefix.",
        settings=[
            SettingSpec("nickname_prefix", "AFK nickname prefix", "text", default="[AFK]"),
            SettingSpec("ignored_channels", "Ignored channel IDs", "text", description="Comma-separated channel IDs."),
        ],
    ),
    ModuleSpec(
        key="autorole",
        label="Join Autoroles",
        emoji="🎭",
        description="Independent roles assigned when members join.",
        settings=[
            SettingSpec("enabled", "Member autoroles", "toggle", default=False),
            SettingSpec("bot_enabled", "Bot autoroles", "toggle", default=False),
            SettingSpec("member_role_1", "Member autorole 1", "role"),
            SettingSpec("member_role_2", "Member autorole 2", "role"),
            SettingSpec("member_role_3", "Member autorole 3", "role"),
            SettingSpec("member_role_4", "Member autorole 4", "role"),
            SettingSpec("member_role_5", "Member autorole 5", "role"),
            SettingSpec("bot_role_1", "Bot autorole 1", "role"),
            SettingSpec("bot_role_2", "Bot autorole 2", "role"),
            SettingSpec("bot_role_3", "Bot autorole 3", "role"),
            SettingSpec("bot_role_4", "Bot autorole 4", "role"),
            SettingSpec("bot_role_5", "Bot autorole 5", "role"),
        ],
    ),
    ModuleSpec(
        key=STICKY_ROLE_MODULE_KEY,
        label="Sticky Roles",
        emoji="📌",
        description="Keep selected roles when members leave and rejoin, even if their username changes.",
        settings=[
            SettingSpec(
                f"{STICKY_ROLE_PREFIX}{index}",
                f"Sticky role {index}",
                "role",
                description=(
                    "Members with this role keep it if they leave and rejoin. "
                    "Observer needs Manage Roles and must be above the role."
                ),
            )
            for index in range(1, MAX_STICKY_ROLES + 1)
        ],
    ),
    ModuleSpec(
        key="verification",
        label="Verification",
        emoji="✅",
        description="Button verification and verified/unverified role settings.",
        settings=[
            SettingSpec("enabled", "Enabled", "toggle", default=False),
            SettingSpec("channel", "Verification channel", "channel"),
            SettingSpec("attempt_cooldown_seconds", "Verification retry cooldown (seconds)", "integer", default=30),
            SettingSpec("log_channel", "Verification attempt log", "channel"),
            SettingSpec("minimum_account_days", "Minimum account age (days)", "integer", default=0),
            SettingSpec("message", "Verification message", "text", default="Click Verify to access the server."),
            SettingSpec("verified_role_1", "Verified role 1", "role"),
            SettingSpec("verified_role_2", "Verified role 2", "role"),
            SettingSpec("verified_role_3", "Verified role 3", "role"),
            SettingSpec("verified_role_4", "Verified role 4", "role"),
            SettingSpec("verified_role_5", "Verified role 5", "role"),
            SettingSpec("unverified_role_1", "Unverified role 1", "role"),
            SettingSpec("unverified_role_2", "Unverified role 2", "role"),
            SettingSpec("unverified_role_3", "Unverified role 3", "role"),
            SettingSpec("unverified_role_4", "Unverified role 4", "role"),
            SettingSpec("unverified_role_5", "Unverified role 5", "role"),
        ],
    ),
    ModuleSpec(
        key="reminders",
        label="Reminders",
        emoji="⏰",
        description="Persistent personal reminders and delivery fallback.",
        settings=[
            SettingSpec("fallback_enabled", "Fallback to source channel", "toggle", default=False),
        ],
    ),
    ModuleSpec(
        key="bot",
        label="Bot System",
        emoji="🤖",
        description="Core bot behavior and logging.",
        settings=[
            SettingSpec(
                "error_channel",
                "Global error channel",
                "channel",
                description="Observer Support only: sanitized errors from all servers, with IDs. Clear to disable.",
            ),
            SettingSpec(
                "log_channel",
                "Bot log channel",
                "channel",
                description="Channel where the bot posts restart/maintenance notices.",
            ),
            SettingSpec(
                "restricted_access",
                "Staff/tester command access",
                "toggle",
                default=True,
                description="For the designated bot identity, limit commands to the staff and tester roles.",
            ),
            SettingSpec("staff_role", "Command staff role", "role"),
            SettingSpec("tester_role", "Command tester role", "role"),
            SettingSpec(
                "custom_embed_role",
                "Custom embed sender role",
                "role",
                description="Members with this role can send custom embeds from the website. The server owner and Observer bot owner can always send.",
            ),
        ],
    ),
    ModuleSpec(
        key="audit_log",
        label="Audit Log",
        emoji="🧾",
        description="Configurable server event logging and permission warnings.",
        settings=[
            SettingSpec("enabled", "Enabled", "toggle", default=False),
            SettingSpec("log_channel", "Log channel", "channel"),
            SettingSpec("log_message_edits", "Message edits", "toggle", default=True),
            SettingSpec("log_message_deletes", "Message deletes", "toggle", default=True),
            SettingSpec("log_role_changes", "Role changes", "toggle", default=True),
            SettingSpec("log_channel_changes", "Channel changes", "toggle", default=True),
            SettingSpec("log_webhook_changes", "Webhook changes", "toggle", default=True),
            SettingSpec("log_emoji_changes", "Emoji and sticker changes", "toggle", default=True),
            SettingSpec("log_member_events", "Member events", "toggle", default=True),
            SettingSpec("log_voice_moves", "Voice moves", "toggle", default=True),
            SettingSpec("log_invites", "Invite changes", "toggle", default=True),
            SettingSpec(
                "log_permission_escalation",
                "Permission escalation warnings",
                "toggle",
                default=True,
            ),
            SettingSpec("ignored_channel_1", "Ignored channel 1", "channel"),
            SettingSpec("ignored_channel_2", "Ignored channel 2", "channel"),
            SettingSpec("ignored_channel_3", "Ignored channel 3", "channel"),
            SettingSpec("ignored_channel_4", "Ignored channel 4", "channel"),
            SettingSpec("ignored_channel_5", "Ignored channel 5", "channel"),
            SettingSpec("ignored_role_1", "Ignored role 1", "role"),
            SettingSpec("ignored_role_2", "Ignored role 2", "role"),
            SettingSpec("ignored_role_3", "Ignored role 3", "role"),
            SettingSpec("ignored_role_4", "Ignored role 4", "role"),
            SettingSpec("ignored_role_5", "Ignored role 5", "role"),
            SettingSpec(
                "ignored_user_ids",
                "Ignored user IDs",
                "text",
                description="Comma-separated user IDs to exclude from audit logs.",
            ),
        ],
    ),
    ModuleSpec(
        key="reaction_roles",
        label="Reaction Roles",
        emoji="🔁",
        description="Self-assigned roles via emoji reactions.",
        settings=[
            SettingSpec("enabled", "Reaction roles", "toggle", default=False,
                        description="Master switch. Manage pairs with /reaction_role_add."),
            SettingSpec("channel", "Reaction message channel", "channel",
                        description="Where the reaction message is posted."),
        ],
    ),
    ModuleSpec(
        key="message_quoter",
        label="Message Quoter",
        emoji="💬",
        description="Reply-quoting of messages.",
        settings=[
            SettingSpec("enabled", "Enabled", "toggle", default=False),
            SettingSpec("embed_color", "Embed color", "text",
                        description="Hex color, e.g. 96edf1",
                        default="96edf1"),
            SettingSpec("require_reply", "Require reply", "toggle", default=True,
                        description="Only quote messages when replied to."),
            SettingSpec("allowed_role_1", "Allowed role 1", "role",
                        description="First role allowed to use the quoter feature."),
            SettingSpec("allowed_role_2", "Allowed role 2", "role",
                        description="Additional role allowed to use the quoter feature."),
            SettingSpec("allowed_role_3", "Allowed role 3", "role",
                        description="Additional role allowed to use the quoter feature."),
            SettingSpec("allowed_role_4", "Allowed role 4", "role",
                        description="Additional role allowed to use the quoter feature."),
            SettingSpec("allowed_role_5", "Allowed role 5", "role",
                        description="Additional role allowed to use the quoter feature."),
            SettingSpec("allowed_role_6", "Allowed role 6", "role",
                        description="Additional role allowed to use the quoter feature."),
            SettingSpec("allowed_role_7", "Allowed role 7", "role",
                        description="Additional role allowed to use the quoter feature."),
            SettingSpec("allowed_role_8", "Allowed role 8", "role",
                        description="Additional role allowed to use the quoter feature."),
            SettingSpec("allowed_role_9", "Allowed role 9", "role",
                        description="Additional role allowed to use the quoter feature."),
            SettingSpec("allowed_role_10", "Allowed role 10", "role",
                        description="Additional role allowed to use the quoter feature."),
        ],
    ),
    ModuleSpec(
        key="spotify",
        label="Spotify",
        emoji="🎵",
        description=(
            "Auto-embed Spotify track links posted in chat. "
            "Also available anywhere via `/spotify`."
        ),
        settings=[
            SettingSpec(
                "enabled",
                "Enabled",
                "toggle",
                default=True,
                description="Replace Spotify track links in chat with a rich embed.",
            ),
        ],
    ),
    ModuleSpec(
        key="acc_link",
        label="Account Linking",
        emoji="🔗",
        description="Link and display public GitHub and Steam profiles.",
        settings=[
            SettingSpec(
                "enabled",
                "Enabled",
                "toggle",
                default=False,
                description="Enable account-linking commands and profile lookups.",
            ),
            SettingSpec(
                "channel",
                "Allowed channel",
                "channel",
                description="Only allow account lookups in this channel. Leave unset for all channels.",
            ),
        ],
    ),
    ModuleSpec(
        key="utilities",
        label="Utilities",
        emoji="🧰",
        description="Misc helper commands.",
        settings=[
            SettingSpec("enabled", "Enabled", "toggle", default=False),
        ],
    ),
    ModuleSpec(
        key="report_msg",
        label="Report Message",
        emoji="📣",
        description="Let users report messages to staff and configure report notifications.",

        settings=[
            SettingSpec("enabled", "Enabled", "toggle", default=False),
            SettingSpec("report_channel", "Reports channel", "channel"),
            SettingSpec("staff_role", "Staff role", "role"),
            SettingSpec(
                "monthly_top_reporter_role",
                "Monthly top reporter role",
                "role",
                description="Award this role to the member with the most staff accepted reports this month.",
            ),
            SettingSpec(
                "ping_mod_role",
                "Notify moderators about reports",
                "toggle",
                default=False,
                description="Also ping the moderator role configured under Moderation when a report is sent.",
            ),
            SettingSpec("anonymous", "Anonymous reports", "toggle", default=False),
            SettingSpec("cooldown", "Cooldown (seconds)", "integer", default=30,
                        description="Per-user report cooldown."),
        ],
    ),
    ModuleSpec(
        key="server_stats",
        label="Server Stats",
        emoji="📊",
        description="Live member / channel counters.",
        settings=[
            SettingSpec("enabled", "Enabled", "toggle", default=False),
            SettingSpec("category", "Stats category", "channel"),
            SettingSpec("show_total", "Show total members", "toggle", default=True),
            SettingSpec("show_online", "Show online members", "toggle", default=True),
            SettingSpec("update_interval", "Update interval (minutes)", "integer", default=10),
        ],
    ),
    ModuleSpec(
        key="temporary_voice",
        label="Temporary Voice",
        emoji="🔊",
        description="Join-to-create private voice channels.",
        settings=[
            SettingSpec("enabled", "Enabled", "toggle", default=False),
            SettingSpec("join_channel", "Join-to-create channel", "channel"),
            SettingSpec("category", "Channel category", "channel"),
            SettingSpec("rename_on_join", "Rename on join", "toggle", default=True,
                        description="Name the channel after its owner."),
            SettingSpec("default_name", "Default channel name", "text",
                        default="{user}'s channel",
                        description="Use {user} for the owner's name."),
        ],
    ),
    ModuleSpec(
        key="rules",
        label="Rules",
        emoji="📜",
        description="Custom rules and rule messages. Create rules with `/rule_add`, "
        "then send them using `/rules`",
        settings=[
            SettingSpec(
                "enabled",
                "Enabled",
                "toggle",
                default=False,
            ),
            SettingSpec(
                "rules_channel",
                "Rules channel",
                "channel",
            ),
            SettingSpec(
                "member_role",
                "Member role (on accept)",
                "role",
            ),
            SettingSpec(
                "react_to_accept",
                "React to accept",
                "toggle",
                default=True,
            ),
            SettingSpec(
                "default_format",
                "Default rule format",
                "text",
                default="embed",
                description="embed or text",
            ),
        ],
    ),
    ModuleSpec(
        key="tickets",
        label="Tickets",
        emoji="🎫",
        description=(
            "Support ticket panels. Configure the settings below, "
            "then use `/ticket_panel` to post the Create Ticket button."
        ),
        settings=[
            SettingSpec(
                "enabled",
                "Ticket system",
                "toggle",
                default=True,
                description="Master switch for creating tickets.",
            ),
            SettingSpec(
                "panel_channel",
                "Panel channel",
                "channel",
                description=(
                    "Where `/ticket_panel` posts the ticket panel."
                ),
            ),
            SettingSpec(
                "support_role",
                "Support role",
                "role",
                description="Role with access to all tickets.",
            ),
            SettingSpec(
                "ping_support_role",
                "Ping support role",
                "toggle",
                default=False,
                description=(
                    "Mention the Support role when a ticket is created."
                ),
            ),
            SettingSpec(
                "priority_role",
                "Priority ticket role",
                "role",
                default=PRIORITY_TICKET_ROLE_ID,
                description=(
                    "Members with this role receive priority handling. "
                    "Available only in Observer Support."
                ),
            ),
            SettingSpec(
                "blacklisted_role",
                "Blacklisted role",
                "role",
                description=(
                    "Role that cannot create tickets (optional)."
                
                ),
            ),
            SettingSpec(
                TICKET_PANEL_SETTING,
                "Edit ticket panel",
                "ticket_panel",
                description=(
                    "Edit the panel preview, button text, and ticket reasons."
                ),
            ),
        ],
    ),
    ModuleSpec(
        key="message_relay",
        label="Message Relay",
        emoji="📡",
        description=(
        "Manual cross-server message relay. Configure source and target "
        "servers with `/relay_setup`, then manage channels with relay commands."
    ),
        settings=[
            SettingSpec(
                "enabled",
                "Enabled",
                "toggle",
                default=False,
                description="Master switch for relaying messages.",
            ),
            SettingSpec(
                "relay_bots",
                "Relay bot messages",
                "toggle",
                default=False,
            ),
            SettingSpec(
                "filter",
                "Filtered words",
                "text",
             description="Comma-separated words to block from relays.",
            ),
        ],
    ),
    ModuleSpec(
        key="moderation",
        label="Moderation",
        emoji="🛡️",
        description="Moderation commands, logs, appeals, and punishment roles that persist across rejoining.",
        settings=[
            SettingSpec("enabled", "Logging enabled", "toggle", default=True,
                        description="Master switch for mod-log messages."),
            SettingSpec("log_channel", "Mod log channel", "channel"),
            SettingSpec(
                "appeal_channel",
                "Ban appeals channel",
                "channel",
                description="Staff-only channel where permanent-ban appeals submitted from DMs are sent. Configure this to receive in-app appeals.",
            ),
            SettingSpec("mod_role", "Moderator role", "role"),
            SettingSpec("head_mod_role", "Head moderator role", "role"),
            *[
                SettingSpec(
                    f"{PUNISHMENT_ROLE_PREFIX}{index}",
                    f"Punishment role {index}",
                    "role",
                    description=(
                        "Members who have this role keep it if they leave and rejoin. "
                        "Observer needs Manage Roles and must be above it. Remove the role "
                        "here or from the member to end the persistence."
                    ),
                )
                for index in range(1, MAX_PUNISHMENT_ROLES + 1)
            ],
            SettingSpec("embed_color", "Log embed color", "text",
                        description="Hex color, e.g. 96edf1",
                        default="96edf1"),
        ],
    ),
    ModuleSpec(
        key="mentions",
        label="Mention Protection",
        emoji="🔔",
        description=(
            "Prevent users from pinging protected members or roles. "
            "Configure protected and exempt roles below."
        ),
        settings=[
            SettingSpec(
                "enabled",
                "Enabled",
                "toggle",
                default=False,
                description="Enable mention protection.",
            ),
            SettingSpec(
                "blocked_role",
                "Protected role",
                "role",
                description=(
                "Members with this role cannot be pinged, and the role "
                "itself cannot be mentioned."
                ),
            ),
            SettingSpec(
                "whitelist_role",
                "Ping bypass role",
                "role",
                description=(
                    "Members with this role can ping protected members and roles."
                ),
            ),
            SettingSpec(
                "timeout_minutes",
                "Timeout duration (minutes)",
                "integer",
                default=60,
                description="Timeout applied after a mention-protection violation.",
            ),
            SettingSpec(
                "delete_warning_after",
                "Warning delete delay (seconds)",
                "integer",
                default=8,
                description="Set to 0 to leave the warning message visible.",
            ),
            SettingSpec(
                "mention_threshold",
                "Mention threshold",
                "integer",
                default=5,
                description="Mentions per user in 30 seconds before abuse handling.",
            ),
            SettingSpec(
                "announcement_channels",
                "Mention-exempt announcement channels",
                "text",
                description="Comma-separated channel IDs exempt from threshold and repeated-ping detection.",
            ),
        ],
    ),
    ModuleSpec(
        key="security",
        label="Anti-Scam and Security",
        emoji="🛡️",
        description="Scam detection, honeypot and join-burst protection, lockdown, and channel controls.",
        settings=[
            SettingSpec("enabled", "Enabled", "toggle", default=True,
                        description="Enable suspicious-account alerts and scam detection listeners."),
            SettingSpec("alert_channel", "Security alert channel", "channel"),
            SettingSpec("scam_bypass_role", "Scam detection bypass role", "role",
                        description="Members with this role are excluded from scam message detection."),
            SettingSpec("allow_advertising", "Allow advertising", "toggle", default=False,
                        description="Off: block Discord invites and common self-promotion. On: allow them everywhere, or only in the advertising channel below."),
            SettingSpec("advertising_channel", "Advertising channel", "channel",
                        description="When Allow advertising is on, allow advertising only here. Leave unset to allow it in all channels."),
            SettingSpec("scam_ban", "EXPERIMENTAL: Instant scam ban", "toggle", default=False,
                        description="EXPERIMENTAL. Do not enable unless you are certain this detection is suitable for your server. When enabled, members are banned automatically when a high-confidence scam is detected. False positives can permanently remove legitimate members."),
            SettingSpec("scam_permanent_mute", "Scam action: Permanent mute", "toggle", default=False,
                        description="On: assign the configured mute role for high-confidence scams. The role must deny Send Messages."),
            SettingSpec("scam_mute_role", "Scam permanent mute role", "role",
                        description="Role used for permanent scam mutes; configure it to deny Send Messages across the server."),
            SettingSpec("cross_server_scam_protection", "Act on confirmed scam bans from other servers", "toggle", default=False,
                        description="Opt in to check Observer's shared moderation history. When an account was automatically banned for a high-confidence scam elsewhere, restrict it when it posts here."),
            SettingSpec("cross_server_scam_ban", "Ban confirmed cross-server scammers", "toggle", default=False,
                        description="On: ban a confirmed scam account found in another server. Off: use the timeout below instead."),
            SettingSpec("cross_server_scam_timeout_minutes", "Cross-server scam timeout (minutes)", "integer", default=1440,
                        description="Timeout duration when confirmed cross-server scam bans are enabled but banning is off."),
            SettingSpec("cross_server_report_timeout", "Timeout on accepted reports from other servers", "toggle", default=False,
                        description="Opt in to timeout an account after staff have accepted reports against it in multiple other servers. Reports are never enough to issue a ban."),
            SettingSpec("cross_server_report_threshold", "Other servers required for report timeout", "integer", default=2,
                        description="Number of distinct other servers with staff-accepted reports required. Only accepted reports from the last 30 days count."),
            SettingSpec("cross_server_report_timeout_minutes", "Cross-server report timeout (minutes)", "integer", default=60,
                        description="Timeout duration after the accepted-report threshold is reached."),
            SettingSpec("honeypot_enabled", "Honeypot enabled", "toggle", default=False),
            SettingSpec("honeypot_channel", "Honeypot channel", "channel",
                        description="Dedicated trap channel. Warn members not to post here."),
            SettingSpec("honeypot_ban", "Honeypot action: Ban", "toggle", default=False,
                        description="On: ban honeypot posters. Off with permanent mute off: use the legacy 1-hour timeout."),
            SettingSpec("honeypot_permanent_mute", "Honeypot action: Permanent mute", "toggle", default=False,
                        description="On: assign the configured mute role with no expiry."),
            SettingSpec("honeypot_mute_role", "Honeypot permanent mute role", "role",
                        description="Role used for permanent honeypot mutes; configure it to deny Send Messages across the server."),
            SettingSpec("lockdown_enabled", "Lockdown enabled", "toggle", default=False),
            SettingSpec("new_account_days", "New-account age threshold (days)", "integer", default=7),
            SettingSpec("invite_use_threshold", "Invite-use alert threshold", "integer", default=2),
            SettingSpec("lockdown_auto_timeout", "Auto-timeout new accounts during lockdown", "toggle", default=False),
            SettingSpec("lockdown_new_account_timeout_minutes", "Lockdown new-account timeout (minutes)", "integer", default=30),
            SettingSpec("scam_alert_cooldown_seconds", "Scam alert cooldown (seconds)", "integer", default=60),
            SettingSpec("delete_scam_messages", "Delete flagged scam messages", "toggle", default=True,
                        description="Delete messages matching high-confidence link or image scam indicators. The bot needs Manage Messages."),
            SettingSpec("raid_enabled", "Automatic anti-raid", "toggle", default=False),
            SettingSpec("raid_join_threshold", "Joins to trigger raid hold", "integer", default=10),
            SettingSpec("raid_join_window_seconds", "Join window (seconds)", "integer", default=30),
            SettingSpec("raid_hold_seconds", "Raid hold duration (seconds)", "integer", default=300),
            SettingSpec("raid_timeout_minutes", "Raid timeout (minutes; 0 disables)", "integer", default=10),
            SettingSpec("raid_alert_channel", "Anti-raid alerts", "channel"),
            SettingSpec("raid_bypass_role", "Anti-raid trusted bypass role", "role"),
        ],
    ),
    ModuleSpec(
        key="tags",
        label="Tags",
        emoji="🏷️",
        description="Reusable plain-text messages for moderators and trusted staff.",
        settings=[
            SettingSpec(
                "enabled",
                "Enabled",
                "toggle",
                default=True,
                description="Enable reusable tag commands.",
            ),
            SettingSpec("trusted_role_1", "Trusted role 1", "role"),
            SettingSpec("trusted_role_2", "Trusted role 2", "role"),
            SettingSpec("trusted_role_3", "Trusted role 3", "role"),
            SettingSpec("trusted_role_4", "Trusted role 4", "role"),
            SettingSpec("trusted_role_5", "Trusted role 5", "role"),
        ],
    ),
    ModuleSpec(
        key="member_commands",
        label="Member Commands",
        emoji="👥",
        description="Member info commands.",
        settings=[
            SettingSpec("enabled", "Enabled", "toggle", default=False),
            SettingSpec("show_join_date", "Show join date", "toggle", default=True),
            SettingSpec("show_roles", "Show roles", "toggle", default=True),
        ],
    ),
    ModuleSpec(
        key="help",
        label="Help",
        emoji="❓",
        description="Custom help command.",
        settings=[
            SettingSpec("enabled", "Enabled", "toggle", default=False),
            SettingSpec("help_channel", "Help channel", "channel"),
            SettingSpec("dm_help", "DM help instead of channel", "toggle", default=False),
        ],
    ),
    ModuleSpec(
        key="leveling",
        label="Leveling",
        emoji="📈",
        description="XP, levels, and level-up messages.",
        settings=[
            SettingSpec("enabled", "XP earning", "toggle", default=True,
                        description="Master switch for earning XP."),
            SettingSpec("level_up_channel", "Level-up channel", "channel",
                        description="Where level-up messages are posted."),
            SettingSpec("level_up_message", "Level-up message", "text",
                        default="🎉 {user} just reached level {level}!",
                        description="Use {user} and {level}."),
            SettingSpec("xp_cooldown", "XP cooldown (seconds)", "integer", default=15,
                        description="Time before XP can be earned again."),
            SettingSpec("weekly_channel", "Weekly leaderboard channel", "channel",
                        description="Schedule the time via /weekly_config."),
            SettingSpec(
                "voice_rename_level",
                "Voice rename level",
                "integer",
                default=10,
                description="Level required to rename a temporary voice channel. Set to 0 to allow everyone.",
            ),
        ],
    ),
    ModuleSpec(
        key="weather",
        label="Weather",
        emoji="🌤️",
        description="Weather lookups.",
        settings=[
            SettingSpec("enabled", "Enabled", "toggle", default=False),
            SettingSpec("location", "Default location", "text",
                        description="City or coordinates."),
            SettingSpec("units", "Default units", "text",
                        description="metric or imperial",
                        default="metric"),
            SettingSpec("show_humidity", "Show humidity", "toggle", default=True),
        ],
    ),
    ModuleSpec(
        key="steam_free",
        label="Steam Free Games",
        emoji="🎮",
        description="Post verified Steam free-to-keep games and DLC promotions.",
        settings=[
            SettingSpec(
                "enabled",
                "Enable Steam free-game alerts",
                "toggle",
                default=False,
                description="Opt in to posting free-to-keep Steam games and DLC in this server.",
            ),
            SettingSpec(
                "channel",
                "Steam alerts channel",
                "channel",
                description="Text channel where new Steam promotions are posted.",
            ),
            SettingSpec(
                "country",
                "Steam country code",
                "text",
                default="si",
                description="Two-letter Steam region code used for local prices and store links (for example: si, de, us).",
            ),
        ],
    ),
    ModuleSpec(
        key="auto_responder",
        label="Auto Responders",
        emoji="💬",
        description="Create keyword-based automatic replies with optional variations.",
        settings=[],
    ),
    ModuleSpec(
        key="setup_ui",
        label="Setup Dashboard",
        emoji="⚙️",
        description="The in-Discord /setup command for configuring Observer.",
        settings=[
            SettingSpec("title", "Dashboard title", "text",
                        default="Bot Setup Dashboard",
                        description="Title shown at the top of this panel."),
            SettingSpec("admin_only", "Admin only", "toggle", default=True,
                        description="Require Manage Server to interact."),
        ],
    ),
]


def get_module(key: str) -> ModuleSpec | None:
    for module in MODULES:
        if module.key == key:
            return module
    return None


def is_message_quoter_role_setting(spec: SettingSpec) -> bool:
    """Return whether a setting is one of the Message Quoter role slots."""
    return (
        spec.kind == "role"
        and spec.key.startswith(MESSAGE_QUOTER_ROLE_PREFIX)
        and spec.key[len(MESSAGE_QUOTER_ROLE_PREFIX):].isdigit()
        and 1 <= int(spec.key[len(MESSAGE_QUOTER_ROLE_PREFIX):]) <= MAX_MESSAGE_QUOTER_ROLES
    )


def message_quoter_role_number(spec: SettingSpec) -> int:
    """Return the numeric slot for a Message Quoter role setting."""
    return int(spec.key[len(MESSAGE_QUOTER_ROLE_PREFIX):])


def get_message_quoter_role_specs() -> list[SettingSpec]:
    """Return the Message Quoter role settings in slot order."""
    module = get_module(MESSAGE_QUOTER_MODULE_KEY)

    if module is None:
        return []

    return sorted(
        (
            spec
            for spec in module.settings
            if is_message_quoter_role_setting(spec)
        ),
        key=message_quoter_role_number,
    )


def get_visible_message_quoter_role_specs(
    store: SetupConfigStore,
    guild: discord.Guild,
) -> list[SettingSpec]:
    """
    Show configured roles plus exactly one next empty role slot.

    Example:
        none configured -> role 1
        role 1 configured -> roles 1 and 2
        roles 1-3 configured -> roles 1-4
    """
    role_specs = get_message_quoter_role_specs()
    visible_specs: list[SettingSpec] = []

    for spec in role_specs:
        role_id = store.get(
            guild.id,
            MESSAGE_QUOTER_MODULE_KEY,
            spec.key,
            None,
        )
# balls y u reading this lol
        if role_id is not None:
            visible_specs.append(spec)
            continue

        # Show only the first empty slot after all previous slots.
        if not visible_specs:
            return [spec]

        previous_spec = role_specs[len(visible_specs) - 1]
        previous_role_id = store.get(
            guild.id,
            MESSAGE_QUOTER_MODULE_KEY,
            previous_spec.key,
            None,
        )

        if previous_role_id is not None:
            visible_specs.append(spec)

        return visible_specs

    return visible_specs


def is_punishment_role_setting(spec: SettingSpec) -> bool:
    """Return whether a setting is one of the Moderation punishment-role slots."""
    suffix = spec.key[len(PUNISHMENT_ROLE_PREFIX):] if spec.key.startswith(PUNISHMENT_ROLE_PREFIX) else ""
    return (
        spec.kind == "role"
        and suffix.isdigit()
        and 1 <= int(suffix) <= MAX_PUNISHMENT_ROLES
    )


def punishment_role_number(spec: SettingSpec) -> int:
    return int(spec.key[len(PUNISHMENT_ROLE_PREFIX):])


def get_punishment_role_specs() -> list[SettingSpec]:
    module = get_module(MODERATION_MODULE_KEY)
    if module is None:
        return []
    return sorted(
        (spec for spec in module.settings if is_punishment_role_setting(spec)),
        key=punishment_role_number,
    )


def get_visible_punishment_role_specs(
    store: SetupConfigStore,
    guild: discord.Guild,
) -> list[SettingSpec]:
    """Show configured punishment roles and one empty slot for adding another."""
    role_specs = get_punishment_role_specs()
    configured = [
        spec for spec in role_specs
        if store.get(guild.id, MODERATION_MODULE_KEY, spec.key, None) is not None
    ]
    configured_numbers = {punishment_role_number(spec) for spec in configured}
    next_number = next(
        (number for number in range(1, MAX_PUNISHMENT_ROLES + 1)
         if number not in configured_numbers),
        None,
    )
    visible = list(configured)
    if next_number is not None:
        visible.append(role_specs[next_number - 1])
    return sorted(visible, key=punishment_role_number)


def get_visible_sticky_role_specs(
    store: SetupConfigStore,
    guild: discord.Guild,
) -> list[SettingSpec]:
    """Show configured sticky roles and one empty slot, up to eight roles."""
    module = get_module(STICKY_ROLE_MODULE_KEY)
    if module is None:
        return []
    configured = {
        index for index, spec in enumerate(module.settings, start=1)
        if store.get(guild.id, STICKY_ROLE_MODULE_KEY, spec.key, None) is not None
    }
    next_number = next(
        (number for number in range(1, MAX_STICKY_ROLES + 1)
         if number not in configured),
        None,
    )
    return [
        spec for index, spec in enumerate(module.settings, start=1)
        if index in configured or index == next_number
    ]


# ============================================================ Value formatting helpers

def format_value(guild: discord.Guild, value) -> str:
    """Human-readable display of a stored setting value."""
    if value is None:
        return "Not set"
    if isinstance(value, bool):
        return "On" if value else "Off"
    if isinstance(value, int):
        return str(value)
    return str(value)


def setting_as_bool(value, default: bool = False) -> bool:
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off", ""}:
            return False
    if value is None:
        return default
    return bool(value)


def format_channel(guild: discord.Guild | None, channel_id) -> str:
    if channel_id is None:
        return "Not set"
    if guild is not None:
        channel = guild.get_channel(int(channel_id))
        if channel is not None:
            return channel.mention
    return f"<#{channel_id}>"


def format_role(guild: discord.Guild | None, role_id) -> str:
    if role_id is None:
        return "Not set"
    if guild is not None:
        role = guild.get_role(int(role_id))
        if role is not None:
            return role.mention
    return f"<@&{role_id}>"


def display_setting(guild: discord.Guild | None, spec: SettingSpec, value) -> str:
    """Format a setting value according to its kind."""
    if value is None:
        value = spec.default
    if spec.kind == "toggle":
        return "On" if bool(value) else "Off"
    if spec.kind == "channel":
        return format_channel(guild, value)
    if spec.kind == "role":
        return format_role(guild, value)
    if value is None:
        return "Not set"
    return str(value)


def get_setting_value(
    store: SetupConfigStore,
    guild: discord.Guild,
    module: ModuleSpec,
    spec: SettingSpec,
):
    value = store.get(guild.id, module.key, spec.key, None)
    if value is None and module.key == "report_msg" and spec.key == "ping_mod_role":
        value = store.get(guild.id, "moderation", "ping_mod_role", spec.default)
    if value is None and module.key == "security":
        legacy_anti_raid_keys = {
            "raid_enabled": "enabled",
            "raid_join_threshold": "join_threshold",
            "raid_join_window_seconds": "join_window_seconds",
            "raid_hold_seconds": "hold_seconds",
            "raid_timeout_minutes": "timeout_minutes",
            "raid_alert_channel": "alert_channel",
            "raid_bypass_role": "bypass_role",
            "honeypot_enabled": "honeypot_enabled",
            "honeypot_channel": "honeypot_channel",
            "honeypot_ban": "honeypot_ban",
        }
        legacy_key = legacy_anti_raid_keys.get(spec.key)
        if legacy_key is not None:
            value = store.get(guild.id, "anti_raid", legacy_key, None)
    return spec.default if value is None else value


# ============================================================ Embed builders

def build_main_embed(store: SetupConfigStore, guild: discord.Guild) -> discord.Embed:
    title = store.get(guild.id, "setup_ui", "title", default="Bot Setup Dashboard")
    embed = discord.Embed(
        title=str(title),
        description=(
            "Pick a feature from the dropdown below to configure it.\n"
            "Everything is saved automatically to the bot's database."
        ),
        color=EMBED_COLOR,
    )
    embed.set_footer(text=f"{guild.name} • Use the menu below")
    return embed


def setting_visible(guild_id: int, module_key: str, setting_key: str) -> bool:
    if (module_key, setting_key) in {
        ("bot", "error_channel"),
        ("tickets", "priority_role"),
    }:
        return guild_id == OBSERVER_SUPPORT_GUILD_ID
    return True


MODULE_SETTINGS_PER_PAGE = 12


def get_module_settings(
    store: SetupConfigStore,
    guild: discord.Guild,
    module: ModuleSpec,
) -> list[SettingSpec]:
    settings = module.settings
    if module.key == MESSAGE_QUOTER_MODULE_KEY:
        visible_roles = {
            spec.key
            for spec in get_visible_message_quoter_role_specs(store, guild)
        }
        settings = [
            spec for spec in settings
            if not is_message_quoter_role_setting(spec) or spec.key in visible_roles
        ]
    elif module.key == MODERATION_MODULE_KEY:
        visible_roles = {
            spec.key
            for spec in get_visible_punishment_role_specs(store, guild)
        }
        settings = [
            spec for spec in settings
            if not is_punishment_role_setting(spec) or spec.key in visible_roles
        ]
    elif module.key == STICKY_ROLE_MODULE_KEY:
        visible_roles = {
            spec.key
            for spec in get_visible_sticky_role_specs(store, guild)
        }
        settings = [spec for spec in settings if spec.key in visible_roles]
    return [
        spec for spec in settings
        if setting_visible(guild.id, module.key, spec.key)
    ]


def build_module_embed(
    store: SetupConfigStore,
    guild: discord.Guild,
    module: ModuleSpec,
    page: int = 0,
) -> discord.Embed:
    enabled_spec = next(
        (s for s in module.settings if s.key == "enabled"),
        None,
    )

    description = module.description

    if enabled_spec is not None:
        enabled = bool(
            store.get(
                guild.id,
                module.key,
                "enabled",
                default=enabled_spec.default,
            )
        )
        status = "🟢 Enabled" if enabled else "🔴 Disabled"
        description += f"\n\n**Status:** {status}"

    embed = discord.Embed(
        title=f"{module.emoji} {module.label}",
        description=description,
        color=EMBED_COLOR,
    )
    embed.set_footer(text="Click a button to edit • ◀ Back returns to the dashboard")

    settings = get_module_settings(store, guild, module)
    page_count = max(
        1,
        (len(settings) + MODULE_SETTINGS_PER_PAGE - 1) // MODULE_SETTINGS_PER_PAGE,
    )
    page = max(0, min(page, page_count - 1))
    start = page * MODULE_SETTINGS_PER_PAGE

    for spec in settings[start : start + MODULE_SETTINGS_PER_PAGE]:
        current = get_setting_value(store, guild, module, spec)

        embed.add_field(
            name=f"{spec.label}",
            value=f"`{display_setting(guild, spec, current)}`"
                  + (f"\n{spec.description}" if spec.description else ""),
            inline=False,
        )
    embed.set_footer(
        text=f"Settings page {page + 1}/{page_count} • Use the buttons to edit or navigate"
    )
    return embed


def build_select_embed(module: ModuleSpec, spec: SettingSpec) -> discord.Embed:
    kind_label = {
        "channel": "Pick a channel",
        "role": "Pick a role",
    }.get(spec.kind, spec.label)
    embed = discord.Embed(
        title=f"{module.emoji} {module.label} – {spec.label}",
        description=f"{kind_label} for **{spec.label}**.",
        color=EMBED_COLOR,
    )
    embed.set_footer(text="◀ Back cancels and returns to the module panel")
    return embed


def build_ticket_panel_preview(
    store: SetupConfigStore,
    guild: discord.Guild,
) -> discord.Embed:
    values = {
        key: store.get(guild.id, "tickets", key, default=default)
        for key, default in TICKET_PANEL_DEFAULTS.items()
    }
    reason_options = get_ticket_reason_options(store, guild.id)
    reasons = "\n".join(
        f"{index}. {reason}"
        for index, reason in enumerate(reason_options, start=1)
    )
    embed = discord.Embed(
        title=str(values["panel_title"]),
        description=str(values["panel_description"]),
        color=discord.Color.yellow(),
    )
    embed.add_field(
        name="Ticket reasons",
        value=reasons,
        inline=False,
    )
    embed.set_footer(text=str(values["panel_footer"]))
    return embed


def get_ticket_reason_options(
    store: SetupConfigStore,
    guild_id: int,
) -> list[str]:
    configured = store.get(
        guild_id,
        "tickets",
        "reason_options",
    )
    if isinstance(configured, list):
        options = [str(reason).strip() for reason in configured]
        options = [reason for reason in options if reason]
        return options[:MAX_TICKET_REASON_OPTIONS]

    legacy_options = [
        store.get(
            guild_id,
            "tickets",
            f"reason_{index}",
            default=default,
        )
        for index, default in enumerate(
            TICKET_PANEL_DEFAULTS["reason_options"],
            start=1,
        )
    ]
    return [str(reason) for reason in legacy_options if str(reason).strip()]


# ============================================================ Views

class AdminOnlyView(ErrorHandledView):
    """Base view that restricts interaction to Manage Server holders or bot owner."""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild is None:
            await interaction.response.send_message(
                "This can only be used inside a server.",
                ephemeral=True,
            )
            return False

        cog = getattr(self, "cog", None)
        if cog is not None and cog.has_setup_access(interaction):
            return True

        await interaction.response.send_message(
            "You need the **Manage Server** permission or a configured staff/tester role to configure the bot.",
            ephemeral=True,
        )
        return False


class MainView(AdminOnlyView):
    """The dashboard root, paginated to Discord's 25-option select limit."""

    def __init__(self, cog: SetupUICog, page: int = 0):
        super().__init__(timeout=600)
        self.cog = cog
        self.page = max(0, min(page, self.page_count - 1))
        self.add_item(self._build_select())
        if self.page_count > 1:
            previous = discord.ui.Button(
                label="Previous",
                style=discord.ButtonStyle.secondary,
                disabled=self.page == 0,
            )
            previous.callback = self._previous_page
            next_button = discord.ui.Button(
                label="Next",
                style=discord.ButtonStyle.secondary,
                disabled=self.page == self.page_count - 1,
            )
            next_button.callback = self._next_page
            self.add_item(previous)
            self.add_item(next_button)

    @property
    def page_count(self) -> int:
        return max(1, (len(MODULES) + 24) // 25)

    def _build_select(self) -> discord.ui.Select:
        start = self.page * 25
        options = [
            discord.SelectOption(
                label=module.label,
                description=module.description[:100],
                emoji=module.emoji or None,  # Convert empty string to None
                value=module.key,
            )
            for module in MODULES[start:start + 25]
        ]
        select = discord.ui.Select(
            placeholder="Select a feature to configure…",
            min_values=1,
            max_values=1,
            options=options,
        )
        select.callback = self._on_select
        return select

    async def _change_page(
        self,
        interaction: discord.Interaction,
        page: int,
    ) -> None:
        await interaction.response.edit_message(
            embed=build_main_embed(self.cog.store, interaction.guild),
            view=MainView(self.cog, page),
        )

    async def _previous_page(self, interaction: discord.Interaction) -> None:
        await self._change_page(interaction, self.page - 1)

    async def _next_page(self, interaction: discord.Interaction) -> None:
        await self._change_page(interaction, self.page + 1)

    async def _on_select(self, interaction: discord.Interaction) -> None:
        try:
            module_key = interaction.data["values"][0]
            module = get_module(module_key)
            if module is None:
                await interaction.response.send_message(
                    "Unknown feature.", ephemeral=True
                )
                return
            embed = build_module_embed(self.cog.store, interaction.guild, module)
            view = ModuleView(self.cog, module_key, interaction.guild)
            await interaction.response.edit_message(embed=embed, view=view)
        except Exception as e:  # noqa: BLE001 - UI boundary must report a user-facing error
            await handle_interaction_error(interaction, e, source="setup_ui")


class TicketPanelTextModal(ErrorHandledModal):
    def __init__(self, parent: TicketPanelEditorView):
        super().__init__(title="Edit ticket panel text")
        self.parent_view = parent
        self.title_input = discord.ui.TextInput(
            label="Panel title",
            default=str(parent.get_value("panel_title")),
            max_length=256,
            required=True,
        )
        self.description_input = discord.ui.TextInput(
            label="Panel description",
            default=str(parent.get_value("panel_description")),
            style=discord.TextStyle.paragraph,
            max_length=4000,
            required=True,
        )
        self.footer_input = discord.ui.TextInput(
            label="Panel footer",
            default=str(parent.get_value("panel_footer")),
            max_length=2048,
            required=True,
        )
        for item in (
            self.title_input,
            self.description_input,
            self.footer_input,
        ):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        for key, item in (
            ("panel_title", self.title_input),
            ("panel_description", self.description_input),
            ("panel_footer", self.footer_input),
        ):
            self.parent_view.set_value(key, str(item.value).strip())
        await self.parent_view.refresh(interaction)


class TicketReasonEditModal(ErrorHandledModal):
    def __init__(
        self,
        parent: TicketPanelEditorView,
        index: int,
    ):
        super().__init__(title=f"Edit ticket reason {index + 1}")
        self.parent_view = parent
        self.index = index
        self.reason_input = discord.ui.TextInput(
            label="Preset reason",
            default=parent.reason_options[index],
            max_length=100,
            required=False,
        )
        self.add_item(self.reason_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        reason = str(self.reason_input.value).strip()
        if reason:
            self.parent_view.reason_options[self.index] = reason
        else:
            self.parent_view.reason_options.pop(self.index)
        self.parent_view.save_reasons()
        await self.parent_view.refresh(interaction)


class TicketReasonAddModal(ErrorHandledModal):
    def __init__(self, parent: TicketPanelEditorView):
        super().__init__(title="Add ticket reason")
        self.parent_view = parent
        self.reason_input = discord.ui.TextInput(
            label="New preset reason",
            placeholder="Enter a reason users can select...",
            max_length=100,
            required=True,
        )
        self.add_item(self.reason_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        reason = str(self.reason_input.value).strip()
        self.parent_view.reason_options.append(reason)
        self.parent_view.save_reasons()
        await self.parent_view.refresh(interaction)


class TicketReasonEditorSelect(discord.ui.Select):
    def __init__(self, parent: TicketPanelEditorView):
        options = [
            discord.SelectOption(
                label=f"{index + 1}. {reason}"[:100],
                value=str(index),
            )
            for index, reason in enumerate(parent.reason_options)
        ]
        super().__init__(
            placeholder="Choose a preset reason to edit",
            min_values=1,
            max_values=1,
            options=options,
        )
        self.parent_view = parent

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            TicketReasonEditModal(
                self.parent_view,
                int(self.values[0]),
            )
        )


class TicketPanelEditorView(AdminOnlyView):
    def __init__(
        self,
        cog: SetupUICog,
        guild: discord.Guild,
    ):
        super().__init__(timeout=600)
        self.cog = cog
        self.guild = guild
        self.reason_options = get_ticket_reason_options(
            cog.store,
            guild.id,
        )

        text_button = discord.ui.Button(
            label="Edit panel text",
            style=discord.ButtonStyle.primary,
        )
        text_button.callback = self._edit_text
        self.add_item(text_button)

        if self.reason_options:
            self.add_item(TicketReasonEditorSelect(self))

        add_button = discord.ui.Button(
            label="Add ticket reason",
            style=discord.ButtonStyle.success,
        )
        add_button.callback = self._add_reason
        self.add_item(add_button)

        back_button = discord.ui.Button(
            label="Back",
            style=discord.ButtonStyle.secondary,
        )
        back_button.callback = self._back
        self.add_item(back_button)

    def get_value(self, key: str):
        return self.cog.store.get(
            self.guild.id,
            "tickets",
            key,
            default=TICKET_PANEL_DEFAULTS[key],
        )

    def set_value(self, key: str, value: str) -> None:
        self.cog.store.set(self.guild.id, "tickets", key, value)

    def save_reasons(self) -> None:
        self.cog.store.set(
            self.guild.id,
            "tickets",
            "reason_options",
            self.reason_options,
        )

    async def _edit_text(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(TicketPanelTextModal(self))

    async def _add_reason(self, interaction: discord.Interaction) -> None:
        if len(self.reason_options) >= MAX_TICKET_REASON_OPTIONS:
            await interaction.response.send_message(
                "Discord supports up to 24 preset reasons plus Other.",
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(TicketReasonAddModal(self))

    async def refresh(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(
            embed=build_ticket_panel_preview(self.cog.store, self.guild),
            view=self,
        )

    async def _back(self, interaction: discord.Interaction) -> None:
        module = get_module("tickets")
        await interaction.response.edit_message(
            embed=build_module_embed(self.cog.store, self.guild, module),
            view=ModuleView(self.cog, "tickets", self.guild),
        )


class ModuleView(AdminOnlyView):
    """Paginated module settings so larger feature panels stay manageable."""

    def __init__(
        self,
        cog: SetupUICog,
        module_key: str,
        guild: discord.Guild,
        page: int = 0,
    ):
        super().__init__(timeout=600)
        self.cog = cog
        self.module_key = module_key
        self.guild = guild
        module = get_module(module_key)
        if module is None:
            return
        settings = get_module_settings(cog.store, guild, module)
        self.page_count = max(
            1,
            (len(settings) + MODULE_SETTINGS_PER_PAGE - 1)
            // MODULE_SETTINGS_PER_PAGE,
        )
        self.page = max(0, min(page, self.page_count - 1))

        start = self.page * MODULE_SETTINGS_PER_PAGE
        for spec in settings[start : start + MODULE_SETTINGS_PER_PAGE]:
            self.add_item(self._make_button(module, spec))

        if module_key == "auto_responder":
            manage = discord.ui.Button(
                label="Manage auto responses",
                style=discord.ButtonStyle.primary,
            )
            async def open_auto_responses(interaction: discord.Interaction) -> None:
                responder = self.cog.bot.get_cog("AutoResponder")
                if responder is None:
                    await interaction.response.send_message(
                        "Auto responders are not available right now.", ephemeral=True
                    )
                    return
                await responder.show_panel(interaction)
            manage.callback = open_auto_responses
            self.add_item(manage)

        if self.page_count > 1:
            previous = discord.ui.Button(
                label="Previous",
                style=discord.ButtonStyle.secondary,
                disabled=self.page == 0,
            )
            previous.callback = lambda interaction: self._change_page(
                interaction, self.page - 1
            )
            next_button = discord.ui.Button(
                label="Next",
                style=discord.ButtonStyle.secondary,
                disabled=self.page >= self.page_count - 1,
            )
            next_button.callback = lambda interaction: self._change_page(
                interaction, self.page + 1
            )
            self.add_item(previous)
            self.add_item(next_button)

        back = discord.ui.Button(label="◀ Back to dashboard", style=discord.ButtonStyle.secondary)
        back.callback = self._on_back
        self.add_item(back)

    def _make_button(self, module: ModuleSpec, spec: SettingSpec) -> discord.ui.Button:
        current = get_setting_value(
            self.cog.store, self.guild, module, spec
        )
        value_text = display_setting(self.guild, spec, current)
        label = f"{spec.label}: {value_text}"[:80]

        if spec.kind == "toggle":
            style = discord.ButtonStyle.success if setting_as_bool(current, bool(spec.default)) else discord.ButtonStyle.danger
        else:
            style = discord.ButtonStyle.primary

        button = discord.ui.Button(
            label=label,
            style=style,
            custom_id=f"setup_{module.key}_{spec.key}",
        )
        button.callback = self._make_callback(module, spec)
        return button

    async def _change_page(
        self,
        interaction: discord.Interaction,
        page: int,
    ) -> None:
        module = get_module(self.module_key)
        await interaction.response.edit_message(
            embed=build_module_embed(self.cog.store, self.guild, module, page),
            view=ModuleView(self.cog, self.module_key, self.guild, page),
        )

    def _make_callback(self, module: ModuleSpec, spec: SettingSpec) -> Callable:
        cog = self.cog
        module_key = self.module_key

        async def callback(interaction: discord.Interaction) -> None:
            try:
                guild = interaction.guild
                if not setting_visible(guild.id, module_key, spec.key):
                    await interaction.response.send_message("This setting is only available in Observer Support.", ephemeral=True)
                    return
                if spec.kind == "toggle":
                    current = get_setting_value(
                        cog.store, guild, module, spec
                    )
                    new_val = not setting_as_bool(current, bool(spec.default))
                    cog.store.set(guild.id, module_key, spec.key, new_val)
                    exclusive_pairs = {
                        "honeypot_ban": "honeypot_permanent_mute",
                        "honeypot_permanent_mute": "honeypot_ban",
                        "scam_ban": "scam_permanent_mute",
                        "scam_permanent_mute": "scam_ban",
                    }
                    paired_key = exclusive_pairs.get(spec.key)
                    if new_val and paired_key:
                        cog.store.set(guild.id, module_key, paired_key, False)
                    await self._refresh(interaction)
                    await interaction.followup.send(
                        f"✅ {spec.label} is now {'On' if new_val else 'Off'}.",
                        ephemeral=True,
                    )
                elif spec.kind in ("text", "integer"):
                    modal = TextModal(cog, module_key, spec, guild, page=self.page)
                    await interaction.response.send_modal(modal)
                elif spec.kind == "ticket_panel":
                    embed = build_ticket_panel_preview(cog.store, guild)
                    view = TicketPanelEditorView(cog, guild)
                    await interaction.response.edit_message(
                        embed=embed,
                        view=view,
                    )
                elif spec.kind == "channel":
                    embed = build_select_embed(module, spec)
                    view = ChannelSelectView(
                        cog, module_key, spec.key, guild, page=self.page
                    )
                    await interaction.response.edit_message(embed=embed, view=view)
                elif spec.kind == "role":
                    embed = build_select_embed(module, spec)
                    view = RoleSelectView(
                        cog, module_key, spec.key, guild, page=self.page
                    )
                    await interaction.response.edit_message(embed=embed, view=view)
            except Exception as e:  # noqa: BLE001 - UI boundary must report a user-facing error
                await handle_interaction_error(interaction, e, source="setup_ui")

        return callback

    async def _on_back(self, interaction: discord.Interaction) -> None:
        try:
            embed = build_main_embed(self.cog.store, interaction.guild)
            view = MainView(self.cog)
            await interaction.response.edit_message(embed=embed, view=view)
        except Exception as e:  # noqa: BLE001 - UI boundary must report a user-facing error
            await handle_interaction_error(interaction, e, source="setup_ui")

    async def _refresh(self, interaction: discord.Interaction) -> None:
        try:
            module = get_module(self.module_key)
            embed = build_module_embed(
                self.cog.store, interaction.guild, module, self.page
            )
            view = ModuleView(
                self.cog, self.module_key, interaction.guild, self.page
            )
            await interaction.response.edit_message(embed=embed, view=view)
        except Exception as e:  # noqa: BLE001 - UI boundary must report a user-facing error
            await handle_interaction_error(interaction, e, source="setup_ui")


class _BackToModuleButton(discord.ui.Button):
    def __init__(self, parent: ChannelSelectView | RoleSelectView):
        super().__init__(label="◀ Back", style=discord.ButtonStyle.secondary)
        self._setup_view = parent

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            cog = self._setup_view.cog
            module_key = self._setup_view.module_key
            page = self._setup_view.page
            module = get_module(module_key)
            embed = build_module_embed(cog.store, interaction.guild, module, page)
            view = ModuleView(cog, module_key, interaction.guild, page)
            await interaction.response.edit_message(embed=embed, view=view)
        except discord.NotFound:
            return
        except Exception as e:  # noqa: BLE001 - UI boundary must report a user-facing error
            await handle_interaction_error(interaction, e, source="setup_ui")


class ChannelSelectView(AdminOnlyView):
    def __init__(
        self,
        cog: SetupUICog,
        module_key: str,
        setting_key: str,
        guild: discord.Guild,
        page: int = 0,
    ):
        super().__init__(timeout=600)
        self.cog = cog
        self.module_key = module_key
        self.setting_key = setting_key
        self.guild = guild
        self.page = page

        select = discord.ui.ChannelSelect(
            placeholder="Select a channel…",
            min_values=1,
            max_values=1,
            channel_types=[discord.ChannelType.text]
            if (module_key, setting_key) in {
                ("bot", "error_channel"),
                ("moderation", "appeal_channel"),
                ("security", "advertising_channel"),
            }
            else None,
        )
        select.callback = self._on_select
        self.add_item(select)
        clear = discord.ui.Button(label="Clear", style=discord.ButtonStyle.danger)
        clear.callback = self._clear
        self.add_item(clear)
        self.add_item(_BackToModuleButton(self))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not await super().interaction_check(interaction):
            return False
        if not setting_visible(interaction.guild_id, self.module_key, self.setting_key):
            await interaction.response.send_message("This setting is only available in Observer Support.", ephemeral=True)
            return False
        return True

    async def _clear(self, interaction: discord.Interaction) -> None:
        self.cog.store.delete(interaction.guild.id, self.module_key, self.setting_key)
        module = get_module(self.module_key)
        await interaction.response.edit_message(
            embed=build_module_embed(
                self.cog.store, interaction.guild, module, self.page
            ),
            view=ModuleView(
                self.cog, self.module_key, interaction.guild, self.page
            ),
        )
        await interaction.followup.send("✅ Setting cleared.", ephemeral=True)

    async def _on_select(self, interaction: discord.Interaction) -> None:
        try:
            await interaction.response.defer()
            channel_id = interaction.data["values"][0]
            channel = await interaction.guild.fetch_channel(int(channel_id))
            if (self.module_key, self.setting_key) in {
                ("bot", "error_channel"),
                ("moderation", "appeal_channel"),
            }:
                permissions = channel.permissions_for(interaction.guild.me)
                can_send = (
                    permissions.view_channel
                    and permissions.send_messages
                    and permissions.embed_links
                )
                if self.module_key == "moderation":
                    can_send = can_send and permissions.attach_files
                if not isinstance(channel, discord.TextChannel) or not can_send:
                    await interaction.followup.send(
                        "Choose a text channel where I can view and send messages, embed links"
                        + (", and attach files." if self.module_key == "moderation" else "."),
                        ephemeral=True,
                    )
                    return
            self.cog.store.set(
                interaction.guild.id, self.module_key, self.setting_key, channel.id
            )
            module = get_module(self.module_key)
            embed = build_module_embed(
                self.cog.store, interaction.guild, module, self.page
            )
            view = ModuleView(
                self.cog, self.module_key, interaction.guild, self.page
            )
            await interaction.edit_original_response(embed=embed, view=view)
            await interaction.followup.send(
                f"✅ Set to {channel.mention}.", ephemeral=True
            )
        except discord.NotFound:
            await interaction.followup.send("That channel is no longer available. Choose another channel.", ephemeral=True)
        except Exception as e:  # noqa: BLE001 - UI boundary must report a user-facing error
            await handle_interaction_error(interaction, e, source="setup_ui")


class RoleSelectView(AdminOnlyView):
    def __init__(
        self,
        cog: SetupUICog,
        module_key: str,
        setting_key: str,
        guild: discord.Guild,
        page: int = 0,
    ):
        super().__init__(timeout=600)
        self.cog = cog
        self.module_key = module_key
        self.setting_key = setting_key
        self.guild = guild
        self.page = page

        select = discord.ui.RoleSelect(
            placeholder="Select a role…",
            min_values=1,
            max_values=1,
        )
        select.callback = self._on_select
        self.add_item(select)
        clear = discord.ui.Button(label="Clear", style=discord.ButtonStyle.danger)
        clear.callback = self._clear
        self.add_item(clear)
        self.add_item(_BackToModuleButton(self))

    async def _clear(self, interaction: discord.Interaction) -> None:
        self.cog.store.delete(interaction.guild.id, self.module_key, self.setting_key)
        module = get_module(self.module_key)
        await interaction.response.edit_message(
            embed=build_module_embed(
                self.cog.store, interaction.guild, module, self.page
            ),
            view=ModuleView(
                self.cog, self.module_key, interaction.guild, self.page
            ),
        )
        await interaction.followup.send("✅ Setting cleared.", ephemeral=True)

    async def _on_select(self, interaction: discord.Interaction) -> None:
        try:
            role_id = interaction.data["values"][0]
            role = interaction.guild.get_role(int(role_id))
            if role is None:
                await interaction.response.send_message(
                    "That role could not be found.",
                    ephemeral=True,
                )
                return
            self.cog.store.set(
                interaction.guild.id, self.module_key, self.setting_key, role.id
            )
            module = get_module(self.module_key)
            embed = build_module_embed(
                self.cog.store, interaction.guild, module, self.page
            )
            view = ModuleView(
                self.cog, self.module_key, interaction.guild, self.page
            )
            await interaction.response.edit_message(embed=embed, view=view)
            await interaction.followup.send(
                f"✅ Set to {role.mention}.", ephemeral=True
            )
        except Exception as e:  # noqa: BLE001 - UI boundary must report a user-facing error
            await handle_interaction_error(interaction, e, source="setup_ui")


class TextModal(ErrorHandledModal):
    """Modal for `text` and `integer` settings."""

    def __init__(
        self,
        cog: SetupUICog,
        module_key: str,
        spec: SettingSpec,
        guild: discord.Guild,
        page: int = 0,
    ):
        title = f"{spec.label}"[:45]
        super().__init__(title=title)
        self.cog = cog
        self.module_key = module_key
        self.spec = spec
        self.guild = guild
        self.page = page

        current = cog.store.get(guild.id, module_key, spec.key, spec.default)
        placeholder = "Enter a value…" if spec.kind == "text" else "Enter a number…"
        self.input = discord.ui.TextInput(
            label=spec.label[:45],
            placeholder=placeholder,
            default=str(current) if current is not None else None,
            required=False,
            max_length=4000,
        )
        self.add_item(self.input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            raw = self.input.value.strip()
            guild = interaction.guild

            if self.spec.kind == "integer":
                if raw == "":
                    value = None
                else:
                    try:
                        value = int(raw)
                    except ValueError:
                        await interaction.response.send_message(
                            "❌ Please enter a whole number.", ephemeral=True
                        )
                        return
            else:
                value = raw if raw != "" else None
# nick-grrr 
            self.cog.store.set(guild.id, self.module_key, self.spec.key, value)

            module = get_module(self.module_key)
            embed = build_module_embed(
                self.cog.store, guild, module, self.page
            )
            view = ModuleView(
                self.cog, self.module_key, guild, self.page
            )
            await interaction.response.edit_message(embed=embed, view=view)
            await interaction.followup.send(
                f"✅ {self.spec.label} updated.", ephemeral=True
            )
        except Exception as e:  # noqa: BLE001 - UI boundary must report a user-facing error
            await handle_interaction_error(interaction, e, source="setup_ui")


# ============================================================ Cog

class SetupUICog(ObserverCog):
    """Posts the interactive setup dashboard via /setup."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.store = SetupConfigStore(DB_PATH)

    @app_commands.command(
        name="setup",
        description="Open the interactive bot setup dashboard.",
    )
    @app_commands.guild_only()
    async def setup_dashboard(self, interaction: discord.Interaction) -> None:
        if not self.has_setup_access(interaction):
            await interaction.response.send_message(
                "You need the **Manage Server** permission or a configured staff/tester role to use /setup.",
                ephemeral=True,
            )
            return
        embed = build_main_embed(self.store, interaction.guild)
        view = MainView(self)
        await interaction.response.send_message(embed=embed, view=view)

    def has_setup_access(self, interaction: discord.Interaction) -> bool:
        if interaction.guild is None or interaction.user is None:
            return False
        if is_bot_owner(interaction.user):
            return True
        restricted = getattr(self.bot.user, "id", None) == RESTRICTED_BOT_ID
        if not restricted:
            return getattr(interaction.user.guild_permissions, "manage_guild", False)
        restricted_access = self.store.get(
            interaction.guild.id, "bot", "restricted_access", default=True
        )
        if isinstance(restricted_access, str):
            restricted_access = restricted_access.strip().lower() not in {
                "false", "0", "no", "off", ""
            }
        if not restricted_access:
            return getattr(interaction.user.guild_permissions, "manage_guild", False)
        role_ids = set()
        for key in ("staff_role", "tester_role"):
            value = self.store.get(interaction.guild.id, "bot", key)
            try:
                if isinstance(value, str):
                    value = value.strip().removeprefix("<@&").removesuffix(">")
                role_ids.add(int(value))
            except (TypeError, ValueError):
                continue
        return any(role.id in role_ids for role in getattr(interaction.user, "roles", []))

    @setup_dashboard.error
    async def setup_dashboard_error(
        self, interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        await handle_interaction_error(interaction, error)



async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(SetupUICog(bot))

