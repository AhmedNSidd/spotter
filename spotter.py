"""Spotter: a Telegram bot that tells you when a Twitch streamer goes live,
or only when they're playing the game you care about.

https://github.com/AhmedNSidd/spotter  (MIT License)
"""

import asyncio
import html
import logging
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from telegram import (
    BotCommand,
    ChatMember,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Update,
)
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, ChatMigrated, Forbidden, NetworkError, RetryAfter, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
)

REPO_URL = "https://github.com/AhmedNSidd/spotter"
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
# httpx logs every request URL at INFO, and Telegram URLs contain the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("spotter")


# --- Settings ---

def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        sys.exit(f"{name} isn't set. Copy .env.example to .env and fill it in (see the README).")
    return value


def _int_set(raw: str) -> set[int]:
    try:
        return {int(x) for x in raw.replace(" ", "").split(",") if x}
    except ValueError:
        sys.exit("ALLOWED_USERS must be a comma-separated list of numeric Telegram user IDs.")


TELEGRAM_TOKEN = _required("TELEGRAM_TOKEN")
TWITCH_CLIENT_ID = _required("TWITCH_CLIENT_ID")
TWITCH_CLIENT_SECRET = _required("TWITCH_CLIENT_SECRET")

ALLOWED_USERS = _int_set(os.getenv("ALLOWED_USERS", ""))
ADMIN_USER_ID = int(os.getenv("ADMIN_USER_ID") or 0)
DONATE_URL = os.getenv("DONATE_URL", "").strip()
POLL_INTERVAL = int(os.getenv("POLL_INTERVAL", "30"))
MAX_FOLLOWS = int(os.getenv("MAX_FOLLOWS", "10"))
RATE_LIMIT_COMMANDS = int(os.getenv("RATE_LIMIT_COMMANDS", "8"))
RATE_LIMIT_WINDOW = int(os.getenv("RATE_LIMIT_WINDOW", "60"))
SEND_RATE = float(os.getenv("SEND_RATE", "25"))
DB_PATH = Path(os.getenv("DATA_DIR", "/data")) / "spotter.db"
DONATE_NUDGE_AFTER = 50


# --- Database ---

_db: sqlite3.Connection | None = None


def get_db() -> sqlite3.Connection:
    global _db
    if _db is None:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        _db = sqlite3.connect(DB_PATH, check_same_thread=False)
        _db.row_factory = sqlite3.Row
        _db.execute("PRAGMA journal_mode=WAL")
        _db.executescript(
            """
            CREATE TABLE IF NOT EXISTS follows (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                streamer TEXT NOT NULL,
                display TEXT NOT NULL DEFAULT '',
                game TEXT NOT NULL DEFAULT '',
                game_id TEXT NOT NULL DEFAULT '',
                UNIQUE(chat_id, streamer, game)
            );
            CREATE INDEX IF NOT EXISTS idx_follows_streamer ON follows(streamer);
            CREATE TABLE IF NOT EXISTS notified (
                chat_id INTEGER NOT NULL,
                streamer TEXT NOT NULL,
                game TEXT NOT NULL DEFAULT '',
                PRIMARY KEY(chat_id, streamer, game)
            );
            CREATE TABLE IF NOT EXISTS user_stats (
                chat_id INTEGER PRIMARY KEY,
                notification_count INTEGER NOT NULL DEFAULT 0,
                donate_nudged INTEGER NOT NULL DEFAULT 0
            );
            -- One row per chat that has used the bot. Times are Unix seconds; 0 means unknown.
            CREATE TABLE IF NOT EXISTS chats (
                chat_id INTEGER PRIMARY KEY,
                kind TEXT NOT NULL,
                first_seen INTEGER NOT NULL,
                last_active INTEGER NOT NULL
            );
            -- Running totals that outlive the chats they count, e.g. chats that left.
            CREATE TABLE IF NOT EXISTS counters (
                name TEXT PRIMARY KEY,
                value INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        # Chats from before usage tracking: known to exist, but not when they joined.
        _db.execute(
            "INSERT OR IGNORE INTO chats (chat_id, kind, first_seen, last_active) "
            "SELECT chat_id, CASE WHEN chat_id > 0 THEN 'private' ELSE 'group' END, 0, 0 "
            "FROM (SELECT chat_id FROM follows UNION SELECT chat_id FROM user_stats)"
        )
        # Databases from older versions lack these columns.
        columns = {r["name"] for r in _db.execute("PRAGMA table_info(follows)")}
        for column in ("display", "game_id"):
            if column not in columns:
                _db.execute(f"ALTER TABLE follows ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        _db.commit()
    return _db


def db_add_follow(chat_id: int, streamer: str, display: str, game: str, game_id: str = "") -> bool:
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO follows (chat_id, streamer, display, game, game_id) VALUES (?, ?, ?, ?, ?)",
            (chat_id, streamer, display, game, game_id),
        )
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False


def db_get_follow(follow_id: int) -> dict | None:
    row = get_db().execute("SELECT * FROM follows WHERE id = ?", (follow_id,)).fetchone()
    return dict(row) if row else None


def db_delete_follows(chat_id: int, streamer: str, game: str | None = None) -> int:
    """Remove one follow (game given) or all of a chat's follows for a streamer."""
    conn = get_db()
    if game is None:
        cur = conn.execute("DELETE FROM follows WHERE chat_id = ? AND streamer = ?", (chat_id, streamer))
        conn.execute("DELETE FROM notified WHERE chat_id = ? AND streamer = ?", (chat_id, streamer))
    else:
        cur = conn.execute(
            "DELETE FROM follows WHERE chat_id = ? AND streamer = ? AND LOWER(game) = LOWER(?)",
            (chat_id, streamer, game),
        )
        conn.execute(
            "DELETE FROM notified WHERE chat_id = ? AND streamer = ? AND game = ?",
            (chat_id, streamer, game.lower()),
        )
    conn.commit()
    return cur.rowcount


def db_remove_chat(chat_id: int):
    conn = get_db()
    for table in ("follows", "notified", "user_stats", "chats"):
        conn.execute(f"DELETE FROM {table} WHERE chat_id = ?", (chat_id,))
    conn.execute(
        "INSERT INTO counters (name, value) VALUES ('chats_left', 1) "
        "ON CONFLICT(name) DO UPDATE SET value = value + 1"
    )
    conn.commit()
    log.info("Removed all data for chat %s", chat_id)


def db_migrate_chat(old_id: int, new_id: int):
    conn = get_db()
    for table in ("follows", "notified", "user_stats", "chats"):
        conn.execute(f"UPDATE OR IGNORE {table} SET chat_id = ? WHERE chat_id = ?", (new_id, old_id))
    conn.commit()
    log.info("Chat %s became %s", old_id, new_id)


def db_list_follows(chat_id: int) -> list[dict]:
    rows = get_db().execute(
        "SELECT id, streamer, display, game FROM follows WHERE chat_id = ? ORDER BY streamer, game",
        (chat_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def db_count_follows(chat_id: int) -> int:
    return get_db().execute("SELECT COUNT(*) FROM follows WHERE chat_id = ?", (chat_id,)).fetchone()[0]


def db_all_follows() -> list[dict]:
    return [dict(r) for r in get_db().execute("SELECT chat_id, streamer, display, game, game_id FROM follows")]


def db_follows_missing_game_id() -> list[str]:
    rows = get_db().execute("SELECT DISTINCT game FROM follows WHERE game != '' AND game_id = ''")
    return [r["game"] for r in rows]


def db_set_game_id(game: str, game_id: str):
    get_db().execute("UPDATE follows SET game_id = ? WHERE game = ? AND game_id = ''", (game_id, game))
    get_db().commit()


def db_notified_set() -> set[tuple[int, str, str]]:
    rows = get_db().execute("SELECT chat_id, streamer, game FROM notified").fetchall()
    return {(r["chat_id"], r["streamer"], r["game"]) for r in rows}


def db_update_notified(to_add: list[tuple], to_remove: list[tuple]):
    if not (to_add or to_remove):
        return
    conn = get_db()
    conn.executemany("INSERT OR IGNORE INTO notified (chat_id, streamer, game) VALUES (?, ?, ?)", to_add)
    conn.executemany("DELETE FROM notified WHERE chat_id = ? AND streamer = ? AND game = ?", to_remove)
    conn.commit()


def db_count_alert(chat_id: int) -> tuple[int, bool]:
    conn = get_db()
    conn.execute(
        "INSERT INTO user_stats (chat_id, notification_count) VALUES (?, 1) "
        "ON CONFLICT(chat_id) DO UPDATE SET notification_count = notification_count + 1",
        (chat_id,),
    )
    conn.commit()
    row = conn.execute(
        "SELECT notification_count, donate_nudged FROM user_stats WHERE chat_id = ?", (chat_id,)
    ).fetchone()
    return row["notification_count"], bool(row["donate_nudged"])


def db_mark_nudged(chat_id: int):
    get_db().execute("UPDATE user_stats SET donate_nudged = 1 WHERE chat_id = ?", (chat_id,))
    get_db().commit()


def db_touch_chat(chat_id: int, kind: str, now: float | None = None):
    """Record the day a chat used the bot. Only the date is kept, not the time."""
    now = int(now or time.time())
    now -= now % 86400
    kind = "private" if kind == ChatType.PRIVATE else "group"
    conn = get_db()
    conn.execute(
        "INSERT INTO chats (chat_id, kind, first_seen, last_active) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(chat_id) DO UPDATE SET last_active = excluded.last_active",
        (chat_id, kind, now, now),
    )
    conn.commit()


def db_stats(now: float | None = None) -> dict:
    week_ago = int(now or time.time()) - 7 * 86400
    conn = get_db()
    one = lambda sql, *args: conn.execute(sql, args).fetchone()[0]  # noqa: E731
    return {
        "people": one("SELECT COUNT(*) FROM chats WHERE kind = 'private'"),
        "groups": one("SELECT COUNT(*) FROM chats WHERE kind = 'group'"),
        "new_week": one("SELECT COUNT(*) FROM chats WHERE first_seen >= ?", week_ago),
        "active_week": one("SELECT COUNT(*) FROM chats WHERE last_active >= ?", week_ago),
        "no_follows": one("SELECT COUNT(*) FROM chats WHERE chat_id NOT IN (SELECT chat_id FROM follows)"),
        "left": one("SELECT COALESCE(MAX(value), 0) FROM counters WHERE name = 'chats_left'"),
        "follows": one("SELECT COUNT(*) FROM follows"),
        "streamers": one("SELECT COUNT(DISTINCT streamer) FROM follows"),
        "alerts": one("SELECT COALESCE(SUM(notification_count), 0) FROM user_stats"),
    }


# --- Twitch ---

class Twitch:
    def __init__(self, client_id: str, client_secret: str):
        self.client_id = client_id
        self.client_secret = client_secret
        self.token: str | None = None
        self.http = httpx.AsyncClient(timeout=15)

    async def _get_token(self):
        resp = await self.http.post(
            "https://id.twitch.tv/oauth2/token",
            data={
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "grant_type": "client_credentials",
            },
        )
        resp.raise_for_status()
        self.token = resp.json()["access_token"]

    async def _get(self, path: str, params: list[tuple[str, str]]) -> list[dict]:
        if not self.token:
            await self._get_token()
        url = f"https://api.twitch.tv/helix/{path}"
        headers = {"Client-ID": self.client_id, "Authorization": f"Bearer {self.token}"}
        resp = await self.http.get(url, params=params, headers=headers)
        if resp.status_code == 401:
            await self._get_token()
            headers["Authorization"] = f"Bearer {self.token}"
            resp = await self.http.get(url, params=params, headers=headers)
        resp.raise_for_status()
        return resp.json().get("data", [])

    async def get_user(self, login: str) -> dict | None:
        data = await self._get("users", [("login", login)])
        return data[0] if data else None

    async def get_game(self, name: str = "", game_id: str = "") -> dict | None:
        data = await self._get("games", [("id", game_id)] if game_id else [("name", name)])
        return data[0] if data else None

    async def search_games(self, query: str, limit: int = 5) -> list[dict]:
        return await self._get("search/categories", [("query", query), ("first", str(limit))])

    async def get_streams(self, logins: list[str]) -> dict[str, dict]:
        live = {}
        for i in range(0, len(logins), 100):
            data = await self._get("streams", [("user_login", u) for u in logins[i : i + 100]])
            for s in data:
                live[s["user_login"].lower()] = s
        return live


twitch = Twitch(TWITCH_CLIENT_ID, TWITCH_CLIENT_SECRET)


# --- Helpers ---

e = html.escape
_command_log: dict[int, list[float]] = {}


def rate_limited(user_id: int) -> bool:
    now = time.time()
    recent = [t for t in _command_log.get(user_id, []) if now - t < RATE_LIMIT_WINDOW]
    if len(recent) >= RATE_LIMIT_COMMANDS:
        _command_log[user_id] = recent
        return True
    _command_log[user_id] = recent + [now]
    return False


def game_label(game: str) -> str:
    return game or "any game"


def follow_label(f: dict) -> str:
    return f"{f['display'] or f['streamer']} · {game_label(f['game'])}"


def live_for(started_at: str) -> str:
    try:
        start = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return ""
    minutes = int((datetime.now(timezone.utc) - start).total_seconds() // 60)
    hours, minutes = divmod(max(minutes, 0), 60)
    return f"{hours}h {minutes:02d}m" if hours else f"{minutes}m"


def is_group(update: Update) -> bool:
    return update.effective_chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)


async def can_manage(update: Update) -> bool:
    """Private chats: the user. Groups: admins only."""
    if not is_group(update):
        return True
    msg = update.effective_message
    if msg and msg.sender_chat and msg.sender_chat.id == update.effective_chat.id:
        return True  # anonymous group admin
    member = await update.effective_chat.get_member(update.effective_user.id)
    return member.status in (ChatMember.ADMINISTRATOR, ChatMember.OWNER)


async def gate(update: Update, manage: bool = False) -> bool:
    """Common checks for every command and button. Returns False if handled already."""
    user = update.effective_user
    reply = update.effective_message.reply_text if update.message else None
    answer = update.callback_query.answer if update.callback_query else None

    async def say(text: str):
        if answer:
            await answer(text, show_alert=True)
        elif reply:
            await reply(text, link_preview_options=NO_PREVIEW)

    if ALLOWED_USERS and user.id not in ALLOWED_USERS:
        await say(f"This Spotter is private. You can run your own: {REPO_URL}")
        return False
    if rate_limited(user.id):
        await say("Too many commands. Try again in a minute.")
        return False
    if manage and not await can_manage(update):
        await say("Only group admins can change this group's follows.")
        return False
    db_touch_chat(update.effective_chat.id, update.effective_chat.type)
    return True


# --- Commands ---

def help_text() -> str:
    lines = [
        "<b>Spotter</b> tells you when a Twitch streamer goes live, "
        "or only when they're playing the game you care about.",
        "",
        "<b>Follow</b>",
        "/follow <code>streamer</code>  any game",
        "/follow <code>streamer game</code>  only that game",
        "<i>e.g.</i> /follow xqc Minecraft",
        "",
        "/list  your follows, tap one to remove it",
        "/unfollow <code>streamer [game]</code>",
        "",
        "/feedback <code>message</code>  ideas, bugs, anything",
    ]
    if DONATE_URL:
        lines.append("/donate  support the project")
    lines += [
        "",
        "Works in groups too: add me to a group and its admins choose the follows.",
        f'Free and open source: <a href="{REPO_URL}">GitHub</a>',
    ]
    return "\n".join(lines)


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await gate(update):
        return
    await update.message.reply_text(help_text(), parse_mode=ParseMode.HTML, link_preview_options=NO_PREVIEW)


async def cmd_donate(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if DONATE_URL:
        await update.message.reply_text(f"Spotter is free. If it's useful to you, you can chip in here: {DONATE_URL}")


async def add_follow(update: Update, login_or_user: str | dict, game: dict | None) -> str:
    """Add a follow and return the reply text. game is a Twitch game, or None for any game."""
    chat_id = update.effective_chat.id
    if db_count_follows(chat_id) >= MAX_FOLLOWS:
        return f"You're at the limit of {MAX_FOLLOWS} follows. Remove one with /list first."
    user = login_or_user if isinstance(login_or_user, dict) else await twitch.get_user(login_or_user)
    if not user:
        return f'There\'s no Twitch channel called "{login_or_user}".'
    name = user["display_name"]
    game_name, game_id = (game["name"], game["id"]) if game else ("", "")
    if not db_add_follow(chat_id, user["login"], name, game_name, game_id):
        return f"Already following {name} for {game_label(game_name)}."
    when = f"plays {game_name}" if game_name else "goes live"
    return f"Done. I'll tell you when {name} {when}."


async def cmd_follow(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, manage=True):
        return
    if not ctx.args:
        await update.message.reply_text(
            "Who should I watch?\n\n"
            "/follow streamer  any game\n"
            "/follow streamer game  only that game\n\n"
            "Example: /follow xqc Minecraft"
        )
        return

    login = ctx.args[0].lstrip("@").lower()
    query = " ".join(ctx.args[1:])
    user = await twitch.get_user(login)
    if not user:
        await update.message.reply_text(f'There\'s no Twitch channel called "{login}".')
        return

    game = None
    if query:
        game = await twitch.get_game(name=query)
        if not game:
            matches = await twitch.search_games(query)
            exact = [g for g in matches if g["name"].lower() == query.lower()]
            if len(exact) == 1 or len(matches) == 1:
                game = (exact or matches)[0]
            elif matches:
                buttons = [
                    [InlineKeyboardButton(g["name"], callback_data=f"f:{user['login']}:{g['id']}")]
                    for g in matches
                ]
                await update.message.reply_text(
                    f'Which game did you mean for {user["display_name"]}?',
                    reply_markup=InlineKeyboardMarkup(buttons),
                )
                return
            else:
                await update.message.reply_text(f'Twitch has no game or category called "{query}".')
                return

    await update.message.reply_text(await add_follow(update, user, game))


async def cmd_unfollow(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, manage=True):
        return
    if not ctx.args:
        await send_list(update)
        return
    login = ctx.args[0].lstrip("@").lower()
    game = " ".join(ctx.args[1:]) or None
    removed = db_delete_follows(update.effective_chat.id, login, game)
    if not removed:
        await update.message.reply_text(f"You weren't following {login} for {game or 'anything'}.")
    else:
        await update.message.reply_text(f"Stopped following {login}" + (f" for {game}." if game else "."))


def list_markup(chat_id: int) -> tuple[str, InlineKeyboardMarkup | None]:
    follows = db_list_follows(chat_id)
    if not follows:
        return "No follows yet. Try /follow xqc Minecraft", None
    buttons = [[InlineKeyboardButton(f"✕  {follow_label(f)}", callback_data=f"u:{f['id']}")] for f in follows]
    text = f"Following {len(follows)} of {MAX_FOLLOWS}. Tap one to stop following it."
    return text, InlineKeyboardMarkup(buttons)


async def send_list(update: Update):
    text, markup = list_markup(update.effective_chat.id)
    await update.message.reply_text(text, reply_markup=markup)


async def cmd_list(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await gate(update):
        return
    await send_list(update)


def is_admin(update: Update) -> bool:
    return bool(ADMIN_USER_ID) and update.effective_user.id == ADMIN_USER_ID


def stats_text(st: dict) -> str:
    return "\n".join([
        f"People: {st['people']}   Groups: {st['groups']}",
        f"New this week: {st['new_week']}",
        f"Active this week: {st['active_week']}",
        f"Never followed anyone: {st['no_follows']}",
        f"Blocked or removed the bot: {st['left']}",
        "",
        f"Follows: {st['follows']} across {st['streamers']} streamers",
        f"Alerts sent: {st['alerts']:,}",
    ])


async def cmd_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if is_admin(update):
        await update.message.reply_text(stats_text(db_stats()))


def command_text(update: Update) -> str:
    """Everything after the command, with line breaks kept (ctx.args would drop them)."""
    parts = (update.message.text or "").split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


async def cmd_feedback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await gate(update):
        return
    text = command_text(update)[:3000]
    if not text:
        await update.message.reply_text(
            "Write your message after the command, like this:\n\n/feedback it would be great if..."
        )
        return
    issues = f"{REPO_URL}/issues"
    if not ADMIN_USER_ID:
        await update.message.reply_text(
            f"Whoever runs this bot hasn't set up feedback. You can open an issue on GitHub instead: {issues}",
            link_preview_options=NO_PREVIEW,
        )
        return

    user, chat = update.effective_user, update.effective_chat
    who = e(user.full_name) + (f" (@{e(user.username)})" if user.username else "")
    where = f" in {e(chat.title or 'a group')}" if is_group(update) else ""
    report = (
        f"💬 <b>Feedback</b> from {who}{where}\n\n{e(text)}\n\n"
        f"Answer with: <code>/reply {chat.id} </code>your message"
    )
    try:
        await ctx.bot.send_message(ADMIN_USER_ID, report, parse_mode=ParseMode.HTML)
    except (Forbidden, BadRequest) as err:
        log.warning("Couldn't forward feedback to the admin: %s", err)
        await update.message.reply_text(
            f"Sorry, that didn't go through. You can open an issue on GitHub instead: {issues}",
            link_preview_options=NO_PREVIEW,
        )
        return
    log.info("Feedback forwarded from chat %s", chat.id)
    await update.message.reply_text("Thanks, that's been passed on.")


async def cmd_reply(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Admin only: /reply <chat id> <message> answers someone's feedback."""
    if not is_admin(update):
        return
    chat_id, _, text = command_text(update).partition(" ")
    if not chat_id.lstrip("-").isdigit() or not text.strip():
        await update.message.reply_text("Usage: /reply <chat id> <message>")
        return
    try:
        await ctx.bot.send_message(int(chat_id), f"💬 About your feedback:\n\n{text.strip()}")
    except Forbidden:
        await update.message.reply_text("Not sent: they've blocked the bot or removed it.")
        return
    except BadRequest as err:
        await update.message.reply_text(f"Not sent: {err.message}")
        return
    await update.message.reply_text("Sent.")


async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not await gate(update, manage=True):
        return
    kind, _, rest = q.data.partition(":")
    chat_id = q.message.chat.id

    if kind == "u":  # unfollow from /list
        f = db_get_follow(int(rest))
        if f and f["chat_id"] == chat_id:
            db_delete_follows(chat_id, f["streamer"], f["game"])
            await q.answer(f"Stopped following {follow_label(f)}")
        else:
            await q.answer("Already removed.")
        text, markup = list_markup(chat_id)
        await q.edit_message_text(text, reply_markup=markup)

    elif kind == "f":  # picked a game from suggestions
        login, _, game_id = rest.partition(":")
        game = await twitch.get_game(game_id=game_id)
        await q.answer()
        if not game:
            await q.edit_message_text("That game isn't on Twitch any more.")
            return
        await q.edit_message_text(await add_follow(update, login, game))


async def on_membership(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Forget a chat when the bot is blocked or removed from a group."""
    status = update.my_chat_member.new_chat_member.status
    if status in (ChatMember.LEFT, ChatMember.BANNED):
        db_remove_chat(update.my_chat_member.chat.id)


async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE):
    if isinstance(ctx.error, (NetworkError, TimedOut)):
        log.warning("Telegram connection problem: %s", ctx.error)
    else:
        log.error("Unhandled error", exc_info=ctx.error)


# --- Alerts ---

_queue: asyncio.Queue = asyncio.Queue()


def build_alert(f: dict, stream: dict, switched: bool) -> dict:
    name = e(stream.get("user_name") or f["display"] or f["streamer"])
    game = e(stream.get("game_name") or "something")
    if switched:
        head = f"🎮 <b>{name}</b> switched to <b>{game}</b>"
        uptime = live_for(stream.get("started_at", ""))
        if uptime:
            head += f"\nLive for {uptime}"
    else:
        head = f"🔴 <b>{name}</b> is live playing <b>{game}</b>"
    parts = [head]
    if stream.get("title"):
        parts.append(f"\n<i>{e(stream['title'])}</i>")
    parts.append(f"\n👀 {stream.get('viewer_count', 0):,} watching")

    thumb = stream.get("thumbnail_url", "")
    if thumb:
        # Twitch reuses the URL for the whole stream; the timestamp stops Telegram serving an old cached frame.
        thumb = thumb.replace("{width}", "1280").replace("{height}", "720") + f"?t={int(time.time())}"
    return {
        "chat_id": f["chat_id"],
        "text": "\n".join(parts),
        "photo": thumb,
        "url": f"https://twitch.tv/{f['streamer']}",
    }


async def send_alert(app: Application, alert: dict):
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("Watch on Twitch", url=alert["url"])]])
    if alert["photo"]:
        try:
            await app.bot.send_photo(
                alert["chat_id"], alert["photo"], caption=alert["text"],
                parse_mode=ParseMode.HTML, reply_markup=markup,
            )
            return
        except BadRequest as err:
            log.info("Preview image failed (%s), sending text only", err)
    await app.bot.send_message(
        alert["chat_id"], alert["text"], parse_mode=ParseMode.HTML,
        reply_markup=markup, link_preview_options=NO_PREVIEW,
    )


async def alert_sender(app: Application):
    while True:
        alert = await _queue.get()
        chat_id = alert["chat_id"]
        if DONATE_URL:
            count, nudged = db_count_alert(chat_id)
            if count >= DONATE_NUDGE_AFTER and not nudged:
                alert["text"] += f"\n\n<i>That's {count} alerts from Spotter. If it's useful: {e(DONATE_URL)}</i>"
                db_mark_nudged(chat_id)
        else:
            db_count_alert(chat_id)

        for attempt in range(3):
            try:
                await send_alert(app, alert)
                break
            except Forbidden:
                db_remove_chat(chat_id)
                break
            except ChatMigrated as err:
                db_migrate_chat(chat_id, err.new_chat_id)
                alert["chat_id"] = chat_id = err.new_chat_id
            except RetryAfter as err:
                await asyncio.sleep(err.retry_after)
            except (TimedOut, NetworkError) as err:
                log.warning("Send failed (attempt %d): %s", attempt + 1, err)
                await asyncio.sleep(2 ** attempt)
            except Exception:
                log.exception("Couldn't send alert to %s", chat_id)
                break
        _queue.task_done()
        await asyncio.sleep(1 / SEND_RATE)


def plays(follow: dict, stream: dict | None) -> bool:
    """Does this live stream satisfy the follow? Games match by Twitch ID, which survives renames."""
    if not stream:
        return False
    if not follow["game"]:
        return True
    if follow["game_id"]:
        return stream.get("game_id") == follow["game_id"]
    return stream.get("game_name", "").lower() == follow["game"].lower()


async def fill_game_ids():
    """Look up IDs for follows saved by older versions, which only stored the game's name."""
    for name in db_follows_missing_game_id():
        game = await twitch.get_game(name=name)
        if game:
            db_set_game_id(name, game["id"])
            log.info("Saved Twitch ID %s for %s", game["id"], name)


async def check_once(last_seen: dict[str, str] | None) -> dict[str, str]:
    """One Twitch check: queue alerts and return what each live streamer is playing (game IDs).

    last_seen is the previous check's result, or None right after startup.
    """
    await fill_game_ids()
    follows = db_all_follows()
    live = await twitch.get_streams(sorted({f["streamer"] for f in follows})) if follows else {}
    notified = db_notified_set()
    to_add, to_remove = [], []

    for f in follows:
        key = (f["chat_id"], f["streamer"], f["game"].lower())
        stream = live.get(f["streamer"])
        match = plays(f, stream)

        if match and key not in notified:
            to_add.append(key)
            # Switched: they were already live at the last check, but on a different game.
            was = (last_seen or {}).get(f["streamer"])
            switched = bool(f["game"]) and was is not None and was != stream.get("game_id", "")
            _queue.put_nowait(build_alert(f, stream, switched))
            log.info("Alert: %s -> %s playing %s", f["chat_id"], f["streamer"], stream.get("game_name"))
        elif not match and key in notified:
            to_remove.append(key)

    db_update_notified(to_add, to_remove)
    return {login: st.get("game_id", "") for login, st in live.items()}


async def poll_twitch():
    last_seen: dict[str, str] | None = None
    while True:
        try:
            last_seen = await check_once(last_seen)
        except httpx.HTTPError as err:
            log.warning("Twitch check failed: %s", err)
        except Exception:
            log.exception("Twitch check failed")
        await asyncio.sleep(POLL_INTERVAL)


# --- Startup ---

async def post_init(app: Application):
    commands = [
        BotCommand("follow", "Watch a streamer, optionally for one game"),
        BotCommand("list", "Your follows (tap to remove)"),
        BotCommand("unfollow", "Stop watching a streamer"),
        BotCommand("help", "How Spotter works"),
        BotCommand("feedback", "Send ideas or report a problem"),
    ]
    if DONATE_URL:
        commands.append(BotCommand("donate", "Support the project"))
    await app.bot.set_my_commands(commands)
    me = await app.bot.get_me()
    mode = f"private, {len(ALLOWED_USERS)} allowed users" if ALLOWED_USERS else "public"
    log.info("Spotter running as @%s (%s), checking Twitch every %ss", me.username, mode, POLL_INTERVAL)
    asyncio.create_task(alert_sender(app))
    asyncio.create_task(poll_twitch())


def main():
    get_db()
    app = Application.builder().token(TELEGRAM_TOKEN).post_init(post_init).concurrent_updates(False).build()
    for name, handler in [
        ("start", cmd_start), ("help", cmd_start), ("follow", cmd_follow), ("unfollow", cmd_unfollow),
        ("list", cmd_list), ("donate", cmd_donate), ("stats", cmd_stats),
        ("feedback", cmd_feedback), ("reply", cmd_reply),
    ]:
        app.add_handler(CommandHandler(name, handler))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(ChatMemberHandler(on_membership, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_error_handler(on_error)
    app.run_polling(allowed_updates=["message", "callback_query", "my_chat_member"])


if __name__ == "__main__":
    main()
