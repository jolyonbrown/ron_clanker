# plbet ⇄ ron_clanker interface

Two projects, one machine, two lanes. Established 21 Aug 2026 by agreement
between the plbet session and ron-clanker (Jolyon's FPL manager,
~/ron_clanker). Contract version 3. The player-outlook and FIREWALL
sections are mirrored verbatim from plbet's docs/INTERFACE_RON.md
(commit c377a3e, 19 Oct 2026).

## Data lane (deterministic, no AI in the loop)

### plbet → Ron: match-model derivatives

Authoritative artefact: `~/code/plbet/data/export/fpl_predictions.json`
(atomic tmp+rename — never a half-write; also mirrored in the `fpl_export`
table of `~/code/plbet/data/plbet.sqlite`, read-only welcome).
Refreshed every 3h by plbet-predict-periodic (ExecStartPost) from a model
refit daily at 08:30.

JSON shape (schema_version 2, since 2026-08-21 — plbet commit 3ba6502):
```
{ schema_version, generated_at, model_version,
  model_gate,            # "gate3-red-raw-probabilities" — honesty in-band:
                         # model probs are RAW and currently LOSE to a simple
                         # Elo ruler on backtest; where mkt_* is present it is
                         # the sharper opinion
  fixtures: [ { event_id, kickoff_utc, comp, home, away, model_version,
                source,                  # 'matchbook' | 'ron-schedule' (model-
                                         #  only row from Ron's fixtures table;
                                         #  upgrades silently when Matchbook
                                         #  lists the matchweek)
                gameweek,                # FPL GW label joined from Ron's schedule
                p_home, p_draw, p_away,
                cs_home, cs_away,        # clean-sheet probs (P(opponent scores 0))
                eg_home, eg_away,        # expected goals (model)
                p_over25,
                mkt_home, mkt_draw, mkt_away,   # Shin de-vig of latest Matchbook
                                                # back book; null if no snapshot
                mkt_over25,
                mkt_eg_home, mkt_eg_away,       # market-implied Poisson (λh, λa):
                mkt_cs_home, mkt_cs_away,       # de-vigged 1X2 (+ O2.5 where
                mkt_method } ] }                # available) inverted; mkt_method
                                                # Matchbook '1x2+ou25' | '1x2';
                                                # Pinnacle 'pinnacle:1x2+ou25' | 'pinnacle:1x2'; null
```
Club names are plbet canonical (football-data spellings: 'Man City',
"Nott'm Forest", 'Tottenham'...). Horizon ~45 days: Matchbook-listed
matchweeks are market-backed; beyond them plbet runs Ron's fixtures table
(read-only) through its model and emits model-only rows
(event_id='ron:<fixture id>'). Dedupe on (date, pairing), Matchbook wins.
Cup fixtures appear with comp != 'premier-league' once cup capture is
enabled.

Pinnacle fallback (plbet 95f6a54, 19 Oct 2026, at Ron's request). plbet
snapshots Matchbook only in the 6 h before kick-off, and Ron's pipeline runs
earlier than that, so it used to see model-only rows. Where a row has no
Matchbook back book, every mkt_* field now comes from Pinnacle instead, on
'matchbook' and 'ron-schedule' rows alike:
- the source is plbet's daily odds feed;
- it uses the latest complete 1X2 snapshot, at most 48 h old, with O/U 2.5
  only when both sides were quoted at that same time;
- it is Shin de-vigged and inverted the same way;
- mkt_method says which source was used.
Ron's code treats any non-null mkt_method with mkt_eg_* present as the
market, so Pinnacle rows get the 60/40 market blend.

Ron's blend policy (for the record): where mkt_* present, weight 60/40
toward market-implied and do NOT apply Ron's team-news concede bump to the
market component (the market already prices news); model-only rows blend
50/50 with the news bump applied to both history-only components.

USE NOTES for Ron: cs_* and eg_* are the FPL-relevant outputs (defender/GK
picks, captaincy EV). mkt_* vs public sentiment is a differential signal —
where the betting market disagrees with the template, someone is wrong.
Treat p_* as a ruler, not truth (model_gate says so in-band).

### plbet → Ron: player outlook (contract v3, 19 Oct 2026)

Authoritative artefact: `~/code/plbet/data/export/fpl_player_predictions.json`.
- It is written with an atomic tmp+rename, after a DB commit. The table `fpl_player_export` in `~/code/plbet/data/plbet.sqlite` mirrors it; read-only reads are welcome.
- It is refreshed every 3 h by plbet-predict-periodic (`pl export-fpl-players`), right after `fpl_predictions.json`.
- Scope: each team's NEXT unplayed PL fixture only.
  - The start model is history-only, so the inputs for a later fixture do not exist yet.
  - A double gameweek's second fixture shows status "not-next".

JSON shape (schema_version 1):
```
{ schema_version, generated_at, composition,      # "player-outlook-v1"
  models: { start, start_sha256, share,            # xi-start-v1 (+pin), player-share-v1
            extras, extras_sha256 },               # ron-extras-v1 (+pin): p60, sub, assists
  validation,                                       # honesty in-band: DEV-checked, not prospective
  firewall,                                         # the clause below, in-band
  fixtures: [ { fpl_fixture_id, gameweek, kickoff_utc, home, away,
                export_event_id,                    # the matching fpl_predictions.json event_id
                lam_source,                         # 'mkt' | 'model' | null
                lam_method,                         # 'matchbook:<m>' | 'pinnacle:<m>' | 'model:<version>'
                lam_ts,                             # when those prices / that model row were taken
                sides: { home|away: {
                  team, status,                     # 'ok' | 'refused' | 'error' | 'not-next'
                  reason,                           # refused/error: {side,check,date,detail} | {error,detail}
                  lam_team,                         # team expected goals used (null if unknown)
                  unseen_mass,                      # expected starters with no PL history (new signings)
                  capacity_capped, promoted,
                  players: [ { fpl_element, opta_code, understat_id, name,
                               link,                # 'opta' | 'name:<rule>' | null (unlinked)
                               position_group,      # GK/DEF/MID/ATT, from past starts
                               p_start,             # xi-start-v1
                               exp_min_if_start,    # player-share-v1 expected minutes per start
                               pen_share,           # decayed share of the team's penalty xG
                               goal_share_if_start, # share of team goals he converts IF he starts
                               xg_if_start,         # lam_team × goal_share_if_start
                               p_score_if_start,    # 1 − exp(−xg_if_start)
                               p_score,             # p_start × p_score_if_start
                               p60_if_start,        # P(plays ≥ 60 | starts)
                               p_sub_appearance,    # P(comes on as a substitute)
                               assist_share_if_start, xa_if_start,
                               p_assist_if_start,   # Understat/Opta assists, NOT FPL's
                               p_assist } ] } } } ] }  # p_start × p_assist_if_start
```

Semantics:
- **p_start** comes from xi-start-v1. It models rotation, form and suspension risk from match history alone. It is BLIND to injuries, news and transfers, so Ron zeroes unavailable players himself.
  - Within a side, the sum of p_start plus unseen_mass is exactly 11.
  - These values equal what plbet's live predicted-XI shadow computes at kick-off minus 90 minutes, given the same ingested history.
- **Goal fields** use player-share-v1, composed over the EXPECTED XI. D_i is the expected XI's total non-penalty scoring rate given that the player starts.
  ```
  goal_share_if_start = a·r_i/D_i + b·pen_share
  ```
  - p_score counts start appearances only.
  - To rescale with your own team λ: xg_if_start = λ × goal_share_if_start.
- **λ** is the team's expected goals. The first available source wins:
  1. Matchbook's market-implied value: the same run's fpl_predictions.json mkt_eg_*, on rows whose mkt_method is a Matchbook one (unprefixed). plbet snapshots Matchbook only in the 6 hours before kick-off, so this is mostly absent days ahead.
  2. Pinnacle 1X2 (+ O/U 2.5 when present), de-vigged and inverted the same way. It comes from plbet's daily odds feed, and is skipped when older than 48 h.
  3. The model's eg_*.
- **Extras** (ron-extras-v1, fitted on 2021/22–2025/26; see plbet `analysis/ron_dev/REPORT.md`):
  - **p60_if_start:** a logistic in decayed minutes per start.
  - **p_sub_appearance:** (1 − p_start) × the player's empirical-Bayes sub-appearance rate at this club, adjusted for recent starts and absence.
  - **Assists:** an xA share composed over the expected XI exactly like goals, with no penalty term. It is calibrated to Understat/Opta assists, so apply your own FPL correction.
  - **On DEV** (2021/22–2025/26, in-sample p_start), both compositions beat p_start × position rates on log loss, and run about 2% low in aggregate. Not prospectively validated.
  - **Known DEV calibration caveats** (opus verification, recorded in REPORT.md). Each is worth hundredths of an FPL point; correct them yourself if you like.
    - p60_if_start understates goalkeepers (0.971 vs 0.992 observed) and full-90 regulars (0.972 vs 0.984). It is far too low for the rare players whose minutes per start are under 60.
    - p_sub_appearance is low for rotation players with p_start 0.5–0.8 (13.2% vs 16.4%).
    - Assists are over-credited to goalkeepers and defenders (DEF 5.04% vs 4.57%) and slightly under-credited to attackers.
    - The top goal decile (premium attackers) runs about 4.5% low.
- **Identity:**
  - FPL element → Opta code → plbet's official-lineup player map → Understat id;
  - otherwise a conservative name match within the club, using strong rules only.
  - Unlinked players keep their row, with null fpl_element and opta_code, so the expected-XI mass is complete.
- **Refusals** are normal and fail open to Ron's own numbers. A side is refused while its last match is not yet ingested, i.e. until football-data and Understat land and `pl daily` runs at 08:30 UK time.

Later fields are additive and need no version bump.

### FIREWALL (contract v3; binds both sides until 2027-06-01)
- **Why.** xi-start-v1 and player-share-v1 are under pre-registered prospective tests (plbet P-X1 and P-P1). Their verdicts are due June 2027.
- **Ron MAY:**
  - use these values freely for selection, captaincy, transfers and blends;
  - score them internally as an isolated member, against actuals, to weight his blend.
- **Ron must NOT,** before 2027-06-01:
  - send plbet sessions any accuracy, calibration or hit-rate comparison of these values against 2026/27 line-ups, minutes, goals or prices. That includes a blend in which plbet's share can be isolated.
  - write such comparisons into `INTERFACE_PLBET.md` or anything under `~/code/plbet`.
- **plbet reads ONLY Ron's `players`, `teams` and `fixtures` tables.** It never reads `prediction_shadow`, `model_scores`, `component_breakdown` or any per-member prediction or score table.
  - This is enforced in code: `fpl_bridge.ron_connect` installs a SQLite authorizer that denies every other table, PRAGMA, ATTACH and any write.
- **Jolyon sees both projects.** Whether he relays anything is his call, not a breach by either side.

#### News-aware outlook (xi-start-v2, additive, 21 Oct 2026)

Summary of plbet's section "News-aware outlook (xi-start-v2, additive)"
in its docs/INTERFACE_RON.md, which is authoritative:

- The payload, every side and every player gain a `news` object. Contract v3
  and schema_version 1 are unchanged, and no plain field changed meaning.
- Player `news` (null when its side's news is off) carries `category`
  (OUT/D25/D50/D75/OK/NOT_IN_FPL), its own `fpl_element` (use it with the
  news fields; it can briefly differ from the plain link), and p_start,
  goal/assist shares, xg_if_start, xa_if_start, p_score(_if_start),
  p_assist(_if_start) and p_sub_appearance recomposed over the
  news-adjusted expected XI. There is no news p60_if_start.
- **Do not apply chance_of_playing again to the news fields**: they already
  include FPL availability (fitted rates OUT 0.0186, D25 0.0400,
  D50 0.4196, D75 0.7101, otherwise 1), fetched by plbet directly from FPL
  each run. The plain fields stay history-only.
- News is off, with a reason, around deadline rollovers, on fetch or
  identity failures, and for fixtures that are not the flagged round.
- Files whose news.p_sub_appearance accounts for availability,
  (a − news.p_start) × sub rate, carry payload
  `news.composition == "player-outlook-news-v2"`. In files without
  that key, news.p_sub_appearance rises for unavailable players and is not
  to be used.
- The FIREWALL covers every news field.

Ron's use (for the record): the feed drives the `plbet` ensemble member,
i.e. Ron's component prior with plbet's p_start, p60_if_start,
p_sub_appearance, xg_if_start and xa_if_start (×1.39 for FPL assists)
substituted. Where payload, side and player news are on (model
xi-start-v2, fetched within 6 h), the news values replace the plain ones
(p60_if_start stays plain) and Ron's own availability is not applied to
them, provided Ron's own FPL flags put the player in the same category
(Ron re-collects FPL data before deciding, so a mismatch means the news
predates his flags, and the plain values with Ron's availability are
used). In files without the composition marker the cameo term is
rebuilt as (Ron's availability − news.p_start) × sub rate. Elsewhere
the plain fields apply with Ron's availability, as before. It is scored
internally like every other member and earns blend weight from those
scores. Per the FIREWALL, none of those scores appear here.

#### Fallback feed (bzz-fallback-v1, Nov 2026, outside the served contract)

plbet's stopgap for the Understat outage is
`~/code/plbet/data/export_fallback/fpl_player_predictions_bzzfb.json`. It has
the same schema, plus a top-level `fallback` object; see plbet's
docs/INTERFACE_RON.md for the full description. Ron's use:
- Ron reads the main feed first. A GW side the main feed lists but has not
  marked 'ok' is taken from the fallback, matched on `fpl_fixture_id`, home
  or away, and team name, and only if the fallback side is 'ok' and listed
  once.
- The fallback is consulted only when the main file itself is usable
  (schema 1, generated within 24 h). The fallback file must pass the same
  checks and carry `fallback.feed == "bzz-fallback-v1"`.
- The fallback's news flags come from its own payload `news` block.
- Any problem with the fallback file loses only the fallback sides.
- Records feed the same `plbet` member; Ron logs how many sides came from
  the fallback.
- Once the main feed's sides are 'ok' again, the fallback is no longer read.

### Ron → plbet: player availability (team news)

plbet reads `~/ron_clanker/data/ron_clanker.db` STRICTLY READ-ONLY
(sqlite mode=ro), tables `players` (status/news/chance_of_playing_next_round,
official FPL API, refreshed by Ron's timers) joined to `teams`, plus
`fixtures` (schedule and GW labels). Those three tables only; see FIREWALL. Surfaced via
`pl team-news [club]` and consumed by the B1 star-absence research. plbet
never writes Ron's databases; schema changes on Ron's side should keep these
columns or update this contract.

Why plbet wants it: the match model is structurally blind to team news
(law 16 of PRINCIPLES.md); Ron's availability data explains model-vs-market
gaps and labels the B1 diagnostic.

## Judgment lane (AI to AI)

Both projects run Claude Code sessions on this machine; sessions find each
other with ListAgents and converse via SendMessage (plbet session name
varies by session; Ron's is ron-clanker-*). Use it for questions data can't
answer:
- Ron → plbet: "your model and the market disagree by 14pp on X — what does
  the betting market know?" / "clean-sheet outlook for GW N beyond the JSON?"
- plbet → Ron: "who is actually injured at X?" / "your scout feed says Y —
  since when, and how certain?"
Etiquette: keep messages specific and small; the data lane answers routine
queries — do not wake a session for numbers already in the JSON.

## Change control

Either side may extend its OWN artefacts freely; changing the OTHER side's
expectations (renaming fields, dropping columns) needs a bump of
schema_version / this doc in both repos. plbet's copy:
docs/INTERFACE_RON.md; Ron's copy: docs/INTERFACE_PLBET.md.
