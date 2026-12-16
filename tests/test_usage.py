import asyncio
import sqlite3
import time
from types import SimpleNamespace

import pytest

DAY = 86400


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text))


def message(text, user_id=11, chat_id=11, chat_type="private", title=None, full_name="Ana B", username="ana"):
    replies = []

    async def reply_text(t, **kwargs):
        replies.append(t)

    msg = SimpleNamespace(text=text, reply_text=reply_text, sender_chat=None)
    update = SimpleNamespace(
        message=msg,
        effective_message=msg,
        callback_query=None,
        effective_user=SimpleNamespace(id=user_id, full_name=full_name, username=username),
        effective_chat=SimpleNamespace(id=chat_id, type=chat_type, title=title),
    )
    return update, replies


def run(handler, update, bot=None):
    asyncio.run(handler(update, SimpleNamespace(bot=bot or FakeBot(), args=update.message.text.split()[1:])))


@pytest.fixture(autouse=True)
def no_rate_limit(s, monkeypatch):
    monkeypatch.setattr(s, "rate_limited", lambda user_id: False)


def test_chats_are_counted_by_kind_and_activity(s):
    now = time.time()
    s.db_touch_chat(1, "private", now - 30 * DAY)  # joined a month ago, quiet since
    s.db_touch_chat(2, "private", now - 30 * DAY)
    s.db_touch_chat(2, "private", now - DAY)        # came back yesterday
    s.db_touch_chat(-3, "supergroup", now)           # new group today
    s.db_add_follow(2, "nova", "Nova", "")
    st = s.db_stats(now)
    assert (st["people"], st["groups"]) == (2, 1)
    assert st["new_week"] == 1
    assert st["active_week"] == 2
    assert st["no_follows"] == 2


def test_only_the_day_is_kept(s):
    s.db_touch_chat(1, "private", 1_700_000_000 + 3600 * 15 + 1234)
    first, last = s.get_db().execute("SELECT first_seen, last_active FROM chats").fetchone()
    assert first == last and first % DAY == 0


def test_leaving_deletes_the_chat_but_keeps_the_count(s):
    s.db_touch_chat(1, "private")
    s.db_add_follow(1, "nova", "Nova", "")
    s.db_remove_chat(1)
    st = s.db_stats()
    assert (st["people"], st["follows"], st["left"]) == (0, 0, 1)


def test_chats_from_before_tracking_are_backfilled_as_unknown(s):
    old = sqlite3.connect(s.DB_PATH)
    old.execute("CREATE TABLE follows (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,"
                " streamer TEXT NOT NULL, game TEXT NOT NULL DEFAULT '', UNIQUE(chat_id, streamer, game))")
    old.execute("INSERT INTO follows (chat_id, streamer) VALUES (5, 'xqc'), (-6, 'xqc')")
    old.commit()
    old.close()
    st = s.db_stats()
    assert (st["people"], st["groups"], st["new_week"], st["active_week"]) == (1, 1, 0, 0)


def test_using_a_command_marks_the_chat_active(s):
    update, _ = message("/list")
    run(s.cmd_list, update)
    assert s.db_stats()["active_week"] == 1


def test_stats_is_admin_only(s, monkeypatch):
    monkeypatch.setattr(s, "ADMIN_USER_ID", 99)
    update, replies = message("/stats", user_id=11)
    run(s.cmd_stats, update)
    assert replies == []
    update, replies = message("/stats", user_id=99, chat_id=99)
    run(s.cmd_stats, update)
    assert replies[0].startswith("People: 0")


def test_feedback_is_forwarded_to_the_admin(s, monkeypatch):
    monkeypatch.setattr(s, "ADMIN_USER_ID", 99)
    bot = FakeBot()
    update, replies = message("/feedback alerts <b>late</b>\nsecond line", chat_id=-42,
                              chat_type="group", title="Gamers")
    run(s.cmd_feedback, update, bot)
    (to, text), = bot.sent
    assert to == 99
    assert "Ana B (@ana) in Gamers" in text
    assert "alerts &lt;b&gt;late&lt;/b&gt;\nsecond line" in text
    assert "/reply -42 " in text
    assert replies == ["Thanks, that's been passed on."]


def test_feedback_without_an_admin_points_to_github(s, monkeypatch):
    monkeypatch.setattr(s, "ADMIN_USER_ID", 0)
    bot = FakeBot()
    update, replies = message("/feedback hello")
    run(s.cmd_feedback, update, bot)
    assert bot.sent == []
    assert "github.com/AhmedNSidd/spotter/issues" in replies[0]


def test_empty_feedback_explains_how(s, monkeypatch):
    monkeypatch.setattr(s, "ADMIN_USER_ID", 99)
    bot = FakeBot()
    update, replies = message("/feedback")
    run(s.cmd_feedback, update, bot)
    assert bot.sent == [] and "/feedback it would be great" in replies[0]


def test_admin_can_reply_to_feedback(s, monkeypatch):
    monkeypatch.setattr(s, "ADMIN_USER_ID", 99)
    bot = FakeBot()
    update, replies = message("/reply -42 thanks, fixed it", user_id=99, chat_id=99)
    run(s.cmd_reply, update, bot)
    assert bot.sent == [(-42, "💬 About your feedback:\n\nthanks, fixed it")]
    assert replies == ["Sent."]


def test_reply_is_ignored_for_everyone_else(s, monkeypatch):
    monkeypatch.setattr(s, "ADMIN_USER_ID", 99)
    bot = FakeBot()
    update, replies = message("/reply -42 hi", user_id=11)
    run(s.cmd_reply, update, bot)
    assert bot.sent == [] and replies == []
