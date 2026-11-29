#!/usr/bin/env python3
"""Daily FPL login check and session keep-alive.

Logs in the way the deadline pipeline does (cached token, then refresh
token, then the browser form) and changes nothing on FPL. Two jobs:

- keep the rotating refresh token in use, so the pipeline normally renews
  its session without the reCAPTCHA sign-in form;
- turn a broken login into a high-priority ntfy alert days before a
  deadline, not six hours before it (GW12 2026-27: three failed runs on
  deadline day, seen only because Jolyon asked).

Exit codes: 0 OK; 2 a handled failure this script has ALREADY alerted
(failed login, lost refresh token), which the unit lists in
SuccessExitStatus so OnFailure doesn't push a second, vaguer alert;
anything else (a crash, a timeout, a kill) is a unit failure and
OnFailure=ron-alert@ alerts.
"""
import logging
import sys
from pathlib import Path

project_root = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(project_root))

import requests

ALERTED = 2   # handled failure, alert already sent (SuccessExitStatus=2)

from notifications import ntfy
from services.fpl_submission import FPLSubmissionClient, FPL_BASE_URL

logger = logging.getLogger('ron_clanker.session_keepalive')


def next_deadline() -> str:
    """The next deadline from FPL's public API, or '' if unavailable."""
    try:
        events = requests.get(f"{FPL_BASE_URL}/bootstrap-static/",
                              timeout=15).json().get('events', [])
        nxt = next((e for e in events if e.get('is_next')), None)
        if nxt:
            return f"GW{nxt['id']} deadline {nxt['deadline_time']}"
    except Exception as e:
        logger.debug(f"deadline lookup failed: {type(e).__name__}")
    return ''


def check() -> int:
    client = FPLSubmissionClient(dry_run=True)
    if client.login():
        logger.info(f"FPL login OK via {client.login_method}")
        if client.state_save_failed:
            ntfy.send(
                "FPL login worked but the new session could not be saved "
                "(disk or permissions on data/.browser_state). The rotated "
                "refresh token is lost, so the next login needs the "
                "reCAPTCHA form. Check: journalctl --user -u "
                "ron-session-keepalive",
                title='Ron ALERT: FPL session not saved', priority='high',
                tags='warning')
            return ALERTED
        if client.login_method == 'browser-unsaved':
            ntfy.send("FPL login worked via the sign-in form, but another "
                      "Ron process held the session lock, so the new session "
                      "was not saved. Normal if a pipeline run overlapped; "
                      "repeats are not.", title='Ron: login note',
                      priority='low', tags='key')
        elif client.login_method == 'browser':
            # Worked, but only through the reCAPTCHA form: the refresh
            # token was missing or rejected. Worth knowing, not urgent.
            ntfy.send("FPL login needed the sign-in form today (refresh "
                      "token missing or rejected). It worked; a new refresh "
                      "token is saved.", title='Ron: login note',
                      priority='low', tags='key')
        return 0

    deadline = next_deadline()
    logger.error("FPL login FAILED")
    ntfy.send(
        "FPL login failed in the daily check: Ron cannot submit until this "
        f"is fixed.{' Next: ' + deadline + '.' if deadline else ''} "
        "Check: journalctl --user -u ron-session-keepalive",
        title='Ron ALERT: FPL login failing', priority='high', tags='warning')
    return ALERTED


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s [%(name)s] %(levelname)s: %(message)s')
    # A crash propagates (exit 1) so the unit fails and OnFailure alerts.
    return check()


if __name__ == '__main__':
    sys.exit(main())
