<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/logo-dark.png">
    <img src="docs/logo-light.png" alt="Spotter" width="460">
  </picture>
</p>

<p align="center">
  A Telegram bot that tells you when a Twitch streamer goes live,<br>
  or only when they start playing the game you care about.
</p>

<p align="center">
  <a href="https://t.me/SpotterLiveBot"><b>Open @SpotterLiveBot in Telegram</b></a>
</p>

<p align="center"><img src="docs/example.png" alt="A Spotter alert with a stream preview and a Watch button, and the /list screen with tap-to-remove follows" width="720"></p>

## Why

Twitch tells you when a channel goes live, whatever they're playing. If you only watch a streamer for one game, that's a lot of noise. Spotter waits until they're actually playing it, including when they switch to it halfway through a stream.

## Using it

Open [@SpotterLiveBot](https://t.me/SpotterLiveBot) and send:

| Command | What it does |
| --- | --- |
| `/follow xqc` | Alert me whenever xqc goes live |
| `/follow xqc Minecraft` | Alert me only when xqc is playing Minecraft |
| `/list` | Show my follows; tap one to remove it |
| `/unfollow xqc` | Stop following xqc |
| `/feedback your message` | Send ideas or report a problem to whoever runs the bot |

If a game name is ambiguous, Spotter shows the closest Twitch categories as buttons. Each alert has the stream's preview image, title, viewer count and a **Watch on Twitch** button. Spotter doesn't repeat itself: after an alert you hear nothing more until they go offline, or switch away from your game and back to it.

**Groups:** add the bot to a group and everyone in it gets the alerts. Only group admins can change what the group follows.

## Privacy

Spotter stores your chat ID, whether it's a private chat or a group, when you first and last used it, the streamers and games you follow, and a count of alerts sent. It doesn't store names or messages. Block the bot or remove it from a group and that chat's data is deleted; only an anonymous count of chats that left remains.

If you use `/feedback`, your message goes to whoever runs the bot along with your Telegram name and username, so they can answer. It isn't saved.

## Run your own

The public bot is free, but you can run your own copy if you'd rather keep it private or change how it works. It's a single small container.

You need:

- A computer or server that stays on, with [Docker](https://docs.docker.com/get-docker/)
- A Telegram bot token: message [@BotFather](https://t.me/BotFather), send `/newbot`, and copy the token
- A Twitch app (free): go to the [Twitch developer console](https://dev.twitch.tv/console/apps), click **Register Your Application**, use `http://localhost` as the OAuth redirect URL and **Application Integration** as the category, then copy the Client ID and create a Client Secret

Then:

```bash
mkdir spotter && cd spotter
curl -fsSLO https://raw.githubusercontent.com/AhmedNSidd/spotter/main/compose.yaml
curl -fsSL https://raw.githubusercontent.com/AhmedNSidd/spotter/main/.env.example -o .env
```

Fill in `.env`, then start it:

```bash
docker compose up -d
docker compose logs -f
```

You should see `Spotter running as @YourBot`. Send your bot `/start`.

To update later: `docker compose pull && docker compose up -d`.

### Settings

All settings go in `.env`.

| Setting | Default | |
| --- | --- | --- |
| `TELEGRAM_TOKEN` | | Required. From @BotFather |
| `TWITCH_CLIENT_ID` | | Required. From the Twitch developer console |
| `TWITCH_CLIENT_SECRET` | | Required |
| `ALLOWED_USERS` | empty | Comma-separated Telegram user IDs. Empty means anyone can use your bot |
| `ADMIN_USER_ID` | | Your Telegram user ID. Enables `/stats` (users, new and active this week, follows, alerts) and sends `/feedback` messages to you; answer them with `/reply <chat id> <message>`. Without it, `/feedback` points people to GitHub issues |
| `DONATE_URL` | | A tip link. Adds `/donate` and a one-time thank-you note after a chat's 50th alert |
| `POLL_INTERVAL` | `30` | Seconds between Twitch checks |
| `MAX_FOLLOWS` | `10` | Follows allowed per chat |

To find your Telegram user ID, message [@userinfobot](https://t.me/userinfobot).

### Without Docker

Python 3.11 or newer:

```bash
pip install -r requirements.txt
set -a && . ./.env && set +a
DATA_DIR=./data python spotter.py
```

## Development

```bash
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest tests
```

The tests use a fake Twitch and a throwaway database, so they need no tokens. GitHub Actions runs them on every push and pull request, and only builds the image if they pass.

## License

[MIT](LICENSE). Spotter isn't affiliated with Twitch or Telegram.
