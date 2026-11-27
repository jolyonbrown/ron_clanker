"""Short ntfy updates: what Ron submitted, and how a finished GW went.

Built from FPL's own data, after the fact: the logged-in /my-team/ and the
public entry, transfers, bootstrap and league endpoints. These are
updates, not alerts: default priority. The send_* wrappers never raise,
so a failed update can't fail the pipeline or the post-GW workflow.
No personal details: only team, player and rank numbers.
"""

import logging
import os
from typing import Dict, List, Optional

import requests

from notifications import ntfy

logger = logging.getLogger('ron_clanker.updates')

API = 'https://fantasy.premierleague.com/api'
_UA = {'User-Agent': 'Mozilla/5.0'}
UPDATE_TIMEOUT = 60      # wall-clock cap on a whole update (FPL + ntfy)


def _get(path: str):
    r = requests.get(f'{API}/{path}', headers=_UA, timeout=20)
    r.raise_for_status()
    return r.json()


def _names(bootstrap: Dict):
    teams = {t['id']: t['short_name'] for t in bootstrap['teams']}
    return {e['id']: (e['web_name'], teams.get(e['team'], '?'))
            for e in bootstrap['elements']}


def format_submission(gameweek: int, my_team: Dict, transfers: List[Dict],
                      names: Dict) -> str:
    """One short block: transfers (and any hit), captaincy, chip, XI and
    bench, from FPL's view of the team just submitted."""
    def nm(el):
        return names.get(el, (f'#{el}', '?'))[0]

    lines = []
    gw_transfers = [t for t in transfers if t.get('event') == gameweek]
    if gw_transfers:
        moves = ', '.join(f"{nm(t['element_out'])} -> {nm(t['element_in'])}"
                          for t in reversed(gw_transfers))
        lines.append(f"Transfers: {moves}")
    else:
        lines.append("Transfers: none")
    tr = my_team.get('transfers') or {}
    if tr.get('status') == 'cost':
        extra = max(0, (tr.get('made') or 0) - (tr.get('limit') or 0))
        if extra:
            lines.append(f"Points hit: -{extra * (tr.get('cost') or 4)}")
    picks = sorted(my_team.get('picks', []), key=lambda p: p['position'])
    cap = next((nm(p['element']) for p in picks if p.get('is_captain')), '?')
    vice = next((nm(p['element']) for p in picks if p.get('is_vice_captain')), '?')
    lines.append(f"Captain {cap}, vice {vice}")
    chips = [c['name'] for c in my_team.get('chips', [])
             if c.get('status_for_entry') == 'active']
    lines.append(f"Chip: {', '.join(chips) if chips else 'none'}")
    lines.append("XI: " + ', '.join(nm(p['element']) for p in picks[:11]))
    lines.append("Bench: " + ', '.join(nm(p['element']) for p in picks[11:]))
    return '\n'.join(lines)


def format_result(gameweek: int, history: Dict, bootstrap: Dict,
                  league: Optional[Dict], entry_id: int) -> Optional[str]:
    """GW points vs average, overall rank and its move, mini-league place;
    None if the GW isn't in the entry's history yet."""
    rows = {r['event']: r for r in history.get('current', [])}
    row = rows.get(gameweek)
    if row is None:
        return None
    ev = next((e for e in bootstrap['events'] if e['id'] == gameweek), {})
    avg = ev.get('average_entry_score')
    lines = [f"{row['points']} pts"
             + (f" (average {avg})" if avg is not None else '')
             + (f", hit -{row['event_transfers_cost']}"
                if row.get('event_transfers_cost') else '')
             + f", {row.get('points_on_bench', 0)} on the bench"]
    prev = rows.get(gameweek - 1)
    rank = row.get('overall_rank')
    if rank:
        move = ''
        if prev and prev.get('overall_rank'):
            d = prev['overall_rank'] - rank
            move = f" ({'up' if d >= 0 else 'down'} {abs(d):,})"
        lines.append(f"Overall rank {rank:,}{move}; total {row['total_points']}")
    if league:
        st = league.get('standings', {})
        res = st.get('results', [])
        me = next((r for r in res if r.get('entry') == entry_id), None)
        if me:
            # the size is known only when this one page is the whole league
            size = '' if st.get('has_next', True) else f" of {len(res)}"
            lines.append(f"Mini-league: {me['rank']}{size}"
                         f" (was {me['last_rank']})")
    return '\n'.join(lines)


def send_submission_update(gameweek: int, client) -> bool:
    """After a verified submission. `client` is the logged-in
    FPLSubmissionClient. At most UPDATE_TIMEOUT seconds."""
    return bool(ntfy.bounded(lambda: _submission_update(gameweek, client),
                             UPDATE_TIMEOUT))


def _submission_update(gameweek: int, client) -> bool:
    try:
        my_team = client.get_my_team()
        if not my_team:
            return False
        entry = int(os.getenv('FPL_TEAM_ID') or 0)
        transfers = _get(f'entry/{entry}/transfers/') if entry else []
        text = format_submission(gameweek, my_team, transfers,
                                 _names(_get('bootstrap-static/')))
        return ntfy.send(text, title=f"Ron: GW{gameweek} team submitted")
    except Exception as e:
        logger.warning(f"submission update not sent: {type(e).__name__}: {e}")
        return False


def send_result_update(gameweek: int) -> bool:
    """After the post-GW workflow has processed `gameweek`. At most
    UPDATE_TIMEOUT seconds."""
    return bool(ntfy.bounded(lambda: _result_update(gameweek),
                             UPDATE_TIMEOUT))


def _result_update(gameweek: int) -> bool:
    try:
        entry = int(os.getenv('FPL_TEAM_ID') or 0)
        if not entry:
            return False
        league_id = os.getenv('FPL_LEAGUE_ID')
        league = None
        if league_id:
            try:
                league = _get(f'leagues-classic/{int(league_id)}/standings/')
            except Exception:
                league = None
        text = format_result(gameweek, _get(f'entry/{entry}/history/'),
                             _get('bootstrap-static/'), league, entry)
        if not text:
            return False
        return ntfy.send(text, title=f"Ron: GW{gameweek} result")
    except Exception as e:
        logger.warning(f"result update not sent: {type(e).__name__}: {e}")
        return False
