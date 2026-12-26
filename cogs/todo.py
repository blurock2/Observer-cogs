from __future__ import annotations

import math
import re
import time
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands

from cogs.setup_ui import DB_PATH
from database import connect_sqlite

_DURATION = re.compile(r"^(\d+(?:\.\d+)?)\s*(s|m|h|d)$", re.IGNORECASE)
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def _parse_due(value: str | None) -> float | None:
	if not value:
		return None
	match = _DURATION.fullmatch(value.strip())
	if match:
		delay = float(match[1]) * _UNITS[match[2].lower()]
		return time.time() + delay if 0 < delay <= 31 * 86400 else None
	try:
		parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
	except ValueError:
		return None
	if parsed.tzinfo is None:
		parsed = parsed.replace(tzinfo=timezone.utc)
	return parsed.timestamp()


def _parse_repeat(value: str | None) -> int | None:
	if not value:
		return 0
	match = _DURATION.fullmatch(value.strip())
	if not match:
		return None
	seconds = float(match[1]) * _UNITS[match[2].lower()]
	return int(seconds) if 3600 <= seconds <= 365 * 86400 else None


def _todo_line(row) -> str:
	mark = "✅" if row["completed"] else "⬜"
	text = f"[{mark}] #{row['id']} {row['text']}"
	if row["due_at"]:
		text += f"\n    Due: <t:{int(row['due_at'])}:f>"
	if row["completed_at"]:
		text += f"\n    Completed <t:{int(row['completed_at'])}:d>"
	return text


class TodoPager(discord.ui.View):
	async def interaction_check(self, interaction: discord.Interaction) -> bool:
		if interaction.user.id != self.user_id:
			await interaction.response.send_message("This todo list belongs to another user.", ephemeral=True)
			return False
		return True

	def __init__(self, cog: Todo, user_id: int, page: int = 0, list_name: str | None = None):
		super().__init__(timeout=300)
		self.cog, self.user_id, self.page, self.list_name = cog, user_id, page, list_name
		rows = cog._list(user_id, list_name)
		self.pages = max(1, math.ceil(len(rows) / 5))
		for label, callback, disabled in (("Previous", self._previous, page <= 0), ("Next", self._next, page >= self.pages - 1)):
			button = discord.ui.Button(label=label, style=discord.ButtonStyle.secondary, disabled=disabled)
			button.callback = callback
			self.add_item(button)

	async def _render(self, interaction: discord.Interaction, page: int):
		rows = self.cog._list(self.user_id, self.list_name)
		pages = max(1, math.ceil(len(rows) / 5))
		page = max(0, min(page, pages - 1))
		await interaction.response.edit_message(embed=self.cog._embed(rows[page * 5:page * 5 + 5], page, pages), view=TodoPager(self.cog, self.user_id, page, self.list_name))

	async def _previous(self, interaction: discord.Interaction):
		await self._render(interaction, self.page - 1)

	async def _next(self, interaction: discord.Interaction):
		await self._render(interaction, self.page + 1)


class Todo(commands.GroupCog, group_name="todo", group_description="Manage your private todo list"):
	def __init__(self, bot: commands.Bot):
		self.bot = bot
		self.db_path = DB_PATH
		with connect_sqlite(self.db_path) as db:
			db.execute("""CREATE TABLE IF NOT EXISTS todos (
				id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
				text TEXT NOT NULL, created_at REAL NOT NULL, due_at REAL,
				completed INTEGER NOT NULL DEFAULT 0, completed_at REAL,
				list_name TEXT NOT NULL DEFAULT 'Personal', priority INTEGER NOT NULL DEFAULT 0,
				repeat_seconds INTEGER NOT NULL DEFAULT 0, successor_id INTEGER)""")
			columns = {row["name"] for row in db.execute("PRAGMA table_info(todos)")}
			for name, definition in (("list_name", "TEXT NOT NULL DEFAULT 'Personal'"), ("priority", "INTEGER NOT NULL DEFAULT 0"), ("repeat_seconds", "INTEGER NOT NULL DEFAULT 0"), ("successor_id", "INTEGER")):
				if name not in columns:
					db.execute(f"ALTER TABLE todos ADD COLUMN {name} {definition}")

	def _list(self, user_id: int, list_name: str | None = None, status: str = "all"):
		where, args = ["user_id = ?"], [user_id]
		if list_name:
			where.append("lower(list_name) = lower(?)")
			args.append(list_name.strip())
		if status in {"active", "completed"}:
			where.append("completed = ?")
			args.append(int(status == "completed"))
		with connect_sqlite(self.db_path) as db:
			return db.execute(f"SELECT * FROM todos WHERE {' AND '.join(where)} ORDER BY completed ASC, priority DESC, COALESCE(due_at, 9223372036), id", args).fetchall()

	def _embed(self, rows, page: int = 0, pages: int = 1) -> discord.Embed:
		embed = discord.Embed(title="Your Todos", color=0x96EDF1)
		embed.description = "\n\n".join(_todo_line(row) for row in rows) or "No todos yet."
		if pages > 1:
			embed.set_footer(text=f"Page {page + 1}/{pages}")
		return embed

	@app_commands.command(name="add", description="Add a private todo.")
	@app_commands.describe(text="Todo text", due="ISO date/time or a delay such as 2h", list_name="List to add this todo to", priority="0 low, 1 normal, 2 high", repeat="Optional repeat interval, at least 1h")
	async def add(self, interaction: discord.Interaction, text: str, due: str | None = None, list_name: str = "Personal", priority: app_commands.Range[int, 0, 2] = 0, repeat: str | None = None):
		text, list_name = text.strip(), (list_name or "Personal").strip()[:80] or "Personal"
		due_at, repeat_seconds = _parse_due(due), _parse_repeat(repeat)
		if not text or len(text) > 400 or (due and due_at is None) or repeat_seconds is None:
			await interaction.response.send_message("Todo text must be 1–400 characters; use a valid due date and repeat interval (at least 1h).", ephemeral=True)
			return
		with connect_sqlite(self.db_path) as db:
			cursor = db.execute("INSERT INTO todos (user_id,text,created_at,due_at,list_name,priority,repeat_seconds) VALUES (?,?,?,?,?,?,?)", (interaction.user.id, text, time.time(), due_at, list_name, priority, repeat_seconds))
		await interaction.response.send_message(f"Todo #{cursor.lastrowid} added.", ephemeral=True)

	@app_commands.command(name="list", description="Show your private todos.")
	async def list(self, interaction: discord.Interaction, list_name: str | None = None):
		rows = self._list(interaction.user.id, list_name)
		pages = max(1, math.ceil(len(rows) / 5))
		await interaction.response.send_message(embed=self._embed(rows[:5], 0, pages), view=TodoPager(self, interaction.user.id, list_name=list_name), ephemeral=True)

	def _complete(self, user_id: int, todo_id: int, completed: bool):
		with connect_sqlite(self.db_path) as db:
			db.execute("BEGIN IMMEDIATE")
			row = db.execute("SELECT * FROM todos WHERE id=? AND user_id=?", (todo_id, user_id)).fetchone()
			if row is None:
				return None
			if bool(row["completed"]) == completed:
				return 0
			now = time.time()
			if not completed:
				db.execute("UPDATE todos SET completed=0, completed_at=NULL WHERE id=? AND user_id=?", (todo_id, user_id))
				return 1
			db.execute("UPDATE todos SET completed=1, completed_at=? WHERE id=? AND user_id=? AND completed=0", (now, todo_id, user_id))
			if row["repeat_seconds"] and not row["successor_id"]:
				due = (row["due_at"] or now) + row["repeat_seconds"]
				cursor = db.execute("INSERT INTO todos (user_id,text,created_at,due_at,list_name,priority,repeat_seconds) VALUES (?,?,?,?,?,?,?)", (user_id, row["text"], now, due, row["list_name"], row["priority"], row["repeat_seconds"]))
				db.execute("UPDATE todos SET successor_id=? WHERE id=?", (cursor.lastrowid, todo_id))
				return int(cursor.lastrowid)
			return 0

	async def _set_completed(self, interaction: discord.Interaction, todo_id: int, completed: bool):
		result = self._complete(interaction.user.id, todo_id, completed)
		await interaction.response.send_message("Todo updated." if result else "That todo was not found or is already in that state.", ephemeral=True)

	@app_commands.command(name="complete", description="Complete one of your todos.")
	async def complete(self, interaction: discord.Interaction, id: int):
		await self._set_completed(interaction, id, True)

	@app_commands.command(name="uncomplete", description="Reopen one of your todos.")
	async def uncomplete(self, interaction: discord.Interaction, id: int):
		await self._set_completed(interaction, id, False)

	@app_commands.command(name="delete", description="Delete one of your todos.")
	async def delete(self, interaction: discord.Interaction, id: int):
		with connect_sqlite(self.db_path) as db:
			result = db.execute("DELETE FROM todos WHERE id=? AND user_id=?", (id, interaction.user.id)).rowcount
		await interaction.response.send_message("Todo deleted." if result else "That todo was not found.", ephemeral=True)

	@app_commands.command(name="edit", description="Edit one of your todos.")
	@app_commands.describe(new_text="Replacement text", due="ISO date/time or delay; leave blank to keep", priority="0 low, 1 normal, 2 high")
	async def edit(self, interaction: discord.Interaction, id: int, new_text: str | None = None, due: str | None = None, priority: app_commands.Range[int, 0, 2] | None = None, repeat: str | None = None):
		row = next((item for item in self._list(interaction.user.id) if item["id"] == id), None)
		if row is None:
			await interaction.response.send_message("That todo was not found.", ephemeral=True)
			return
		if new_text is not None and (not new_text.strip() or len(new_text.strip()) > 400):
			await interaction.response.send_message("Todo text must be 1–400 characters.", ephemeral=True)
			return
		due_at, repeat_seconds = (_parse_due(due) if due else row["due_at"]), (_parse_repeat(repeat) if repeat is not None else row["repeat_seconds"])
		if (due and due_at is None) or repeat_seconds is None:
			await interaction.response.send_message("Use a valid due date and repeat interval (at least 1h).", ephemeral=True)
			return
		with connect_sqlite(self.db_path) as db:
			db.execute("UPDATE todos SET text=?, due_at=?, priority=?, repeat_seconds=? WHERE id=? AND user_id=?", (new_text.strip() if new_text is not None else row["text"], due_at, priority if priority is not None else row["priority"], repeat_seconds, id, interaction.user.id))
		await interaction.response.send_message("Todo updated.", ephemeral=True)

	@app_commands.command(name="clear", description="Delete all of your todos.")
	async def clear(self, interaction: discord.Interaction):
		with connect_sqlite(self.db_path) as db:
			db.execute("DELETE FROM todos WHERE user_id=?", (interaction.user.id,))
		await interaction.response.send_message("Your todo list was cleared.", ephemeral=True)

	@app_commands.command(name="clear-completed", description="Delete your completed todos.")
	async def clear_completed(self, interaction: discord.Interaction):
		with connect_sqlite(self.db_path) as db:
			db.execute("DELETE FROM todos WHERE user_id=? AND completed=1", (interaction.user.id,))
		await interaction.response.send_message("Completed todos cleared.", ephemeral=True)


async def setup(bot: commands.Bot):
	await bot.add_cog(Todo(bot))
