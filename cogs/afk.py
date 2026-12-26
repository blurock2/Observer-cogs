from __future__ import annotations

import asyncio
import logging
import time

import discord
from discord import app_commands
from discord.ext import commands

from cogs.setup_ui import DB_PATH, SetupConfigStore
from database import connect_sqlite

logger = logging.getLogger("observer.afk")
AFK_MAX_SECONDS = 24 * 60 * 60
AFK_EXPIRY_POLL_SECONDS = 60
AFK_MENTION_COLUMNS = {"id", "guild_id", "afk_user_id", "message_id", "channel_id", "author_id", "jump_url", "mentioned_at"}


class AFK(commands.Cog):
	def __init__(self, bot: commands.Bot):
		self.bot = bot
		self.db_path = DB_PATH
		self.store = SetupConfigStore(self.db_path)
		self._expiry_task: asyncio.Task | None = None
		with connect_sqlite(self.db_path) as db:
			db.execute("""CREATE TABLE IF NOT EXISTS afk_users (
				guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, reason TEXT NOT NULL,
				started_at REAL NOT NULL, original_nick TEXT, applied_nick TEXT,
				PRIMARY KEY (guild_id, user_id))""")
			columns = {row["name"] for row in db.execute("PRAGMA table_info(afk_users)")}
			if "applied_nick" not in columns:
				db.execute("ALTER TABLE afk_users ADD COLUMN applied_nick TEXT")
			self._migrate_mentions(db)

	@staticmethod
	def _create_mentions_table(db, table_name: str = "afk_mentions") -> None:
		db.execute(f"""CREATE TABLE {table_name} (
			id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
			afk_user_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
			channel_id INTEGER NOT NULL, author_id INTEGER NOT NULL,
			jump_url TEXT NOT NULL, mentioned_at REAL NOT NULL,
			UNIQUE(guild_id, afk_user_id, message_id))""")

	@classmethod
	def _migrate_mentions(cls, db) -> None:
		tables = {row["name"] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
		if "afk_mentions" not in tables:
			cls._create_mentions_table(db)
			return
		columns = {row["name"] for row in db.execute("PRAGMA table_info(afk_mentions)")}
		if AFK_MENTION_COLUMNS <= columns:
			return
		legacy_user = "afk_user_id" if "afk_user_id" in columns else "user_id"
		legacy_url = "jump_url" if "jump_url" in columns else "message_url"
		required = {legacy_user, legacy_url, "guild_id", "message_id", "channel_id", "author_id", "mentioned_at"}
		if not required <= columns:
			missing = ", ".join(sorted(required - columns))
			raise RuntimeError(f"Cannot migrate afk_mentions; missing legacy columns: {missing}")
		db.execute("ALTER TABLE afk_mentions RENAME TO afk_mentions_legacy")
		cls._create_mentions_table(db)
		db.execute(f"""INSERT OR IGNORE INTO afk_mentions
			(guild_id, afk_user_id, message_id, channel_id, author_id, jump_url, mentioned_at)
			SELECT guild_id, {legacy_user}, message_id, channel_id, author_id, {legacy_url}, mentioned_at
			FROM afk_mentions_legacy""")
		db.execute("DROP TABLE afk_mentions_legacy")

	async def cog_load(self):
		self._expiry_task = asyncio.create_task(self._expiry_loop())

	def cog_unload(self):
		if self._expiry_task is not None:
			self._expiry_task.cancel()
			self._expiry_task = None

	async def _expiry_loop(self):
		await self.bot.wait_until_ready()
		while True:
			try:
				await self._expire_stale()
			except asyncio.CancelledError:
				raise
			except Exception:
				logger.exception("Could not expire AFK statuses")
			await asyncio.sleep(AFK_EXPIRY_POLL_SECONDS)

	async def _expire_stale(self, now: float | None = None) -> int:
		cutoff = (time.time() if now is None else now) - AFK_MAX_SECONDS
		with connect_sqlite(self.db_path) as db:
			rows = db.execute("SELECT * FROM afk_users WHERE started_at <= ?", (cutoff,)).fetchall()
			expired = [row for row in rows if db.execute(
				"DELETE FROM afk_users WHERE guild_id=? AND user_id=? AND started_at=? AND started_at <= ?",
				(row["guild_id"], row["user_id"], row["started_at"], cutoff),
			).rowcount]
		for row in expired:
			guild = self.bot.get_guild(row["guild_id"])
			if guild is not None and row["applied_nick"]:
				member = guild.get_member(row["user_id"])
				if member is None:
					try:
						member = await guild.fetch_member(row["user_id"])
					except (discord.NotFound, discord.Forbidden, discord.HTTPException):
						member = None
				if member is not None and member.nick == row["applied_nick"]:
					try:
						await member.edit(nick=row["original_nick"], reason="AFK status expired after 24 hours")
					except discord.HTTPException:
						logger.info("Could not restore nickname after AFK expiry for user %s in guild %s", row["user_id"], row["guild_id"])
			await self._notify_expired(row["user_id"])
		return len(expired)

	async def _notify_expired(self, user_id: int) -> None:
		user = self.bot.get_user(user_id) if hasattr(self.bot, "get_user") else None
		if user is None and hasattr(self.bot, "fetch_user"):
			try:
				user = await self.bot.fetch_user(user_id)
			except (discord.NotFound, discord.Forbidden, discord.HTTPException):
				return
		if user is None:
			return
		try:
			await user.send("Your AFK status was removed after 24 hours. Run `/afk` again if you want to set it again.")
		except (discord.Forbidden, discord.HTTPException):
			logger.debug("Could not DM user %s about expired AFK status", user_id)

	@staticmethod
	def _duration_text(started_at: float, now: float | None = None) -> str:
		minutes = max(0, int(((time.time() if now is None else now) - started_at) // 60))
		if minutes < 1:
			return "less than a minute"
		hours, remaining = divmod(minutes, 60)
		if not hours:
			return f"{minutes} minute" if minutes == 1 else f"{minutes} minutes"
		if not remaining:
			return f"{hours} hour" if hours == 1 else f"{hours} hours"
		return f"{hours} hour{'s' if hours != 1 else ''} and {remaining} minute{'s' if remaining != 1 else ''}"

	@app_commands.command(name="afk", description="Mark yourself as AFK in this server.")
	@app_commands.describe(reason="Why you are AFK")
	@app_commands.guild_only()
	async def afk(self, interaction: discord.Interaction, reason: str = "AFK"):
		member, now = interaction.user, time.time()
		original_nick = member.nick if isinstance(member, discord.Member) else None
		with connect_sqlite(self.db_path) as db:
			old = db.execute("SELECT original_nick FROM afk_users WHERE guild_id=? AND user_id=?", (interaction.guild.id, member.id)).fetchone()
			db.execute("INSERT INTO afk_users (guild_id,user_id,reason,started_at,original_nick) VALUES (?,?,?,?,?) ON CONFLICT(guild_id,user_id) DO UPDATE SET reason=excluded.reason,started_at=excluded.started_at", (interaction.guild.id, member.id, reason.strip() or "AFK", now, old["original_nick"] if old else original_nick))
		prefix = str(self.store.get(interaction.guild.id, "afk", "nickname_prefix", "[AFK]") or "").strip()
		if prefix and isinstance(member, discord.Member):
			base_name = member.nick or member.name
			if not base_name.startswith(f"{prefix} "):
				applied_nick = f"{prefix} {base_name}"[:32]
				try:
					await member.edit(nick=applied_nick, reason="AFK status")
					with connect_sqlite(self.db_path) as db:
						db.execute("UPDATE afk_users SET applied_nick=? WHERE guild_id=? AND user_id=?", (applied_nick, interaction.guild.id, member.id))
				except discord.HTTPException:
					pass
		await interaction.response.send_message(f"You are now AFK: {reason.strip() or 'AFK'}", ephemeral=True)

	async def _return(self, member: discord.Member) -> bool | None:
		with connect_sqlite(self.db_path) as db:
			row = db.execute("SELECT * FROM afk_users WHERE guild_id=? AND user_id=?", (member.guild.id, member.id)).fetchone()
			if row is None:
				return None
			db.execute("DELETE FROM afk_users WHERE guild_id=? AND user_id=?", (member.guild.id, member.id))
		if row["applied_nick"] and member.nick == row["applied_nick"]:
			try:
				# An unchanged bot-set nickname is safe to restore.
				await member.edit(nick=row["original_nick"], reason="Returned from AFK")
			except discord.HTTPException:
				pass
		return True

	def _record_mention(self, message: discord.Message, row, now: float) -> bool:
		if getattr(message.author, "bot", False):
			return False
		with connect_sqlite(self.db_path) as db:
			inserted = db.execute("INSERT OR IGNORE INTO afk_mentions (guild_id,afk_user_id,message_id,channel_id,author_id,jump_url,mentioned_at) VALUES (?,?,?,?,?,?,?)", (message.guild.id, int(row["user_id"]), message.id, message.channel.id, message.author.id, message.jump_url, now)).rowcount
			# Keep storage bounded per AFK user while preserving the newest context.
			db.execute("DELETE FROM afk_mentions WHERE guild_id=? AND afk_user_id=? AND id NOT IN (SELECT id FROM afk_mentions WHERE guild_id=? AND afk_user_id=? ORDER BY mentioned_at DESC,id DESC LIMIT 25)", (message.guild.id, int(row["user_id"]), message.guild.id, int(row["user_id"])))
		return bool(inserted)

	def _mentions(self, guild_id: int, user_id: int):
		with connect_sqlite(self.db_path) as db:
			return db.execute("SELECT * FROM afk_mentions WHERE guild_id=? AND afk_user_id=? ORDER BY mentioned_at DESC,id DESC LIMIT 25", (guild_id, user_id)).fetchall()

	def _summary(self, guild: discord.Guild, target: discord.Member, rows=None) -> discord.Embed:
		visible = []
		for row in self._mentions(guild.id, target.id) if rows is None else rows:
			channel = guild.get_channel_or_thread(row["channel_id"])
			if channel is None:
				continue
			try:
				if channel.permissions_for(target).view_channel:
					visible.append(row)
			except (AttributeError, discord.DiscordException):
				continue
		embed = discord.Embed(title=f"Recent mentions for {target.display_name}", color=0x96EDF1)
		embed.description = "\n".join(f"<#{row['channel_id']}> • <t:{int(row['mentioned_at'])}:R> [Jump]({row['jump_url']})" for row in visible) or "No recent mentions."
		return embed

	async def _send_summary_dm(self, guild: discord.Guild, target: discord.Member) -> bool:
		rows = self._mentions(guild.id, target.id)
		embed = self._summary(guild, target, rows)
		try:
			await target.send(embed=embed)
		except (discord.Forbidden, discord.HTTPException):
			logger.info("Could not DM AFK mention summary to user %s in guild %s", target.id, guild.id)
			return False
		if rows:
			latest_id = max(row["id"] for row in rows)
			with connect_sqlite(self.db_path) as db:
				db.execute("DELETE FROM afk_mentions WHERE guild_id=? AND afk_user_id=? AND id<=?", (guild.id, target.id, latest_id))
		return True

	@app_commands.command(name="afk-back", description="Clear your AFK status and restore your nickname if it has not changed.")
	@app_commands.guild_only()
	async def afk_back(self, interaction: discord.Interaction):
		result = await self._return(interaction.user)
		if result:
			await self._send_summary_dm(interaction.guild, interaction.user)
		await interaction.response.send_message("Welcome back; your AFK status is cleared." if result else "You are not marked AFK.", ephemeral=True)

	@app_commands.command(name="afk-summary", description="Review recent mentions of an AFK member.")
	@app_commands.guild_only()
	async def afk_summary(self, interaction: discord.Interaction, member: discord.Member):
		with connect_sqlite(self.db_path) as db:
			afk = db.execute("SELECT 1 FROM afk_users WHERE guild_id=? AND user_id=?", (interaction.guild.id, member.id)).fetchone()
		if not afk:
			await interaction.response.send_message("That member is not currently AFK.", ephemeral=True)
			return
		await interaction.response.send_message(embed=self._summary(interaction.guild, member), ephemeral=True)

	@commands.Cog.listener()
	async def on_message(self, message: discord.Message):
		if message.guild is None or message.author.bot or message.webhook_id or message.content.startswith(("!", "/")):
			return
		ignored = self.store.get(message.guild.id, "afk", "ignored_channels", "") or ""
		if str(message.channel.id) in {part.strip() for part in str(ignored).split(",") if part.strip()}:
			return
		with connect_sqlite(self.db_path) as db:
			own = db.execute("SELECT * FROM afk_users WHERE guild_id=? AND user_id=?", (message.guild.id, message.author.id)).fetchone()
			mentioned = [db.execute("SELECT * FROM afk_users WHERE guild_id=? AND user_id=?", (message.guild.id, uid)).fetchone() for uid in {member.id for member in message.mentions}]
		if own:
			duration = int((time.time() - own["started_at"]) // 60)
			if await self._return(message.author):
				await message.channel.send(f"Welcome back {message.author.mention}. I removed your AFK status.\nYou were AFK for {duration} minutes.")
				await self._send_summary_dm(message.guild, message.author)
		for row in (item for item in mentioned if item):
			self._record_mention(message, row, time.time())
			member = message.guild.get_member(row["user_id"])
			name = member.display_name if member else f"<@{row['user_id']}>"
			duration = self._duration_text(row["started_at"])
			await message.channel.send(f"{name} is currently AFK.\nReason: {row['reason']}\nThey have been AFK for {duration}.")


async def setup(bot: commands.Bot):
	await bot.add_cog(AFK(bot))
