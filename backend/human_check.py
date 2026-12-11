"""Accounts whose check-in needs a human verification, and a once-a-day desktop reminder.

The reminder only says that a site is waiting for a manual check-in. It never opens or
solves the verification; the human completes it through the assisted check-in window.
"""
import asyncio
import subprocess
import sys
from datetime import datetime

HUMAN_CHECK_PREFIX = '该站点签到需要人机验证'
_notified = {}


def is_pending(row):
    try:
        return row['status'] == 'manual_required' and (row['last_message'] or '').startswith(HUMAN_CHECK_PREFIX)
    except (KeyError, IndexError):
        return False


async def notify_once(account_id, site, name):
    """Best-effort macOS notification, at most once per account per local day."""
    today = datetime.now().astimezone().date()
    if _notified.get(account_id) == today:
        return False
    _notified[account_id] = today
    if sys.platform != 'darwin':
        return False
    text = f'{site} · {name} 今日需要手动签到（人机验证）。打开码粮，点击「开始依次签到」。'
    try:
        # Text goes in as argv, never spliced into the script itself.
        process = await asyncio.create_subprocess_exec(
            '/usr/bin/osascript', '-e', 'on run argv', '-e',
            'display notification (item 1 of argv) with title (item 2 of argv)', '-e', 'end run',
            text[:200], '码粮 CodeFuel', stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        await asyncio.wait_for(process.wait(), 10)
        return process.returncode == 0
    except Exception:
        return False
