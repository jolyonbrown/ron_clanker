# plbet ⇄ ron_clanker interface

Two projects, one machine, two lanes. Established 21 Aug 2026 by agreement
between the plbet session and ron-clanker (Jolyon's FPL manager,
~/ron_clanker). Contract version 1.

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
                                                # '1x2+ou25' | '1x2' | null
```
Club names are plbet canonical (football-data spellings: 'Man City',
"Nott'm Forest", 'Tottenham'...). Horizon ~45 days: Matchbook-listed
matchweeks are market-backed; beyond them plbet runs Ron's fixtures table
(read-only) through its model and emits model-only rows
(event_id='ron:<fixture id>'). Dedupe on (date, pairing), Matchbook wins.
Cup fixtures appear with comp != 'premier-league' once cup capture is
enabled.

Ron's blend policy (for the record): where mkt_* present, weight 60/40
toward market-implied and do NOT apply Ron's team-news concede bump to the
market component (the market already prices news); model-only rows blend
50/50 with the news bump applied to both history-only components.

USE NOTES for Ron: cs_* and eg_* are the FPL-relevant outputs (defender/GK
picks, captaincy EV). mkt_* vs public sentiment is a differential signal —
where the betting market disagrees with the template, someone is wrong.
Treat p_* as a ruler, not truth (model_gate says so in-band).

### Ron → plbet: player availability (team news)

plbet reads `~/ron_clanker/data/ron_clanker.db` STRICTLY READ-ONLY
(sqlite mode=ro), tables `players` (status/news/chance_of_playing_next_round,
official FPL API, refreshed by Ron's timers) joined to `teams`. Surfaced via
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
