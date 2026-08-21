"""
Component-based cold-start predictor (season prior).

Decomposes expected points into FPL scoring categories — appearance,
60-minute point, goals, assists, clean sheets, 2+-conceded penalty,
defensive contribution, bonus, saves, yellow cards — each computed as
P(event) x points with Poisson machinery where the event is a count
threshold. Method adapted from FPL Benchwarmers' 2026-27 model
(youtu.be/-dngf6NwUEM) with corrections validated on our own history
(ron_clanker-xp8d, -rnlf, -4tf6, -gjuu, -y1yp).

Data sources:
  - last season's archived bootstrap (per-player per-90 rates, starts,
    set-piece orders) joined by the stable players.code;
  - last season's archived fixtures (team goals for/against per game);
  - the live DB for this season's players, teams, fixtures, prices,
    availability;
  - optional config/season_<season>.json for manager-change dampening
    and promoted-team priors.

Used while player_gameweek_history is empty (GW1 until the ML models
retrain on real data); kept afterwards as an interpretable ensemble
sanity check.
"""

import json
import logging
import math
from collections import defaultdict
from pathlib import Path
from typing import Dict, Optional

logger = logging.getLogger('ron_clanker.component_prior')

project_root = Path(__file__).parent.parent.parent

# FPL point values per category, keyed by element_type (1 GK .. 4 FWD)
GOAL_POINTS = {1: 10, 2: 6, 3: 5, 4: 4}
CS_POINTS = {1: 4, 2: 4, 3: 1, 4: 0}
DC_THRESHOLD = {2: 10, 3: 12, 4: 12}   # GK earns no defcon points

# Validated on historical_gameweek_data 2023-26: FPL fantasy assists
# exceed FPL xA by a stable ~1.38-1.42 (fantasy assists are broader
# than Opta assists). See ron_clanker-rnlf.
ASSIST_CORRECTION = 1.39

HOME_FACTOR = 1.05   # blanket venue adjustment (nets ~5% historically)
AWAY_FACTOR = 0.95

MIN_MINUTES = 500    # below this, per-90 rates are noise → price prior


def _poisson_cdf(k: int, lam: float) -> float:
    """P(X <= k) for X ~ Poisson(lam)."""
    if lam <= 0:
        return 1.0
    term = math.exp(-lam)
    total = term
    for i in range(1, k + 1):
        term *= lam / i
        total += term
    return min(1.0, total)


def _p60_from_mps(mps: float) -> float:
    """P(reaches 60' | started) from minutes-per-start (hand lookup)."""
    if mps >= 85:
        return 0.97
    if mps >= 80:
        return 0.92
    if mps >= 75:
        return 0.85
    if mps >= 70:
        return 0.75
    if mps >= 65:
        return 0.65
    if mps >= 60:
        return 0.55
    return max(0.05, mps / 110.0)


class ComponentColdStart:
    """Per-category season prior for a fresh season's early gameweeks."""

    def __init__(self, db, archive_dir: Optional[str] = None,
                 season_config: Optional[str] = None):
        self.db = db
        archive_dir = Path(archive_dir) if archive_dir else self._latest_archive()
        snap = archive_dir / 'fpl_api_snapshots'
        self._bootstrap = json.load(open(snap / 'bootstrap_static.json'))
        self._fixtures = json.load(open(snap / 'fixtures_all.json'))

        self.config = self._load_season_config(season_config)

        # Last season's per-player stats keyed by stable player code
        self.hist = {e['code']: e for e in self._bootstrap['elements']}

        # Last season's team rates keyed by stable CLUB code
        self.team_rates = self._compute_team_rates()
        rates = list(self.team_rates.values())
        self.league_att = sum(r['gf'] for r in rates) / len(rates)
        self.league_def = sum(r['ga'] for r in rates) / len(rates)

        logger.info(
            f"ComponentColdStart: {len(self.hist)} archived players, "
            f"{len(self.team_rates)} team rates "
            f"(league avg GF/game {self.league_att:.2f})")

    @staticmethod
    def _latest_archive() -> Path:
        archives = sorted((project_root / 'data' / 'archives').glob('*_*/manifest.json'))
        if not archives:
            raise FileNotFoundError("no season archive found under data/archives/")
        return archives[-1].parent

    @staticmethod
    def _load_season_config(path: Optional[str]) -> Dict:
        """Season knobs: manager-change dampening, promoted priors."""
        default = {
            'manager_changes': {},          # club short_name -> {dampen, att_tilt, def_tilt}
            'promoted': {'att': 1.05, 'def': 1.75},   # λ per game
        }
        p = Path(path) if path else project_root / 'config' / 'season_2026_27.json'
        if p.exists():
            try:
                loaded = json.loads(p.read_text())
                default.update(loaded)
                logger.info(f"ComponentColdStart: season config loaded from {p}")
            except Exception as e:
                logger.warning(f"ComponentColdStart: bad season config {p}: {e}")
        return default

    def _compute_team_rates(self) -> Dict[int, Dict]:
        """Goals for/against per game last season, keyed by club code."""
        id_to_code = {t['id']: t['code'] for t in self._bootstrap['teams']}
        gf, ga, n = defaultdict(float), defaultdict(float), defaultdict(int)
        for f in self._fixtures:
            if not f.get('finished'):
                continue
            h, a = f['team_h'], f['team_a']
            gf[h] += f['team_h_score']; ga[h] += f['team_a_score']
            gf[a] += f['team_a_score']; ga[a] += f['team_h_score']
            n[h] += 1; n[a] += 1
        return {
            id_to_code[tid]: {'gf': gf[tid] / n[tid], 'ga': ga[tid] / n[tid]}
            for tid in n
        }

    # ------------------------------------------------------------------
    def predict_gameweek(self, gameweek: int) -> Dict[int, float]:
        """Return {player_id: xP} for every available player."""
        teams = {t['id']: t for t in self.db.execute_query(
            "SELECT id, code, name, short_name FROM teams")}

        # This season's team λs (attack = goals scored/game, defence =
        # goals conceded/game), from last season by club code; promoted
        # clubs get the promoted prior; manager-change clubs are
        # dampened toward league average (system changed → last
        # season's deviation is less trustworthy).
        team_att, team_def = {}, {}
        changes = self.config.get('manager_changes', {})
        promoted = self.config.get('promoted', {'att': 1.05, 'def': 1.75})
        promoted_teams = self.config.get('promoted_teams', {})
        for tid, t in teams.items():
            rates = self.team_rates.get(t['code'])
            if rates is None:
                # Promoted club: per-club Championship-converted prior
                # if configured, else the generic promoted prior
                club = promoted_teams.get(t['short_name'], promoted)
                att, dfn = club['att'], club['def']
            else:
                att, dfn = rates['gf'], rates['ga']
            chg = changes.get(t['short_name'])
            if chg:
                d = chg.get('dampen', 0.4)
                att = self.league_att + (att - self.league_att) * (1 - d)
                dfn = self.league_def + (dfn - self.league_def) * (1 - d)
                att *= chg.get('att_tilt', 1.0)
                dfn *= chg.get('def_tilt', 1.0)
            team_att[tid], team_def[tid] = att, dfn

        # Fixture map for the target GW: team -> (opponent, is_home)
        fixture_of = {}
        for f in self.db.execute_query(
                "SELECT team_h, team_a FROM fixtures WHERE event = ?",
                (gameweek,)):
            fixture_of[f['team_h']] = (f['team_a'], True)
            fixture_of[f['team_a']] = (f['team_h'], False)

        players = self.db.execute_query("""
            SELECT id, code, web_name, element_type, team_id, now_cost,
                   status, chance_of_playing_next_round, penalties_order,
                   corners_and_indirect_freekicks_order,
                   direct_freekicks_order
            FROM players WHERE status != 'u'
        """)

        predictions: Dict[int, float] = {}
        modeled = []           # (player, xp) with real component model
        needs_prior = []       # players falling back to the price fit

        for p in players:
            fx = fixture_of.get(p['team_id'])
            if fx is None:
                predictions[p['id']] = 0.0     # blank GW
                continue
            h = self.hist.get(p['code'])
            if h and h.get('minutes', 0) >= MIN_MINUTES and h.get('starts', 0) > 0:
                xp = self._component_xp(p, h, fx, team_att, team_def)
                modeled.append((p, xp))
            else:
                needs_prior.append((p, fx))

        # Price prior for the rest, fitted per position on the players
        # the component model just scored (self-calibrating to this
        # season's price scale).
        fits = self._fit_price_curves(modeled)
        for p, fx in needs_prior:
            xp = self._price_prior_xp(p, fx, fits, team_att, team_def)
            predictions[p['id']] = xp
        for p, xp in modeled:
            predictions[p['id']] = xp

        logger.info(
            f"ComponentColdStart GW{gameweek}: {len(modeled)} component-"
            f"modeled, {len(needs_prior)} on price prior")
        return {pid: round(v, 3) for pid, v in predictions.items()}

    # ------------------------------------------------------------------
    def _component_xp(self, p, h, fx, team_att, team_def) -> float:
        opp_id, is_home = fx
        et = p['element_type']

        att_ratio = team_def[opp_id] / self.league_def   # opponent leakiness
        def_ratio = team_att[opp_id] / self.league_att   # opponent threat

        starts = h['starts']
        minutes = h['minutes']
        mps = min(90.0, minutes / starts)
        p_start = min(0.95, starts / 38.0)
        # Nailed-when-fit heuristic: heavy minutes per start with a real
        # sample means absences were fitness/mid-season arrival, not
        # selection — don't punish availability twice.
        if mps >= 80 and starts >= 10:
            p_start = max(p_start, 0.75)
        p60 = _p60_from_mps(mps)
        start_factor = mps / 90.0

        # --- per-start expected points ---
        pts = 1.0 + p60 * 1.0                                   # appearance

        # Goals. Tail-bias shrink (audited on 2023-26 own data,
        # ron_clanker-jnr1): players with tiny season xG convert well
        # below the model rate (ratio ~0.6-0.9); high/mid volume is
        # unbiased (0.98-1.05).
        season_xg = float(h.get('expected_goals') or 0)
        xg_shrink = 1.0 if season_xg >= 4 else (0.9 if season_xg >= 1 else 0.75)
        pts += float(h.get('expected_goals_per_90') or 0) \
            * start_factor * att_ratio * GOAL_POINTS[et] * xg_shrink

        pts += float(h.get('expected_assists_per_90') or 0) \
            * start_factor * att_ratio * 3 * ASSIST_CORRECTION  # assists

        lam_concede = team_def[p['team_id']] * def_ratio
        p_cs = math.exp(-lam_concede)
        pts += p_cs * p60 * CS_POINTS[et]                       # clean sheet

        if et in (1, 2):                                        # 2+ conceded
            p_2plus = 1 - math.exp(-lam_concede) * (1 + lam_concede)
            pts -= p_2plus

        thr = DC_THRESHOLD.get(et)
        if thr:                                                 # defcon
            lam_dc = float(h.get('defensive_contribution_per_90') or 0) \
                * start_factor
            p_dc = 1 - _poisson_cdf(thr - 1, lam_dc)
            pts += 2 * p_dc

        if et == 1:                                             # saves
            pts += float(h.get('saves_per_90') or 0) / 3.0 \
                * def_ratio * start_factor

        bonus_ps = (h.get('bonus') or 0) / starts               # bonus
        if et in (3, 4):
            bonus_scale = max(0.7, min(1.3, att_ratio))
        else:
            bonus_scale = max(0.7, min(1.3, 1.0 / def_ratio if def_ratio else 1.0))
        pts += bonus_ps * bonus_scale

        pts -= (h.get('yellow_cards') or 0) / starts            # yellows

        pts += self._set_piece_bonus(p, h)

        # --- blend start and bench-cameo scenarios ---
        xp = p_start * pts + (1 - p_start) * 0.5 * 1.2

        xp *= HOME_FACTOR if is_home else AWAY_FACTOR

        chance = p['chance_of_playing_next_round']
        if chance is not None and p['status'] in ('i', 'd', 's', 'n'):
            xp *= max(0, min(100, chance)) / 100.0

        return max(0.0, xp)

    def _set_piece_bonus(self, p, h) -> float:
        """Newly-gained set-piece duty this season (ron_clanker-4tf6).
        Duty already held last season is embedded in the per-90 rates —
        only NEW duty needs an explicit bump."""
        bonus = 0.0
        had = h or {}
        if p['penalties_order'] == 1 and had.get('penalties_order') != 1:
            bonus += 0.35
        if (p['corners_and_indirect_freekicks_order'] == 1
                and had.get('corners_and_indirect_freekicks_order') != 1):
            bonus += 0.10
        if (p['direct_freekicks_order'] == 1
                and had.get('direct_freekicks_order') != 1):
            bonus += 0.10
        return bonus

    # ------------------------------------------------------------------
    def _fit_price_curves(self, modeled) -> Dict[int, tuple]:
        by_type = defaultdict(list)
        for p, xp in modeled:
            if xp > 0:
                by_type[p['element_type']].append((p['now_cost'] / 10.0, xp))
        fits = {}
        for et in (1, 2, 3, 4):
            pairs = by_type.get(et, [])
            if len(pairs) >= 10:
                n = len(pairs)
                sx = sum(a for a, _ in pairs); sy = sum(b for _, b in pairs)
                sxx = sum(a * a for a, _ in pairs)
                sxy = sum(a * b for a, b in pairs)
                denom = n * sxx - sx * sx
                slope = (n * sxy - sx * sy) / denom if denom else 0.5
                intercept = (sy - slope * sx) / n
                fits[et] = (slope, intercept)
            else:
                fits[et] = (0.6, -0.5)
        return fits

    def _price_prior_xp(self, p, fx, fits, team_att, team_def) -> float:
        opp_id, is_home = fx
        et = p['element_type']
        slope, intercept = fits[et]
        xp = max(0.5, slope * (p['now_cost'] / 10.0) + intercept)
        xp *= 0.85    # unproven-in-PL discount

        # Team context: defenders/GKs ride their team's defence,
        # attackers their team's attack, both scaled to the fixture.
        att_ratio = team_def[opp_id] / self.league_def
        def_ratio = team_att[opp_id] / self.league_att
        if et in (1, 2):
            lam = team_def[p['team_id']] * def_ratio
            team_factor = 0.6 + 0.4 * (math.exp(-lam) / math.exp(-self.league_def))
        else:
            team_factor = 0.6 + 0.4 * (team_att[p['team_id']] / self.league_att) * att_ratio
        xp *= max(0.5, min(1.5, team_factor))

        xp += self._set_piece_bonus(p, self.hist.get(p['code']))

        xp *= HOME_FACTOR if is_home else AWAY_FACTOR

        chance = p['chance_of_playing_next_round']
        if chance is not None and p['status'] in ('i', 'd', 's', 'n'):
            xp *= max(0, min(100, chance)) / 100.0

        return max(0.0, xp)
