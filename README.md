# DerpBot v0.1.9

Private alpha Discord bot for YouTube scheduled/live streams, uploads (including Shorts), Twitch streams, and linked-platform announcements.

## Hosting

Use Python 3.12 or a compatible newer version. Install dependencies with `python -m pip install -r requirements.txt` and start with `python bot.py`. Run one instance only.

Set environment variables using the hosting panel or copy `.env.example` to `.env` on the host only and fill in the values securely. Never commit `.env` or credentials. `DISCORD_GUILD_IDS` is a comma-separated list of allowed Discord server IDs.

The bot stores persistent settings and history in `bot.sqlite3` next to `bot.py` and writes rotating logs to `bot.log`. Use persistent writable storage and keep these files outside Git. To migrate, stop the local bot before copying the database (and any SQLite sidecar files if present) via a secure host file manager or SFTP. Back up the database before redeploying.

For Windows, use Setup.bat and StartBot.bat. For Linux hosting, use the Python commands above.

Use `/status`, `/addstreamer`, `/editannouncements`, `/streamers` and `/test` in Discord. `/resetstreamers` is destructive and intended for testing.
