import sqlite3

from conftest import GAMES, stream


def heads(alerts):
    return [(a["chat_id"], a["text"].splitlines()[0]) for a in alerts]


def follow(s, chat, login, game=""):
    s.db_add_follow(chat, login, login.title(), game, GAMES.get(game, ""))


def test_any_game_follow_alerts_once_per_stream(s, check):
    follow(s, 1, "nova")
    assert heads(check({"nova": stream("nova", "Just Chatting")})) == [
        (1, "🔴 <b>Nova</b> is live playing <b>Just Chatting</b>")
    ]
    assert check({"nova": stream("nova", "Minecraft")}) == []  # still the same stream
    assert check({}) == []
    assert len(check({"nova": stream("nova", "Minecraft")})) == 1  # new stream


def test_game_follow_ignores_other_games(s, check):
    follow(s, 1, "nova", "Minecraft")
    assert check({"nova": stream("nova", "Just Chatting")}) == []
    assert check({}) == []


def test_switching_into_the_game_mid_stream(s, check):
    follow(s, 1, "nova", "Minecraft")
    check({"nova": stream("nova", "Just Chatting")})
    alerts = check({"nova": stream("nova", "Minecraft")})
    assert heads(alerts) == [(1, "🎮 <b>Nova</b> switched to <b>Minecraft</b>")]
    assert "Live for" in alerts[0]["text"]
    assert check({"nova": stream("nova", "Minecraft")}) == []


def test_leaving_and_returning_to_the_game_alerts_again(s, check):
    follow(s, 1, "nova", "Minecraft")
    check({"nova": stream("nova", "Minecraft")})
    assert check({"nova": stream("nova", "Just Chatting")}) == []
    assert len(check({"nova": stream("nova", "Minecraft")})) == 1


def test_already_live_at_startup_is_not_called_a_switch(s, check):
    follow(s, 1, "nova", "Minecraft")
    assert heads(check({"nova": stream("nova", "Minecraft")}))[0][1].startswith("🔴")


def test_no_repeat_after_restart(s, check):
    follow(s, 1, "nova", "Minecraft")
    check({"nova": stream("nova", "Minecraft")})
    check.last_seen = None  # what a restart looks like: the database remembers, memory doesn't
    assert check({"nova": stream("nova", "Minecraft")}) == []


def test_each_chat_gets_its_own_alert(s, check):
    follow(s, 1, "nova", "Minecraft")
    follow(s, 2, "nova")
    follow(s, 3, "pix")
    chats = sorted(a["chat_id"] for a in check({"nova": stream("nova", "Minecraft")}))
    assert chats == [1, 2]


def test_renamed_game_still_matches_by_id(s, check):
    follow(s, 1, "nova", "Minecraft")
    renamed = stream("nova", "Minecraft") | {"game_name": "Minecraft: Java Edition"}
    alerts = check({"nova": renamed})
    assert len(alerts) == 1
    assert "Minecraft: Java Edition" in alerts[0]["text"]


def test_different_game_with_the_same_name_does_not_match(s, check):
    follow(s, 1, "nova", "Minecraft")
    impostor = stream("nova", "Minecraft") | {"game_id": "424242"}
    assert check({"nova": impostor}) == []


def test_old_follows_get_their_game_id_filled_in(s, check):
    s.db_add_follow(1, "nova", "Nova", "Minecraft")  # saved by an older version: name only
    check({})
    assert s.db_all_follows()[0]["game_id"] == GAMES["Minecraft"]


def test_old_database_is_upgraded(s, tmp_path):
    old = sqlite3.connect(s.DB_PATH)
    old.execute("CREATE TABLE follows (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,"
                " streamer TEXT NOT NULL, game TEXT NOT NULL DEFAULT '', UNIQUE(chat_id, streamer, game))")
    old.execute("INSERT INTO follows (chat_id, streamer, game) VALUES (1, 'xqc', 'Minecraft')")
    old.commit()
    old.close()
    row = s.db_all_follows()[0]
    assert (row["streamer"], row["display"], row["game_id"]) == ("xqc", "", "")


def test_alert_content(s):
    f = {"chat_id": 1, "streamer": "nova", "display": "Nova", "game": "Minecraft", "game_id": "27471"}
    alert = s.build_alert(f, stream("nova", "Minecraft", title="day 40 <3 & counting", viewers=12408), False)
    assert "<i>day 40 &lt;3 &amp; counting</i>" in alert["text"]
    assert "12,408 watching" in alert["text"]
    assert alert["photo"].startswith("https://static-cdn.jtvnw.net/previews-ttv/live_user_nova-1280x720.jpg?t=")
    assert alert["url"] == "https://twitch.tv/nova"


def test_unfollow_one_game_or_all(s):
    follow(s, 1, "nova", "Minecraft")
    follow(s, 1, "nova", "Hades II")
    follow(s, 1, "nova")
    assert s.db_delete_follows(1, "nova", "minecraft") == 1
    assert s.db_delete_follows(1, "nova") == 2
    assert s.db_list_follows(1) == []


def test_live_for():
    from spotter import live_for
    assert live_for("not a date") == ""
    assert live_for("2000-01-01T00:00:00Z").endswith("m")
