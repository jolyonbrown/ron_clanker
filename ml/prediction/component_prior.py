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

from ml.prediction.availability import availability_factor, deadlines_for
from ml.prediction.player_feed import availability_category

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

# --- Early-season handover ramp (ron_clanker-ptwr part 1) ---
# This season's observed rates blend into the archive rates as exposure
# accrues, with exposure-based shrinkage: w = exposure / (exposure + K).
# K is the prior strength — the amount of current-season evidence at
# which archive and current carry equal weight. 450 minutes ≈ 5 full
# matches, matching the bead's w=min(1, gws/10) intent (50/50 at GW5
# for an ever-present) but per-player: a January signing's blend tracks
# HIS minutes, not the calendar.
BLEND_PRIOR_MINUTES = 450   # per-90 rates (xG, xA, defcon, saves)
BLEND_PRIOR_STARTS = 5      # per-start rates (bonus, yellows)
TEAM_BLEND_PRIOR_GAMES = 6  # team GF/GA per game

# Start probability (fitted 2026-09-23 on live GW1-5 with REAL lineup
# starts, available players only, causal): prior = 1.1 x last season's
# starts/38 (capped), updated with THIS season's recency-weighted starts
# over every fixture the player was registered for — 0-minute rows count
# as non-starts, so a regular who has vanished from the XI decays at
# once. p = (K*prior + sum d^(age-1)*started) / (K + sum d^(age-1)).
# Brier 0.173 -> 0.115 vs the old archive-floor/team-games blend; mean
# calibration exact per GW. "Did he start last time" dominates — the
# old nailed-when-fit floor (0.75) was the single worst component (501
# player-GWs predicted 0.76, actual 0.43).
START_PRIOR_SCALE = 1.1
START_PRIOR_K = 0.5
START_DECAY = 0.5
START_PRIOR_UNKNOWN = 0.5   # no archive (new to the PL)

# Opponent defcon factor (ron_clanker-hh63): some opponents concede more
# defensive actions than others (they dominate the ball / attack more).
# Split-half reliability on 2026-27 GW1-5: MID/FWD r=+0.36, DEF r=+0.19
# — real but noisy, so heavily shrunk toward 1.0: weight = team games /
# (team games + K). Causal test (GW3-5, factors from earlier GWs only):
# Brier 0.1335 -> 0.1327 at these K; weaker shrinkage made it WORSE.
# Re-run the test around GW10 before loosening K.
DC_OPP_SHRINK_K = {'DEF': 10.0, 'MID': 4.0}
# A player with no usable archive record needs this many current-season
# minutes before his observed rates beat the price prior at all.
CURRENT_MIN_MINUTES = 180

# Per-category correction factors (ron_clanker-7u6u), multiplied into the
# category's contribution AND its recorded breakdown value (so the
# calibration loop measures RESIDUAL miscalibration). Overridable via
# config/component_corrections.json.
#
# Set 2026-09-23 from LIVE per-start calibration (GW1-5, real starts,
# conditioned on the player starting, so p_start error cannot leak in):
# bonus 0.94 -> 0.93, yellows ~0.86, defcon ~0.82, goals ~0.95,
# assists ~0.97. Clean sheets are NOT corrected: team-level raw exp(-λ)
# predicted a 0.254 CS rate vs 0.286 actual over 98 team-games (ratio
# 1.13 ± 0.18) and last season's base rate was 0.255 — the walk-forward's
# 0.85 came from a replay with flat team priors and no market blend.
# The population-level under-performance the loop kept reporting was
# start probability (fixed above), not these categories.
DEFAULT_CORRECTIONS = {
    'cs': 1.0,
    'defcon': 0.85,
    'bonus': 0.93,
    'yellows': 0.85,
    'goals': 1.0,
    'assists': 1.0,
    'conceded2': 1.0,
    'saves': 1.0,      # structural floor fix below, not a factor
}

# plbet match-model export (docs/INTERFACE_PLBET.md): per-fixture
# expected goals and clean-sheet probabilities from Jolyon's betting
# campaign, refreshed every 3h, ~10-day horizon. Blended 50/50 into the
# concede rate and used to scale attack — two independent history-based
# estimators average out each other's noise, and plbet's is a properly
# fitted match model where mine is a last-season table.
PLBET_EXPORT = Path('/home/jolyon/code/plbet/data/export/fpl_predictions.json')

# FPL name → plbet (football-data) canonical name, where they differ
PLBET_NAME_MAP = {
    'Coventry City': 'Coventry',
    'Hull City': 'Hull',
    'Ipswich Town': 'Ipswich',
    'Man Utd': 'Man United',
    'Spurs': 'Tottenham',
}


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
        self.corrections = self._load_corrections()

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
    def _load_corrections() -> Dict[str, float]:
        """Per-category factors; file overrides the walk-forward defaults."""
        corrections = dict(DEFAULT_CORRECTIONS)
        p = project_root / 'config' / 'component_corrections.json'
        if p.exists():
            try:
                corrections.update(json.loads(p.read_text()))
                logger.info(f"ComponentColdStart: corrections loaded from {p}")
            except Exception as e:
                logger.warning(f"ComponentColdStart: bad corrections {p}: {e}")
        return corrections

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
    # Current-season observations (ptwr part 1)
    # ------------------------------------------------------------------

    def _load_current_rates(self, before_gw: int) -> Dict[int, Dict]:
        """This season's per-player aggregates from completed GWs before
        `before_gw`, keyed by player_id. pgh rows are per FIXTURE (DGWs
        give two rows). 'starts' is the real lineup start from FPL
        history, falling back to a >=60-minute proxy on rows collected
        before the column existed. defensive_contribution_points holds
        the raw ACTION COUNT, not the awarded points."""
        rows = self.db.execute_query("""
            SELECT h.player_id,
                   COUNT(*)                              AS apps,
                   SUM(h.minutes)                        AS minutes,
                   SUM(COALESCE(h.starts, h.minutes >= 60) > 0) AS starts,
                   SUM(CASE WHEN COALESCE(h.starts, h.minutes >= 60) > 0
                            THEN h.minutes ELSE 0 END)
                                                         AS start_minutes,
                   SUM(h.expected_goals)                 AS xg,
                   SUM(h.expected_assists)               AS xa,
                   SUM(h.tackles + h.clearances_blocks_interceptions
                       + CASE WHEN p.element_type IN (3, 4)
                              THEN h.recoveries ELSE 0 END)
                                                         AS dc_actions,
                   SUM(h.saves)                          AS saves,
                   SUM(h.bonus)                          AS bonus,
                   SUM(h.yellow_cards)                   AS yellows
            FROM player_gameweek_history h
            JOIN players p ON p.id = h.player_id
            WHERE h.gameweek < ? AND h.minutes > 0
            GROUP BY h.player_id
        """, (before_gw,))
        return {r['player_id']: dict(r) for r in rows}

    def _load_start_sequences(self, before_gw: int):
        """Per-fixture start record for every completed fixture before
        `before_gw`, as (age_in_gws, started) pairs.

        Players with any pgh rows: their own rows, 0-minute rows included
        (the collector fetches every player with season minutes, and FPL
        history lists each fixture the player was registered for, so a
        late arrival's sequence starts at his first registered fixture).
        Players with no rows have never appeared: callers use the team's
        fixture list, each counting as a non-start."""
        per_player: Dict[int, list] = defaultdict(list)
        for r in self.db.execute_query("""
                SELECT player_id, gameweek,
                       COALESCE(starts, minutes >= 60) AS started
                FROM player_gameweek_history
                WHERE gameweek < ?""", (before_gw,)):
            per_player[r['player_id']].append(
                (before_gw - r['gameweek'], 1 if r['started'] else 0))
        per_team: Dict[int, list] = defaultdict(list)
        for f in self.db.execute_query("""
                SELECT event, team_h, team_a FROM fixtures
                WHERE finished = 1 AND event < ?""", (before_gw,)):
            for tid in (f['team_h'], f['team_a']):
                per_team[tid].append((before_gw - f['event'], 0))
        return per_player, per_team

    @staticmethod
    def _start_probability(prior: float, seq) -> float:
        """Recency-weighted start probability (see START_* constants)."""
        num = START_PRIOR_K * prior
        den = START_PRIOR_K
        for age, started in seq:
            wt = START_DECAY ** (age - 1)
            num += wt * started
            den += wt
        return min(0.95, max(0.0, num / den))

    def _opponent_dc_factors(self, before_gw: int) -> Dict[tuple, float]:
        """{('DEF'|'MID', opponent_team_id): multiplier on a player's
        expected defensive actions}. MID covers MID and FWD (both count
        recoveries). Each player's expectation uses his OTHER matches
        (leave-one-out), so a player's own big game isn't credited to
        the opponent."""
        rows = self.db.execute_query("""
            SELECT h.player_id, h.minutes, h.defensive_contribution_points AS dc,
                   p.element_type, p.team_id, f.team_h, f.team_a
            FROM player_gameweek_history h
            JOIN players p ON p.id = h.player_id
            JOIN fixtures f ON f.id = h.fixture_id
            WHERE h.gameweek < ? AND h.minutes >= 60
              AND p.element_type IN (2, 3, 4)""", (before_gw,))
        tot: Dict[int, list] = defaultdict(lambda: [0.0, 0.0])
        for r in rows:
            tot[r['player_id']][0] += r['dc'] or 0
            tot[r['player_id']][1] += r['minutes']
        agg: Dict[tuple, list] = defaultdict(lambda: [0.0, 0.0, set()])
        for r in rows:
            a, m = tot[r['player_id']]
            other_m = m - r['minutes']
            if other_m < 90:
                continue
            expected = (a - (r['dc'] or 0)) / other_m * r['minutes']
            if expected <= 0:
                continue
            opp = r['team_a'] if r['team_h'] == r['team_id'] else r['team_h']
            cls = 'DEF' if r['element_type'] == 2 else 'MID'
            key = (cls, opp)
            agg[key][0] += r['dc'] or 0
            agg[key][1] += expected
            agg[key][2].add((r['team_h'], r['team_a']))
        factors = {}
        for (cls, opp), (actual, expected, games) in agg.items():
            if expected <= 0 or actual <= 0:
                continue
            w = len(games) / (len(games) + DC_OPP_SHRINK_K[cls])
            factors[(cls, opp)] = math.exp(w * math.log(actual / expected))
        return factors

    def _current_team_rates(self, before_gw: int) -> Dict[int, Dict]:
        """This season's observed GF/GA per game by team_id."""
        gf, ga, n = defaultdict(float), defaultdict(float), defaultdict(int)
        for f in self.db.execute_query("""
                SELECT team_h, team_a, team_h_score, team_a_score
                FROM fixtures
                WHERE finished = 1 AND team_h_score IS NOT NULL
                  AND event < ?""", (before_gw,)):
            h, a = f['team_h'], f['team_a']
            gf[h] += f['team_h_score']; ga[h] += f['team_a_score']
            gf[a] += f['team_a_score']; ga[a] += f['team_h_score']
            n[h] += 1; n[a] += 1
        return {tid: {'gf': gf[tid] / n[tid], 'ga': ga[tid] / n[tid],
                      'games': n[tid]} for tid in n}

    def _effective_history(self, p, cur: Optional[Dict],
                           start_seq=()) -> Optional[Dict]:
        """The per-player rate set the component math consumes, with
        this season's observations blended in.

        `start_seq` is the player's (age, started) fixture record this
        season (see _load_start_sequences). Returns a dict carrying the
        archive fields _component_xp reads plus precomputed role
        parameters (_p_start, _mps, _bonus_ps, _yellows_ps) and
        '_w_current' for the breakdown. None = no usable evidence either
        season → price prior.
        """
        h = self.hist.get(p['code'])
        archive_ok = bool(h and h.get('minutes', 0) >= MIN_MINUTES
                          and h.get('starts', 0) > 0)
        cur_ok = bool(cur and cur['minutes'] >= CURRENT_MIN_MINUTES
                      and cur['starts'] > 0)

        # Archive role parameters
        if archive_ok:
            a_starts, a_minutes = h['starts'], h['minutes']
            a_mps = min(90.0, a_minutes / a_starts)
            start_prior = min(0.95, START_PRIOR_SCALE * a_starts / 38.0)
        else:
            start_prior = START_PRIOR_UNKNOWN
        p_start = self._start_probability(start_prior, start_seq)

        # Current-season role parameters
        if cur and cur['starts'] > 0:
            c_mps = min(90.0, cur['start_minutes'] / cur['starts'])
        elif cur:
            c_mps = 0.0

        def per90(total, minutes):
            return (total or 0) / minutes * 90.0 if minutes else 0.0

        if archive_ok and cur:
            w_m = cur['minutes'] / (cur['minutes'] + BLEND_PRIOR_MINUTES)
            w_s = cur['starts'] / (cur['starts'] + BLEND_PRIOR_STARTS)
            eff = dict(h)
            eff['expected_goals_per_90'] = (
                (1 - w_m) * float(h.get('expected_goals_per_90') or 0)
                + w_m * per90(cur['xg'], cur['minutes']))
            eff['expected_assists_per_90'] = (
                (1 - w_m) * float(h.get('expected_assists_per_90') or 0)
                + w_m * per90(cur['xa'], cur['minutes']))
            eff['defensive_contribution_per_90'] = (
                (1 - w_m) * float(h.get('defensive_contribution_per_90') or 0)
                + w_m * per90(cur['dc_actions'], cur['minutes']))
            eff['saves_per_90'] = (
                (1 - w_m) * float(h.get('saves_per_90') or 0)
                + w_m * per90(cur['saves'], cur['minutes']))
            # Volume evidence for the low-xG shrink accumulates
            eff['expected_goals'] = (float(h.get('expected_goals') or 0)
                                     + float(cur['xg'] or 0))
            eff['_p_start'] = p_start
            eff['_mps'] = ((1 - w_s) * a_mps + w_s * c_mps
                           if cur['starts'] > 0 else a_mps)
            eff['_bonus_ps'] = ((1 - w_s) * (h.get('bonus') or 0) / a_starts
                                + (w_s * cur['bonus'] / cur['starts']
                                   if cur['starts'] > 0 else 0))
            eff['_yellows_ps'] = ((1 - w_s) * (h.get('yellow_cards') or 0) / a_starts
                                  + (w_s * cur['yellows'] / cur['starts']
                                     if cur['starts'] > 0 else 0))
            eff['_w_current'] = w_m
            eff['_mode'] = 'blended'
            return eff

        if archive_ok:
            eff = dict(h)
            eff['_p_start'] = p_start
            eff['_mps'] = a_mps
            eff['_bonus_ps'] = (h.get('bonus') or 0) / a_starts
            eff['_yellows_ps'] = (h.get('yellow_cards') or 0) / a_starts
            eff['_w_current'] = 0.0
            eff['_mode'] = 'archive'
            return eff

        if cur_ok:
            # No usable archive (new signing, promoted-club player under
            # the minutes floor): current-season rates only. The caller
            # blends the resulting xP with the price prior by exposure —
            # this dict deliberately carries no archive fields.
            eff = {
                'starts': cur['starts'], 'minutes': cur['minutes'],
                'expected_goals': float(cur['xg'] or 0),
                'expected_goals_per_90': per90(cur['xg'], cur['minutes']),
                'expected_assists_per_90': per90(cur['xa'], cur['minutes']),
                'defensive_contribution_per_90':
                    per90(cur['dc_actions'], cur['minutes']),
                'saves_per_90': per90(cur['saves'], cur['minutes']),
                'bonus': cur['bonus'], 'yellow_cards': cur['yellows'],
                '_p_start': p_start,
                '_mps': c_mps,
                '_bonus_ps': (cur['bonus'] / cur['starts']
                              if cur['starts'] else 0.0),
                '_yellows_ps': (cur['yellows'] / cur['starts']
                                if cur['starts'] else 0.0),
                '_w_current': cur['minutes'] / (cur['minutes']
                                                + BLEND_PRIOR_MINUTES),
                '_mode': 'current',
            }
            return eff

        return None

    # ------------------------------------------------------------------
    def predict_gameweek(self, gameweek: int,
                         player_feed: Optional[Dict[int, Dict]] = None,
                         fixture_feed: bool = True
                         ) -> Dict[int, float]:
        """Return {player_id: xP} for every available player.

        `player_feed` (ml/prediction/player_feed.py, plbet contract v3)
        substitutes plbet's per-player start, 60-minute, sub-appearance,
        xG and xA inputs where present — the 'plbet' ensemble member.
        `fixture_feed=False` ignores plbet's match-model export — the
        'nofeed' shadow member, which measures what that export adds.
        Neither run stores breakdowns: component_breakdown is the
        component member's calibration record."""
        self._feed = player_feed or {}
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
        cur_team = self._current_team_rates(gameweek)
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
            # ptwr ramp: observed 2026-27 scoring blends over the
            # archive/config prior as matches accumulate. Applied AFTER
            # dampening/tilts — those correct the archive component;
            # current results are already observed under the new regime.
            ct = cur_team.get(tid)
            if ct:
                w_t = ct['games'] / (ct['games'] + TEAM_BLEND_PRIOR_GAMES)
                att = (1 - w_t) * att + w_t * ct['gf']
                dfn = (1 - w_t) * dfn + w_t * ct['ga']
            team_att[tid], team_def[tid] = att, dfn

        # Per-team fixture context (opponent, venue, attack scaling,
        # fixture-adjusted concede rate; plbet blend + team-news bump)
        fixture_of = self._fixture_context(gameweek, teams, team_att, team_def,
                                           fixture_feed)

        players = self.db.execute_query("""
            SELECT id, code, web_name, element_type, team_id, now_cost,
                   status, chance_of_playing_next_round, news, penalties_order,
                   corners_and_indirect_freekicks_order,
                   direct_freekicks_order
            FROM players WHERE status != 'u'
        """)

        cur_rates = self._load_current_rates(gameweek)
        seq_player, seq_team = self._load_start_sequences(gameweek)
        self._dc_opp = self._opponent_dc_factors(gameweek)

        # Availability for THIS gameweek (chance of playing describes the
        # next round only; later GWs read return dates from the news)
        gw_deadline, next_deadline = deadlines_for(self.db, gameweek)
        players = [dict(p) for p in players]
        for p in players:
            p['_avail'] = availability_factor(
                p['status'], p['chance_of_playing_next_round'], p['news'],
                gw_deadline, next_deadline)

        predictions: Dict[int, float] = {}
        breakdowns: Dict[int, Dict] = {}
        modeled = []           # (player, xp) archive/blended component model
        current_only = []      # (p, fc, eff) current-season evidence only
        needs_prior = []       # players falling back to the price fit

        for p in players:
            fc = fixture_of.get(p['team_id'])
            if fc is None:
                predictions[p['id']] = 0.0     # blank GW
                continue
            seq = (seq_player.get(p['id'])
                   or seq_team.get(p['team_id'], ()))
            eff = self._effective_history(p, cur_rates.get(p['id']), seq)
            if eff is None:
                needs_prior.append((p, fc))
            elif eff['_mode'] == 'current':
                current_only.append((p, fc, eff))
            else:
                bd: Dict = {}
                xp = self._component_xp(p, eff, fc, breakdown=bd)
                bd['mode'] = eff['_mode']
                bd['xp'] = round(xp, 3)
                modeled.append((p, xp))
                breakdowns[p['id']] = bd

        # Price prior for the rest, fitted per position on the players
        # the component model just scored (self-calibrating to this
        # season's price scale).
        fits = self._fit_price_curves(modeled)
        for p, fc in needs_prior:
            xp = self._price_prior_xp(p, fc, fits)
            predictions[p['id']] = xp
            breakdowns[p['id']] = {'mode': 'price', 'xp': round(xp, 3)}
        for p, fc, eff in current_only:
            # New-to-PL player with real minutes this season: component
            # xP from his observed rates, shrunk toward the price prior
            # by exposure (ptwr ramp — by ~5 full matches his own data
            # dominates).
            bd = {}
            xp_c = self._component_xp(p, eff, fc, breakdown=bd)
            w = eff['_w_current']
            xp = w * xp_c + (1 - w) * self._price_prior_xp(p, fc, fits)
            predictions[p['id']] = xp
            bd['mode'] = 'current'
            bd['xp'] = round(xp, 3)
            breakdowns[p['id']] = bd
        for p, xp in modeled:
            predictions[p['id']] = xp

        if not self._feed and fixture_feed:
            self._store_breakdowns(gameweek, breakdowns)
        self._feed = {}
        logger.info(
            f"ComponentColdStart GW{gameweek}: {len(modeled)} component-"
            f"modeled, {len(current_only)} current-season-only, "
            f"{len(needs_prior)} on price prior")
        return {pid: round(v, 3) for pid, v in predictions.items()}

    def _store_breakdowns(self, gameweek: int, breakdowns: Dict[int, Dict]):
        """Persist per-player category decompositions for the calibration
        loop (ron_clanker-7u6u). Re-predicting a GW overwrites, so a
        completed GW holds the last pre-deadline snapshot — writes after
        the GW's deadline are refused (they would calibrate with
        hindsight)."""
        from datetime import datetime, timezone
        deadline, _ = deadlines_for(self.db, gameweek)
        if (getattr(self, 'enforce_deadline_guard', True) and deadline is not None
                and datetime.now(timezone.utc) >= deadline):
            return
        try:
            self.db.execute_update("""
                CREATE TABLE IF NOT EXISTS component_breakdown (
                    gameweek INTEGER NOT NULL,
                    player_id INTEGER NOT NULL,
                    data TEXT NOT NULL,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (gameweek, player_id)
                )""")
            with self.db.get_connection() as conn:
                # replace the GW's snapshot: departed players must not
                # keep a stale breakdown the calibration loop would score
                conn.execute("DELETE FROM component_breakdown WHERE gameweek = ?",
                             (gameweek,))
                conn.executemany(
                    "INSERT INTO component_breakdown "
                    "(gameweek, player_id, data) VALUES (?, ?, ?)",
                    [(gameweek, pid, json.dumps(bd))
                     for pid, bd in breakdowns.items()])
                conn.commit()
        except Exception as e:
            logger.warning(f"ComponentColdStart: breakdown store failed: {e}")

    # ------------------------------------------------------------------
    def _load_plbet_fixtures(self, teams) -> Dict[tuple, Dict]:
        """plbet export records keyed by (home_team_id, away_team_id).
        Missing/stale/unreadable export → empty dict (fail open)."""
        if not PLBET_EXPORT.exists():
            return {}
        try:
            data = json.loads(PLBET_EXPORT.read_text())
            name_to_id = {}
            for tid, t in teams.items():
                name_to_id[PLBET_NAME_MAP.get(t['name'], t['name'])] = tid
            out = {}
            for f in data.get('fixtures', []):
                if f.get('comp') not in (None, 'premier-league'):
                    continue
                h = name_to_id.get(f['home'])
                a = name_to_id.get(f['away'])
                if h and a:
                    out[(h, a)] = f
            logger.info(f"ComponentColdStart: plbet export loaded — "
                        f"{len(out)} PL fixtures mapped "
                        f"(generated {data.get('generated_at')})")
            return out
        except Exception as e:
            logger.warning(f"ComponentColdStart: plbet export unreadable: {e}")
            return {}

    def _defence_news_multiplier(self) -> Dict[int, float]:
        """Team concede-rate bump when regular defenders/GKs (2000+
        archive minutes) are flagged out — the team-news signal both
        our last-season table and plbet's history-only model are blind
        to. +7% per missing regular, capped +20%. (GW1 case: Saliba +
        Timber out → Arsenal λ ×1.14.)"""
        rows = self.db.execute_query("""
            SELECT team_id, code FROM players
            WHERE element_type IN (1, 2)
              AND (status IN ('i', 's', 'n')
                   OR (chance_of_playing_next_round IS NOT NULL
                       AND chance_of_playing_next_round < 50))
        """)
        counts: Dict[int, int] = defaultdict(int)
        for r in rows:
            h = self.hist.get(r['code'])
            if h and h.get('minutes', 0) >= 2000:
                counts[r['team_id']] += 1
        return {tid: min(1.20, 1.0 + 0.07 * n) for tid, n in counts.items()}

    def _fixture_context(self, gameweek, teams, team_att, team_def,
                         fixture_feed: bool = True) -> Dict[int, Dict]:
        """Per-team context for the GW: opponent, venue, attack scale,
        fixture-adjusted concede rate (λ), save/bonus scale."""
        plbet = self._load_plbet_fixtures(teams) if fixture_feed else {}
        news_mult = self._defence_news_multiplier()
        ctx: Dict[int, Dict] = {}
        for f in self.db.execute_query(
                "SELECT team_h, team_a FROM fixtures WHERE event = ?",
                (gameweek,)):
            rec = plbet.get((f['team_h'], f['team_a']))
            for tid, opp, home in ((f['team_h'], f['team_a'], True),
                                   (f['team_a'], f['team_h'], False)):
                news = news_mult.get(tid, 1.0)
                att_scale = team_def[opp] / self.league_def
                lam = team_def[tid] * (team_att[opp] / self.league_att) * news
                def_scale = team_att[opp] / self.league_att
                venue = HOME_FACTOR if home else AWAY_FACTOR
                if rec:
                    # Schema v2: mkt_eg_* are market-implied (de-vigged
                    # 1X2 + O2.5 Poisson-inverted). Their in-band gate
                    # says the market is the sharper opinion, so lean
                    # 60/40 toward it where present; plain eg_* rows
                    # (model-only, source='ron-schedule') blend 50/50.
                    market = (rec.get('mkt_method')
                              and rec.get('mkt_eg_home') is not None)
                    if market:
                        eg_team = rec['mkt_eg_home'] if home else rec['mkt_eg_away']
                        eg_opp = rec['mkt_eg_away'] if home else rec['mkt_eg_home']
                        w = 0.6
                        # The market already prices team news — bumping
                        # its component for flagged defenders would
                        # double-count. Only history-only estimates
                        # (mine, and plbet's model rows) get the bump.
                        their_lam = eg_opp
                    else:
                        eg_team = rec['eg_home'] if home else rec['eg_away']
                        eg_opp = rec['eg_away'] if home else rec['eg_home']
                        w = 0.5
                        their_lam = eg_opp * news
                    # Player rates embed his team's last-season attack
                    # level, so scale by this fixture's expected team
                    # goals relative to that baseline
                    att_scale = max(0.4, min(2.0, eg_team / max(0.3, team_att[tid])))
                    lam = (1 - w) * lam + w * their_lam
                    def_scale = max(0.5, min(2.0, eg_opp / self.league_att))
                    venue = 1.0   # plbet eg is already venue-aware
                ctx[tid] = {
                    'opp': opp, 'home': home, 'att_scale': att_scale,
                    'lam': lam, 'def_scale': def_scale, 'venue': venue,
                }
        return ctx

    # ------------------------------------------------------------------
    def _component_xp(self, p, h, fc, breakdown: Optional[Dict] = None) -> float:
        """Per-category xP. `h` comes from _effective_history and carries
        precomputed role parameters (_p_start, _mps, _bonus_ps,
        _yellows_ps) with the current-season ramp already blended in.
        `breakdown`, when given, is filled with per-GW category
        expectations for the calibration loop (probabilities/counts are
        pre-venue, xp is final)."""
        et = p['element_type']
        att_ratio = fc['att_scale']
        def_ratio = fc['def_scale']
        cor = self.corrections

        mps = h['_mps']
        p_start = h['_p_start']
        p60 = _p60_from_mps(mps)
        start_factor = mps / 90.0
        # plbet member: its start / minutes / goal / assist inputs replace
        # ours; defcon, saves, cards, bonus and clean sheets stay ours
        pf = getattr(self, '_feed', {}).get(p['id'])
        if pf and pf.get('news') and pf.get('category') != availability_category(
                p.get('status'), p.get('chance_of_playing_next_round')):
            # Ron's flags moved since plbet's fetch: its news values are
            # stale, the plain ones take Ron's availability
            pf = pf.get('plain')
        if pf:
            p_start = pf['p_start']
            p60 = pf['p60_if_start']

        # --- per-start expected points ---
        pts = 1.0 + p60 * 1.0                                   # appearance

        # Goals. Tail-bias shrink (audited on 2023-26 own data,
        # ron_clanker-jnr1): players with tiny season xG convert well
        # below the model rate (ratio ~0.6-0.9); high/mid volume is
        # unbiased (0.98-1.05).
        season_xg = float(h.get('expected_goals') or 0)
        xg_shrink = 1.0 if season_xg >= 4 else (0.9 if season_xg >= 1 else 0.75)
        e_goals_ps = float(h.get('expected_goals_per_90') or 0) \
            * start_factor * att_ratio * xg_shrink * cor['goals']
        if pf:   # per start, fixture-specific (plbet team λ x share)
            e_goals_ps = pf['xg_if_start'] * cor['goals']
        pts += e_goals_ps * GOAL_POINTS[et]

        e_assists_ps = float(h.get('expected_assists_per_90') or 0) \
            * start_factor * att_ratio * ASSIST_CORRECTION \
            * cor['assists']                                    # assists
        if pf:   # Opta/Understat xA -> FPL assists
            e_assists_ps = pf['xa_if_start'] * ASSIST_CORRECTION * cor['assists']
        pts += e_assists_ps * 3

        lam_concede = fc['lam']
        p_cs = math.exp(-lam_concede) * cor['cs']
        pts += p_cs * p60 * CS_POINTS[et]                       # clean sheet

        p_2plus = 0.0
        if et in (1, 2):                                        # 2+ conceded
            p_2plus = (1 - math.exp(-lam_concede) * (1 + lam_concede)) \
                * cor['conceded2']
            pts -= p_2plus

        thr = DC_THRESHOLD.get(et)
        p_dc = 0.0
        dc_opp = 1.0
        if thr:                                                 # defcon
            dc_opp = getattr(self, '_dc_opp', {}).get(
                ('DEF' if et == 2 else 'MID', fc['opp']), 1.0)
            lam_dc = float(h.get('defensive_contribution_per_90') or 0) \
                * start_factor * dc_opp
            p_dc = (1 - _poisson_cdf(thr - 1, lam_dc)) * cor['defcon']
            pts += 2 * p_dc

        saves_pts_ps = 0.0
        if et == 1:                                             # saves
            # FPL pays floor(saves/3) per match; E[floor(S/3)] under
            # Poisson is Σ_j P(S >= 3j), well below E[S]/3 (the naive
            # /3 over-paid keepers 40-65% — walk-forward 2025-26 ratio
            # 0.35-0.58 across the whole season).
            lam_s = float(h.get('saves_per_90') or 0) \
                * start_factor * def_ratio
            saves_pts_ps = sum(
                1 - _poisson_cdf(3 * j - 1, lam_s) for j in (1, 2, 3, 4)
            ) * cor['saves']
            pts += saves_pts_ps

        bonus_ps = h['_bonus_ps'] * cor['bonus']                # bonus
        if et in (3, 4):
            bonus_scale = max(0.7, min(1.3, att_ratio))
        else:
            bonus_scale = max(0.7, min(1.3, 1.0 / def_ratio if def_ratio else 1.0))
        pts += bonus_ps * bonus_scale

        pts -= h['_yellows_ps'] * cor['yellows']                # yellows

        pts += self._set_piece_bonus(p, h if h.get('_mode') != 'current'
                                     else self.hist.get(p['code']))

        # --- blend start and bench-cameo scenarios ---
        p_cameo = pf['p_sub_appearance'] if pf else (1 - p_start) * 0.5
        avail = p.get('_avail', 1.0)
        if pf and pf.get('news'):
            # plbet's news-aware inputs already include FPL availability,
            # so it is not applied again. Unmarked files' cameo ignores
            # it (player_feed.NEWS_SUB_COMPOSITIONS): rebuild it as
            # (a - p') x rate with Ron's availability as a.
            if pf.get('sub_unmarked'):
                rate = (pf['p_sub_appearance'] / (1.0 - p_start)
                        if p_start < 1.0 else 0.0)
                p_cameo = max(0.0, avail - p_start) * rate
            avail = 1.0
        xp = p_start * pts + p_cameo * 1.2

        xp *= fc['venue']

        xp *= avail

        xp = max(0.0, xp)

        if breakdown is not None:
            breakdown.update({
                # category values below are PRE-availability; the
                # calibration loop multiplies by avail (xp already has it)
                'avail': round(avail, 3),
                'w_current': round(h.get('_w_current', 0.0), 3),
                'p_start': round(p_start, 4),
                'p60': round(p60, 4),
                'mps': round(mps, 1),
                'e_goals': round(e_goals_ps * p_start, 4),
                'e_assists': round(e_assists_ps * p_start, 4),
                'p_cs': round(p_cs * p60 * p_start, 4),
                'p_2plus': round(p_2plus * p_start, 4),
                'p_dc': round(p_dc * p_start, 4),
                'dc_opp': round(dc_opp, 3),
                'e_bonus': round(bonus_ps * bonus_scale * p_start, 4),
                'e_yellows': round(h['_yellows_ps'] * cor['yellows'] * p_start, 4),
                'e_saves_pts': round(saves_pts_ps * p_start, 4),
            })

        return xp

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
            # ruled-out players stay out of the fit even when a news-aware
            # plbet input leaves them a sliver of xP
            if xp > 0 and p.get('_avail', 1.0) > 0:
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

    def _price_prior_xp(self, p, fc, fits) -> float:
        et = p['element_type']
        slope, intercept = fits[et]
        xp = max(0.5, slope * (p['now_cost'] / 10.0) + intercept)
        xp *= 0.85    # unproven-in-PL discount

        # Team context: defenders/GKs ride their team's fixture-adjusted
        # concede rate, attackers the fixture attack scale (both already
        # carry the plbet blend and team-news bump via the context).
        if et in (1, 2):
            team_factor = 0.6 + 0.4 * (math.exp(-fc['lam'])
                                       / math.exp(-self.league_def))
        else:
            team_factor = 0.6 + 0.4 * fc['att_scale']
        xp *= max(0.5, min(1.5, team_factor))

        xp += self._set_piece_bonus(p, self.hist.get(p['code']))

        xp *= fc['venue']

        xp *= p.get('_avail', 1.0)

        return max(0.0, xp)
