"""ntfy push notifications: Ron's alerts and short updates to Jolyon's phone.

Slack is muted (RON_CHANNEL_MUTED), so until Nov 2026 ops alerts went only
to the log. On 27 Nov three failed GW12 logins went unseen for four hours.
This is the out-of-band channel, the same pattern other projects on this
machine use (plbet: src/plbet/alerts.py).

RON_ALERT_URL in .env (gitignored) is the full topic URL
(https://ntfy.sh/<topic>). ntfy.sh has no auth: the unguessable topic is
the only secret. Never log or print it, and never send secrets or
personal details (tokens, cookies, the FPL login email) in a message.
Anyone who has the topic can read it.

send() never raises: an alert failure must not break the job it reports
on. Without RON_ALERT_URL it is a no-op that returns False.

CLI (used by the ron-alert@.service OnFailure template):
    python -m notifications.ntfy --title "Ron FAILURE" --priority high "text"
"""

import argparse
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Optional

import requests

logger = logging.getLogger('ron_clanker.ntfy')

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PRIORITIES = ('min', 'low', 'default', 'high', 'urgent')
MAX_BODY = 4000          # ntfy.sh truncates message bodies past 4096 bytes
HARD_TIMEOUT = 15        # wall-clock cap per push, DNS included
_env_loaded = False


def _alert_url() -> Optional[str]:
    global _env_loaded
    url = os.getenv('RON_ALERT_URL')
    if not url and not _env_loaded:
        _env_loaded = True
        try:
            from dotenv import load_dotenv
            load_dotenv(PROJECT_ROOT / '.env', override=False)
        except Exception:
            pass
        url = os.getenv('RON_ALERT_URL')
    return url or None


def _header(text: str) -> str:
    """HTTP headers must be latin-1: keep titles plain ASCII."""
    return text.encode('ascii', 'replace').decode('ascii')[:200]


def send(message: str, title: str = 'Ron Clanker',
         priority: str = 'default', tags: str = 'soccer',
         url: Optional[str] = None) -> bool:
    """Push `message` to Ron's ntfy topic; True if ntfy accepted it."""
    try:
        url = url or _alert_url()
        if not url:
            logger.debug("ntfy: RON_ALERT_URL not set, not sent")
            return False
        if priority not in PRIORITIES:
            priority = 'default'
        body = (message or '').encode('utf-8')[:MAX_BODY]
        headers = {'Title': _header(title), 'Priority': priority,
                   'Tags': _header(tags)}

        def post():
            r = requests.post(url, data=body, timeout=10, headers=headers)
            if r.status_code == 200:
                return True
            logger.warning(f"ntfy post failed: HTTP {r.status_code}")
            return False
        ok = bounded(post, HARD_TIMEOUT)
        if ok is None:
            logger.warning(f"ntfy post gave up after {HARD_TIMEOUT}s")
        return bool(ok)
    except Exception as e:
        # the exception text can carry the URL (the topic): type only
        logger.warning(f"ntfy post failed: {type(e).__name__}")
        return False


def bounded(fn, timeout: float):
    """fn() in a daemon thread, waited on for at most `timeout` seconds:
    its result, or None if it is still running or raised. requests'
    timeouts don't bound DNS resolution, and a hung notification must not
    keep a failing job alive (its unit's OnFailure alert fires only when
    the job exits). A daemon thread left running does not block exit."""
    box = {}

    def run():
        try:
            box['v'] = fn()
        except Exception as e:
            box['e'] = e
    t = threading.Thread(target=run, daemon=True, name='ron-notify')
    t.start()
    t.join(timeout)
    if 'e' in box:
        # the exception text can carry the URL (the topic): type only
        logger.warning(f"notification failed: {type(box['e']).__name__}")
    return box.get('v')


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('message')
    ap.add_argument('--title', default='Ron Clanker')
    ap.add_argument('--priority', default='default', choices=PRIORITIES)
    ap.add_argument('--tags', default='soccer')
    a = ap.parse_args(argv)
    ok = send(a.message, title=a.title, priority=a.priority, tags=a.tags)
    print('sent' if ok else 'NOT sent (RON_ALERT_URL unset or ntfy error)')
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
