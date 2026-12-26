from __future__ import annotations

import time

import discord
from discord import app_commands
from discord.ext import commands

from cogs.member_tools import ConfirmClearView
from cogs.setup_ui import DB_PATH
from database import connect_sqlite

bookmark_group = app_commands.Group(name="bookmark", description="Manage your private bookmarks")


class BookmarkView(discord.ui.View):
	def __init__(self, cog: Bookmarks, user_id: int, bookmark_id: int, ids: list[int] | None = None):
		super().__init__(timeout=300)
		self.cog, self.user_id, self.bookmark_id = cog, user_id, bookmark_id
		self.ids = ids if ids is not None else [bookmark_id]
		self.index = self.ids.index(bookmark_id) if bookmark_id in self.ids else 0
		self.add_item(discord.ui.Button(label="Jump to Message", style=discord.ButtonStyle.link, url=cog._url(bookmark_id)))
		previous = discord.ui.Button(label="Previous", disabled=self.index == 0)
		previous.callback = self._previous
		self.add_item(previous)
		next_button = discord.ui.Button(label="Next", disabled=self.index >= len(self.ids) - 1)
		next_button.callback = self._next
		self.add_item(next_button)
		delete = discord.ui.Button(label="Delete", style=discord.ButtonStyle.danger)
		delete.callback = self._delete
		self.add_item(delete)

	async def interaction_check(self, interaction: discord.Interaction) -> bool:
		if interaction.user.id != self.user_id:
			await interaction.response.send_message("These bookmarks belong to another user.", ephemeral=True)
			return False
		return True

	async def _show(self, interaction: discord.Interaction, index: int) -> None:
		ids = [int(row["id"]) for row in self.cog._find(self.user_id)]
		if not ids:
			await interaction.response.edit_message(content="You have no bookmarks.", embed=None, view=None)
			return
		index = max(0, min(index, len(ids) - 1))
		bookmark_id = ids[index]
		await interaction.response.edit_message(embed=self.cog._embed(self.cog._get(bookmark_id, self.user_id)), view=BookmarkView(self.cog, self.user_id, bookmark_id, ids))

	async def _previous(self, interaction: discord.Interaction) -> None:
		await self._show(interaction, self.index - 1)

	async def _next(self, interaction: discord.Interaction) -> None:
		await self._show(interaction, self.index + 1)

	async def _delete(self, interaction: discord.Interaction) -> None:
		self.cog._delete(self.bookmark_id, self.user_id)
		await self._show(interaction, self.index)


class Bookmarks(commands.Cog):
	def __init__(self, bot: commands.Bot):
		self.bot = bot
		with connect_sqlite(DB_PATH) as db:
			db.execute("""CREATE TABLE IF NOT EXISTS bookmarks (
				id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
				guild_id INTEGER, channel_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
				author_id INTEGER NOT NULL, content TEXT NOT NULL, attachment_urls TEXT NOT NULL,
				message_url TEXT NOT NULL, bookmarked_at REAL NOT NULL, original_timestamp REAL,
				folder TEXT NOT NULL DEFAULT 'Inbox', tags TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '')""")
			columns = {row["name"] for row in db.execute("PRAGMA table_info(bookmarks)")}
			for name, definition in (("folder", "TEXT NOT NULL DEFAULT 'Inbox'"), ("tags", "TEXT NOT NULL DEFAULT ''"), ("note", "TEXT NOT NULL DEFAULT ''")):
				if name not in columns:
					db.execute(f"ALTER TABLE bookmarks ADD COLUMN {name} {definition}")

	def _get(self, bookmark_id: int, user_id: int):
		with connect_sqlite(DB_PATH) as db:
			return db.execute("SELECT * FROM bookmarks WHERE id = ? AND user_id = ?", (bookmark_id, user_id)).fetchone()

	def _find(self, user_id: int, search: str | None = None, folder: str | None = None, tag: str | None = None):
		with connect_sqlite(DB_PATH) as db:
			rows = db.execute("SELECT * FROM bookmarks WHERE user_id = ? ORDER BY bookmarked_at DESC, id DESC", (user_id,)).fetchall()
		search_key = (search or "").casefold()
		folder_key = (folder or "").casefold()
		tag_key = (tag or "").casefold()
		return [row for row in rows
			if (not search_key or search_key in " ".join((row["content"], row["note"], row["folder"], row["tags"])).casefold())
			and (not folder_key or row["folder"].casefold() == folder_key)
			and (not tag_key or tag_key in {value.strip().casefold() for value in row["tags"].split(",") if value.strip()})]

	def _delete(self, bookmark_id: int, user_id: int) -> int:
		with connect_sqlite(DB_PATH) as db:
			return db.execute("DELETE FROM bookmarks WHERE id = ? AND user_id = ?", (bookmark_id, user_id)).rowcount

	def _clear(self, user_id: int) -> int:
		with connect_sqlite(DB_PATH) as db:
			return db.execute("DELETE FROM bookmarks WHERE user_id = ?", (user_id,)).rowcount

	def _url(self, bookmark_id: int) -> str:
		with connect_sqlite(DB_PATH) as db:
			row = db.execute("SELECT message_url FROM bookmarks WHERE id = ?", (bookmark_id,)).fetchone()
		return row["message_url"] if row else "https://discord.com"

	def _embed(self, row) -> discord.Embed:
		if row is None:
			return discord.Embed(title="Bookmark unavailable", color=0x96EDF1)
		embed = discord.Embed(title=f"Bookmark #{row['id']}", description=f"{row['content'] or '(no text)'}", color=0x96EDF1)
		embed.add_field(name="Author", value=f"<@{row['author_id']}>\nChannel: <#{row['channel_id']}>", inline=False)
		embed.add_field(name="Folder", value=row["folder"] or "Inbox", inline=True)
		if row["tags"]:
			embed.add_field(name="Tags", value=row["tags"][:1000], inline=True)
		if row["note"]:
			embed.add_field(name="Note", value=row["note"][:1000], inline=False)
		if row["attachment_urls"]:
			embed.add_field(name="Attachments", value=row["attachment_urls"][:1000], inline=False)
		return embed

	async def bookmark_message(self, interaction: discord.Interaction, message: discord.Message):
		with connect_sqlite(DB_PATH) as db:
			row = db.execute("SELECT id FROM bookmarks WHERE user_id = ? AND channel_id = ? AND message_id = ? ORDER BY id LIMIT 1", (interaction.user.id, message.channel.id, message.id)).fetchone()
			if row:
				bookmark_id = int(row["id"])
			else:
				cursor = db.execute("INSERT INTO bookmarks (user_id,guild_id,channel_id,message_id,author_id,content,attachment_urls,message_url,bookmarked_at,original_timestamp) VALUES (?,?,?,?,?,?,?,?,?,?)", (interaction.user.id, message.guild.id if message.guild else None, message.channel.id, message.id, message.author.id, message.content, "\n".join(item.url for item in message.attachments), message.jump_url, time.time(), message.created_at.timestamp()))
				bookmark_id = int(cursor.lastrowid)
		await interaction.response.send_message("Message bookmarked.", ephemeral=True, view=BookmarkView(self, interaction.user.id, bookmark_id))

	@app_commands.command(name="bookmarks", description="View or search your private bookmarks.")
	async def bookmarks(self, interaction: discord.Interaction, search: str | None = None, folder: str | None = None, tag: str | None = None):
		rows = self._find(interaction.user.id, search, folder, tag)
		if not rows:
			await interaction.response.send_message("You have no matching bookmarks.", ephemeral=True)
			return
		ids = [int(row["id"]) for row in rows]
		await interaction.response.send_message(embed=self._embed(rows[0]), view=BookmarkView(self, interaction.user.id, ids[0], ids), ephemeral=True)

	@app_commands.command(name="bookmark-edit", description="Edit a bookmark's folder, tags, or note.")
	async def bookmark_edit(self, interaction: discord.Interaction, id: int, folder: str | None = None, tags: str | None = None, note: str | None = None):
		row = self._get(id, interaction.user.id)
		if row is None:
			await interaction.response.send_message("Bookmark not found.", ephemeral=True)
			return
		folder = (folder or row["folder"] or "Inbox").strip()[:100] or "Inbox"
		clean_tags = list(dict.fromkeys(part.strip() for part in (tags if tags is not None else row["tags"]).split(",") if part.strip()))
		note = (row["note"] if note is None else note).strip()[:1000]
		with connect_sqlite(DB_PATH) as db:
			db.execute("UPDATE bookmarks SET folder=?, tags=?, note=? WHERE id=? AND user_id=?", (folder, ", ".join(clean_tags), note, id, interaction.user.id))
		await interaction.response.send_message("Bookmark updated.", ephemeral=True)

	@app_commands.command(name="bookmark-delete", description="Delete one of your bookmarks.")
	async def bookmark_delete(self, interaction: discord.Interaction, id: int):
		result = self._delete(id, interaction.user.id)
		await interaction.response.send_message("Bookmark deleted." if result else "Bookmark not found.", ephemeral=True)

	@app_commands.command(name="bookmark-clear", description="Delete all of your bookmarks.")
	async def bookmark_clear(self, interaction: discord.Interaction):
		await interaction.response.send_message("Clear all your bookmarks?", ephemeral=True, view=ConfirmClearView(interaction.user.id, lambda: self._clear(interaction.user.id)))

	@bookmark_group.command(name="delete", description="Delete one of your bookmarks.")
	async def bookmark_delete_subcommand(self, interaction: discord.Interaction, id: int):
		await self.bookmark_delete.callback(self, interaction, id)

	@bookmark_group.command(name="clear", description="Delete all of your bookmarks.")
	async def bookmark_clear_subcommand(self, interaction: discord.Interaction):
		await self.bookmark_clear.callback(self, interaction)


async def setup(bot: commands.Bot):
	cog = Bookmarks(bot)
	await bot.add_cog(cog)
	bot.tree.remove_command("Bookmark", type=discord.AppCommandType.message)
	bot.tree.remove_command("bookmark")
	for command in bookmark_group.walk_commands():
		command.binding = cog
	bot.tree.add_command(app_commands.ContextMenu(name="Bookmark", callback=cog.bookmark_message))
	bot.tree.add_command(bookmark_group)
