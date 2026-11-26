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

News-aware fields (xi-start-v2, additive): where plbet's news overlay
is on (payload, side and player), its start / sub / goal / assist
values already include FPL availability, so the record is marked
news=True and the component prior must NOT apply chance_of_playing to
it again. Elsewhere the plain history-only fields are used with news=False
and Ron's own availability applies, as before.

Exception, the cameo term: xi-start-v2's news.p_sub_appearance is
(1 - news.p_start) x rate, so it RISES when a player is ruled out (an OUT
player gets nearly his full sub rate). plbet fixed it as
(a - news.p_start) x rate and marks fixed files with payload
news.composition in NEWS_SUB_COMPOSITIONS. Unmarked files' news records
are flagged sub_unmarked, and the component prior rebuilds the cameo the
same way with Ron's own availability as a: rate = p_sub / (1 - p_start).

News is used only for the model Ron knows (NEWS_MODELS) and when plbet
fetched it from FPL within NEWS_MAX_AGE; otherwise the plain fields and
Ron's availability apply. Each news record also carries its category
and the row's plain record: the component prior uses the news values
only while Ron's own (fresher at pipeline time — it re-collects FPL data
first) flags put the player in the same category, else the plain ones.

Fail-open everywhere: a missing, stale, unparseable or wrong-version
file, or a side that is not 'ok', yields no records and Ron's own
numbers stand. A side the main feed refuses may come from plbet's
fallback file instead (FALLBACK_FEED, see load_player_feed); a bad
fallback file only loses those sides.
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Optional

logger = logging.getLogger('ron_clanker.ml.player_feed')

PLAYER_FEED = Path('/home/jolyon/code/plbet/data/export/fpl_player_predictions.json')
# plbet's stopgap while Understat is down (Nov 2026): the same frozen
# models over history patched from Bzzoiro. Same schema; a side from it
# is used only where the main feed's side is not 'ok'.
FALLBACK_FEED = Path('/home/jolyon/code/plbet/data/export_fallback/'
                     'fpl_player_predictions_bzzfb.json')
FALLBACK_FEED_NAME = 'bzz-fallback-v1'
SCHEMA_VERSION = 1
# Refreshed every 3h; a day without a write means plbet's timer is down
# and the expected XIs predate the latest round.
MAX_AGE = timedelta(hours=24)

FIELDS = ('p_start', 'p60_if_start', 'p_sub_appearance',
          'xg_if_start', 'xa_if_start')


# fields the news object replaces; p60_if_start has no news version
# (availability does not change the conditional minutes model)
NEWS_FIELDS = ('p_start', 'p_sub_appearance', 'xg_if_start', 'xa_if_start')

# payload news.composition values whose news.p_sub_appearance accounts
# for availability (plbet fix, 2026-10-21); earlier files lack the key
NEWS_SUB_COMPOSITIONS = frozenset({'player-outlook-news-v2'})
# news overlay models whose semantics Ron implements
NEWS_MODELS = frozenset({'xi-start-v2'})
# plbet re-fetches FPL every 3h; older news may predate a fresh flag
# that Ron's own availability already has
NEWS_MAX_AGE = timedelta(hours=6)

PROBABILITIES = ('p_start', 'p60_if_start', 'p_sub_appearance')
# per-start expected goals/assists above this are not a real player
MAX_RATE = 3.0


def availability_category(status: Optional[str],
                          chance: Optional[int]) -> str:
    """plbet's news category rule (contract v3, xi-start-v2) applied to
    Ron's players row: D25/D50/D75 by chance regardless of status; OUT
    for chance 0, or no chance / 100 with status i, s, u or n; else OK."""
    if chance in (25, 50, 75):
        return f'D{chance}'
    if chance == 0 or (chance in (None, 100) and status in ('i', 's', 'u', 'n')):
        return 'OUT'
    return 'OK'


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


def _news_validated(pl: Dict, sub_ok: bool) -> Optional[tuple]:
    """(fpl_element, record) from the player's news object, or None.
    The news link (news.fpl_element) identifies it: it can briefly
    differ from the plain link after a registration or transfer.
    Unless sub_ok, the record is flagged sub_unmarked (see module doc)."""
    news = pl.get('news')
    if not isinstance(news, dict):
        return None
    el = news.get('fpl_element')
    if isinstance(el, bool) or not isinstance(el, int):
        return None
    rec = _validated({**{k: news.get(k) for k in NEWS_FIELDS},
                      'p60_if_start': pl.get('p60_if_start')})
    if rec is None:
        return None
    cat = news.get('category')
    if not isinstance(cat, str):
        return None
    rec['news'] = True
    # NOT_IN_FPL (no club link) has availability 1, like OK
    rec['category'] = 'OK' if cat == 'NOT_IN_FPL' else cat
    plain = _validated(pl)
    if plain is not None:
        plain['news'] = False
    rec['plain'] = plain        # used if Ron's flags disagree
    if not sub_ok:
        rec['sub_unmarked'] = True
    return el, rec


def _is_on(block) -> bool:
    return isinstance(block, dict) and block.get('status') == 'on'


def _news_run(block, now: datetime) -> tuple:
    """(news usable, sub values usable) for the payload news block."""
    if not _is_on(block) or block.get('model') not in NEWS_MODELS:
        return False, False
    fetched = block.get('fpl_fetched_at')
    if not isinstance(fetched, str):
        return False, False
    fetched = datetime.fromisoformat(fetched.replace('Z', '+00:00'))
    if not timedelta(hours=-1) <= now - fetched <= NEWS_MAX_AGE:
        logger.warning(f"player feed news fetched {block['fpl_fetched_at']} "
                       f"— too old, plain fields used")
        return False, False
    comp = block.get('composition')
    return True, isinstance(comp, str) and comp in NEWS_SUB_COMPOSITIONS


def _payload(path: Path, now: datetime, label: str) -> Optional[Dict]:
    """The parsed file if it is schema SCHEMA_VERSION and fresher than
    MAX_AGE, else None (logged, except a missing file)."""
    try:
        data = json.loads(Path(path).read_text())
    except FileNotFoundError:
        return None
    except Exception as e:
        logger.warning(f"{label} unreadable: {e}")
        return None
    try:
        if data.get('schema_version') != SCHEMA_VERSION:
            logger.warning(f"{label} schema_version "
                           f"{data.get('schema_version')} != {SCHEMA_VERSION} — ignored")
            return None
        generated = datetime.fromisoformat(
            data['generated_at'].replace('Z', '+00:00'))
        if now - generated > MAX_AGE:
            logger.warning(f"{label} stale (generated {data['generated_at']}) — ignored")
            return None
    except Exception as e:
        logger.warning(f"{label} malformed: {e}")
        return None
    return data


def _news_flags(data: Dict, now: datetime, label: str) -> tuple:
    try:
        return _news_run(data.get('news'), now)
    except Exception as e:          # bad news block: plain fields only
        logger.warning(f"{label} news block unusable: {e}")
        return False, False


def _element(v) -> Optional[int]:
    """An FPL element id, or None: only a real int counts ("1" or 1.2
    must not land on, or overwrite, player 1)."""
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _team(v) -> bool:
    """A usable team name for side matching: a non-empty string."""
    return isinstance(v, str) and bool(v.strip())


def _records(sides: list) -> Dict[int, Dict]:
    """{fpl_element: record} from [(side, news_run, sub_ok)], earlier
    sides first. Raises on a malformed side; the caller decides what
    that loses."""
    out: Dict[int, Dict] = {}
    news_out: Dict[int, Dict] = {}
    relinked = set()                # plain links the news link replaced
    for side, news_run, sub_ok in sides:
        news_side = news_run and _is_on(side.get('news'))
        for pl in side.get('players', []):
            el = _element(pl.get('fpl_element'))
            if news_side:
                hit = _news_validated(pl, sub_ok)
                if hit:
                    if hit[0] not in news_out:
                        news_out[hit[0]] = hit[1]
                    # the row's plain link is stale whichever listing's
                    # news record is kept for its news link
                    if el not in (None, hit[0]):
                        relinked.add(el)
            if el is None or el in out:
                # unlinked; or a DGW's second listing (only the
                # next fixture is 'ok', so keep the first)
                continue
            rec = _validated(pl)
            if rec is None:
                continue
            rec['news'] = False
            out[el] = rec
    # a news record supersedes the plain one for the same element;
    # unflagged, unlinked or invalid news leaves the plain one. A
    # plain link the fresher news link replaced would feed the same
    # player twice, so it goes (an element with its own news record
    # gets it back from the update).
    for el in relinked:
        out.pop(el, None)
    out.update(news_out)
    return out


def _fallback_records(gameweek: int, refused: Dict[tuple, str],
                      path: Path, now: datetime) -> tuple:
    """({fpl_element: record}, sides used) from plbet's fallback file
    for the main feed's refused sides: matched on (fpl_fixture_id,
    home/away) and team name, and only where the fallback side is 'ok'.
    ({}, 0) on any problem: the main feed's records stand whatever this
    file holds."""
    label = 'fallback player feed'
    data = _payload(path, now, label)
    if data is None:
        return {}, 0
    try:
        fb = data.get('fallback')
        if not isinstance(fb, dict) or fb.get('feed') != FALLBACK_FEED_NAME:
            logger.warning(f"{label}: no {FALLBACK_FEED_NAME} provenance — ignored")
            return {}, 0
        news_run, sub_ok = _news_flags(data, now, label)
        matched: Dict[tuple, list] = {}
        for fx in data.get('fixtures', []):
            if fx.get('gameweek') != gameweek:
                continue
            for key, side in (fx.get('sides') or {}).items():
                k = (_element(fx.get('fpl_fixture_id')), key)
                # refused holds only real team names, so equality also
                # rejects a missing or malformed fallback name
                if (k[0] is not None and k in refused
                        and side.get('status') == 'ok'
                        and side.get('team') == refused[k]):
                    matched.setdefault(k, []).append(side)
        # a side listed twice is ambiguous (which one is current?): drop it
        sides = [(v[0], news_run, sub_ok) for v in matched.values()
                 if len(v) == 1]
        if len(sides) < len(matched):
            logger.warning(f"{label}: {len(matched) - len(sides)} "
                           f"duplicated side(s) ignored")
        return _records(sides), len(sides)
    except Exception as e:
        logger.warning(f"{label} malformed: {e}")
        return {}, 0


_DEFAULT = object()


def load_player_feed(gameweek: int, path: Path = PLAYER_FEED,
                     now: Optional[datetime] = None,
                     fallback_path=_DEFAULT) -> Dict[int, Dict]:
    """{fpl_element: {p_start, p60_if_start, p_sub_appearance,
    xg_if_start, xa_if_start, news}} for players whose team's next
    fixture is in `gameweek` and whose side is 'ok'. news=True records
    carry plbet's availability-aware values; news=False the plain ones.
    Empty dict on any problem.

    A side the main feed lists but has not 'ok'd is taken from plbet's
    fallback file (FALLBACK_FEED) when that side is 'ok' there, as plbet
    asks (docs/INTERFACE_PLBET.md, fallback feed). The fallback is
    consulted only when the main file itself is usable, is read on its
    own (a bad fallback loses only its sides), and never replaces a
    player the main feed has a record for. `fallback_path` defaults to
    FALLBACK_FEED for the live feed and to none for any other `path`;
    None switches it off."""
    now = now or datetime.now(timezone.utc)
    if fallback_path is _DEFAULT:
        fallback_path = FALLBACK_FEED if Path(path) == PLAYER_FEED else None
    data = _payload(path, now, 'player feed')
    if data is None:
        return {}
    try:
        news_run, sub_ok = _news_flags(data, now, 'player feed')
        sides = []
        refused: Dict[tuple, str] = {}
        ok_keys = set()
        for fx in data.get('fixtures', []):
            if fx.get('gameweek') != gameweek:
                continue
            fid = _element(fx.get('fpl_fixture_id'))
            for key, side in (fx.get('sides') or {}).items():
                if side.get('status') == 'ok':
                    sides.append((side, news_run, sub_ok))
                    ok_keys.add((fid, key))
                elif fid is not None and _team(side.get('team')):
                    refused[(fid, key)] = side.get('team')
        # a side the main feed also lists as 'ok' is never filled in
        for k in ok_keys:
            refused.pop(k, None)
        out = _records(sides)
    except Exception as e:
        logger.warning(f"player feed malformed: {e}")
        return {}
    n_fallback = n_from_fallback = 0
    if refused and fallback_path is not None:
        extra, n_fallback = _fallback_records(gameweek, refused,
                                              fallback_path, now)
        for el, rec in extra.items():
            if el not in out:           # the main feed wins any overlap
                out[el] = rec
                n_from_fallback += 1
    if out:
        logger.info(f"player feed: {len(out)} players for GW{gameweek} "
                    f"({sum(1 for r in out.values() if r['news'])} news-aware; "
                    f"{n_from_fallback} from {n_fallback} fallback sides; "
                    f"generated {data['generated_at']})")
    return out
