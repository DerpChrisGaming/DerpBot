# DerpBot v0.2.0

Private alpha Discord bot for YouTube scheduled/live streams, uploads (including Shorts), Twitch streams, and linked-platform announcements.

## Hosting

Use Python 3.12 or a compatible newer version. Install dependencies with `python -m pip install -r requirements.txt` and start with `python bot.py`. Run one instance only.

Set environment variables using the hosting panel or copy `.env.example` to `.env` on the host only and fill in the values securely. Never commit `.env` or credentials. `DISCORD_GUILD_IDS` is a comma-separated list of allowed Discord server IDs.

The bot stores persistent settings and history in `bot.sqlite3` next to `bot.py` and writes rotating logs to `bot.log`. Use persistent writable storage and keep these files outside Git. To migrate, stop the local bot before copying the database (and any SQLite sidecar files if present) via a secure host file manager or SFTP. Back up the database before redeploying.

For Windows, use Setup.bat and StartBot.bat. For Linux hosting, use the Python commands above.

Use `/status`, `/addstreamer`, `/editannouncements`, `/streamers` and `/test` in Discord. `/resetstreamers` is destructive and intended for testing.

## v0.2.0 stability update (Windows)

Stop the running bot using Ctrl+C. Back up the existing installation, including the database and any SQLite sidecar files. Extract the update ZIP into the existing bot directory and overwrite the supplied files. Run UpdateDependencies.bat once, then StartBot.bat. Do not delete .env or bot.sqlite3. The database migration adds archive bookkeeping columns automatically; it retains all settings and delivery history. If reverting to an earlier version, restore the pre-upgrade database backup as well as the code.

- `/status`: process resident RAM, sampled peak RAM, CPU (one logical core = 100%), uptime, logging mode, log storage, database working/archived counts, pending retries, and API status. Resource sampling runs every 30 seconds and logs every five minutes in Normal or Verbose mode.
- `/loglevel`: Normal (important events), Verbose (detailed polling, default), Errors only. The application owner can change both file and console logging without restarting. The preference persists in the database. The optional `DERPBOT_LOG_LEVEL` environment setting is used when no preference has been saved.
- `/restart`: application owner only; requires the updated StartBot.bat or a compatible host supervisor configured to restart on exit code 75 and `DERPBOT_RESTART_SUPPORTED=1`. There are no scheduled restarts; ordinary crashes still require manual restart or an external supervisor.
- Rotating logs: approximately 8 MB total (2 MB per file, three backups). The hosting panel or Windows terminal manages its own console scrollback separately.
- Daily SQLite backup: first monitoring cycle, then hourly checks, retaining seven dated UTC snapshots in `backups/`. No off-machine backup is included. Never publish these files. To restore, stop the bot, save the existing database and sidecars elsewhere, then copy the desired snapshot to `bot.sqlite3` with no stale sidecars present.
- Hourly maintenance archives terminal items unchanged for more than 30 days from routine scans, without deleting their records or delivery history. Active/scheduled/pending records remain monitored. Old terminal announcements no longer receive routine edits after archival unless the state changes or a paired stream is still being tracked. Historical disk usage may still grow; archive is a processing optimization, not destructive pruning.
- Discord message caching disabled; expired retries are removed each cycle. These measures reduce avoidable RAM usage but actual long-term resource consumption needs live testing.
