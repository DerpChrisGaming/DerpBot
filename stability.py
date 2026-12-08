"""Bounded runtime bookkeeping, resource measurements and SQLite snapshots."""
import logging
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
import psutil

LEVELS = {'normal': logging.INFO, 'verbose': logging.DEBUG, 'errors': logging.ERROR}

def set_logging(mode):
    if mode not in LEVELS:
        raise ValueError('Unknown logging mode')
    logging.getLogger().setLevel(LEVELS[mode])
    for handler in logging.getLogger().handlers:
        handler.setLevel(LEVELS[mode])
    # Keep warnings from network libraries without enabling raw transport debugging.
    logging.getLogger('discord').setLevel(max(logging.INFO, LEVELS[mode]))
    logging.getLogger('aiohttp').setLevel(max(logging.WARNING, LEVELS[mode]))


def prune_retries(retry, now=None):
    now = time.monotonic() if now is None else now
    expired = [key for key, deadline in retry.items() if deadline <= now]
    for key in expired:
        retry.pop(key, None)
    return len(expired)


class Metrics:
    def __init__(self):
        self.started = time.monotonic()
        self.process = psutil.Process()
        self.process.cpu_percent(None)
        self.cpu = None
        self.rss = None
        self.peak = 0

    def sample(self):
        self.rss = self.process.memory_info().rss
        self.peak = max(self.peak, self.rss)
        self.cpu = self.process.cpu_percent(None)
        return self.rss, self.cpu

    def uptime(self):
        seconds = int(time.monotonic() - self.started)
        days, seconds = divmod(seconds, 86400)
        hours, seconds = divmod(seconds, 3600)
        minutes, seconds = divmod(seconds, 60)
        return f'{days}d {hours}h {minutes}m {seconds}s'


def log_bytes(root):
    return sum(p.stat().st_size for p in Path(root).glob('bot.log*') if p.is_file())


def daily_backup(database, directory, keep=7, day=None):
    """SQLite online backup captures committed WAL changes; keep last seven dated snapshots."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    day = day or datetime.now(timezone.utc).strftime('%Y-%m-%d')
    destination = directory / f'derpbot-{day}.sqlite3'
    if not destination.exists():
        temporary = destination.with_suffix('.tmp')
        try:
            if temporary.exists(): temporary.unlink()
            with sqlite3.connect(database, timeout=15) as source, sqlite3.connect(temporary) as target:
                source.backup(target)
                if target.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                    raise RuntimeError('Backup integrity check failed')
            # Context managers commit but do not close sqlite connections on Windows.
            # Explicit close before renaming.
            source.close(); target.close()
            os.replace(temporary, destination)
        except BaseException:
            if 'source' in locals(): source.close()
            if 'target' in locals(): target.close()
            temporary.unlink(missing_ok=True)
            raise
    snapshots = sorted(directory.glob('derpbot-????-??-??.sqlite3'), reverse=True)
    for old in snapshots[keep:]: old.unlink()
    return destination.name
