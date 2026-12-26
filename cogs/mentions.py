from __future__ import annotations

from datetime import timedelta

import discord
from discord.ext import commands

from cogs.setup_ui import DB_PATH, SetupConfigStore
from database import ModerationActionStore, ModerationCaseStore
from error_handling import ObserverCog
from moderation_notifications import dm_moderation_action

MODULE_KEY = "mentions"
NO_MENTIONS = discord.AllowedMentions.none()

DEFAULT_TIMEOUT_MINUTES = 60
DEFAULT_WARNING_DELETE_DELAY = 8
MAX_TIMEOUT_MINUTES = 40320


class Mentions(ObserverCog):
    """
    Mention-protection moderation system.

    Dashboard settings:
    - mentions.enabled
    - mentions.blocked_role
    - mentions.whitelist_role (sender bypass role)
    - mentions.timeout_minutes
    - mentions.delete_warning_after
    """

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.store = SetupConfigStore(DB_PATH)
        self.cases = ModerationCaseStore(DB_PATH)
        self.actions = ModerationActionStore(DB_PATH)

    # ============================================================ Setup config

    def _get(self, guild_id: int, key: str, default=None):
        return self.store.get(guild_id, MODULE_KEY, key, default)

    def _is_enabled(self, guild_id: int) -> bool:
        return bool(self._get(guild_id, "enabled", default=False))

    def _get_role_id(
        self,
        guild_id: int,
        key: str,
    ) -> int | None:
        value = self._get(guild_id, key)

        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    def _get_timeout_minutes(self, guild_id: int) -> int:
        value = self._get(
            guild_id,
            "timeout_minutes",
            default=DEFAULT_TIMEOUT_MINUTES,
        )

        try:
            return max(
                0,
                min(MAX_TIMEOUT_MINUTES, int(value)),
            )
        except (TypeError, ValueError):
            return DEFAULT_TIMEOUT_MINUTES

    def _get_warning_delete_delay(
        self,
        guild_id: int,
    ) -> float | None:
        value = self._get(
            guild_id,
            "delete_warning_after",
            default=DEFAULT_WARNING_DELETE_DELAY,
        )

        try:
            seconds = int(value)
        except (TypeError, ValueError):
            seconds = DEFAULT_WARNING_DELETE_DELAY

        return float(seconds) if seconds > 0 else None

    # ============================================================ Violation checks

    @staticmethod
    def _has_role(
        member: discord.Member,
        role_id: int,
    ) -> bool:
        return any(role.id == role_id for role in member.roles)

    def _get_violation_reason(
        self,
        message: discord.Message,
        blocked_role_id: int,
        bypass_role_id: int | None,
    ) -> str | None:
        """Return a reason when a protected mention is found."""
        author = message.author
        can_ping_protected = self._has_role(author, blocked_role_id) or (
            bypass_role_id is not None
            and self._has_role(author, bypass_role_id)
        )

        if can_ping_protected:
            return None

        # Discord includes the replied-to author in ``message.mentions`` when
        # a reply pings its author. That notification is not a direct ping by
        # the sender, so exempt it unless the sender also wrote an explicit
        # user mention in the reply content.
        reference = getattr(message, "reference", None)
        referenced_message = (
            reference.resolved
            if reference is not None
            else None
        )
        replied_author = getattr(referenced_message, "author", None)
        replied_user_id = getattr(replied_author, "id", None)

        for mentioned_member in message.mentions:
            if not self._has_role(mentioned_member, blocked_role_id):
                continue

            mentioned_id = getattr(mentioned_member, "id", None)
            if (
                mentioned_id is not None
                and mentioned_id == replied_user_id
                and f"<@{mentioned_member.id}>" not in message.content
                and f"<@!{mentioned_member.id}>" not in message.content
            ):
                continue

            if (
                bypass_role_id is not None
                and self._has_role(mentioned_member, bypass_role_id)
            ):
                continue

            return (
                "pinging protected member "
                f"{mentioned_member.mention}"
            )

        for mentioned_role in message.role_mentions:
            if mentioned_role.id == blocked_role_id:
                return (
                    "pinging protected role "
                    f"{mentioned_role.name}"
                )

        return None

    # ============================================================ Listener

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot:
            return

        guild = message.guild

        if not self._is_enabled(guild.id):
            return

        blocked_role_id = self._get_role_id(guild.id, "blocked_role")

        if blocked_role_id is None:
            return

        bypass_role_id = self._get_role_id(
            guild.id,
            "whitelist_role",
        )

        violation_reason = self._get_violation_reason(
            message,
            blocked_role_id,
            bypass_role_id,
        )

        if violation_reason is None:
            return

        member = message.author

        message_deleted = False
        try:
            await message.delete()
            message_deleted = True
        except discord.Forbidden:
            print(
                "[mentions] Could not delete a protected-mention "
                "violation: missing Manage Messages."
            )
        except discord.HTTPException as error:
            print(f"[mentions] Could not delete message: {error}")

        timeout_succeeded = False
        timeout_minutes = self._get_timeout_minutes(guild.id)

        if (
            timeout_minutes > 0
            and isinstance(member, discord.Member)
        ):
            try:
                await member.timeout(
                    timedelta(minutes=timeout_minutes),
                    reason=(
                        "Mention protection violation: "
                        f"{violation_reason}"
                    ),
                )
                timeout_succeeded = True
            except discord.Forbidden:
                print(
                    "[mentions] Could not timeout "
                    f"{member} ({member.id}): missing permission or "
                    "role hierarchy prevents it."
                )
            except discord.HTTPException as error:
                print(
                    "[mentions] Discord rejected timeout for "
                    f"{member} ({member.id}): {error}"
                )

        if timeout_succeeded or message_deleted:
            reason = f"Mention protection violation: {violation_reason}"
            expiry = (
                (discord.utils.utcnow() + timedelta(minutes=timeout_minutes)).isoformat()
                if timeout_succeeded
                else None
            )
            action_type = "timeout" if timeout_succeeded else "mention_protection"
            action_id = self.actions.create(
                guild.id,
                action_type,
                member.id,
                self.bot.user.id,
                status="active" if timeout_succeeded else "resolved",
            )
            self.cases.create_case(
                guild.id,
                action_type,
                member.id,
                self.bot.user.id if self.bot.user else None,
                reason,
                status="active" if timeout_succeeded else "resolved",
                action_id=action_id,
                expires_at=expiry,
            )

        if timeout_succeeded:
            await dm_moderation_action(
                member,
                guild,
                f"Timeout for {timeout_minutes} minute(s)"
                + (" and message removed" if message_deleted else ""),
                f"Mention protection violation: {violation_reason}",
            )
            warning = (
                f"{member.mention}, your message was removed and you "
                f"were timed out for {timeout_minutes} minute(s) because "
                "you pinged a protected member or role."
            )
        elif timeout_minutes == 0:
            if message_deleted:
                await dm_moderation_action(
                    member,
                    guild,
                    "Message removed",
                    f"Mention protection violation: {violation_reason}",
                )
            warning = (
                f"{member.mention}, your message was removed because "
                "you pinged a protected member or role."
            )
        else:
            if message_deleted:
                await dm_moderation_action(
                    member,
                    guild,
                    "Message removed",
                    f"Mention protection violation: {violation_reason}",
                )
            warning = (
                f"{member.mention}, your message was removed because "
                "you pinged a protected member or role. I could not "
                "apply the configured timeout."
            )

        try:
            await message.channel.send(
                warning,
                delete_after=self._get_warning_delete_delay(guild.id),
                allowed_mentions=NO_MENTIONS,
            )
        except (discord.Forbidden, discord.HTTPException):
            pass


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Mentions(bot))
