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

        # Per-team fixture context (opponent, venue, attack scaling,
        # fixture-adjusted concede rate; plbet blend + team-news bump)
        fixture_of = self._fixture_context(gameweek, teams, team_att, team_def)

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
            fc = fixture_of.get(p['team_id'])
            if fc is None:
                predictions[p['id']] = 0.0     # blank GW
                continue
            h = self.hist.get(p['code'])
            if h and h.get('minutes', 0) >= MIN_MINUTES and h.get('starts', 0) > 0:
                xp = self._component_xp(p, h, fc)
                modeled.append((p, xp))
            else:
                needs_prior.append((p, fc))

        # Price prior for the rest, fitted per position on the players
        # the component model just scored (self-calibrating to this
        # season's price scale).
        fits = self._fit_price_curves(modeled)
        for p, fc in needs_prior:
            xp = self._price_prior_xp(p, fc, fits)
            predictions[p['id']] = xp
        for p, xp in modeled:
            predictions[p['id']] = xp

        logger.info(
            f"ComponentColdStart GW{gameweek}: {len(modeled)} component-"
            f"modeled, {len(needs_prior)} on price prior")
        return {pid: round(v, 3) for pid, v in predictions.items()}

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

    def _fixture_context(self, gameweek, teams, team_att, team_def) -> Dict[int, Dict]:
        """Per-team context for the GW: opponent, venue, attack scale,
        fixture-adjusted concede rate (λ), save/bonus scale."""
        plbet = self._load_plbet_fixtures(teams)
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
    def _component_xp(self, p, h, fc) -> float:
        et = p['element_type']
        att_ratio = fc['att_scale']
        def_ratio = fc['def_scale']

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

        lam_concede = fc['lam']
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

        xp *= fc['venue']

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

        chance = p['chance_of_playing_next_round']
        if chance is not None and p['status'] in ('i', 'd', 's', 'n'):
            xp *= max(0, min(100, chance)) / 100.0

        return max(0.0, xp)
