# Ron Clanker's FPL Management System

The AI FPL manager. Sunbed not included.

![Image of Ron Clanker,wearing 70s style football managers clothing, sheepskin jacket and smoking a cigar. On the sidelines of the pitch showing no emotion](https://github.com/jolyonbrown/ron_clanker/blob/main/ron_clanker/RON_CLANKER.png?raw=true)

## What it is

Ron Clanker is a fully autonomous Fantasy Premier League manager. Every
gameweek he collects the latest FPL data, predicts every player's
points, decides transfers, chips, the starting XI and the armband,
submits the team to FPL himself, checks the submission took, and
announces it in the voice of a 1970s lower-league gaffer. Humans improve
the data and the architecture; Ron picks the team.

## How it works

- **Predictions** — a per-category expected-points model (goals,
  assists, clean sheets, defensive contributions, bonus, …) blended with
  an ML ensemble that earns its weight from scored gameweeks; team
  strength leans on betting-market expected goals where available.
- **Decisions** — an 8-gameweek transfer planner, a MILP squad/XI
  optimizer, chip timing with value floors, captain = highest expected
  points.
- **Operation** — systemd timers on a single Linux machine, SQLite, a
  headless browser for the FPL login. No servers, no message bus.
- **Learning** — after every gameweek, per-category calibration and
  head-to-head scoring of the prediction models; decision rules are
  A/B-tested on replays of past seasons.

Details: [ARCHITECTURE.md](ARCHITECTURE.md) ·
running it: [OPERATIONS.md](OPERATIONS.md) ·
working on it: [CLAUDE.md](CLAUDE.md). Planning lives in beads (`bd ready`).

## Setup

```bash
python3 -m venv venv && venv/bin/pip install -r requirements.txt
venv/bin/playwright install chromium        # FPL login
cp .env.example .env                        # FPL credentials, team/league ids
venv/bin/python scripts/setup_database.py
scripts/setup_systemd_timers.sh             # schedule everything
```

## Tests

```bash
venv/bin/pytest tests/                                   # suite
RON_REHEARSAL=1 venv/bin/pytest tests/test_pipeline_rehearsal.py   # full offline gameweek
```
