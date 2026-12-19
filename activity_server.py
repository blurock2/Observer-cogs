"""HTTP backend and static host for Observer's Discord Activity."""
from __future__ import annotations

import asyncio
import hashlib
from html import unescape
from io import BytesIO
import json
import logging
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import monotonic
from urllib.parse import urlencode, urljoin, urlparse

from PIL import Image

import aiohttp
import discord
from aiohttp import web

from cogs.config import BOT_OWNER_ID
from cogs.setup_ui import (
    DB_PATH,
    MODULES,
    MAX_TICKET_REASON_OPTIONS,
    TICKET_PANEL_DEFAULTS,
    get_module_settings,
    get_setting_value,
    setting_visible,
)
from database import connect_sqlite

logger = logging.getLogger("observer.activity")
ACTIVITY_DIR = Path(__file__).resolve().parent / "activity"
SESSION_TTL = 7 * 24 * 60 * 60
CUSTOM_EMBED_IMAGE_MAX_BYTES = 8 * 1024 * 1024
CUSTOM_EMBED_IMAGE_TOTAL_MAX_BYTES = 25 * 1024 * 1024
CUSTOM_EMBED_IMAGE_MAX_COUNT = 10
ALL_THEME_OWNER_IDS = frozenset({"805687087784394773", "1445292939789078571"})


def _report_user_id(value: str) -> str | None:
    match = re.search(
        r"<@!?(\d{15,22})>|\((\d{15,22})\)|\b(\d{15,22})\b",
        value or "",
    )
    return next((group for group in match.groups() if group), None) if match else None


def _session_storage_key(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


def _parse_discord_message_url(value: str) -> tuple[int, int, int] | None:
    parsed = urlparse(value.strip())
    if parsed.scheme != "https" or parsed.hostname not in {"discord.com", "www.discord.com", "discordapp.com", "www.discordapp.com"}:
        return None
    match = re.fullmatch(r"/channels/(\d{15,22})/(\d{15,22})/(\d{15,22})/?", parsed.path)
    if not match:
        return None
    return tuple(map(int, match.groups()))


def _custom_button_style(value: str) -> discord.ButtonStyle:
    return {
        "primary": discord.ButtonStyle.primary,
        "secondary": discord.ButtonStyle.secondary,
        "success": discord.ButtonStyle.success,
        "danger": discord.ButtonStyle.danger,
    }.get(value, discord.ButtonStyle.secondary)


def _custom_card_view(payload: dict) -> tuple[discord.ui.LayoutView, bool]:
    """Build a persistent Components V2 card with selectable-color link actions."""
    view = discord.ui.LayoutView(timeout=None)
    title = payload.get("title", "").strip()
    description = payload.get("description", "").strip()
    footer = payload.get("footer", "").strip()
    image_urls = payload.get("image_urls") or ([payload.get("image_url", "").strip()] if payload.get("image_url", "").strip() else [])
    card_text = "\n\n".join(part for part in (
        f"# {title}" if title else "",
        description,
    ) if part)
    card = discord.ui.Container(discord.ui.TextDisplay(card_text))
    if footer:
        card.add_item(discord.ui.Separator())
        card.add_item(discord.ui.TextDisplay(footer))
    if image_urls:
        card.add_item(discord.ui.MediaGallery(*[
            discord.MediaGalleryItem(image_url) for image_url in image_urls[:CUSTOM_EMBED_IMAGE_MAX_COUNT]
        ]))
    view.add_item(card)

    buttons = []
    for index in range(1, 4):
        label = payload.get(f"button_{index}_label", "").strip()
        url = payload.get(f"button_{index}_url", "").strip()
        if not label or not url:
            continue
        button = discord.ui.Button(
            style=_custom_button_style(payload.get(f"button_{index}_style", "secondary")),
            label=label,
            custom_id=f"observer_custom_link:{index}",
        )

        async def open_link(interaction: discord.Interaction, link=url) -> None:
            link_view = discord.ui.View(timeout=60)
            link_view.add_item(discord.ui.Button(style=discord.ButtonStyle.link, label="Open link", url=link))
            await interaction.response.send_message("Open this link:", view=link_view, ephemeral=True)

        button.callback = open_link
        buttons.append(button)
    if buttons:
        view.add_item(discord.ui.ActionRow(*buttons))
    return view, bool(buttons)


class ActivityServer:
    def __init__(self, bot):
        self.bot = bot
        self.started = monotonic()
        self.runner: web.AppRunner | None = None
        self.session: aiohttp.ClientSession | None = None
        self.site: web.TCPSite | None = None
        self.client_id = os.getenv("DISCORD_CLIENT_ID", "").strip()
        self.client_secret = os.getenv("DISCORD_CLIENT_SECRET", "").strip()
        self.public_base_url = os.getenv("PUBLIC_BASE_URL", "https://observer-dashboard.observer").rstrip("/")
        self.sessions: dict[str, dict] = {}
        self.oauth_states: dict[str, float] = {}
        self._public_updates_cache_until = 0.0
        self._public_updates_cache: list[dict[str, str]] = []
        with connect_sqlite(DB_PATH) as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS activity_sessions (
                    session_id TEXT PRIMARY KEY,
                    user_json TEXT NOT NULL,
                    guilds_json TEXT NOT NULL,
                    expires_at REAL NOT NULL
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS website_user_preferences (
                    discord_user_id TEXT PRIMARY KEY,
                    theme TEXT NOT NULL DEFAULT 'observer',
                    theme_unlocked INTEGER NOT NULL DEFAULT 0,
                    christmas_unlocked INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )"""
            )
            preference_columns = {
                row["name"]
                for row in db.execute("PRAGMA table_info(website_user_preferences)").fetchall()
            }
            if "christmas_unlocked" not in preference_columns:
                db.execute(
                    "ALTER TABLE website_user_preferences "
                    "ADD COLUMN christmas_unlocked INTEGER NOT NULL DEFAULT 0"
                )
            db.execute("DELETE FROM activity_sessions WHERE expires_at <= ?", (datetime.now(timezone.utc).timestamp(),))
            db.execute(
                """CREATE TABLE IF NOT EXISTS custom_embed_messages (
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    style TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_by INTEGER NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (guild_id, message_id)
                )"""
            )

    async def start(self) -> None:
        # Register saved card actions before connecting to Discord so colored
        # link buttons continue to work after bot restarts.
        with connect_sqlite(DB_PATH) as db:
            saved_cards = db.execute(
                "SELECT message_id, payload_json FROM custom_embed_messages WHERE style = 'card'"
            ).fetchall()
        for row in saved_cards:
            try:
                payload = json.loads(row["payload_json"])
                view, has_buttons = _custom_card_view(payload)
                if has_buttons:
                    self.bot.add_view(view, message_id=int(row["message_id"]))
            except (TypeError, ValueError, AttributeError):
                logger.warning("Could not restore custom card buttons for message %s", row["message_id"])
        if not self.client_id or not self.client_secret:
            logger.info("Activity web server disabled; set DISCORD_CLIENT_ID and DISCORD_CLIENT_SECRET to enable it")
            return
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12))
        app = web.Application(client_max_size=CUSTOM_EMBED_IMAGE_TOTAL_MAX_BYTES + 1024 * 1024)
        app.router.add_get("/auth/login", self.login)
        app.router.add_get("/auth/callback", self.oauth_callback)
        app.router.add_post("/auth/logout", self.logout)
        app.router.add_get("/api/session", self.session_info)
        app.router.add_get("/api/diary", self.diary_data)
        app.router.add_get("/api/preferences", self.get_user_preferences)
        app.router.add_post("/api/preferences", self.save_user_preferences)
        app.router.add_get("/api/servers", self.servers)
        app.router.add_get("/api/control-panel/{guild_id}", self.control_panel)
        app.router.add_post("/api/control-panel/{guild_id}/setting", self.save_control_panel_setting)
        app.router.add_post("/api/control-panel/{guild_id}/gif-check", self.check_welcome_gif)
        app.router.add_post("/api/control-panel/{guild_id}/auto-responses", self.save_auto_response)
        app.router.add_delete("/api/control-panel/{guild_id}/auto-responses/{response_id}", self.delete_auto_response)
        app.router.add_post("/api/control-panel/{guild_id}/ticket-panel", self.send_ticket_panel)
        app.router.add_post("/api/control-panel/{guild_id}/verification-panel", self.send_verification_panel)
        app.router.add_get("/api/public-updates", self.public_updates)
        app.router.add_get("/api/custom-embed/{guild_id}", self.custom_embed_info)
        app.router.add_get("/api/custom-embed/{guild_id}/message", self.custom_embed_message)
        app.router.add_post("/api/custom-embed/{guild_id}", self.send_custom_embed)
        app.router.add_get("/api/mod-dashboard/{guild_id}", self.mod_dashboard)
        app.router.add_post("/api/mod-dashboard/{guild_id}/reports/{message_id}/{action}", self.mod_report_action)
        app.router.add_get("/api/public-info", self.public_info)
        app.router.add_get("/observer-stats.json", self.observer_stats)
        app.router.add_post("/api/token", self.exchange_code)
        app.router.add_get("/api/activity/{view}", self.activity_data)
        app.router.add_get("/healthz", self.health)
        app.router.add_get("/robots.txt", self.robots_txt)
        app.router.add_get("/observer-oracle.txt", self.observer_oracle)
        app.router.add_get("/observer.png", self.observer_icon)
        app.router.add_get("/observer-icon.svg", self.observer_favicon)
        app.router.add_get("/og-card.png", self.og_card)
        for asset_name in (
            "christmas-nativity.svg",
            "christmas-garland-01.svg",
            "christmas-garland-02.svg",
            "christmas-garland-03.svg",
        ):
            app.router.add_get(f"/{asset_name}", self.christmas_asset)
        app.router.add_get("/", self.index)
        app.router.add_get("/staff", self.index)
        app.router.add_get("/setup", self.index)
        app.router.add_get("/embeds", self.index)
        app.router.add_get("/moderate", self.index)
        app.router.add_get("/privacy", self.index)
        app.router.add_get("/terms", self.index)
        app.router.add_get("/diary", self.index)
        assets = ACTIVITY_DIR / "dist" / "assets"
        if assets.is_dir():
            app.router.add_static("/assets/", assets, show_index=False)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        host = os.getenv("ACTIVITY_HOST", "127.0.0.1")
        port = int(os.getenv("ACTIVITY_PORT", "8081"))
        self.site = web.TCPSite(self.runner, host, port)
        await self.site.start()
        logger.info("Observer Activity server listening on %s:%s", host, port)

    async def close(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None
        if self.session is not None:
            await self.session.close()
            self.session = None

    def _oauth_redirect_uri(self) -> str:
        return f"{self.public_base_url}/auth/callback"

    @staticmethod
    def _secure_cookie() -> bool:
        return os.getenv("PUBLIC_BASE_URL", "https://observer-dashboard.observer").startswith("https://")

    async def login(self, request: web.Request) -> web.Response:
        if not self.client_id or not self.client_secret:
            raise web.HTTPServiceUnavailable(text="Discord login is not configured")
        state = secrets.token_urlsafe(32)
        self.oauth_states[state] = monotonic() + 600
        # Expire stale one-time states while keeping the map bounded.
        self.oauth_states = {key: expiry for key, expiry in self.oauth_states.items() if expiry > monotonic()}
        query = urlencode({
            "client_id": self.client_id,
            "redirect_uri": self._oauth_redirect_uri(),
            "response_type": "code",
            "scope": "identify guilds",
            "state": state,
        })
        response = web.HTTPFound(f"https://discord.com/oauth2/authorize?{query}")
        response.set_cookie("observer_oauth_state", state, max_age=600, httponly=True, secure=self._secure_cookie(), samesite="Lax", path="/")
        return response

    async def oauth_callback(self, request: web.Request) -> web.Response:
        state = request.query.get("state", "")
        expected = request.cookies.get("observer_oauth_state", "")
        expiry = self.oauth_states.pop(state, 0)
        if not state or not secrets.compare_digest(state, expected) or expiry < monotonic():
            raise web.HTTPBadRequest(text="Discord sign-in expired. Please try again.")
        code = request.query.get("code", "")
        if not code:
            raise web.HTTPBadRequest(text="Discord did not return an authorization code")
        assert self.session is not None
        try:
            async with self.session.post(
                "https://discord.com/api/oauth2/token",
                data={
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": self._oauth_redirect_uri(),
                },
            ) as response:
                tokens = await response.json()
                if response.status != 200:
                    logger.warning("Discord OAuth code exchange failed with status %s", response.status)
                    raise web.HTTPUnauthorized(text="Discord sign-in could not be completed")
            access_token = tokens.get("access_token")
            if not access_token:
                raise web.HTTPUnauthorized(text="Discord did not authorize this account")
            async with self.session.get(
                "https://discord.com/api/users/@me",
                headers={"Authorization": f"Bearer {access_token}"},
            ) as response:
                user = await response.json()
                if response.status != 200:
                    raise web.HTTPUnauthorized(text="Could not read your Discord account")
            async with self.session.get(
                "https://discord.com/api/users/@me/guilds",
                headers={"Authorization": f"Bearer {access_token}"},
            ) as response:
                guilds = await response.json()
                if response.status != 200 or not isinstance(guilds, list):
                    raise web.HTTPBadGateway(text="Could not load your Discord servers")
            key = secrets.token_urlsafe(32)
            expires_at = datetime.now(timezone.utc).timestamp() + SESSION_TTL
            manageable = [guild for guild in guilds if self._oauth_can_moderate(guild)]
            session = {"user": user, "guilds": manageable, "expires_at": expires_at}
            self.sessions[key] = session
            with connect_sqlite(DB_PATH) as db:
                db.execute(
                    "INSERT INTO activity_sessions (session_id, user_json, guilds_json, expires_at) VALUES (?, ?, ?, ?)",
                    (_session_storage_key(key), json.dumps(user), json.dumps(session["guilds"]), expires_at),
                )
        except (aiohttp.ClientError, asyncio.TimeoutError):
            logger.exception("Discord OAuth callback failed")
            raise web.HTTPBadGateway(text="Discord sign-in is temporarily unavailable")
        response = web.HTTPFound("/?dashboard=1")
        response.del_cookie("observer_oauth_state", path="/")
        response.set_cookie("observer_session", key, max_age=SESSION_TTL, httponly=True, secure=self._secure_cookie(), samesite="Lax", path="/")
        return response

    async def public_info(self, request: web.Request) -> web.Response:
        support_guild_id = os.getenv("OBSERVER_SUPPORT_GUILD_ID", "1535974879554437210")
        stats = {"reports": 0, "honeypot_bans": 0, "image_scam_bans": 0}
        try:
            with connect_sqlite(DB_PATH) as db:
                tables = {
                    row["name"]
                    for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                if "accepted_report_tracking" in tables:
                    stats["reports"] = int(db.execute("SELECT COUNT(*) FROM accepted_report_tracking").fetchone()[0])
                elif "reports" in tables:
                    stats["reports"] = int(db.execute("SELECT COUNT(*) FROM reports").fetchone()[0])
                if "moderation_cases" in tables:
                    stats["honeypot_bans"] = int(db.execute(
                        """SELECT COUNT(*) FROM moderation_cases
                           WHERE case_type = 'ban'
                           AND reason = 'Posted in the configured do-not-post honeypot channel'"""
                    ).fetchone()[0])
                    stats["image_scam_bans"] = int(db.execute(
                        """SELECT COUNT(*) FROM moderation_cases
                           WHERE case_type = 'ban'
                           AND reason LIKE 'High-confidence scam detection:%'
                           AND (
                               reason LIKE '%image text:%'
                               OR reason LIKE '%scam phrase in image:%'
                               OR reason LIKE '%image resembles confirmed scam:%'
                               OR reason LIKE '%MrBeast-style image giveaway bait%'
                               OR reason LIKE '%suspicious Nitro gift claim image%'
                           )"""
                    ).fetchone()[0])
        except Exception:
            logger.exception("Could not load public Observer statistics")
        info = {
            "creator": os.getenv("OBSERVER_CREATOR_NAME", "").strip() or "Rocky / Rockus26",
            "support_url": os.getenv("OBSERVER_SUPPORT_URL", f"https://discord.com/channels/{support_guild_id}"),
            "source_url": os.getenv("OBSERVER_SOURCE_URL", "").strip() or "https://github.com/blurock2/Observer-cogs",
            "portfolio_url": os.getenv("OBSERVER_PORTFOLIO_URL", "").strip() or "https://my-website.rockus26.workers.dev/#projects",
            "kofi_url": os.getenv("OBSERVER_KOFI_URL", "").strip() or "https://ko-fi.com/supporting_observer",
            "stats": stats,
        }
        return web.json_response(info, headers={"Cache-Control": "public, max-age=300"})

    async def public_updates(self, request: web.Request) -> web.Response:
        """Proxy the portfolio's shared devlog so both sites display the same updates."""
        now = monotonic()
        if now >= self._public_updates_cache_until:
            source_url = os.getenv(
                "OBSERVER_DEVLOG_URL",
                "https://my-website.rockus26.workers.dev/observer-devlog.json",
            ).strip()
            try:
                if self.session is None:
                    raise aiohttp.ClientError("HTTP client is not ready")
                async with self.session.get(source_url) as response:
                    if response.status != 200:
                        raise aiohttp.ClientError(f"Devlog returned HTTP {response.status}")
                    payload = await response.json(content_type=None)
                if not isinstance(payload, list):
                    raise ValueError("Devlog response must be a JSON list")
                updates = []
                for item in payload[:50]:
                    if not isinstance(item, dict):
                        continue
                    updates.append({
                        "date": str(item.get("date", ""))[:32],
                        "type": str(item.get("type", "Update"))[:40],
                        "title": str(item.get("title", "Untitled update"))[:200],
                        "description": str(item.get("description", ""))[:5000],
                    })
                self._public_updates_cache = updates
                self._public_updates_cache_until = monotonic() + 300
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
                logger.warning("Could not refresh public Observer devlog (%s)", type(error).__name__)
                self._public_updates_cache_until = monotonic() + 60
                if not self._public_updates_cache:
                    raise web.HTTPBadGateway(text="Recent updates are temporarily unavailable")
        return web.json_response(
            {"updates": self._public_updates_cache},
            headers={"Cache-Control": "public, max-age=60"},
        )

    def _get_session(self, request: web.Request) -> dict:
        key = request.cookies.get("observer_session", "")
        session = self._load_session(key)
        if session is None:
            raise web.HTTPUnauthorized(text="Sign in with Discord to continue")
        return session

    def _load_session(self, key: str) -> dict | None:
        if not key:
            return None
        session = self.sessions.get(key)
        if session is None:
            with connect_sqlite(DB_PATH) as db:
                row = db.execute(
                    "SELECT user_json, guilds_json, expires_at FROM activity_sessions WHERE session_id = ?",
                    (_session_storage_key(key),),
                ).fetchone()
            if row is None:
                return None
            try:
                session = {
                    "user": json.loads(row["user_json"]),
                    "guilds": json.loads(row["guilds_json"]),
                    "expires_at": float(row["expires_at"]),
                }
            except (TypeError, ValueError, json.JSONDecodeError):
                session = None
        if session is None or session.get("expires_at", 0) <= datetime.now(timezone.utc).timestamp():
            self.sessions.pop(key, None)
            with connect_sqlite(DB_PATH) as db:
                db.execute("DELETE FROM activity_sessions WHERE session_id = ?", (_session_storage_key(key),))
            return None
        self.sessions[key] = session
        return session

    async def session_info(self, request: web.Request) -> web.Response:
        key = request.cookies.get("observer_session", "")
        session = self._load_session(key)
        if session is None:
            return web.json_response({"signed_in": False}, headers={"Cache-Control": "no-store"})
        user = session["user"]
        return web.json_response({
            "signed_in": True,
            "user": {"id": user.get("id"), "username": user.get("global_name") or user.get("username"), "avatar": user.get("avatar")},
        }, headers={"Cache-Control": "no-store"})

    async def diary_data(self, request: web.Request) -> web.Response:
        """Return only the signed-in user's private bookmarks and reminders."""
        session = self._get_session(request)
        try:
            user_id = int(session["user"].get("id", 0))
        except (TypeError, ValueError):
            raise web.HTTPUnauthorized(text="Sign in through Discord to continue")
        if user_id <= 0:
            raise web.HTTPUnauthorized(text="Sign in through Discord to continue")

        with connect_sqlite(DB_PATH) as db:
            bookmark_rows = db.execute(
                "SELECT id, content, attachment_urls, message_url, bookmarked_at, original_timestamp "
                "FROM bookmarks WHERE user_id = ? ORDER BY bookmarked_at DESC LIMIT 100",
                (user_id,),
            ).fetchall()
            reminder_rows = db.execute(
                "SELECT id, content, next_send_at, created_at, source_url "
                "FROM reminders WHERE user_id = ? AND acknowledged = 0 ORDER BY next_send_at ASC LIMIT 100",
                (user_id,),
            ).fetchall()
        bookmarks = [dict(row) for row in bookmark_rows]
        reminders = [dict(row) for row in reminder_rows]
        return web.json_response(
            {"bookmarks": bookmarks, "reminders": reminders},
            headers={"Cache-Control": "no-store", "Vary": "Cookie"},
        )

    async def get_user_preferences(self, request: web.Request) -> web.Response:
        session = self._get_session(request)
        user_id = str(session["user"].get("id", ""))
        all_themes_unlocked = user_id in ALL_THEME_OWNER_IDS
        with connect_sqlite(DB_PATH) as db:
            row = db.execute(
                "SELECT theme, theme_unlocked, christmas_unlocked FROM website_user_preferences WHERE discord_user_id = ?",
                (user_id,),
            ).fetchone()
        return web.json_response(
            {
                "exists": row is not None,
                "theme": row["theme"] if row and isinstance(row["theme"], str) and re.fullmatch(r"[a-z][a-z0-9-]{0,31}", row["theme"]) else "observer",
                "theme_unlocked": bool(row["theme_unlocked"]) if row else False,
                "christmas_unlocked": bool(row["christmas_unlocked"]) if row else False,
                "all_themes_unlocked": all_themes_unlocked,
            },
            headers={"Cache-Control": "no-store"},
        )

    async def save_user_preferences(self, request: web.Request) -> web.Response:
        session = self._get_session(request)
        try:
            payload = await request.json()
        except (json.JSONDecodeError, ValueError):
            raise web.HTTPBadRequest(text="Theme preferences must be valid JSON")
        if not isinstance(payload, dict):
            raise web.HTTPBadRequest(text="Theme preferences must be an object")
        theme = payload.get("theme", "observer")
        if not isinstance(theme, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", theme):
            raise web.HTTPBadRequest(text="Choose a valid theme")
        unlocked = payload.get("theme_unlocked") is True
        christmas_unlocked = payload.get("christmas_unlocked") is True
        user_id = str(session["user"].get("id", ""))
        with connect_sqlite(DB_PATH) as db:
            db.execute(
                """INSERT INTO website_user_preferences (discord_user_id, theme, theme_unlocked, christmas_unlocked)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(discord_user_id) DO UPDATE SET
                       theme = excluded.theme,
                       theme_unlocked = MAX(website_user_preferences.theme_unlocked, excluded.theme_unlocked),
                       christmas_unlocked = MAX(website_user_preferences.christmas_unlocked, excluded.christmas_unlocked),
                       updated_at = CURRENT_TIMESTAMP""",
                (user_id, theme, int(unlocked), int(christmas_unlocked)),
            )
        return web.json_response({"ok": True, "theme": theme, "theme_unlocked": unlocked, "christmas_unlocked": christmas_unlocked}, headers={"Cache-Control": "no-store"})

    async def _user_guilds(self, session: dict) -> list[dict]:
        if "guilds" in session:
            return session["guilds"]
        assert self.session is not None
        if monotonic() > session["expires_at"] - 30:
            refresh_token = session.get("refresh_token")
            if not refresh_token:
                raise web.HTTPUnauthorized(text="Your Discord session expired. Sign in again.")
            try:
                async with self.session.post(
                    "https://discord.com/api/oauth2/token",
                    data={"client_id": self.client_id, "client_secret": self.client_secret,
                          "grant_type": "refresh_token", "refresh_token": refresh_token},
                ) as response:
                    tokens = await response.json()
                    if response.status != 200:
                        raise web.HTTPUnauthorized(text="Your Discord session expired. Sign in again.")
                session["access_token"] = tokens["access_token"]
                session["refresh_token"] = tokens.get("refresh_token", refresh_token)
                session["expires_at"] = monotonic() + int(tokens.get("expires_in", 3600))
            except (aiohttp.ClientError, asyncio.TimeoutError):
                logger.exception("Discord OAuth token refresh failed")
                raise web.HTTPBadGateway(text="Discord is temporarily unavailable")
        try:
            async with self.session.get(
                "https://discord.com/api/users/@me/guilds",
                headers={"Authorization": f"Bearer {session['access_token']}"},
            ) as response:
                data = await response.json()
                if response.status == 401:
                    raise web.HTTPUnauthorized(text="Your Discord session expired. Sign in again.")
                if response.status != 200:
                    raise web.HTTPBadGateway(text="Could not load your Discord servers")
                return data
        except (aiohttp.ClientError, asyncio.TimeoutError):
            logger.exception("Could not load Discord server list")
            raise web.HTTPBadGateway(text="Discord is temporarily unavailable")

    async def servers(self, request: web.Request) -> web.Response:
        session = self._get_session(request)
        try:
            await asyncio.wait_for(self.bot.wait_until_ready(), timeout=15)
        except asyncio.TimeoutError:
            raise web.HTTPServiceUnavailable(text="Observer is connecting to Discord. Try again shortly.")
        items = []
        user_id = int(session["user"].get("id", 0))
        for guild in await self._user_guilds(session):
            try:
                guild_id = int(guild["id"])
            except (KeyError, TypeError, ValueError):
                continue
            bot_guild = self.bot.get_guild(guild_id)
            can_moderate = self._oauth_can_moderate(guild)
            can_send_embeds = bool(bot_guild and (
                user_id == BOT_OWNER_ID
                or guild.get("owner") is True
            ))
            if not can_moderate and not can_send_embeds:
                continue
            items.append({
                "id": str(guild_id),
                "name": guild.get("name", "Discord server"),
                "icon": guild.get("icon"),
                "bot_present": bot_guild is not None,
                "is_owner": guild.get("owner") is True,
                "can_moderate": can_moderate,
                "can_send_embeds": can_send_embeds,
            })
        items.sort(key=lambda item: (not item["bot_present"], item["name"].casefold()))
        return web.json_response({"servers": items, "invite_url": self._bot_invite_url()}, headers={"Cache-Control": "no-store"})

    async def _require_custom_embed_access(
        self, request: web.Request, guild_id: int | None = None
    ) -> tuple[dict, discord.Guild]:
        session = self._get_session(request)
        try:
            resolved_guild_id = guild_id or int(request.match_info["guild_id"])
        except (KeyError, TypeError, ValueError):
            raise web.HTTPBadRequest(text="A valid server ID is required")
        guild = self.bot.get_guild(resolved_guild_id)
        if guild is None:
            raise web.HTTPNotFound(text="Observer is not in that server")
        user_id = int(session["user"].get("id", 0))
        if user_id not in (BOT_OWNER_ID, guild.owner_id):
            raise web.HTTPForbidden(text="Only the server owner or Observer bot owner can send custom messages")
        return session, guild

    async def custom_embed_info(self, request: web.Request) -> web.Response:
        _, guild = await self._require_custom_embed_access(request)
        bot_member = guild.me
        channels = []
        for channel in guild.text_channels:
            permissions = channel.permissions_for(bot_member) if bot_member else None
            if permissions and permissions.view_channel and permissions.send_messages and permissions.read_message_history:
                channels.append({"id": str(channel.id), "name": channel.name, "category": channel.category.name if channel.category else "", "can_embed": permissions.embed_links})
        with connect_sqlite(DB_PATH) as db:
            saved_messages = db.execute(
                """SELECT channel_id, message_id, style, payload_json, updated_at
                   FROM custom_embed_messages WHERE guild_id = ? ORDER BY updated_at DESC LIMIT 5""",
                (guild.id,),
            ).fetchall()
        messages = []
        for row in saved_messages:
            channel = guild.get_channel(row["channel_id"])
            if channel is None:
                continue
            try:
                payload = json.loads(row["payload_json"])
            except (TypeError, ValueError):
                payload = {}
            messages.append({
                "url": f"https://discord.com/channels/{guild.id}/{row['channel_id']}/{row['message_id']}",
                "style": row["style"],
                "title": payload.get("title", ""),
                "channel_name": channel.name,
                "updated_at": row["updated_at"],
            })
        return web.json_response({
            "guild": {"id": str(guild.id), "name": guild.name, "icon": guild.icon.key if guild.icon else None},
            "channels": channels,
            "messages": messages,
        }, headers={"Cache-Control": "no-store"})

    async def custom_embed_message(self, request: web.Request) -> web.Response:
        _, guild = await self._require_custom_embed_access(request)
        message_url = request.query.get("url", "")
        parts = _parse_discord_message_url(message_url)
        if not parts:
            raise web.HTTPBadRequest(text="Enter a Discord message link")
        url_guild_id, channel_id, message_id = parts
        if url_guild_id != guild.id:
            raise web.HTTPBadRequest(text="That message link is for a different server")
        with connect_sqlite(DB_PATH) as db:
            row = db.execute(
                """SELECT style, payload_json FROM custom_embed_messages
                   WHERE guild_id = ? AND channel_id = ? AND message_id = ?""",
                (guild.id, channel_id, message_id),
            ).fetchone()
        if row is None:
            raise web.HTTPNotFound(text="That message is not saved by Observer’s custom sender")
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            raise web.HTTPNotFound(text="The message channel is no longer available")
        try:
            message = await channel.fetch_message(message_id)
        except discord.NotFound:
            raise web.HTTPNotFound(text="That Discord message no longer exists")
        except discord.Forbidden:
            raise web.HTTPForbidden(text="Observer cannot view that message")
        if not self.bot.user or message.author.id != self.bot.user.id:
            raise web.HTTPForbidden(text="Observer can only edit its own saved messages")
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            raise web.HTTPBadGateway(text="Saved message details could not be read")
        image_names = payload.get("image_attachments")
        if not isinstance(image_names, list):
            image_names = [payload.get("image_attachment", "")]
        image_names = {name for name in image_names if isinstance(name, str) and name}
        return web.json_response({
            "ok": True,
            "message_url": message.jump_url,
            "channel_id": str(channel_id),
            "style": row["style"],
            "payload": payload,
            "image_preview_urls": [
                attachment.url for attachment in message.attachments
                if attachment.filename in image_names
            ],
        }, headers={"Cache-Control": "no-store"})

    async def send_custom_embed(self, request: web.Request) -> web.Response:
        session, guild = await self._require_custom_embed_access(request)
        try:
            uploaded_images = []
            if request.content_type == "multipart/form-data":
                reader = await request.multipart()
                payload = None
                while part := await reader.next():
                    if part.name == "payload":
                        try:
                            payload = json.loads(await part.text())
                        except (ValueError, TypeError):
                            raise web.HTTPBadRequest(text="Invalid embed details")
                    elif part.name == "image_file":
                        if len(uploaded_images) >= CUSTOM_EMBED_IMAGE_MAX_COUNT:
                            raise web.HTTPBadRequest(text="Upload up to 10 images per message")
                        uploaded_images.append((await part.read(decode=False), part.filename or "image"))
            else:
                payload = await request.json()
        except web.HTTPException:
            raise
        except (ValueError, TypeError):
            raise web.HTTPBadRequest(text="Invalid request body")
        if not isinstance(payload, dict):
            raise web.HTTPBadRequest(text="Invalid embed details")

        style = payload.get("style", "embed")
        if not isinstance(style, str) or style not in {"embed", "card"}:
            raise web.HTTPBadRequest(text="Choose either embed or card format")
        title = payload.get("title", "")
        description = payload.get("description", "")
        content = payload.get("content", "")
        author_name = payload.get("author_name", "")
        author_url = payload.get("author_url", "")
        author_icon_url = payload.get("author_icon_url", "")
        title_url = payload.get("title_url", "")
        thumbnail_url = payload.get("thumbnail_url", "")
        footer = payload.get("footer", "")
        footer_icon_url = payload.get("footer_icon_url", "")
        image_url = payload.get("image_url", "")
        color = payload.get("color", "#42d7e8")
        message_url = payload.get("message_url", "")
        timestamp = payload.get("timestamp", False)
        fields = payload.get("fields", [])
        button_values = [payload.get(f"button_{index}_{part}", "") for index in range(1, 4) for part in ("label", "url", "style")]
        text_values = (title, description, content, author_name, author_url, author_icon_url, title_url, thumbnail_url, footer, footer_icon_url, image_url, color, message_url, *button_values)
        if not all(isinstance(value, str) for value in text_values):
            raise web.HTTPBadRequest(text="Embed fields must be text")
        image_files = []
        image_attachment_names = []
        total_image_bytes = 0
        used_image_names = set()
        for uploaded_image, uploaded_filename in uploaded_images:
            total_image_bytes += len(uploaded_image)
            if not uploaded_image or len(uploaded_image) > CUSTOM_EMBED_IMAGE_MAX_BYTES:
                raise web.HTTPBadRequest(text="Each image must be 8 MB or smaller")
            if total_image_bytes > CUSTOM_EMBED_IMAGE_TOTAL_MAX_BYTES:
                raise web.HTTPBadRequest(text="Uploaded images must total 25 MB or less")
            try:
                with Image.open(BytesIO(uploaded_image)) as uploaded:
                    uploaded.verify()
                    image_format = uploaded.format
            except Exception:
                raise web.HTTPBadRequest(text="Choose a valid image file")
            extension = {"JPEG": ".jpg", "PNG": ".png", "GIF": ".gif", "WEBP": ".webp"}.get(image_format)
            if extension is None:
                raise web.HTTPBadRequest(text="Use a PNG, JPG, GIF, or WebP image")
            raw_name = (uploaded_filename or "image").replace("\\", "/").rsplit("/", 1)[-1]
            stem = re.sub(r"[^A-Za-z0-9_-]+", "_", Path(raw_name).stem).strip("_") or "image"
            base_name = f"{stem[:76]}{extension}"
            attachment_name = base_name
            suffix = 2
            while attachment_name.casefold() in used_image_names:
                attachment_name = f"{stem[:70]}_{suffix}{extension}"
                suffix += 1
            used_image_names.add(attachment_name.casefold())
            image_attachment_names.append(attachment_name)
            image_files.append(discord.File(BytesIO(uploaded_image), filename=attachment_name))
        if not isinstance(timestamp, bool) or not isinstance(fields, list) or len(fields) > 25:
            raise web.HTTPBadRequest(text="Embed timestamp or fields are invalid")
        normalized_fields = []
        for field in fields:
            if not isinstance(field, dict):
                raise web.HTTPBadRequest(text="Embed fields must be objects")
            name, value, inline = field.get("name"), field.get("value"), field.get("inline", False)
            if not isinstance(name, str) or not isinstance(value, str) or not isinstance(inline, bool):
                raise web.HTTPBadRequest(text="Embed field names and values must be text")
            name, value = name.strip(), value.strip()
            if not name or not value or len(name) > 256 or len(value) > 1024:
                raise web.HTTPBadRequest(text="Each embed field needs a name under 256 characters and a value under 1,024 characters")
            normalized_fields.append({"name": name, "value": value, "inline": inline})
        if len(title) > 256 or len(description) > 4096 or len(content) > 2000 or len(author_name) > 256 or len(footer) > 2048:
            raise web.HTTPBadRequest(text="Embed title, description, message content, author, or footer is too long")
        if style == "embed" and sum((len(title), len(description), len(author_name), len(footer), *(len(field["name"]) + len(field["value"]) for field in normalized_fields))) > 6000:
            raise web.HTTPBadRequest(text="Embed text must total 6,000 characters or fewer")
        if style == "card" and not title.strip() and not description.strip():
            raise web.HTTPBadRequest(text="Add a title or description to the card")
        if style == "embed" and not title.strip() and not description.strip() and not normalized_fields:
            raise web.HTTPBadRequest(text="Add a title, description, or at least one embed field")
        for label, url_value in (
            ("Title URL", title_url), ("Author URL", author_url), ("Author icon URL", author_icon_url),
            ("Thumbnail URL", thumbnail_url), ("Footer icon URL", footer_icon_url), ("Image URL", image_url),
        ):
            if len(url_value) > 1000:
                raise web.HTTPBadRequest(text=f"{label} is too long")
            if url_value:
                parsed_url = urlparse(url_value)
                if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
                    raise web.HTTPBadRequest(text=f"{label} must start with http:// or https://")
        if title_url.strip() and not title.strip():
            raise web.HTTPBadRequest(text="A title is required when using a title URL")
        if (author_url.strip() or author_icon_url.strip()) and not author_name.strip():
            raise web.HTTPBadRequest(text="An author name is required when using an author URL or icon")
        if footer_icon_url.strip() and not footer.strip():
            raise web.HTTPBadRequest(text="Footer text is required when using a footer icon")
        edit_parts = _parse_discord_message_url(message_url) if message_url.strip() else None
        if message_url.strip() and not edit_parts:
            raise web.HTTPBadRequest(text="Enter a valid Discord message URL")
        try:
            selected_channel_id = int(payload.get("channel_id", ""))
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text="Choose a channel")
        if edit_parts:
            edit_guild_id, edit_channel_id, edit_message_id = edit_parts
            if edit_guild_id != guild.id:
                raise web.HTTPBadRequest(text="That message link is for a different server")
            if selected_channel_id != edit_channel_id:
                raise web.HTTPBadRequest(text="Choose the same channel as the message link")
            channel_id = edit_channel_id
        else:
            channel_id = selected_channel_id
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            raise web.HTTPBadRequest(text="Choose a text channel in this server")
        permissions = channel.permissions_for(guild.me) if guild.me else None
        if not permissions or not permissions.view_channel or not permissions.send_messages or not permissions.read_message_history:
            raise web.HTTPForbidden(text="Observer needs View Channel, Send Messages, and Read Message History permissions in that channel")

        if style == "embed":
            if not permissions.embed_links:
                raise web.HTTPForbidden(text="Observer needs Embed Links permission in that channel")
            if not re.fullmatch(r"#?[0-9a-fA-F]{6}", color):
                raise web.HTTPBadRequest(text="Choose a valid six-digit hex color")
            message_embed = discord.Embed(
                title=title.strip() or None,
                description=description.strip() or None,
                url=title_url.strip() or None,
                color=int(color.removeprefix("#"), 16),
            )
            if author_name.strip():
                message_embed.set_author(
                    name=author_name.strip(),
                    url=author_url.strip() or None,
                    icon_url=author_icon_url.strip() or None,
                )
            for field in normalized_fields:
                message_embed.add_field(name=field["name"], value=field["value"], inline=field["inline"])
            if footer.strip():
                message_embed.set_footer(text=footer.strip(), icon_url=footer_icon_url.strip() or None)
            if timestamp:
                message_embed.timestamp = datetime.now(timezone.utc)
            if thumbnail_url.strip():
                message_embed.set_thumbnail(url=thumbnail_url.strip())
            image_refs = (
                [f"attachment://{name}" for name in image_attachment_names]
                or ([image_url] if image_url else [])
            )
            if image_refs:
                message_embed.set_image(url=image_refs[0])
            if len(image_refs) > 1:
                extra_embeds = []
                for image_ref in image_refs[1:]:
                    image_embed = discord.Embed()
                    image_embed.set_image(url=image_ref)
                    extra_embeds.append(image_embed)
                send_kwargs = {"content": content.strip() or None, "embeds": [message_embed, *extra_embeds]}
            else:
                send_kwargs = {"content": content.strip() or None, "embed": message_embed}
        else:
            card_text = "\n\n".join(part for part in (
                f"# {title.strip()}" if title.strip() else "",
                description.strip(),
            ) if part)
            if len(card_text) > 4000:
                raise web.HTTPBadRequest(text="Card title and description must total 4,000 characters or fewer")
            for index in range(1, 4):
                label = payload.get(f"button_{index}_label", "")
                url = payload.get(f"button_{index}_url", "")
                button_style = payload.get(f"button_{index}_style", "secondary") or "secondary"
                label, url = label.strip(), url.strip()
                if not isinstance(button_style, str) or button_style not in {"primary", "secondary", "success", "danger"}:
                    raise web.HTTPBadRequest(text="Choose a valid button color")
                if bool(label) != bool(url):
                    raise web.HTTPBadRequest(text="Each link button needs both a label and a URL")
                if label:
                    parsed_button_url = urlparse(url)
                    if len(label) > 80 or len(url) > 512 or parsed_button_url.scheme not in {"http", "https"} or not parsed_button_url.netloc:
                        raise web.HTTPBadRequest(text="Link buttons need a label under 80 characters and a valid http(s) URL")
            image_refs = (
                [f"attachment://{name}" for name in image_attachment_names]
                or ([image_url] if image_url else [])
            )
            view, has_custom_buttons = _custom_card_view({**payload, "image_urls": image_refs})
            send_kwargs = {"view": view}
        saved_payload = {
            "channel_id": str(channel.id),
            "style": style,
            "title": title.strip(),
            "description": description.strip(),
            "content": content.strip(),
            "author_name": author_name.strip(),
            "author_url": author_url.strip(),
            "author_icon_url": author_icon_url.strip(),
            "title_url": title_url.strip(),
            "thumbnail_url": thumbnail_url.strip(),
            "footer": footer.strip(),
            "footer_icon_url": footer_icon_url.strip(),
            "image_url": "" if image_attachment_names else image_url.strip(),
            "image_attachment": image_attachment_names[0] if image_attachment_names else "",
            "image_attachments": image_attachment_names,
            "color": color.strip(),
            "timestamp": timestamp,
            "fields": normalized_fields,
            **{
                f"button_{index}_{part}": payload.get(f"button_{index}_{part}", "").strip()
                for index in range(1, 4)
                for part in ("label", "url", "style")
            },
        }
        try:
            if edit_parts:
                with connect_sqlite(DB_PATH) as db:
                    saved = db.execute(
                        """SELECT style, payload_json FROM custom_embed_messages
                           WHERE guild_id = ? AND channel_id = ? AND message_id = ?""",
                        (guild.id, channel.id, edit_message_id),
                    ).fetchone()
                if saved is None:
                    raise web.HTTPNotFound(text="That message is not saved by Observer’s custom sender")
                if saved["style"] != style:
                    raise web.HTTPBadRequest(text="Discord does not allow switching the format of an existing message")
                message = await channel.fetch_message(edit_message_id)
                if not self.bot.user or message.author.id != self.bot.user.id:
                    raise web.HTTPForbidden(text="Observer can only edit its own saved messages")
                try:
                    previous_payload = json.loads(saved["payload_json"] or "{}")
                except (TypeError, ValueError):
                    previous_payload = {}
                existing_attachments = previous_payload.get("image_attachments")
                if not isinstance(existing_attachments, list):
                    existing_attachments = [previous_payload.get("image_attachment", "")]
                existing_attachments = [name for name in existing_attachments if isinstance(name, str) and name]
                if image_attachment_names:
                    saved_payload["image_attachments"] = image_attachment_names
                    saved_payload["image_attachment"] = image_attachment_names[0]
                    image_refs = [f"attachment://{name}" for name in image_attachment_names]
                elif image_url.strip():
                    saved_payload["image_attachments"] = []
                    saved_payload["image_attachment"] = ""
                    image_refs = [image_url.strip()]
                elif existing_attachments:
                    saved_payload["image_attachments"] = existing_attachments
                    saved_payload["image_attachment"] = existing_attachments[0]
                    image_refs = [f"attachment://{name}" for name in existing_attachments]
                else:
                    saved_payload["image_attachments"] = []
                    saved_payload["image_attachment"] = ""
                    image_refs = []
                if style == "embed":
                    message_embed.set_image(url=None)
                    if image_refs:
                        message_embed.set_image(url=image_refs[0])
                    if len(image_refs) > 1:
                        extra_embeds = []
                        for image_ref in image_refs[1:]:
                            image_embed = discord.Embed()
                            image_embed.set_image(url=image_ref)
                            extra_embeds.append(image_embed)
                        send_kwargs.pop("embed", None)
                        send_kwargs["embeds"] = [message_embed, *extra_embeds]
                    else:
                        send_kwargs.pop("embeds", None)
                        send_kwargs["embed"] = message_embed
                else:
                    view, has_custom_buttons = _custom_card_view({**saved_payload, "image_urls": image_refs})
                    send_kwargs["view"] = view
                if image_files:
                    attachments = image_files
                elif existing_attachments and image_url.strip():
                    attachments = []
                else:
                    attachments = list(message.attachments)
                await message.edit(**send_kwargs, attachments=attachments, allowed_mentions=discord.AllowedMentions.none())
                action = "updated"
            else:
                if image_files:
                    send_kwargs["files"] = image_files
                message = await channel.send(**send_kwargs, allowed_mentions=discord.AllowedMentions.none())
                action = "sent"
            if style == "card" and has_custom_buttons:
                self.bot.add_view(view, message_id=message.id)
            with connect_sqlite(DB_PATH) as db:
                db.execute(
                    """INSERT INTO custom_embed_messages
                       (guild_id, channel_id, message_id, style, payload_json, created_by, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                       ON CONFLICT(guild_id, message_id) DO UPDATE SET
                         channel_id = excluded.channel_id,
                         style = excluded.style,
                         payload_json = excluded.payload_json,
                         updated_at = CURRENT_TIMESTAMP""",
                    (guild.id, channel.id, message.id, style, json.dumps(saved_payload), int(session["user"].get("id", 0))),
                )
        except web.HTTPException:
            raise
        except discord.Forbidden:
            raise web.HTTPForbidden(text="Observer cannot send this message in that channel")
        except discord.NotFound:
            raise web.HTTPNotFound(text="The Discord message or channel no longer exists")
        except discord.HTTPException:
            logger.exception("Failed to send custom %s in guild %s", style, guild.id)
            raise web.HTTPBadGateway(text="Discord could not send the message")
        image_preview_urls = [
            attachment.url for attachment in message.attachments
            if attachment.filename in set(saved_payload.get("image_attachments", []))
        ]
        return web.json_response({"ok": True, "action": action, "message_url": message.jump_url, "image_preview_urls": image_preview_urls}, headers={"Cache-Control": "no-store"})

    @staticmethod
    def _oauth_can_moderate(guild: dict) -> bool:
        if guild.get("owner") is True:
            return True
        try:
            permissions = int(guild.get("permissions", "0"))
        except (TypeError, ValueError):
            return False
        # Administrator, Manage Server, Manage Messages, Moderate Members,
        # Kick Members, or Ban Members are sufficient for report review.
        return bool(permissions & ((1 << 3) | (1 << 5) | (1 << 13) | (1 << 40) | (1 << 1) | (1 << 2)))

    async def _moderator_guild(self, request: web.Request) -> tuple[dict, discord.Guild]:
        session = self._get_session(request)
        try:
            guild_id = int(request.match_info["guild_id"])
        except (KeyError, TypeError, ValueError):
            raise web.HTTPBadRequest(text="A valid server ID is required")
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            raise web.HTTPNotFound(text="Observer is not in that server")
        user_id = str(session["user"].get("id", ""))
        if str(guild.owner_id) == user_id:
            return session, guild
        oauth_guild = next((item for item in session.get("guilds", []) if str(item.get("id")) == str(guild_id)), None)
        if oauth_guild and self._oauth_can_moderate(oauth_guild):
            return session, guild
        try:
            member = await guild.fetch_member(int(user_id))
        except (discord.HTTPException, TypeError, ValueError):
            raise web.HTTPForbidden(text="You need server moderation permissions to view reports")
        perms = member.guild_permissions
        if any((perms.administrator, perms.manage_guild, perms.manage_messages, perms.moderate_members, perms.kick_members, perms.ban_members)):
            return session, guild
        role_ids = {role.id for role in member.roles}
        for module, key in (("moderation", "mod_role"), ("moderation", "head_mod_role"), ("bot", "staff_role"), ("report_msg", "staff_role")):
            try:
                role_id = int(self.bot.setup_store.get(guild_id, module, key))
            except (TypeError, ValueError):
                continue
            if role_id in role_ids:
                return session, guild
        raise web.HTTPForbidden(text="You need server moderation permissions to view reports")

    async def mod_dashboard(self, request: web.Request) -> web.Response:
        session, guild = await self._moderator_guild(request)
        raw_channel_id = self.bot.setup_store.get(guild.id, "report_msg", "report_channel")
        try:
            channel_id = int(raw_channel_id)
        except (TypeError, ValueError):
            channel_id = 0
        channel = guild.get_channel(channel_id) if channel_id else None
        reports = []
        if isinstance(channel, (discord.TextChannel, discord.Thread)):
            try:
                async for message in channel.history(limit=100):
                    if not message.embeds or message.embeds[0].title != "New Message Report":
                        continue
                    embed = message.embeds[0]
                    fields = {field.name.casefold(): field.value for field in embed.fields}
                    target_raw = fields.get("message author", "")
                    target_match = re.search(r"`(\d{15,22})`", target_raw)
                    target_id = target_match.group(1) if target_match else ""
                    member = guild.get_member(int(target_id)) if target_id.isdigit() else None
                    claimed_fields = [field for field in embed.fields if field.name.casefold() == "claimed by"]
                    claimed_id = next(
                        (user_id for field in reversed(claimed_fields) if (user_id := _report_user_id(field.value))),
                        None,
                    )
                    # A claim removes the report from the website queue and is
                    # counted with closed reports there. Discord keeps its own
                    # claim/unclaim controls for the assigned moderator.
                    accepted = "accepted by staff" in fields
                    closed = accepted
                    report_status = "closed" if accepted else "claimed" if claimed_fields else "open"
                    claimed_member = guild.get_member(int(claimed_id)) if claimed_id else None
                    accepted_raw = fields.get("accepted by staff", "")
                    accepted_match = re.search(r"<@!?(\d{15,22})>", accepted_raw)
                    accepted_id = accepted_match.group(1) if accepted_match else None
                    accepted_member = guild.get_member(int(accepted_id)) if accepted_id else None
                    escalated_raw = fields.get("escalated by", "")
                    escalated_match = re.search(r"\((\d{15,22})\)", escalated_raw)
                    escalated_id = escalated_match.group(1) if escalated_match else None
                    escalated_member = guild.get_member(int(escalated_id)) if escalated_id else None
                    message_link = fields.get("message link", "")
                    linked_message_match = re.search(
                        r"https?://(?:canary\.|ptb\.)?discord(?:app)?\.com/channels/\d+/\d+/(\d{15,22})",
                        message_link,
                    )
                    reports.append({
                        "id": str(message.id),
                        "target_name": member.display_name if member else (f"User {target_id}" if target_id else "Unknown member"),
                        "target_id": target_id,
                        "channel": fields.get("channel", "").split(" ", 1)[0],
                        "reason": fields.get("reason", "No reason provided"),
                        "created_at": message.created_at.isoformat(),
                        "url": message.jump_url,
                        "status": report_status,
                        "claimed": bool(claimed_fields),
                        "claimed_by": claimed_id,
                        "claimed_by_name": claimed_member.display_name if claimed_member else (f"User {claimed_id}" if claimed_id else None),
                        "accepted": accepted,
                        "accepted_by_name": accepted_member.display_name if accepted_member else (f"User {accepted_id}" if accepted_id else None),
                        "escalated_by_name": escalated_member.display_name if escalated_member else (f"User {escalated_id}" if escalated_id else None),
                        "reported_message_id": linked_message_match.group(1) if linked_message_match else None,
                        "linked_actions": [],
                    })
            except discord.Forbidden:
                raise web.HTTPServiceUnavailable(text="Observer needs permission to view the configured reports channel")
            except discord.HTTPException:
                raise web.HTTPBadGateway(text="Could not load reports from Discord")
        visible_reports = reports
        source_ids = sorted({
            report["reported_message_id"]
            for report in visible_reports
            if report["reported_message_id"]
        })
        if source_ids:
            with connect_sqlite(DB_PATH) as db:
                case_table = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='moderation_cases'"
                ).fetchone()
                if case_table:
                    placeholders = ",".join("?" for _ in source_ids)
                    rows = db.execute(
                        "SELECT case_number, case_type, target_id, moderator_id, reason, status, created_at, source_message_id "
                        f"FROM moderation_cases WHERE guild_id=? AND source_message_id IN ({placeholders}) "
                        "ORDER BY id DESC",
                        (guild.id, *[int(source_id) for source_id in source_ids]),
                    ).fetchall()
                    linked_by_message = {}
                    for row in rows:
                        target = guild.get_member(int(row["target_id"]))
                        moderator = guild.get_member(int(row["moderator_id"])) if row["moderator_id"] else None
                        linked_by_message.setdefault(str(row["source_message_id"]), []).append({
                            "case_number": row["case_number"],
                            "case_type": row["case_type"],
                            "target_name": target.display_name if target else str(row["target_id"]),
                            "moderator_name": moderator.display_name if moderator else (str(row["moderator_id"]) if row["moderator_id"] else "Observer"),
                            "reason": row["reason"] or "No reason recorded",
                            "status": row["status"],
                            "created_at": row["created_at"],
                        })
                    for report in visible_reports:
                        report["linked_actions"] = linked_by_message.get(report["reported_message_id"], [])

        open_reports = sum(report["status"] == "open" for report in reports)
        claimed_reports = sum(report["status"] == "claimed" for report in reports)
        closed_reports = sum(report["status"] == "closed" for report in reports)
        recent_actions = []
        with connect_sqlite(DB_PATH) as db:
            case_table = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='moderation_cases'"
            ).fetchone()
            if case_table:
                rows = db.execute(
                    "SELECT case_number, case_type, target_id, moderator_id, reason, status, created_at "
                    "FROM moderation_cases WHERE guild_id=? AND case_type!='report' "
                    "ORDER BY id DESC LIMIT 6",
                    (guild.id,),
                ).fetchall()
                for row in rows:
                    target = guild.get_member(int(row["target_id"]))
                    moderator = guild.get_member(int(row["moderator_id"])) if row["moderator_id"] else None
                    recent_actions.append({
                        "case_number": row["case_number"],
                        "case_type": row["case_type"],
                        "target_id": str(row["target_id"]),
                        "target_name": target.display_name if target else str(row["target_id"]),
                        "moderator_name": moderator.display_name if moderator else (str(row["moderator_id"]) if row["moderator_id"] else "Observer"),
                        "reason": row["reason"] or "No reason recorded",
                        "status": row["status"],
                        "created_at": row["created_at"],
                    })
        return web.json_response({
            "guild": {"id": str(guild.id), "name": guild.name, "icon": guild.icon.key if guild.icon else None,
                      "is_owner": str(guild.owner_id) == str(session["user"].get("id", ""))},
            "viewer_id": str(session["user"].get("id", "")),
            "bot_online": self.bot.is_ready(),
            "member_count": guild.member_count or 0,
            "open_reports": open_reports,
            "claimed_reports": claimed_reports,
            "closed_reports": closed_reports,
            "reports": visible_reports,
            "recent_report_reasons": [
                {
                    "reason": report["reason"],
                    "target_name": report["target_name"],
                    "created_at": report["created_at"],
                    "status": report["status"],
                    "url": report["url"],
                }
                for report in reports[:5]
            ],
            "recent_actions": recent_actions,
            "reports_configured": bool(channel_id),
            "reports_channel": channel.name if channel else None,
        }, headers={"Cache-Control": "no-store"})

    async def _web_moderation_action(
        self,
        guild: discord.Guild,
        actor: discord.Member,
        action: str,
        target_id: int,
        source_channel_id: int | None,
        source_message_id: int | None,
        reason: str,
        duration_minutes: int | None = None,
    ) -> dict:
        moderation = self.bot.get_cog("ModerationCog")
        if moderation is None:
            raise web.HTTPServiceUnavailable(text="Observer's moderation tools are unavailable")
        from cogs.config import is_bot_owner

        configured_roles = {
            self.bot.setup_store.get(guild.id, "moderation", "mod_role"),
            self.bot.setup_store.get(guild.id, "moderation", "head_mod_role"),
        }
        role_ids = {role.id for role in actor.roles}
        has_mod_role = any(str(role_id).isdigit() and int(role_id) in role_ids for role_id in configured_roles)
        if actor.id != guild.owner_id and not is_bot_owner(actor) and not has_mod_role:
            raise web.HTTPForbidden(text="This action requires the configured moderator or head moderator role")

        target = guild.get_member(target_id)
        if action in {"warn", "timeout"}:
            if target is None:
                try:
                    target = await guild.fetch_member(target_id)
                except discord.NotFound:
                    raise web.HTTPNotFound(text="The reported member is no longer in this server")
                except discord.HTTPException:
                    raise web.HTTPBadGateway(text="Could not load the reported member")
            if target.id == actor.id or target.id == guild.owner_id:
                raise web.HTTPForbidden(text="You cannot moderate yourself or the server owner")
            if actor.id != guild.owner_id and target.top_role >= actor.top_role:
                raise web.HTTPForbidden(text="You cannot moderate a member with equal or higher roles")
            bot_member = guild.me
            if bot_member is not None and target.top_role >= bot_member.top_role:
                raise web.HTTPForbidden(text="Observer cannot act on a member with an equal or higher role")
        elif action == "delete":
            if not source_channel_id or not source_message_id:
                raise web.HTTPConflict(text="The original reported message link is missing")
            source_channel = guild.get_channel(source_channel_id) or guild.get_thread(source_channel_id)
            if source_channel is None:
                try:
                    source_channel = await guild.fetch_channel(source_channel_id)
                except discord.NotFound:
                    raise web.HTTPNotFound(text="The original message channel no longer exists")
            if not isinstance(source_channel, (discord.TextChannel, discord.Thread)):
                raise web.HTTPConflict(text="The original report is not in a deletable text channel")
            bot_member = guild.me
            if bot_member is None or not source_channel.permissions_for(bot_member).manage_messages:
                raise web.HTTPForbidden(text="Observer needs Manage Messages in the original message channel")
            if target is None:
                try:
                    target = await self.bot.fetch_user(target_id)
                except discord.HTTPException:
                    raise web.HTTPBadGateway(text="Observer could not load the reported member profile")
            try:
                source_message = await source_channel.fetch_message(source_message_id)
            except discord.NotFound:
                raise web.HTTPConflict(text="The original reported message has already been deleted")
            try:
                await source_message.delete(reason=f"Deleted after report review by {actor}: {reason}")
            except discord.Forbidden:
                raise web.HTTPForbidden(text="Observer cannot delete the original message")
            except discord.HTTPException:
                raise web.HTTPBadGateway(text="Discord rejected deletion of the original message")
        else:
            raise web.HTTPBadRequest(text="Unsupported moderation action")

        if action == "timeout":
            if duration_minutes is None or not 1 <= duration_minutes <= 40320:
                raise web.HTTPBadRequest(text="Timeout duration must be between 1 and 40,320 minutes")
            expires = discord.utils.utcnow() + timedelta(minutes=duration_minutes)
            try:
                await target.timeout(expires, reason=reason)
            except discord.Forbidden:
                raise web.HTTPForbidden(text="Observer cannot timeout this member")
            except discord.HTTPException:
                raise web.HTTPBadGateway(text="Discord rejected the timeout")
            from moderation_notifications import dm_moderation_action
            await dm_moderation_action(target, guild, f"Timeout for {duration_minutes} minute(s)", reason)
            action_id = moderation.actions.create(guild.id, "timeout", target.id, actor.id)
            case_id = moderation.cases.create_case(
                guild.id, "timeout", target.id, actor.id, reason,
                status="active", action_id=action_id, expires_at=expires.isoformat(),
                source_message_id=source_message_id,
            )
            moderation.mod_stats.increment(guild.id, actor.id, "timeouts")
            await moderation._send_mod_log(guild, "Timeout", actor, target, reason, action_id=action_id, case_id=case_id)
        elif action == "warn":
            from moderation_notifications import dm_moderation_action
            await dm_moderation_action(target, guild, "Warning", reason)
            action_id = moderation.actions.create(guild.id, "warn", target.id, actor.id, status="resolved")
            case_id = moderation.cases.create_case(
                guild.id, "warn", target.id, actor.id, reason,
                status="resolved", action_id=action_id, source_message_id=source_message_id,
            )
            await moderation._send_mod_log(guild, "Warning", actor, target, reason, action_id=action_id, case_id=case_id, undoable=False)
        else:
            action_id = moderation.actions.create(guild.id, "delete", target.id, actor.id, status="resolved")
            case_id = moderation.cases.create_case(
                guild.id, "delete", target.id, actor.id, reason,
                status="resolved", action_id=action_id, source_message_id=source_message_id,
            )
            await moderation._send_mod_log(guild, "Delete reported message", actor, target, reason, action_id=action_id, case_id=case_id, undoable=False)
        case = moderation.cases.get_case(case_id)
        return {"case_number": int(case["case_number"]), "case_id": int(case_id), "action": action}

    async def mod_report_action(self, request: web.Request) -> web.Response:
        session, guild = await self._moderator_guild(request)
        action = request.match_info.get("action", "")
        if action not in {"claim", "unclaim", "accept", "close", "warn", "timeout", "delete", "escalate"}:
            raise web.HTTPNotFound(text="Unknown report action")
        try:
            message_id = int(request.match_info["message_id"])
        except (KeyError, TypeError, ValueError):
            raise web.HTTPBadRequest(text="A valid report ID is required")

        user_id = int(session["user"].get("id", 0))
        try:
            member = guild.get_member(user_id) or await guild.fetch_member(user_id)
        except (discord.HTTPException, ValueError):
            raise web.HTTPForbidden(text="Could not verify your server permissions")
        staff_role_id = self.bot.setup_store.get(guild.id, "report_msg", "staff_role")
        try:
            staff_role_id = int(staff_role_id) if staff_role_id is not None else None
        except (TypeError, ValueError):
            staff_role_id = None
        is_report_staff = user_id == guild.owner_id or (
            member is not None and (
                member.guild_permissions.manage_messages
                or (staff_role_id is not None and any(role.id == staff_role_id for role in member.roles))
            )
        )
        if action in {"claim", "unclaim", "accept", "close", "escalate"} and not is_report_staff:
            raise web.HTTPForbidden(text="You need Manage Messages or the configured report staff role to act on reports")
        payload = {}
        if action in {"warn", "timeout", "delete"}:
            try:
                payload = await request.json()
            except (ValueError, web.HTTPException):
                raise web.HTTPBadRequest(text="Provide a reason and confirm the moderation action")
            if not isinstance(payload, dict):
                raise web.HTTPBadRequest(text="Invalid moderation action")
            if action == "delete" and payload.get("confirm") is not True:
                raise web.HTTPBadRequest(text="Confirm deletion of the original reported message")
            raw_reason = payload.get("reason", "")
            if not isinstance(raw_reason, str) or len(raw_reason) > 1000:
                raise web.HTTPBadRequest(text="Reason must be 1,000 characters or fewer")
            payload["reason"] = raw_reason.strip()
            if action == "timeout":
                duration = payload.get("duration_minutes")
                if type(duration) is not int or not 1 <= duration <= 40320:
                    raise web.HTTPBadRequest(text="Timeout duration must be between 1 and 40,320 minutes")
        elif action == "escalate" and not isinstance(member, discord.Member):
            raise web.HTTPForbidden(text="Could not verify your moderator account")

        report_cog = self.bot.get_cog("ReportMessage")
        if report_cog is None:
            raise web.HTTPServiceUnavailable(text="Observer's report controls are unavailable")
        try:
            report_channel_id = int(report_cog.get_report_channel_id(guild.id) or 0)
        except (TypeError, ValueError):
            report_channel_id = 0
        channel = guild.get_channel(report_channel_id) if report_channel_id else None
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            raise web.HTTPConflict(text="This server has no valid reports channel configured")
        try:
            message = await channel.fetch_message(message_id)
        except discord.NotFound:
            raise web.HTTPNotFound(text="This report could not be found in the configured reports channel")
        except discord.Forbidden:
            raise web.HTTPServiceUnavailable(text="Observer cannot access the reports channel")
        except discord.HTTPException:
            raise web.HTTPBadGateway(text="Could not load this report from Discord")
        if not message.embeds or message.embeds[0].title != "New Message Report":
            raise web.HTTPBadRequest(text="That message is not an Observer report")

        embed = message.embeds[0]
        claimed_fields = [field for field in embed.fields if field.name.casefold() == "claimed by"]
        accepted = any(field.name.casefold() == "accepted by staff" for field in embed.fields)
        claimed_id = next(
            (user_id for field in reversed(claimed_fields) if (user_id := _report_user_id(field.value))),
            None,
        )
        claimed_by = int(claimed_id) if claimed_id else None
        if action not in {"claim", "unclaim"} and claimed_by != user_id:
            if claimed_by is None:
                raise web.HTTPForbidden(text="Claim this report before taking action")
            raise web.HTTPForbidden(text="Only the moderator who claimed this report can take action")
        fields = {field.name.casefold(): field.value for field in embed.fields}
        target_match = re.search(r"\((\d{15,22})\)", fields.get("message author", ""))
        target_id = int(target_match.group(1)) if target_match else None
        if action in {"warn", "timeout", "delete"} and target_id is None:
            raise web.HTTPConflict(text="The report does not contain a valid reported member ID")
        link_match = re.search(r"discord(?:app)?\.com/channels/\d+/(\d+)/(\d{15,22})", fields.get("message link", ""))
        source_channel_id = int(link_match.group(1)) if link_match else None
        source_message_id = int(link_match.group(2)) if link_match else None
        action_result = None
        escalated = any(field.name.casefold() == "escalated by" for field in embed.fields)
        reporter_id = None
        newly_accepted = False
        reopened_accepted = False
        report_cog_member = guild.get_member(user_id)
        display_name = report_cog_member.display_name if report_cog_member else session["user"].get("global_name") or session["user"].get("username", "Moderator")

        if action == "claim":
            if claimed_fields:
                raise web.HTTPConflict(text="This report has already been claimed")
            embed.add_field(name="Claimed by", value=f"<@{user_id}> (`{user_id}`)", inline=False)
            claimed_by = user_id
            report_cog.mod_stats.increment(guild.id, user_id, "reports_claimed")
        elif action == "unclaim":
            if not claimed_fields:
                raise web.HTTPConflict(text="This report is not currently claimed")
            if claimed_by != user_id and user_id != guild.owner_id:
                try:
                    moderator = guild.get_member(user_id) or await guild.fetch_member(user_id)
                except discord.HTTPException:
                    raise web.HTTPForbidden(text="Could not verify your server permissions")
                staff_role = report_cog.get_staff_role_id(guild.id)
                is_configured_staff = staff_role is not None and any(role.id == staff_role for role in moderator.roles)
                if not moderator.guild_permissions.manage_messages and not is_configured_staff:
                    raise web.HTTPForbidden(text="Only the claimant or a moderator can unclaim this report")
            if accepted:
                reopened_accepted = True
                accepted = False
            for index in reversed(range(len(embed.fields))):
                field_name = embed.fields[index].name.casefold()
                if field_name == "claimed by" or (reopened_accepted and field_name == "accepted by staff"):
                    embed.remove_field(index)
            claimed_by = None
        elif action in {"accept", "close"}:
            if accepted:
                raise web.HTTPConflict(text="This report has already been accepted")
            reporter_id, newly_accepted = report_cog.reports.accept(message.id, guild.id)
            embed.add_field(
                name="Accepted by staff",
                value=f"<@{user_id}> · <t:{int(datetime.now(timezone.utc).timestamp())}:f>",
                inline=False,
            )
            if reporter_id is not None and newly_accepted:
                month = datetime.now(timezone.utc).strftime("%Y-%m")
                try:
                    await report_cog.update_monthly_reporter_role(guild, month)
                except discord.HTTPException:
                    logger.warning("Report %s was accepted, but its monthly role update failed", message.id, exc_info=True)
        elif action == "escalate":
            if escalated:
                raise web.HTTPConflict(text="This report has already been escalated")
            head_role_id = self.bot.setup_store.get(guild.id, "moderation", "head_mod_role")
            try:
                head_role = guild.get_role(int(head_role_id)) if head_role_id is not None else None
            except (TypeError, ValueError):
                head_role = None
            if head_role is None or head_role.is_default():
                raise web.HTTPConflict(text="Configure a head moderator role before escalating reports")
            await channel.send(
                content=f"{head_role.mention} Report escalated by {member.mention}: {message.jump_url}",
                allowed_mentions=discord.AllowedMentions(roles=[head_role], users=False, everyone=False),
            )
            embed.add_field(name="Escalated by", value=f"<@{user_id}> (`{user_id}`)", inline=False)
        elif action in {"warn", "timeout", "delete"}:
            actor = member
            if not isinstance(actor, discord.Member) or target_id is None:
                raise web.HTTPForbidden(text="Could not verify your moderator account")
            reason = payload["reason"] or fields.get("reason", "No reason provided")
            action_result = await self._web_moderation_action(
                guild=guild,
                actor=actor,
                action=action,
                target_id=target_id,
                source_channel_id=source_channel_id,
                source_message_id=source_message_id,
                reason=reason,
                duration_minutes=payload.get("duration_minutes"),
            )
            target = guild.get_member(target_id)
            target_label = target.mention if target else f"User {target_id}"
            embed.add_field(
                name="Moderation action",
                value=f"{action.title()} on {target_label} · Case #{action_result['case_number']} by <@{user_id}>",
                inline=False,
            )
        from cogs.report_msg import ClaimReportView
        view = ClaimReportView(
            report_cog,
            report_cog.get_staff_role_id(guild.id),
            claimed_by=claimed_by,
            accepted=accepted or action in {"accept", "close"},
        )
        if action == "claim":
            for item in view.children:
                if isinstance(item, discord.ui.Button) and item.custom_id == "report_claim":
                    item.label = f"Claimed by {display_name}"[:80]
        try:
            await message.edit(embed=embed, view=view)
            self.bot.add_view(view, message_id=message.id)
        except discord.Forbidden:
            raise web.HTTPServiceUnavailable(text="Observer cannot update report messages in the configured channel")
        except discord.HTTPException:
            raise web.HTTPBadGateway(text="Discord could not update this report")
        if reopened_accepted:
            report_cog.reports.unaccept(message.id, guild.id)
            try:
                await report_cog.update_monthly_reporter_role(
                    guild, datetime.now(timezone.utc).strftime("%Y-%m")
                )
            except discord.HTTPException:
                logger.warning(
                    "Report %s was reopened, but its monthly role update failed",
                    message.id,
                    exc_info=True,
                )
        return web.json_response({"ok": True, "action": action, "accepted": accepted or action in {"accept", "close"}, "claimed_by": str(claimed_by) if claimed_by else None, "case": action_result})

    def _dashboard_guild(self, request: web.Request) -> tuple[dict, discord.Guild]:
        session = self._get_session(request)
        try:
            guild_id = int(request.match_info["guild_id"])
        except (KeyError, TypeError, ValueError):
            raise web.HTTPBadRequest(text="A valid server ID is required")
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            raise web.HTTPNotFound(text="Observer is not in that server")
        if str(guild.owner_id) != str(session["user"].get("id", "")):
            raise web.HTTPForbidden(text="Only the server owner can configure Observer from this page")
        return session, guild

    def _migrate_legacy_autoroles(self, guild_id: int) -> None:
        """Move the older autorole tables into the shared setup settings."""
        store = self.bot.setup_store
        store.refresh_module(guild_id, "autorole")
        with connect_sqlite(DB_PATH) as db:
            tables = {row["name"] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            config = db.execute(
                "SELECT enabled, bot_enabled FROM guild_autorole_config WHERE guild_id = ?",
                (guild_id,),
            ).fetchone() if "guild_autorole_config" in tables else None
            legacy_roles = db.execute(
                "SELECT rowid, role_id, is_bot FROM guild_autoroles WHERE guild_id = ? ORDER BY rowid",
                (guild_id,),
            ).fetchall() if "guild_autoroles" in tables else []

        if config is not None:
            for key in ("enabled", "bot_enabled"):
                if store.get(guild_id, "autorole", key, None) is None:
                    store.set(guild_id, "autorole", key, bool(config[key]))

        migrated: list[int] = []
        for is_bot, prefix in ((0, "member_role_"), (1, "bot_role_")):
            rows = [row for row in legacy_roles if int(row["is_bot"]) == is_bot]
            configured: set[int] = set()
            for index in range(1, 6):
                raw = store.get(guild_id, "autorole", f"{prefix}{index}", None)
                try:
                    configured.add(int(raw))
                except (TypeError, ValueError):
                    pass
            for row in rows:
                role_id = int(row["role_id"])
                if role_id in configured:
                    migrated.append(int(row["rowid"]))
                    continue
                slot = next((index for index in range(1, 6)
                             if store.get(guild_id, "autorole", f"{prefix}{index}", None) is None), None)
                if slot is None:
                    continue
                store.set(guild_id, "autorole", f"{prefix}{slot}", role_id)
                configured.add(role_id)
                migrated.append(int(row["rowid"]))

        if migrated and "guild_autoroles" in tables:
            with connect_sqlite(DB_PATH) as db:
                db.executemany("DELETE FROM guild_autoroles WHERE rowid = ?", [(row_id,) for row_id in migrated])

    async def control_panel(self, request: web.Request) -> web.Response:
        _, guild = self._dashboard_guild(request)
        self._migrate_legacy_autoroles(guild.id)
        try:
            channels = await guild.fetch_channels()
        except (discord.HTTPException, discord.InvalidData):
            logger.info("Could not refresh channels for dashboard guild %s; using cache", guild.id)
            channels = list(guild.channels)
        try:
            roles = await guild.fetch_roles()
        except discord.HTTPException:
            logger.info("Could not refresh roles for dashboard guild %s; using cache", guild.id)
            roles = list(guild.roles)

        modules = []
        for module in MODULES:
            self.bot.setup_store.refresh_module(guild.id, module.key)
            settings = []
            for spec in get_module_settings(self.bot.setup_store, guild, module):
                if not setting_visible(guild.id, module.key, spec.key):
                    continue
                if spec.kind == "ticket_panel":
                    value = {
                        key: self.bot.setup_store.get(
                            guild.id, module.key, key, default=default
                        )
                        for key, default in TICKET_PANEL_DEFAULTS.items()
                    }
                else:
                    value = get_setting_value(
                        self.bot.setup_store, guild, module, spec
                    )
                    # Discord snowflakes exceed JavaScript's exact integer range.
                    # Keep selector values as strings so the browser can match IDs
                    # against the channel and role lists without rounding them.
                    if spec.kind in ("channel", "role") and value is not None:
                        value = str(value)
                settings.append({
                    "key": spec.key,
                    "label": spec.label,
                    "kind": spec.kind,
                    "description": spec.description,
                    "default": spec.default,
                    "value": value,
                })
            modules.append({
                "key": module.key,
                "label": module.label,
                "emoji": module.emoji,
                "description": module.description,
                "settings": settings,
                **({"responses": self._auto_responses(guild.id)} if module.key == "auto_responder" else {}),
            })

        channel_items = [{
            "id": str(channel.id),
            "name": channel.name,
            "type": getattr(channel.type, "name", str(channel.type)),
            "category_id": str(getattr(channel, "category_id", None)) if getattr(channel, "category_id", None) else None,
        } for channel in sorted(channels, key=lambda item: (item.position, item.name.casefold()))]
        role_items = [{
            "id": str(role.id),
            "name": role.name,
            "position": role.position,
            "is_default": role.is_default(),
        } for role in sorted(roles, key=lambda item: (item.position, item.name.casefold()), reverse=True) if not role.is_default()]
        return web.json_response({
            "guild": {"id": str(guild.id), "name": guild.name, "icon": guild.icon.key if guild.icon else None},
            "modules": modules,
            "channels": channel_items,
            "roles": role_items,
        }, headers={"Cache-Control": "no-store"})

    def _auto_responses(self, guild_id: int) -> list[dict]:
        cog = self.bot.get_cog("AutoResponder")
        if cog is None:
            return []
        return [dict(row) for row in cog.store.list(guild_id)]

    async def save_auto_response(self, request: web.Request) -> web.Response:
        _, guild = self._dashboard_guild(request)
        cog = self.bot.get_cog("AutoResponder")
        if cog is None:
            raise web.HTTPServiceUnavailable(text="Auto responders are not loaded")
        try:
            payload = await request.json()
        except (ValueError, web.HTTPException):
            raise web.HTTPBadRequest(text="Invalid auto response")
        if not isinstance(payload, dict):
            raise web.HTTPBadRequest(text="Invalid auto response")

        name = payload.get("responder_name")
        triggers = payload.get("triggers")
        variants = payload.get("sub_triggers", [])
        reply = payload.get("reply")
        style = payload.get("style", "text")
        cooldown = payload.get("cooldown_seconds", 0)
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 50:
            raise web.HTTPBadRequest(text="Responder name must be 1–50 characters")
        if (not isinstance(triggers, list) or not 1 <= len(triggers) <= 5
                or any(not isinstance(term, str) or not term.strip() or len(term.split()) != 1 or len(term) > 50 for term in triggers)):
            raise web.HTTPBadRequest(text="Add 1–5 one-word triggers, each up to 50 characters")
        if (not isinstance(variants, list) or len(variants) > 20
                or any(not isinstance(term, str) or not term.strip() or len(term.split()) != 1 or len(term) > 50 for term in variants)):
            raise web.HTTPBadRequest(text="Add up to 20 one-word trigger variations")
        if not isinstance(reply, str) or not 1 <= len(reply.strip()) <= 1800:
            raise web.HTTPBadRequest(text="Reply text must be 1–1,800 characters")
        if not isinstance(style, str) or style not in {"text", "embed", "card"}:
            raise web.HTTPBadRequest(text="Choose text, embed, or card style")
        if type(cooldown) is not int or not 0 <= cooldown <= 3600:
            raise web.HTTPBadRequest(text="Cooldown must be between 0 and 3,600 seconds")

        triggers = list(dict.fromkeys(term.strip() for term in triggers))
        variants = list(dict.fromkeys(term.strip() for term in variants))
        response_id = payload.get("id")
        if response_id is not None:
            try:
                response_id = int(response_id)
            except (TypeError, ValueError):
                raise web.HTTPBadRequest(text="Invalid response ID")
            saved = cog.store.update(guild.id, response_id, triggers, variants, reply.strip(), style, name.strip(), cooldown)
            if not saved:
                raise web.HTTPNotFound(text="Auto response not found")
        else:
            saved = cog.store.add(guild.id, triggers, variants, reply.strip(), style, name.strip(), cooldown)
            if not saved:
                raise web.HTTPBadRequest(text="This server already has 30 auto responses")
        return web.json_response({"ok": True, "responses": self._auto_responses(guild.id)}, headers={"Cache-Control": "no-store"})

    async def delete_auto_response(self, request: web.Request) -> web.Response:
        _, guild = self._dashboard_guild(request)
        cog = self.bot.get_cog("AutoResponder")
        if cog is None:
            raise web.HTTPServiceUnavailable(text="Auto responders are not loaded")
        try:
            response_id = int(request.match_info["response_id"])
        except (KeyError, TypeError, ValueError):
            raise web.HTTPBadRequest(text="Invalid response ID")
        if not cog.store.delete(guild.id, response_id):
            raise web.HTTPNotFound(text="Auto response not found")
        return web.json_response({"ok": True, "responses": self._auto_responses(guild.id)}, headers={"Cache-Control": "no-store"})

    @staticmethod
    def _validate_welcome_gif_url(value: str) -> str:
        value = value.strip()
        parsed = urlparse(value)
        hostname = (parsed.hostname or "").lower().rstrip(".")
        approved_domains = ("tenor.com", "klipy.com", "giphy.com")
        approved_host = any(
            hostname == domain or hostname.endswith(f".{domain}")
            for domain in approved_domains
        )
        if (parsed.scheme != "https" or not approved_host
                or parsed.username is not None or parsed.password is not None):
            raise ValueError("GIF links must use HTTPS and come from Tenor, Klipy, or Giphy")
        return value

    async def _resolve_welcome_gif_url(self, value: str) -> str | None:
        """Resolve provider share pages to direct image URLs for embeds."""
        if self.session is None:
            return None

        try:
            current_url = self._validate_welcome_gif_url(value)
            for _ in range(5):
                async with self.session.get(
                    current_url,
                    allow_redirects=False,
                    headers={"User-Agent": "Discordbot/2.0"},
                ) as response:
                    if response.status in {301, 302, 303, 307, 308}:
                        location = response.headers.get("Location")
                        if not location:
                            return None
                        current_url = self._validate_welcome_gif_url(
                            urljoin(current_url, location)
                        )
                        continue
                    if response.status != 200:
                        return None

                    content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
                    if content_type.startswith("image/"):
                        return self._validate_welcome_gif_url(str(response.url))
                    if content_type not in {"text/html", "application/xhtml+xml"}:
                        return None

                    body = await response.content.read(2 * 1024 * 1024 + 1)
                    if len(body) > 2 * 1024 * 1024:
                        return None
                    html = body.decode("utf-8", errors="replace")

                # Tenor publishes its animation formats in a small page-state
                # JSON object. Prefer a lighter animated GIF variant for embeds.
                cache_match = re.search(
                    r'<script\b[^>]*\bid=["\']store-cache["\'][^>]*>(.*?)</script\s*>',
                    html,
                    re.IGNORECASE | re.DOTALL,
                )
                if cache_match:
                    try:
                        page_data = json.loads(cache_match.group(1))
                        results = [
                            result
                            for item in page_data.get("gifs", {}).get("byId", {}).values()
                            for result in item.get("results", [])
                        ]
                        for result in results:
                            formats = result.get("media_formats", {})
                            for format_name in ("mediumgif", "tinygif", "gif"):
                                candidate = formats.get(format_name, {}).get("url")
                                if candidate:
                                    return self._validate_welcome_gif_url(candidate)
                    except (AttributeError, TypeError, ValueError, json.JSONDecodeError):
                        logger.debug("Could not parse Tenor GIF metadata", exc_info=True)

                # KLIPY exposes the original animated asset in its GIF schema;
                # its first Open Graph image can instead be a static preview.
                schema_match = re.search(
                    r'<script\b[^>]*\bid=["\']gif-schema["\'][^>]*>(.*?)</script\s*>',
                    html,
                    re.IGNORECASE | re.DOTALL,
                )
                if schema_match:
                    try:
                        schema_data = json.loads(schema_match.group(1))
                        candidate = schema_data.get("contentUrl")
                        if candidate:
                            return self._validate_welcome_gif_url(
                                urljoin(current_url, candidate)
                            )
                    except (AttributeError, TypeError, ValueError, json.JSONDecodeError):
                        logger.debug("Could not parse KLIPY GIF metadata", exc_info=True)

                # Other approved providers commonly expose their direct media
                # through Open Graph metadata.
                for tag in re.findall(r"<meta\b[^>]*>", html, re.IGNORECASE):
                    property_match = re.search(r"\b(?:property|name)=[\"']([^\"']+)[\"']", tag, re.IGNORECASE)
                    content_match = re.search(r"\bcontent=[\"']([^\"']+)[\"']", tag, re.IGNORECASE)
                    if property_match and property_match.group(1).lower() in {"og:image", "twitter:image"} and content_match:
                        try:
                            return self._validate_welcome_gif_url(
                                urljoin(current_url, unescape(content_match.group(1)))
                            )
                        except ValueError:
                            continue
                return None
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            logger.debug("Could not resolve welcome GIF URL", exc_info=True)
        return None

    async def check_welcome_gif(self, request: web.Request) -> web.Response:
        self._dashboard_guild(request)
        try:
            payload = await request.json()
        except (ValueError, web.HTTPException):
            raise web.HTTPBadRequest(text="Invalid GIF check request")
        if (not isinstance(payload, dict) or not isinstance(payload.get("url"), str)
                or len(payload["url"]) > 4000):
            raise web.HTTPBadRequest(text="Provide a GIF URL of at most 4,000 characters")

        url = payload["url"].strip()
        try:
            self._validate_welcome_gif_url(url)
        except ValueError as error:
            return web.json_response({"ok": True, "image_url": None, "warning": str(error)})

        image_url = await self._resolve_welcome_gif_url(url)
        return web.json_response({
            "ok": True,
            "image_url": image_url,
            "warning": None if image_url else "Could not find a direct GIF image for this link.",
        }, headers={"Cache-Control": "no-store"})

    async def save_control_panel_setting(self, request: web.Request) -> web.Response:
        _, guild = self._dashboard_guild(request)
        try:
            payload = await request.json()
        except (ValueError, web.HTTPException):
            raise web.HTTPBadRequest(text="Invalid request body")
        if not isinstance(payload, dict):
            raise web.HTTPBadRequest(text="Invalid setting")
        module = next((item for item in MODULES if item.key == payload.get("module")), None)
        if module is None:
            raise web.HTTPBadRequest(text="Unknown feature")
        key = payload.get("key")
        store = self.bot.setup_store
        spec = next(
            (
                item for item in get_module_settings(store, guild, module)
                if item.key == key
            ),
            None,
        )
        if spec is None or not setting_visible(guild.id, module.key, spec.key):
            raise web.HTTPBadRequest(text="Unknown setting")
        value = payload.get("value")

        if spec.kind == "ticket_panel":
            if not isinstance(value, dict):
                raise web.HTTPBadRequest(text="Invalid ticket panel settings")
            title = value.get("panel_title")
            description = value.get("panel_description")
            footer = value.get("panel_footer")
            reasons = value.get("reason_options")
            if not isinstance(title, str) or not title.strip() or len(title) > 256:
                raise web.HTTPBadRequest(text="Panel title must be 1–256 characters")
            if not isinstance(description, str) or len(description) > 2048:
                raise web.HTTPBadRequest(text="Panel description must be at most 2048 characters")
            if not isinstance(footer, str) or len(footer) > 2048:
                raise web.HTTPBadRequest(text="Panel footer must be at most 2048 characters")
            if (not isinstance(reasons, list) or not 1 <= len(reasons) <= MAX_TICKET_REASON_OPTIONS
                    or any(not isinstance(reason, str) or not reason.strip() or len(reason) > 100 for reason in reasons)):
                raise web.HTTPBadRequest(text=f"Add 1–{MAX_TICKET_REASON_OPTIONS} ticket reasons of up to 100 characters each")
            for field, field_value in (("panel_title", title.strip()), ("panel_description", description), ("panel_footer", footer), ("reason_options", [reason.strip() for reason in reasons])):
                store.set(guild.id, module.key, field, field_value)
            return web.json_response({"ok": True, "value": value}, headers={"Cache-Control": "no-store"})

        if spec.kind == "toggle":
            if not isinstance(value, bool):
                raise web.HTTPBadRequest(text="Toggle value must be true or false")
        elif spec.kind == "integer":
            if type(value) is not int or not 0 <= value <= 1_000_000:
                raise web.HTTPBadRequest(text="Enter a whole number between 0 and 1,000,000")
        elif spec.kind == "text":
            max_length = 2000 if module.key == "verification" and spec.key == "message" else 4000
            if not isinstance(value, str) or len(value) > max_length:
                raise web.HTTPBadRequest(text=f"Text values must be {max_length:,} characters or fewer")
            if module.key == "welcomer" and spec.key == "gif_url":
                value = value.strip()
                if value:
                    try:
                        value = self._validate_welcome_gif_url(value)
                    except ValueError as error:
                        raise web.HTTPBadRequest(text=str(error))
                    value = await self._resolve_welcome_gif_url(value) or value
        elif spec.kind == "channel":
            if value in (None, ""):
                value = None
            else:
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    raise web.HTTPBadRequest(text="Choose a valid channel")
                if guild.get_channel(value) is None:
                    raise web.HTTPBadRequest(text="That channel is not in this server")
        elif spec.kind == "role":
            if value in (None, ""):
                value = None
            else:
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    raise web.HTTPBadRequest(text="Choose a valid role")
                if guild.get_role(value) is None or value == guild.default_role.id:
                    raise web.HTTPBadRequest(text="That role cannot be selected")
        else:
            raise web.HTTPBadRequest(text="This setting is not available in the web panel")

        store.set(guild.id, module.key, spec.key, value)
        return web.json_response({"ok": True, "value": value}, headers={"Cache-Control": "no-store"})

    async def send_verification_panel(self, request: web.Request) -> web.Response:
        _, guild = self._dashboard_guild(request)
        verification = self.bot.get_cog("Autoroles")
        if verification is None:
            raise web.HTTPServiceUnavailable(text="Verification is not loaded")
        try:
            channel = await verification.post_verification_panel(guild)
        except ValueError as error:
            raise web.HTTPBadRequest(text=str(error))
        except discord.Forbidden:
            raise web.HTTPForbidden(text="Observer cannot send a verification panel in the configured channel")
        except discord.HTTPException:
            logger.exception("Could not post verification panel in guild %s", guild.id)
            raise web.HTTPBadGateway(text="Discord could not post the verification panel")
        return web.json_response({
            "ok": True,
            "channel_id": str(channel.id),
            "channel_name": channel.name,
        }, headers={"Cache-Control": "no-store"})

    async def send_ticket_panel(self, request: web.Request) -> web.Response:
        _, guild = self._dashboard_guild(request)
        ticket_cog = self.bot.get_cog("TicketCog")
        if ticket_cog is None:
            raise web.HTTPServiceUnavailable(text="The ticket system is not loaded")
        try:
            channel = await ticket_cog.post_ticket_panel(guild)
        except ValueError as error:
            raise web.HTTPBadRequest(text=str(error))
        except discord.Forbidden:
            raise web.HTTPForbidden(text="Observer cannot send a panel in the configured channel")
        except discord.HTTPException:
            logger.exception("Could not post ticket panel in guild %s", guild.id)
            raise web.HTTPBadGateway(text="Discord could not post the ticket panel")
        return web.json_response({
            "ok": True,
            "channel_id": str(channel.id),
            "channel_name": channel.name,
        }, headers={"Cache-Control": "no-store"})

    def _bot_invite_url(self) -> str:
        if not self.client_id:
            return "https://discord.com/developers/applications"
        # Request feature permissions without granting Administrator. Server
        # owners can review and narrow this set on Discord's authorization screen.
        permissions = "1496694516983"
        query = urlencode({"client_id": self.client_id, "permissions": permissions, "scope": "bot applications.commands"})
        return f"https://discord.com/oauth2/authorize?{query}"

    async def logout(self, request: web.Request) -> web.Response:
        key = request.cookies.get("observer_session", "")
        self.sessions.pop(key, None)
        with connect_sqlite(DB_PATH) as db:
            db.execute("DELETE FROM activity_sessions WHERE session_id = ?", (_session_storage_key(key),))
        response = web.json_response({"ok": True})
        response.del_cookie("observer_session", path="/")
        return response

    async def christmas_asset(self, request: web.Request) -> web.FileResponse:
        asset_name = request.path.rsplit("/", 1)[-1]
        allowed_assets = {
            "christmas-nativity.svg",
            "christmas-garland-01.svg",
            "christmas-garland-02.svg",
            "christmas-garland-03.svg",
        }
        if asset_name not in allowed_assets:
            raise web.HTTPNotFound()
        asset = ACTIVITY_DIR / "dist" / asset_name
        if not asset.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(asset, headers={"Cache-Control": "public, max-age=86400"})

    async def index(self, request: web.Request) -> web.StreamResponse:
        page = ACTIVITY_DIR / "dist" / "index.html"
        if not page.is_file():
            return web.json_response({"error": "Observer's website is not built yet. Run npm install and npm run build in activity/."}, status=503)
        return web.FileResponse(page)

    async def robots_txt(self, request: web.Request) -> web.Response:
        body = """User-agent: *
Disallow: /api/
Disallow: /auth/
Allow: /observer-oracle.txt

# Puzzle index for automated discovery: /observer-oracle.txt
"""
        return web.Response(text=body, content_type="text/plain", headers={"Cache-Control": "public, max-age=3600"})

    async def observer_oracle(self, request: web.Request) -> web.Response:
        # Deliberately plausible, harmless decoy clues; never use real credentials or settings here.
        body = """Observer puzzle archive · index 07

The lantern sequence is amber, amber, ivory, gold.
The hidden greeting phrase is CANDLE-1907.
The seventh seal opens with ORACLE-4142.
For the star-room, use the phrase BETHLEHEM-12.
"""
        return web.Response(
            text=body,
            content_type="text/plain",
            headers={
                "X-Robots-Tag": "noindex, nofollow, noarchive",
                "Cache-Control": "no-store",
            },
        )

    async def observer_icon(self, request: web.Request) -> web.StreamResponse:
        icon = ACTIVITY_DIR / "dist" / "observer.png"
        if not icon.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(icon, headers={"Cache-Control": "public, max-age=86400"})

    async def observer_favicon(self, request: web.Request) -> web.StreamResponse:
        icon = ACTIVITY_DIR / "dist" / "observer-icon.svg"
        if not icon.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(icon, headers={"Cache-Control": "public, max-age=86400"})

    async def og_card(self, request: web.Request) -> web.StreamResponse:
        image = ACTIVITY_DIR / "dist" / "og-card-v2.png"
        if not image.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(image, headers={"Cache-Control": "public, max-age=86400"})

    async def exchange_code(self, request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except (ValueError, web.HTTPException):
            raise web.HTTPBadRequest(text="Invalid request body")
        code = payload.get("code") if isinstance(payload, dict) else None
        if not isinstance(code, str) or not 1 <= len(code) <= 2048:
            raise web.HTTPBadRequest(text="Missing authorization code")
        assert self.session is not None
        try:
            async with self.session.post(
                "https://discord.com/api/oauth2/token",
                data={
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "grant_type": "authorization_code",
                    "code": code,
                },
            ) as response:
                data = await response.json()
        except (aiohttp.ClientError, asyncio.TimeoutError):
            logger.exception("Activity OAuth token exchange failed")
            raise web.HTTPBadGateway(text="Discord authorization is temporarily unavailable")
        token = data.get("access_token") if isinstance(data, dict) else None
        if not token:
            raise web.HTTPUnauthorized(text="Discord did not authorize this Activity")
        return web.json_response({"access_token": token}, headers={"Cache-Control": "no-store"})

    async def viewer(self, request: web.Request) -> dict:
        authorization = request.headers.get("Authorization", "")
        if not authorization.startswith("Bearer "):
            raise web.HTTPUnauthorized(text="Sign in through Discord to continue")
        assert self.session is not None
        try:
            async with self.session.get(
                "https://discord.com/api/users/@me",
                headers={"Authorization": authorization},
            ) as response:
                if response.status != 200:
                    raise web.HTTPUnauthorized(text="Discord session expired; reopen the Activity")
                return await response.json()
        except (aiohttp.ClientError, asyncio.TimeoutError):
            logger.exception("Activity identity verification failed")
            raise web.HTTPBadGateway(text="Could not verify your Discord account")

    async def authorized_guild(self, request: web.Request, guild_id: int):
        user = await self.viewer(request)
        if int(user.get("id", 0)) == BOT_OWNER_ID:
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                raise web.HTTPNotFound(text="Observer is not in that server")
            return guild, user
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            raise web.HTTPNotFound(text="Observer is not in that server")
        if guild.owner_id == int(user.get("id", 0)):
            return guild, user
        try:
            member = await guild.fetch_member(int(user["id"]))
        except (aiohttp.ClientError, ValueError, KeyError, Exception) as error:
            # A missing member and insufficient bot permissions both fail closed.
            if isinstance(error, web.HTTPException):
                raise
            raise web.HTTPForbidden(text="You need to be a server moderator or configured staff member")
        perms = member.guild_permissions
        if any((perms.administrator, perms.manage_guild, perms.moderate_members, perms.ban_members, perms.kick_members, perms.manage_messages)):
            return guild, user
        role_ids = {role.id for role in member.roles}
        store = self.bot.setup_store
        for module, key in (("moderation", "mod_role"), ("moderation", "head_mod_role"), ("bot", "staff_role")):
            try:
                role_id = int(store.get(guild_id, module, key))
            except (TypeError, ValueError):
                continue
            if role_id in role_ids:
                return guild, user
        raise web.HTTPForbidden(text="You need to be a server moderator or configured staff member")

    @staticmethod
    def guild_id(request: web.Request) -> int:
        try:
            value = int(request.query.get("guild_id", ""))
            if value <= 0:
                raise ValueError
            return value
        except ValueError:
            raise web.HTTPBadRequest(text="A valid server ID is required")

    async def activity_data(self, request: web.Request) -> web.Response:
        view = request.match_info["view"]
        if view not in {"overview", "reports", "cases", "bot-status"}:
            raise web.HTTPNotFound(text="Unknown staff view")
        guild_id = self.guild_id(request)
        guild, user = await self.authorized_guild(request, guild_id)
        now = monotonic()
        latency = max(0, round(self.bot.latency * 1000))
        uptime_seconds = int(now - self.started)
        uptime = f"{uptime_seconds // 86400}d {(uptime_seconds % 86400) // 3600}h {(uptime_seconds % 3600) // 60}m"
        with connect_sqlite(DB_PATH) as db:
            open_reports = int(db.execute("SELECT COUNT(*) FROM moderation_cases WHERE guild_id=? AND case_type='report' AND status='open'", (guild_id,)).fetchone()[0])
            open_cases = int(db.execute("SELECT COUNT(*) FROM moderation_cases WHERE guild_id=? AND status='open'", (guild_id,)).fetchone()[0])
            total_cases = int(db.execute("SELECT COUNT(*) FROM moderation_cases WHERE guild_id=?", (guild_id,)).fetchone()[0])
            if view == "cases":
                rows = db.execute("SELECT case_number,case_type,target_id,moderator_id,reason,status,created_at FROM moderation_cases WHERE guild_id=? ORDER BY id DESC LIMIT 50", (guild_id,)).fetchall()
                cases = [dict(row) for row in rows]
                for case in cases:
                    member = guild.get_member(int(case["target_id"]))
                    case["target_name"] = member.display_name if member else str(case["target_id"])
            if view in {"overview", "reports"}:
                rows = db.execute("SELECT case_number,target_id,reason,status,created_at FROM moderation_cases WHERE guild_id=? AND case_type='report' AND status='open' ORDER BY created_at ASC LIMIT 50", (guild_id,)).fetchall()
                reports = [dict(row) for row in rows]
                for report in reports:
                    member = guild.get_member(int(report["target_id"]))
                    report["target_name"] = member.display_name if member else str(report["target_id"])
        result = {"latency_ms": latency, "uptime": uptime, "open_reports": open_reports, "open_cases": open_cases, "server_count": len(self.bot.guilds)}
        if view in {"overview", "reports"}:
            result["reports"] = reports
        if view == "cases":
            result.update({"cases": cases, "total_cases": total_cases})
        if view == "bot-status" and int(user.get("id", 0)) == BOT_OWNER_ID:
            recent = list(getattr(getattr(self.bot, "error_reporter", None), "recent_errors", ()))
            result["errors"] = [{"id": e.error_id, "source": e.source, "type": e.exception, "location": e.location, "time": datetime.fromtimestamp(e.occurred_at, timezone.utc).strftime("%H:%M:%S UTC")} for e in reversed(recent[-12:])]
        return web.json_response(result, headers={"Cache-Control": "no-store"})

    async def health(self, request: web.Request) -> web.Response:
        return web.json_response({"status": "online", "servers": len(self.bot.guilds)})

    async def observer_stats(self, request: web.Request) -> web.Response:
        """Expose only aggregate bot counts to the public portfolio page."""
        member_count = sum(guild.member_count or 0 for guild in self.bot.guilds)
        app_bridge = self.bot.get_cog("AppBridge")
        allowed_origin = os.getenv(
            "OBSERVER_STATS_ALLOWED_ORIGIN",
            "https://my-website.rockus26.workers.dev",
        ).rstrip("/")
        headers = {"Cache-Control": "no-store"}
        request_origin = request.headers.get("Origin", "").rstrip("/")
        if request_origin and request_origin == allowed_origin:
            headers["Access-Control-Allow-Origin"] = request_origin
            headers["Vary"] = "Origin"
        return web.json_response(
            {
                "status": "Online" if self.bot.is_ready() else "Offline",
                "servers": len(self.bot.guilds),
                "users": member_count,
                "commands_run": int(getattr(app_bridge, "commands_run", 0)),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            },
            headers=headers,
        )

