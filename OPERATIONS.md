# Ron Clanker — Operations Runbook

Ron runs unattended. This is what runs when, how to check on it, and
what to do when something goes wrong. Architecture: [ARCHITECTURE.md](ARCHITECTURE.md).
All commands run from the repo root with `venv/bin/python`.

## Schedule (systemd user timers)

| Timer | When | Runs |
|---|---|---|
| `ron-deadline-check` | every 2h | `schedule_next_deadline.py` → transient `ron-gw{N}-pipeline` timer 6h before the deadline → `autonomous_gameweek.py` |
| `ron-post-gameweek` | 08:00, 20:00 | `post_gameweek_workflow.py` (acts once the GW is finished) |
| `ron-data-collection` | 02:30 | `collect_fpl_data.py` |
| `ron-daily-scout` | 03:00 | `daily_scout.py` (news gathering; output not yet persisted) |
| `ron-session-keepalive` | 09:15 | `fpl_session_keepalive.py` (FPL login check; ntfy alert if it fails) |
| `ron-price-snapshot` | 22:30 | `collect_price_snapshots.py` (+ price-change detection) |
| `ron-price-predict` | 23:00 | `predict_price_changes.py` (informational) |
| `ron-db-maintenance` | Sun 03:00 | `db_maintenance.py`, `backup_database.py`, `rotate_logs.py` |
| `ron-price-train` | Sun 04:00 | `train_price_model.py` |

```bash
systemctl --user list-timers --all | grep ron      # what's scheduled
systemctl --user --failed                          # anything broken
journalctl --user -u ron-post-gameweek --since today
```

Install/refresh the units: `scripts/setup_systemd_timers.sh`
(definitions in `config/systemd/`).

## Is Ron OK? (weekly check)

1. GW pipeline timer exists before each deadline:
   `systemctl --user list-timers | grep pipeline`.
2. After the deadline: `data/.pipeline_complete_gw{N}.json` exists and
   `logs/autonomous_gw{N}_*.log` ends with "VERIFIED".
3. After the GW: `logs/cron_post_gw.log` shows the workflow summary,
   `model_scores` / `component_calibration` have rows for the GW.
4. Outputs, not just exit codes. Slack is muted, but failures now push
   to ntfy (see below). A job can still exit 0 and produce nothing (the
   scout and the price predictor did, for a whole season). Check freshness:
   `players.updated_at`, `player_transfer_snapshots` max date,
   `player_gameweek_history` max GW.

## Routine commands

```bash
# Rehearse a gameweek (no FPL submission, no Slack)
venv/bin/python scripts/autonomous_gameweek.py --gameweek N --dry-run
#  ...then remove its rows so they can't leak into the real run:
#  DELETE FROM draft_team WHERE for_gameweek=N; DELETE FROM decisions
#  WHERE gameweek=N; DELETE FROM transfers WHERE gameweek=N;

# Offline end-to-end check (DB copy, network blocked, ~3.5 min)
RON_REHEARSAL=1 venv/bin/pytest tests/test_pipeline_rehearsal.py

# Run the real pipeline now (e.g. a missed run before the deadline)
venv/bin/python scripts/autonomous_gameweek.py --gameweek N

# Post-gameweek workflow for a specific GW
venv/bin/python scripts/post_gameweek_workflow.py --gw N

# Prediction member scores / calibration
venv/bin/python scripts/score_prediction_models.py
venv/bin/python scripts/component_calibration.py

# A/B a decision-rule change on last season (minutes per run)
venv/bin/pytest tests/test_backtest -q
```

Before merging anything that touches the decision path: the full test
suite, the rehearsal test, and a `--dry-run`.

## Incident playbooks

**FPL login fails.** First check whether it's FPL's side:
`curl -s -o /dev/null -w "%{http_code}" https://account.premierleague.com/as/.well-known/openid-configuration`
(200 = up; 5xx/403 = their sign-in is down — the deadline check re-fires
the pipeline every 2h, so it retries on its own). A site redesign
breaking the selectors shows as a timeout while that URL returns 200.
List the sign-in form's buttons (headless, no credentials) before
editing selectors. On 27 Nov 2026 a hidden `#recaptchaButton` took
`button[type=submit]`, and the visible `#btnSignIn` has no type
attribute. Run the real pipeline as soon as it's fixed (see Routine
commands).

How login works (since 29 Nov 2026): the cached access token (1h life),
then the OIDC refresh token (no browser, no reCAPTCHA; 180-day life,
rotates on every use), and only then the sign-in form, which saves a
fresh refresh token. All three live in `data/.browser_state/session.json`
(owner-only, gitignored; never print or commit it). `ron-session-keepalive`
runs this daily and pushes a high-priority ntfy alert when all three
fail, so a broken login shows up days before a deadline. A low-priority
"login note" means the refresh token was missing or rejected and the
form was needed; one is normal after the token expires, repeats are not.
Check which path the pipeline used: `grep -h "renewed with refresh\|via
headless\|Restored existing" logs/autonomous_gw*.log | tail`.

**Submission partly failed.** Transfers and picks are separate POSTs.
Check `FPLSubmissionClient().get_my_team()` (15 picks, no duplicates,
`transfers.made`). Fix the cause, re-run the pipeline; then dedupe the
`transfers` log rows it re-wrote.

**A chip was armed wrongly.** Before the deadline, POST the same picks
with `chip: null` (`submit_team(picks, chip=None)`); trust
`chips[].status_for_entry`, not `active_chip`. Insert a superseding
`decisions` row `{"chip": "none"}` (don't delete the original) or the
next submission re-arms it.

**Pipeline never ran / machine was down.** Check for the completion
marker and run the pipeline by hand if the deadline hasn't passed.
After downtime: sweep job outputs (above) and grep the latest
`autonomous_gw*` logs for FAILED.

## Season rollover (each summer)

1. `scripts/season_rollover.py --closing-season YYYY-YY` (dry-run by
   default; `--execute` archives to `data/archives/`, migrates history,
   wipes id-keyed tables).
2. New FPL entry: created automatically on the first submission
   (`/api/entry-create/`); its id is written to `.env` (`FPL_TEAM_ID`).
3. League ids are reissued too: find this season's mini-league in
   `/api/entry/{id}/` → `leagues.classic` (match last season's rival
   names) and set `FPL_LEAGUE_ID` in `.env`. The collector errors if Ron
   isn't a member.
4. Recreate `config/season_YYYY_YY.json` (manager changes, promoted
   club priors) for the component prior.
5. Rebuild the backtest DB: `scripts/build_backtest_db.sh YYYY-YY`.
6. Set `season:` in `config/special_events.yaml` to the new season and
   list any FT top-ups FPL announces (AFCON-style windows). Entries for
   another season are ignored, never applied.

Free transfers come from FPL's own `/my-team/` `transfers.limit` minus
`made` (`services/free_transfer_tracker.py`); the entry-history
reconstruction is only a fallback, and its disagreement with FPL is
logged as a warning. The reconstruction miscounted at GW14 2026-27 (-4
hit) and a stale AFCON top-up would have claimed 5 FTs at GW16.

## Configuration

`.env` (not in git): FPL credentials, `FPL_TEAM_ID`, `FPL_LEAGUE_ID`,
Slack webhooks, `RON_CHANNEL_MUTED=true` (silences Ron's Slack posts —
remove the line to unmute), `RON_ALERT_URL` (ntfy topic, see above). `config/component_corrections.json`
overrides component-prior correction factors.

## Alerts and updates (ntfy)

Ron pushes to his own ntfy.sh topic. `RON_ALERT_URL` in `.env` holds the
full topic URL; the topic is the only secret, so never log, print or
commit it. Subscribe to it in the ntfy app.
- **Failures (high):** any ops message that reads as a failure (ALERT,
  FAILED, crashed, timed out...), plus `ron-alert@<unit>`, which fires
  whenever any `ron-*` unit fails, including the transient GW pipeline
  units.
- **Updates (default):** "GWn team submitted" after a verified
  submission, and "GWn result" after the post-GW workflow.
- **Routine (low):** daily scout and price reports.

Every push runs with a hard time limit and never fails the job it
reports on (`notifications/ntfy.py`). Tests can't send real pushes, because
`tests/conftest.py` blanks the URL. Unit files live in
`config/systemd/`; copy them to `~/.config/systemd/user/` and run
`systemctl --user daemon-reload` after changing them.
```bash
venv/bin/python -m notifications.ntfy "test from Ron"          # a push
systemd-run --user --unit ron-alert-selftest \
  -p OnFailure=ron-alert@ron-alert-selftest.service.service /bin/false
```

## Manual intelligence (Claude Code)

Prompts for injury / press-conference / expert sweeps live in
`intelligence/subagent_prompts.py`; run them through a general-purpose
subagent and always include the training-data warning (the FPL API, not
model memory, is the truth for player clubs and status).
