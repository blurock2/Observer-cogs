from __future__ import annotations

from io import BytesIO
import logging

import discord
from discord.ext import commands
from PIL import Image, UnidentifiedImageError

from cogs.setup_ui import DB_PATH, SetupConfigStore


logger = logging.getLogger("observer.welcomer")
DEFAULT_EMBED_COLOR = 0x96EDF1
MAX_BANNER_BYTES = 8 * 1024 * 1024


def ordinal(number: int) -> str:
    tail = number % 100
    suffix = "th" if 11 <= tail <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{suffix}"


def dominant_banner_color(data: bytes) -> int | None:
    """Return the most common opaque color sampled across an image/GIF."""
    try:
        with Image.open(BytesIO(data)) as image:
            frame_count = getattr(image, "n_frames", 1)
            frame_indexes = sorted({round(index * (frame_count - 1) / min(frame_count, 12)) for index in range(min(frame_count, 12))})
            counts: dict[tuple[int, int, int], int] = {}
            for frame_index in frame_indexes:
                image.seek(frame_index)
                frame = image.convert("RGBA")
                frame.thumbnail((64, 64))
                for red, green, blue, alpha in frame.getdata():
                    if alpha < 32:
                        continue
                    color = (red // 16 * 16, green // 16 * 16, blue // 16 * 16)
                    counts[color] = counts.get(color, 0) + 1
            if not counts:
                return None
            red, green, blue = max(counts.items(), key=lambda item: item[1])[0]
            return (red << 16) | (green << 8) | blue
    except (OSError, ValueError, UnidentifiedImageError):
        return None


class Welcomer(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.store = SetupConfigStore(DB_PATH)

    async def _member_color(self, member: discord.Member) -> int:
        user = member
        try:
            user = await self.bot.fetch_user(member.id)
        except discord.HTTPException:
            pass

        banner = getattr(user, "banner", None)
        if banner is not None:
            try:
                data = await banner.read()
                if len(data) <= MAX_BANNER_BYTES:
                    color = dominant_banner_color(data)
                    if color is not None:
                        return color
            except (discord.HTTPException, OSError):
                logger.debug("Could not read banner for member %s", member.id, exc_info=True)

        accent_color = getattr(user, "accent_color", None)
        return accent_color.value if accent_color is not None else DEFAULT_EMBED_COLOR

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        guild = member.guild
        if not self.store.is_enabled(guild.id, "welcomer"):
            return

        channel_id = self.store.get(guild.id, "welcomer", "channel")
        channel = guild.get_channel(int(channel_id)) if channel_id else guild.system_channel
        if channel is None or not hasattr(channel, "send"):
            logger.info("No usable welcome channel configured for guild %s", guild.id)
            return

        count = guild.member_count or len(guild.members)
        template = str(self.store.get(
            guild.id,
            "welcomer",
            "message",
            "Welcome to {server} {user}. You are the {number} member to join!",
        ))
        message = template.replace("{user}", member.mention)
        message = message.replace("{server}", guild.name)
        message = message.replace("{number}", ordinal(count))[:4096]

        embed = discord.Embed(description=message, color=await self._member_color(member))
        gif_url = str(self.store.get(guild.id, "welcomer", "gif_url", "") or "").strip()
        if gif_url:
            embed.set_image(url=gif_url)
        try:
            await channel.send(
                embed=embed,
                allowed_mentions=discord.AllowedMentions(users=[member], roles=False, everyone=False),
            )
        except discord.HTTPException:
            logger.exception("Could not send welcome embed to guild %s", guild.id)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Welcomer(bot))
