"""
Gameweek-aware availability (shared by every prediction member and the
transfer optimizer).

FPL's chance_of_playing_next_round describes the NEXT round only, but
predictions span a multi-GW horizon: applying it to every GW zeroed a
player suspended for one match across all six planning GWs, and the
forced-transfer rule sold players due back the following week (GW5
2026-27: Foden, "Suspended until 17 Oct", sold with GW7 his return).

The news string usually carries the date that matters:
  "Suspended until 17 Oct", "Hamstring injury - Expected back 10 Oct",
  "Knee injury - Unknown return date", "Calf injury - 75% chance of playing"
"""

import re
from datetime import datetime, timedelta, timezone
from typing import Optional

_RETURN_DATE = re.compile(
    r'(?:until|back|returns?(?:\s+on)?)\s+(\d{1,2})\s+([A-Za-z]{3})', re.I)
_MONTHS = {m: i for i, m in enumerate(
    ['jan', 'feb', 'mar', 'apr', 'may', 'jun',
     'jul', 'aug', 'sep', 'oct', 'nov', 'dec'], start=1)}

# First match back from a dated injury: start odds are below a fit
# player's (fitness, minutes management). Suspensions carry no such cost.
RETURN_FROM_INJURY_FACTOR = 0.8


def parse_return_date(news: Optional[str],
                      now: Optional[datetime] = None) -> Optional[datetime]:
    """UTC date a flagged player is expected back, or None if the news
    carries no date. The year is inferred: a day-month more than 60 days
    in the past belongs to next year ("back 5 Jan" read in December)."""
    if not news:
        return None
    m = _RETURN_DATE.search(news)
    if not m:
        return None
    month = _MONTHS.get(m.group(2).lower())
    if not month:
        return None
    now = now or datetime.now(timezone.utc)
    try:
        d = datetime(now.year, month, int(m.group(1)), tzinfo=timezone.utc)
    except ValueError:
        return None
    if d < now - timedelta(days=60):
        d = d.replace(year=now.year + 1)
    return d


def availability_factor(status: Optional[str], chance: Optional[int],
                        news: Optional[str], gw_deadline: Optional[datetime],
                        next_deadline: Optional[datetime],
                        now: Optional[datetime] = None) -> float:
    """Multiplier on a player's xP for the gameweek whose deadline is
    `gw_deadline`; `next_deadline` is the upcoming (next) deadline.

    - available ('a' / unknown status): 1.0
    - left or ineligible ('u', 'n'): 0.0 for every GW
    - next GW, or no dates to reason with: FPL's chance of playing
    - a later GW with a dated return (suspension end / expected back):
      unavailable until then, then 1.0 (suspension) or
      RETURN_FROM_INJURY_FACTOR (first GW back from injury), 1.0 after
    - a later GW, doubtful ('d'): 1.0 — the doubt is about the next match
    - a later GW, injured/suspended with no date: the chance carries over
      (an unknown return is the case where zero is the honest answer)
    """
    if status in (None, '', 'a'):
        return 1.0
    if status in ('u', 'n'):
        return 0.0
    base = max(0, min(100, chance)) / 100.0 if chance is not None else 1.0
    if gw_deadline is None or next_deadline is None:
        return base
    if gw_deadline <= next_deadline:
        return base                      # the round FPL's chance describes
    if status == 'd':
        return 1.0
    ret = parse_return_date(news, now)
    if ret is None:
        return base
    if gw_deadline < ret:
        return base
    if status == 's':
        return 1.0
    # Injured, dated return: the first GW whose deadline is on/after the
    # return date gets the return discount; later ones are clear.
    if gw_deadline - ret < timedelta(days=7):
        return RETURN_FROM_INJURY_FACTOR
    return 1.0


def misses_gameweeks(status: Optional[str], chance: Optional[int],
                     news: Optional[str], deadlines: list,
                     now: Optional[datetime] = None) -> int:
    """How many of the given upcoming GW deadlines (ascending) the player
    is expected to miss outright (availability 0). Used for forced-sale
    decisions: only players out for a long stretch are forced."""
    if not deadlines:
        return 0
    return sum(
        1 for d in deadlines
        if availability_factor(status, chance, news, d, deadlines[0], now) == 0.0)


def deadlines_for(db, gameweek: int):
    """(deadline of `gameweek`, next upcoming deadline) as aware UTC
    datetimes, (None, None) when unknown. Deadlines are stored as
    'YYYY-MM-DDTHH:MM:SSZ', so string comparison orders them."""
    def parse(v):
        return datetime.fromisoformat(v.replace('Z', '+00:00')) if v else None
    try:
        row = db.execute_query(
            "SELECT deadline_time FROM gameweeks WHERE id = ?", (gameweek,))
        nxt = db.execute_query(
            "SELECT MIN(deadline_time) AS d FROM gameweeks WHERE deadline_time > ?",
            (datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),))
        return (parse(row[0]['deadline_time']) if row else None,
                parse(nxt[0]['d']) if nxt else None)
    except Exception:
        return None, None
