"""plbet per-player outlook feed (contract v3, docs/INTERFACE_PLBET.md).

plbet publishes, for each team's NEXT unplayed fixture, history-only
start probabilities and goal/assist shares composed over the expected
XI. Ron uses them as an ensemble member (component prior with these
per-player inputs substituted), scored like any other member.

FIREWALL until 2027-06-01: never send plbet sessions, or write into
anything plbet reads, an accuracy/calibration comparison of these values
against 2026-27 outcomes. Internal scoring (prediction_shadow,
model_scores) is allowed — plbet's DB access is limited to players,
teams and fixtures.

Fail-open everywhere: a missing, stale, unparseable or wrong-version
file, or a side that is not 'ok', yields no records and Ron's own
numbers stand.
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Optional

logger = logging.getLogger('ron_clanker.ml.player_feed')

PLAYER_FEED = Path('/home/jolyon/code/plbet/data/export/fpl_player_predictions.json')
SCHEMA_VERSION = 1
# Refreshed every 3h; a day without a write means plbet's timer is down
# and the expected XIs predate the latest round.
MAX_AGE = timedelta(hours=24)

FIELDS = ('p_start', 'p60_if_start', 'p_sub_appearance',
          'xg_if_start', 'xa_if_start')


PROBABILITIES = ('p_start', 'p60_if_start', 'p_sub_appearance')
# per-start expected goals/assists above this are not a real player
MAX_RATE = 3.0


def _validated(pl: Dict) -> Optional[Dict[str, float]]:
    """The record's fields as floats, or None if any is missing, not a
    finite number, or out of range (probabilities in [0, 1], rates in
    [0, MAX_RATE]) — a bad value must fail open, not reach xP."""
    rec = {}
    for k in FIELDS:
        v = pl.get(k)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        v = float(v)
        hi = 1.0 if k in PROBABILITIES else MAX_RATE
        if not (0.0 <= v <= hi):      # also rejects NaN
            return None
        rec[k] = v
    if rec['p_start'] + rec['p_sub_appearance'] > 1.0 + 1e-6:
        return None
    return rec


def load_player_feed(gameweek: int, path: Path = PLAYER_FEED,
                     now: Optional[datetime] = None) -> Dict[int, Dict]:
    """{fpl_element: {p_start, p60_if_start, p_sub_appearance,
    xg_if_start, xa_if_start}} for players whose team's next fixture is
    in `gameweek` and whose side is 'ok'. Empty dict on any problem."""
    now = now or datetime.now(timezone.utc)
    try:
        data = json.loads(Path(path).read_text())
    except FileNotFoundError:
        return {}
    except Exception as e:
        logger.warning(f"player feed unreadable: {e}")
        return {}
    try:
        if data.get('schema_version') != SCHEMA_VERSION:
            logger.warning(f"player feed schema_version "
                           f"{data.get('schema_version')} != {SCHEMA_VERSION} — ignored")
            return {}
        generated = datetime.fromisoformat(
            data['generated_at'].replace('Z', '+00:00'))
        if now - generated > MAX_AGE:
            logger.warning(f"player feed stale (generated {data['generated_at']}) — ignored")
            return {}
        out: Dict[int, Dict] = {}
        for fx in data.get('fixtures', []):
            if fx.get('gameweek') != gameweek:
                continue
            for side in (fx.get('sides') or {}).values():
                if side.get('status') != 'ok':
                    continue
                for pl in side.get('players', []):
                    el = pl.get('fpl_element')
                    if el is None or el in out:
                        # unlinked; or a DGW's second listing (only the
                        # next fixture is 'ok', so keep the first)
                        continue
                    rec = _validated(pl)
                    if rec is None:
                        continue
                    out[int(el)] = rec
        if out:
            logger.info(f"player feed: {len(out)} players for GW{gameweek} "
                        f"(generated {data['generated_at']})")
        return out
    except Exception as e:
        logger.warning(f"player feed malformed: {e}")
        return {}
