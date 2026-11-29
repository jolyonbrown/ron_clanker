# Ron Clanker — Architecture

How the system actually works, as of October 2026 (season 2026-27).
Operational commands are in [OPERATIONS.md](OPERATIONS.md); superseded
design documents are in `docs/archive/`.

## Shape

Ron is a set of **scheduled Python scripts** over one **SQLite database**
(`data/ron_clanker.db`, WAL mode). Components call each other directly;
there is no message bus (the Redis event bus was removed in October 2026
— nothing ever consumed its events). Scheduling is **systemd user
timers**; the network dependencies are the public FPL API, the FPL login
(headless Chromium), and the optional plbet export file.

```
systemd timers ──► scripts/*.py ──► agents/ + services/ + ml/ ──► SQLite
                                         │
                       FPL API (data) ◄──┤──► FPL API (submission, OIDC login)
                plbet export (market λ) ─┘
```

## The weekly decision (pre-deadline)

`ron-deadline-check` (every 2h) runs `schedule_next_deadline.py`, which
creates a transient timer 6h before the next deadline. That fires
`autonomous_gameweek.py`:

1. **Collect** — `collect_fpl_data.py` syncs players, fixtures, prices,
   availability from the FPL API.
2. **Select** — `pre_deadline_selection.py` → `RonManager.make_weekly_decision`
   (`agents/manager_agent_v2.py`):
   - predictions for the 8-GW horizon (below);
   - transfers: `agents/transfer_optimizer.py` — XI-aware: a swap is
     worth what it adds, summed over 8 GWs, to the best formation-legal
     XI's xP + the captain's second share + 0.25 × outfield bench; any of
     the 15 can be sold. Greedy single swaps while each gains ≥ 4 pts
     (the first only > 0 when 5 FTs are banked); no hits. Forced sales
     (players gone or out ≥ 3 of the next 4 GWs) go first. Optional
     swaps use raw xP: the ownership multipliers of the LOW/BOLD risk
     strategy no longer steer them. The legacy raw-xP scan remains behind
     `XI_AWARE = False`;
   - chips: `services/chip_strategy.py` — plan every available chip over
     its window; play only if EV clears an absolute floor AND beats the
     best visible future by a premium; at window end, team chips (BB/TC)
     are forced, transfer chips (FH/WC) lapse unless above their floor;
   - XI and bench: `services/squad_optimizer.py` (MILP, starter- and
     captain-weighted); wildcard/free-hit rebuilds use the same MILP;
   - captain = highest-xP starter, vice = second;
   - writes `draft_team`, `decisions` (with reasoning), `transfers`.
3. **Submit** — `services/fpl_submission.py`: Playwright login
   (PingOne OIDC at account.premierleague.com), transfers POST, then
   picks/captain/chip POST (separate calls — one can succeed while the
   other fails).
4. **Verify** — reads `/my-team/` back and compares with the draft.
5. **Announce** — `send_team_announcement.py` (Slack; currently muted).
6. On success writes `data/.pipeline_complete_gw{N}.json`; without it
   the 2-hourly check re-runs the pipeline until the deadline.

## Predictions

`agents/synthesis/engine.py` (`DecisionSynthesisEngine.run_ml_predictions`)
blends up to three members and stores GW-total xP in `player_predictions`
(each pass replaces the GW's snapshot):

- **Component prior** (`ml/prediction/component_prior.py`) — per-category
  Poisson expected points (appearance, goals, assists, clean sheet,
  2+ conceded, defensive contribution with opponent factors, saves,
  bonus, cards). Player rates: last season's archive blended with this
  season's by exposure. Start probability: recency-weighted real lineup
  starts over a prior of 1.1 × last season's start share. Team strength:
  archive/config priors blended with this season's results and, where
  available, plbet's market-implied expected goals (60/40 toward the
  market). Interpretable, works from GW1.
- **ML ensemble** (`ml/prediction/model.py`) — position-specific stacked
  models on engineered features, adjusted for availability and P(plays).
  Its features read live season aggregates, so it cannot be honestly
  back-tested on past GWs of the current season; it runs in **shadow**.
- **plbet member** — the component prior with plbet's per-player inputs
  (start probability, P(60+ | start), sub appearance, xG and xA per start)
  substituted, from `fpl_player_predictions.json` (contract v3,
  `ml/prediction/player_feed.py`). It covers each team's next fixture
  only, and fails open to the component. Where plbet's news overlay is
  on, its availability-aware values are used and Ron's own
  chance-of-playing factor is not applied a second time.
- **nofeed** (diagnostic, never blended) — the component prior with
  plbet's match-model export switched off. It is scored with the others
  so the export's contribution is measured on the decisions as made; it
  is kept out of the scoring universe, so adding it moves nothing else.
- **Blend** — the weights are fitted to minimise the blend's squared
  error over every decision-pool player (any member's xP >= 2) in the
  last 3 scored GWs, with each challenger (ML, plbet) >= 0 and the
  challengers together capped at 0.8. Fitting the pooled errors, rather
  than weighting by inverse-MSE, accounts for the members' errors being
  correlated (ML vs component: 0.92 over GW6-8). A challenger gets 0
  until it has 2 GWs scored alongside the component, and only the
  latest 3 component-scored GWs count. A challenger that drops out (as
  plbet's feed did in the November 2026 Understat outage) therefore
  re-earns its weight on fresh GWs and isn't refitted on stale ones.
  When the challengers' scored GWs don't overlap enough, the one with
  the least history sits out. Every member's predictions and scores stay internal
  (`prediction_shadow`, `model_scores`). Under the plbet FIREWALL, they
  are never shared with plbet before 2027-06-01.

Availability for every member and the transfer optimizer is one rule
(`ml/prediction/availability.py`): FPL's chance of playing applies to the
next GW only; later GWs use the return date in the news ("Expected back
17 Oct", "Suspended until 17 Oct").

## Learning loops (post-gameweek)

`ron-post-gameweek` (08:00 and 20:00 daily; acts once a GW is finished)
runs `post_gameweek_workflow.py`: collect results (`player_gameweek_history`,
incl. real starts), league standings and rivals, Ron's team sync,
performance review, and:

- `component_calibration.py` — per-category predicted vs actual
  (`component_breakdown` → `component_calibration`); correction factors
  live in `DEFAULT_CORRECTIONS` / `config/component_corrections.json` and
  are derived **per start**, never from population ratios;
- `score_prediction_models.py` — scores each ensemble member
  (`prediction_shadow` → `model_scores`); these rows set the ML weight.

## Evaluation tooling

- **Backtest harness** (`backtest/`) replays a finished season through the
  live optimizer and chip code (`data/backtest/` DB, rebuilt by
  `scripts/build_backtest_db.sh` after each rollover). Use it to A/B any
  decision-rule change in points.
- **Walk-forward** (`scripts/component_walkforward.py`) replays the
  component prior on last season.
- **Rehearsal test** (`RON_REHEARSAL=1 pytest tests/test_pipeline_rehearsal.py`)
  runs the full weekly decision offline on a DB copy and checks FPL's
  submission invariants. Run it before merging decision-path changes.

## Data and seasons

- FPL API is the source of truth for players, teams, prices, chips.
- Entry ids AND league ids are reissued every season:
  `scripts/season_rollover.py` archives the closing season
  (`data/archives/`), migrates history by stable player code, wipes
  id-keyed tables; the new entry is created via `/api/entry-create/`.
- `data/schema.sql` must match the live DB; new tables go in both, with
  a migration in `data/migrations/`.

## External interfaces

- **plbet** (`docs/INTERFACE_PLBET.md`, contract v3) — reads its fixture
  export (market-implied goals/clean sheets) and per-player outlook feed;
  plbet reads only our `players`, `teams` and `fixtures` tables.
- **Slack** (`notifications/slack.py`) — Ron's voice to the league
  channel, ops alerts to a private channel; both muted via
  `RON_CHANNEL_MUTED`.
