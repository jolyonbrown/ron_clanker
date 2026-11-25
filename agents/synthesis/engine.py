#!/usr/bin/env python3
"""
Decision Synthesis Engine - The Brain

Integrates all intelligence sources and ML predictions to generate
unified, context-aware recommendations for team decisions.

This is the critical integration layer that connects:
- ML predictions (expected points)
- League intelligence (competitive position, rivals)
- Global rankings (elite template)
- Fixture analysis (difficulty swings, DGW/BGW)
- Chip strategy (optimal timing)
- Price predictions (transfer urgency)

Output: Structured recommendations for Manager Agent
"""

import logging
from typing import Dict, List, Optional, Tuple
from datetime import datetime
from pathlib import Path

from data.database import Database
from utils.gameweek import get_current_gameweek
from intelligence.league_intel import LeagueIntelligenceService
from intelligence.chip_strategy import ChipStrategyAnalyzer
from intelligence.fixture_optimizer import FixtureOptimizer
from ml.prediction.model import PlayerPerformancePredictor
from ml.prediction.model_scoring import decision_universe, load_gameweek
from ml.prediction.features import FeatureEngineer
from ml.prediction.news_adjustment import NewsAwarePredictionAdjuster
from models.price_change import PriceChangePredictor

logger = logging.getLogger('ron_clanker.synthesis')


class DecisionSynthesisEngine:
    """
    The brain that connects all intelligence to decisions.

    Pre-deadline workflow:
    1. Run ML predictions → player_predictions table
    2. Gather all intelligence (league, global, fixtures, chips)
    3. Synthesize context-aware recommendations
    4. Output structured recommendations for Manager Agent
    """

    def __init__(self, database: Database = None, config: Dict = None):
        """
        Initialize Decision Synthesis Engine.

        Args:
            database: Database connection
            config: Configuration dict with team_id, league_id, etc.
        """
        self.db = database or Database()
        self.config = config or self._load_config()

        # Intelligence services
        self.league_intel = LeagueIntelligenceService(self.db)
        self.chip_analyzer = ChipStrategyAnalyzer(self.db, self.league_intel)
        self.fixture_optimizer = FixtureOptimizer(self.db)

        # ML systems
        self.feature_engineer = FeatureEngineer(self.db)
        self.performance_predictor = PlayerPerformancePredictor(
            model_dir=Path('models/prediction')
        )
        self.price_predictor = PriceChangePredictor()
        self.news_adjuster = NewsAwarePredictionAdjuster(self.db)

        # Two-stage prediction (ron_clanker-e71f): stored xP is
        # P(plays) x E[points|plays]. Applied at WRITE time so every
        # consumer (transfer optimizer, chip strategy, squad builds)
        # inherits it. PredictionCalibrator must therefore keep its own
        # two_stage OFF (double-apply hazard).
        from ml.prediction.calibration import LivePlayProbability
        self.play_probability = LivePlayProbability(self.db)

        # State
        self.current_gw = None
        self.ml_predictions = {}
        self.intelligence_cache = {}

        # Within-process memoization of synthesize_recommendations().
        # The full synthesis (~9 min ML inference + intel gathering) runs
        # once per gameweek per process; repeated calls for the same GW
        # return the cached dict. Cross-process runs are handled by the
        # freshness check in run_ml_predictions against player_predictions.
        self._cached_recs_gw: Optional[int] = None
        self._cached_recs: Optional[Dict] = None

        # How recent player_predictions rows must be to skip the ML
        # inference loop. Daily data collection refreshes the table, so
        # 24h is the right ceiling; during a selection run nothing else
        # would write to the table so intra-process reads are always fresh.
        self._predictions_cache_ttl_hours = 24

        logger.info("DecisionSynthesisEngine: Initialized")

    def _load_config(self) -> Dict:
        """Load configuration from file."""
        import json
        config_file = Path('config/ron_config.json')

        if config_file.exists():
            with open(config_file, 'r') as f:
                return json.load(f)

        logger.warning("DecisionSynthesis: No config file found")
        return {}

    def run_ml_predictions(self, gameweek: int) -> Dict[int, float]:
        """
        Run ML predictions for all players for target gameweek.

        If `player_predictions` already has fresh rows for this GW
        (within self._predictions_cache_ttl_hours), they are loaded
        directly and the ML inference loop is skipped. That loop is
        ~9 min of per-player feature engineering + neural inference —
        worth avoiding when the daily data-collection job has already
        populated the table.

        Args:
            gameweek: Target gameweek

        Returns:
            Dict mapping player_id -> expected_points
        """
        cached = self._load_cached_predictions(gameweek)
        if cached is not None:
            logger.info(
                f"DecisionSynthesis: Using {len(cached)} cached predictions "
                f"for GW{gameweek} (skipping ML inference)"
            )
            return cached

        logger.info(f"DecisionSynthesis: Running predictions for GW{gameweek}")

        # Two ensemble members, blended by recent out-of-sample error
        # (ron_clanker-ptwr parts 2-3). The component prior always runs —
        # it is the interpretable sanity floor and the only member that
        # works from GW1. The ML ensemble runs in SHADOW from the start of
        # the season and earns weight only through scored results
        # (scripts/score_prediction_models.py, post-GW): its features read
        # live season aggregates, so no retroactive test of it is honest —
        # the hard switch at 6 GWs it replaces would have handed over on
        # faith.
        # A third member (contract v3): the component prior with plbet's
        # per-player start/minutes/goal/assist inputs substituted. Same
        # earn-your-weight rule as ML.
        # 'nofeed' is a diagnostic, never blended: the component prior
        # without plbet's match-model export, scored post-GW so the
        # export's contribution is measured on decisions as they were made
        # (ron_clanker-p9lg; a retroactive ablation would leak live season
        # aggregates). FIREWALL: its scores stay internal, like plbet's.
        members: Dict[str, Dict[int, float]] = {}
        members['component'] = self._component_member(gameweek)
        nofeed = self._nofeed_member(gameweek)
        if nofeed:
            members['nofeed'] = nofeed
        ml = self._ml_member(gameweek)
        if ml:
            members['ml'] = ml
        plbet = self._plbet_member(gameweek)
        if plbet:
            members['plbet'] = plbet

        weights = self._blend_weights(
            [m for m in self.CHALLENGERS if m in members])
        if len(weights) > 1:
            pids = set().union(*(members[m] for m in weights))
            predictions = {
                pid: sum(w * members[m].get(pid, 0.0)
                         for m, w in weights.items())
                for pid in pids
            }
            logger.info(f"DecisionSynthesis: blend GW{gameweek} " + ", ".join(
                f"{m}={w:.2f}" for m, w in weights.items()))
        else:
            predictions = members['component']
        members['blend'] = predictions

        self._store_shadow(gameweek, members)
        self._store_predictions(predictions, gameweek)
        print(f"\n📊 Predictions GW{gameweek}: {len(predictions)} players "
              f"(weights {', '.join(f'{m} {w:.2f}' for m, w in weights.items())}; "
              f"members: {', '.join(sorted(members))})")
        return predictions

    # ------------------------------------------------------------------
    # Ensemble members
    # ------------------------------------------------------------------

    def _component_member(self, gameweek: int) -> Dict[int, float]:
        """Component prior xP, GW totals. Availability (chance of
        playing) and start probability are inside the model, so the news
        adjuster runs with FPL-status handling OFF here (double-count)."""
        try:
            from ml.prediction.component_prior import ComponentColdStart
            if not hasattr(self, '_component_prior'):
                self._component_prior = ComponentColdStart(self.db)
            predictions = self._component_prior.predict_gameweek(gameweek)
        except Exception as e:
            logger.warning(
                f"DecisionSynthesis: component prior failed ({e}) — "
                f"falling back to pts/38 prior")
            predictions = self._cold_start_predictions(gameweek)
        try:
            predictions = self.news_adjuster.adjust_predictions(
                predictions, gameweek, apply_fpl_status=False)
        except Exception as e:
            logger.warning(f"DecisionSynthesis: news adjust skipped: {e}")
        return self._apply_dgw_multiplier(predictions, gameweek)

    def _nofeed_member(self, gameweek: int) -> Optional[Dict[int, float]]:
        """Component prior without plbet's fixture export, GW totals, or
        None if any step fails: it is a diagnostic, so it must never stop
        the deployed pass, and a partial result (no news adjustment, or a
        pts/38 fallback) would be scored as if it were the ablation."""
        try:
            from ml.prediction.component_prior import ComponentColdStart
            if not hasattr(self, '_component_prior'):
                self._component_prior = ComponentColdStart(self.db)
            predictions = self._component_prior.predict_gameweek(
                gameweek, fixture_feed=False)
            predictions = self.news_adjuster.adjust_predictions(
                predictions, gameweek, apply_fpl_status=False)
            return self._apply_dgw_multiplier(predictions, gameweek)
        except Exception as e:
            logger.warning(f"DecisionSynthesis: nofeed member failed: {e}")
            return None

    def _plbet_member(self, gameweek: int) -> Optional[Dict[int, float]]:
        """Component prior with plbet's per-player inputs (contract v3,
        ml/prediction/player_feed.py), GW totals; None when the feed has
        nothing usable for this GW (it covers only each team's next
        fixture) or anything fails. Players the feed lacks keep the
        component's inputs (their outputs can still shift slightly: the
        price-prior curve is refitted on the fed predictions).
        FIREWALL: its scores stay internal — see player_feed.py."""
        try:
            from ml.prediction.player_feed import load_player_feed
            feed = self._single_fixture_only(load_player_feed(gameweek), gameweek)
            if not feed:
                return None
            from ml.prediction.component_prior import ComponentColdStart
            if not hasattr(self, '_component_prior'):
                self._component_prior = ComponentColdStart(self.db)
            predictions = self._component_prior.predict_gameweek(
                gameweek, player_feed=feed)
        except Exception as e:
            logger.warning(f"DecisionSynthesis: plbet member failed: {e}")
            return None
        try:
            predictions = self.news_adjuster.adjust_predictions(
                predictions, gameweek, apply_fpl_status=False)
        except Exception as e:
            logger.warning(f"DecisionSynthesis: news adjust skipped: {e}")
        return self._apply_dgw_multiplier(predictions, gameweek)

    def _single_fixture_only(self, feed: Dict[int, Dict],
                             gameweek: int) -> Dict[int, Dict]:
        """The feed describes one fixture and _apply_dgw_multiplier would
        double it, so double-gameweek teams keep the component's inputs."""
        if not feed:
            return feed
        dgw_teams = {r['team'] for r in self.db.execute_query("""
            SELECT team FROM (
                SELECT team_h AS team FROM fixtures WHERE event = ?
                UNION ALL
                SELECT team_a FROM fixtures WHERE event = ?)
            GROUP BY team HAVING COUNT(*) > 1""", (gameweek, gameweek))}
        if not dgw_teams:
            return feed
        team_of = {r['id']: r['team_id'] for r in self.db.execute_query(
            "SELECT id, team_id FROM players")}
        return {pid: rec for pid, rec in feed.items()
                if team_of.get(pid) not in dgw_teams}

    def _ml_member(self, gameweek: int) -> Optional[Dict[int, float]]:
        """Stacked-ensemble xP, GW totals, or None when the models cannot
        load or the season has no history for their features yet."""
        if not self._season_has_history():
            return None
        if not getattr(self, '_ml_models_loaded', False):
            try:
                self.performance_predictor.load_models(version=None)
                self._ml_models_loaded = True
            except Exception as e:
                logger.warning(f"DecisionSynthesis: ML models unavailable: {e}")
                return None

        players = self.db.execute_query("""
            SELECT id, web_name FROM players WHERE status != 'u' ORDER BY id
        """)
        predictions: Dict[int, float] = {}
        failures = 0
        for player in players:
            try:
                features = self.feature_engineer.engineer_features(
                    player_id=player['id'], gameweek=gameweek)
                if features:
                    form_sequence_dicts = self._get_form_sequence_dicts(
                        player['id'], gameweek)
                    predictions[player['id']] = float(
                        self.performance_predictor.predict(
                            features, form_sequence_dicts=form_sequence_dicts))
                else:
                    predictions[player['id']] = self._simple_prediction(player['id'])
            except Exception as e:
                failures += 1
                logger.debug(f"DecisionSynthesis: ML failed for {player['web_name']}: {e}")
        if not predictions or failures > len(players) // 2:
            logger.warning(
                f"DecisionSynthesis: ML member unusable for GW{gameweek} "
                f"({failures} failures) — omitted")
            return None

        # FPL status (injured/doubtful/suspended/unavailable) — the ML
        # features cannot see it. The adjuster used to skip this entirely
        # whenever no news intelligence existed (all of 2026-27 so far).
        predictions = self.news_adjuster.adjust_predictions(
            predictions, gameweek, apply_fpl_status=True)
        # Raw model output is per fixture (see _apply_dgw_multiplier)
        predictions = self._apply_dgw_multiplier(predictions, gameweek)
        # Two-stage P(plays) x E[points | plays] — measured on 2025-26:
        # MAE -20%, top-15 no-shows -48%.
        return self._apply_play_probability(predictions, gameweek)

    # Blend-weight policy: constrained stacking (ron_clanker-ullt). The
    # weights minimise the blend's pooled squared error over every player
    # in the decision universe of the last ML_BLEND_WINDOW scored GWs,
    # with each challenger >= 0 and the challengers together capped so the
    # component prior always keeps a voice (bead ptwr item 4: permanent
    # ensemble member + sanity floor). Inverse-MSE, the previous rule,
    # assumes the members' errors are independent; ML's and the
    # component's correlate at 0.92 (GW6-8), so it gave a worse ML member
    # ~0.48 where the pooled fit gives ~0.3.
    # A challenger needs ML_MIN_SCORED_GWS GWs scored alongside the
    # component (scored = a model_scores row AND shadow rows to fit on),
    # counted only within the latest ML_BLEND_WINDOW GWs the component
    # was scored in.
    # The window is the GWs where every eligible challenger was scored.
    # Two or more challengers need a full ML_BLEND_WINDOW of shared GWs:
    # plbet's errors track the component's at r=0.99, so on two GWs a
    # joint fit is ill-conditioned (GW8 alone: component pushed to the
    # floor in 89% of player bootstraps). If the window is short, the one
    # with the least history sits out until it has caught up.
    CHALLENGERS = ('ml', 'plbet')
    ML_BLEND_WINDOW = 3
    ML_MIN_SCORED_GWS = 2
    ML_WEIGHT_CAP = 0.8

    def _blend_weights(self, challengers) -> Dict[str, float]:
        """{member: weight} summing to 1; 'component' always present,
        challengers only once they have earned weight."""
        challengers = list(challengers)
        if not challengers:
            return {'component': 1.0}
        try:
            rows = self.db.execute_query(
                "SELECT gameweek, model FROM model_scores "
                "WHERE model IN ({})".format(
                    ', '.join('?' * (len(challengers) + 1))),
                ('component', *challengers))
        except Exception:
            return {'component': 1.0}   # no scoring run yet
        scored: Dict[int, set] = {}
        for r in rows:
            scored.setdefault(r['gameweek'], set()).add(r['model'])
        try:
            shadowed = {(r['gameweek'], r['model']) for r in
                        self.db.execute_query(
                            "SELECT DISTINCT gameweek, model "
                            "FROM prediction_shadow")}
        except Exception:
            return {'component': 1.0}
        # only the latest ML_BLEND_WINDOW component-scored GWs count: a
        # challenger that drops out (plbet's feed during the Nov 2026
        # Understat outage) re-earns its weight on fresh GWs instead of
        # coming back fitted on the old ones, which would also push the
        # other challengers' window back with it
        recent = set(sorted((g for g, ms in scored.items()
                             if 'component' in ms
                             and (g, 'component') in shadowed),
                            reverse=True)[:self.ML_BLEND_WINDOW])
        history = {m: {g for g in recent
                       if m in scored[g] and (g, m) in shadowed}
                   for m in challengers}
        active = [m for m in challengers
                  if len(history[m]) >= self.ML_MIN_SCORED_GWS]
        window: List[int] = []
        while active:
            shared = set.intersection(*(history[m] for m in active))
            window = sorted(shared, reverse=True)[:self.ML_BLEND_WINDOW]
            need = (self.ML_MIN_SCORED_GWS if len(active) == 1
                    else self.ML_BLEND_WINDOW)
            if len(window) >= need:
                break
            # least history sits out; on a tie, the later in CHALLENGERS
            active.remove(min(reversed(active),
                              key=lambda m: len(history[m])))
        if not active:
            return {'component': 1.0}

        # residual form: actual - component = sum_k w_k (member_k - component)
        y: List[float] = []
        X: List[List[float]] = []
        try:
            for g in window:
                by_model, actual = load_gameweek(self.db, g)
                comp = by_model.get('component', {})
                for pid in decision_universe(by_model):
                    c = comp.get(pid, 0.0)
                    y.append(actual.get(pid, 0) - c)
                    X.append([by_model.get(m, {}).get(pid, 0.0) - c
                              for m in active])
        except Exception as e:
            logger.warning(f"DecisionSynthesis: blend fit failed ({e}); "
                           "component only")
            return {'component': 1.0}
        if not y:
            return {'component': 1.0}
        fit = self._stack_weights(y, X, self.ML_WEIGHT_CAP)
        w = {m: round(v, 3) for m, v in zip(active, fit)}
        # rounding each weight can carry the total past the cap
        excess = round(sum(w.values()) - self.ML_WEIGHT_CAP, 3)
        if excess > 0:
            top = max(w, key=w.get)
            w[top] = round(w[top] - excess, 3)
        return {'component': round(1.0 - sum(w.values()), 3), **w}

    @staticmethod
    def _stack_weights(y: List[float], X: List[List[float]],
                       cap: float) -> List[float]:
        """argmin ||y - Xw||^2 subject to w >= 0 and sum(w) <= cap.

        A convex QP whose optimum is the least-squares solution on one
        face of the feasible region, so with a handful of members every
        face is tried: each subset of free weights, with the cap either
        slack or binding. Singular faces (a member identical to the
        component over the window) are skipped.
        """
        import itertools
        import numpy as np
        Xa, ya = np.asarray(X, dtype=float), np.asarray(y, dtype=float)
        k = Xa.shape[1]
        best, best_sse = np.zeros(k), float(ya @ ya)
        for size in range(1, k + 1):
            for subset in itertools.combinations(range(k), size):
                Xs = Xa[:, subset]
                A, b = Xs.T @ Xs, Xs.T @ ya
                candidates = []
                try:
                    candidates.append(np.linalg.solve(A, b))
                except np.linalg.LinAlgError:
                    pass
                # cap binding: KKT system with sum(w_S) = cap
                kkt = np.zeros((size + 1, size + 1))
                kkt[:size, :size], kkt[:size, size], kkt[size, :size] = A, 1, 1
                try:
                    candidates.append(np.linalg.solve(
                        kkt, np.append(b, cap))[:size])
                except np.linalg.LinAlgError:
                    pass
                for ws in candidates:
                    if (ws < -1e-12).any() or ws.sum() > cap + 1e-12:
                        continue
                    full = np.zeros(k)
                    full[list(subset)] = np.clip(ws, 0.0, None)
                    r = ya - Xa @ full
                    sse = float(r @ r)
                    if sse < best_sse - 1e-12:
                        best, best_sse = full, sse
        return [float(v) for v in best]

    def _ml_blend_weight(self) -> float:
        return self._blend_weights(['ml']).get('ml', 0.0)

    def _season_has_history(self) -> bool:
        rows = self.db.execute_query(
            "SELECT COUNT(DISTINCT gameweek) AS n FROM player_gameweek_history")
        return rows[0]['n'] > 0

    def _store_shadow(self, gameweek: int, members: Dict[str, Dict[int, float]]):
        """Persist each member's predictions for post-GW scoring. Only
        BEFORE the gameweek's deadline — a prediction written after it
        (daily jobs re-predicting a live GW) would score with hindsight.
        Re-predicting replaces the GW's whole snapshot — including members
        absent from this pass — so exactly the last pre-deadline pass is
        what gets scored (a member that dropped out must not be scored on
        predictions the deployed blend never used)."""
        try:
            dl = self.db.execute_query(
                "SELECT deadline_time FROM gameweeks WHERE id = ?", (gameweek,))
            if dl and dl[0]['deadline_time']:
                from datetime import timezone
                deadline = datetime.fromisoformat(
                    dl[0]['deadline_time'].replace('Z', '+00:00'))
                if datetime.now(timezone.utc) >= deadline:
                    return
            self.db.execute_update("""
                CREATE TABLE IF NOT EXISTS prediction_shadow (
                    gameweek INTEGER NOT NULL,
                    player_id INTEGER NOT NULL,
                    model TEXT NOT NULL,
                    xp REAL NOT NULL,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (gameweek, player_id, model)
                )""")
            with self.db.get_connection() as conn:
                conn.execute("DELETE FROM prediction_shadow WHERE gameweek = ?",
                             (gameweek,))
                conn.executemany(
                    "INSERT INTO prediction_shadow "
                    "(gameweek, player_id, model, xp) VALUES (?, ?, ?, ?)",
                    [(gameweek, pid, model, float(xp))
                     for model, preds in members.items()
                     for pid, xp in preds.items()])
                conn.commit()
        except Exception as e:
            logger.warning(f"DecisionSynthesis: shadow store failed: {e}")

    def _apply_play_probability(self, predictions: Dict[int, float],
                                gameweek: int) -> Dict[int, float]:
        """xP' = P(plays) x xP, with P(plays) from recent minutes."""
        try:
            return {
                pid: xp * self.play_probability.prob(pid, gameweek)
                for pid, xp in predictions.items()
            }
        except Exception as e:
            logger.warning(f"DecisionSynthesis: play-probability failed: {e}")
            return predictions

    def _apply_dgw_multiplier(self, predictions: Dict[int, float], gameweek: int) -> Dict[int, float]:
        """
        Multiply each player's per-fixture xP by their team's fixture
        count for the target gameweek. Players whose teams have no
        fixture get xP = 0; SGW players unchanged; DGW players doubled.

        Returns a new dict, doesn't mutate the input.
        """
        # Count fixtures per team for the gameweek
        rows = self.db.execute_query(
            "SELECT team_h AS team_id FROM fixtures WHERE event = ? "
            "UNION ALL "
            "SELECT team_a AS team_id FROM fixtures WHERE event = ?",
            (gameweek, gameweek),
        )
        from collections import Counter
        fixture_count: Dict[int, int] = Counter(r['team_id'] for r in rows)

        # Map player_id -> team_id once
        player_ids = list(predictions.keys())
        if not player_ids:
            return predictions
        placeholders = ','.join('?' * len(player_ids))
        team_rows = self.db.execute_query(
            f"SELECT id, team_id FROM players WHERE id IN ({placeholders})",
            tuple(player_ids),
        )
        player_team = {r['id']: r['team_id'] for r in team_rows}

        adjusted: Dict[int, float] = {}
        dgw_players = 0
        blank_players = 0
        for pid, xp in predictions.items():
            team_id = player_team.get(pid)
            if team_id is None:
                adjusted[pid] = xp  # unknown team — leave alone
                continue
            count = fixture_count.get(team_id, 0)
            adjusted[pid] = xp * count
            if count == 2:
                dgw_players += 1
            elif count == 0:
                blank_players += 1

        if dgw_players or blank_players:
            logger.info(
                f"DecisionSynthesis: DGW multiplier applied for GW{gameweek} — "
                f"{dgw_players} DGW players doubled, {blank_players} blanking players zeroed"
            )

        return adjusted

    def _cold_start_predictions(self, gameweek: int) -> Dict[int, float]:
        """
        GW1-of-a-fresh-season predictions, before any current-season data
        exists.

        Per player:
          - with last-season PL history (joined via the stable players.code
            into historical_gameweek_data): season points / 38, which bakes
            in minutes share and availability, blended 70/30 with the price
            prior below;
          - without history (promoted-team players, new signings): a price
            prior fitted per position on the players who DO have history —
            FPL's new-season prices encode expected returns — shrunk by 0.85
            for being unproven;
          - scaled by chance_of_playing_next_round when FPL flags a doubt,
            and by a mild GW fixture-difficulty factor.
        """
        latest = self.db.execute_query(
            "SELECT MAX(season_id) AS s FROM historical_gameweek_data")
        season = latest[0]['s'] if latest else None
        hist = {}
        if season:
            for r in self.db.execute_query(
                "SELECT player_code, SUM(total_points) AS pts "
                "FROM historical_gameweek_data WHERE season_id = ? "
                "GROUP BY player_code", (season,)
            ):
                hist[r['player_code']] = (r['pts'] or 0) / 38.0

        players = self.db.execute_query("""
            SELECT id, code, element_type, team_id, now_cost, status,
                   chance_of_playing_next_round
            FROM players WHERE status != 'u'
        """)

        # Fit xP ~ price per position on players with history, so the
        # prior for history-less players is calibrated to this season's
        # price scale rather than hand-tuned constants.
        by_type: Dict[int, List] = {1: [], 2: [], 3: [], 4: []}
        for p in players:
            h = hist.get(p['code'])
            if h is not None and h > 0:
                by_type[p['element_type']].append((p['now_cost'] / 10.0, h))
        price_fit = {}
        for et, pairs in by_type.items():
            if len(pairs) >= 10:
                import numpy as np
                xs = np.array([a for a, _ in pairs])
                ys = np.array([b for _, b in pairs])
                slope, intercept = np.polyfit(xs, ys, 1)
                price_fit[et] = (float(slope), float(intercept))
            else:
                price_fit[et] = (0.6, -0.5)  # crude fallback

        # Mild fixture-difficulty factor for the target GW
        diff_factor = {1: 1.1, 2: 1.1, 3: 1.0, 4: 0.92, 5: 0.85}
        team_diff = {}
        for f in self.db.execute_query(
            "SELECT team_h, team_a, team_h_difficulty, team_a_difficulty "
            "FROM fixtures WHERE event = ?", (gameweek,)
        ):
            team_diff[f['team_h']] = f['team_h_difficulty']
            team_diff[f['team_a']] = f['team_a_difficulty']

        predictions = {}
        n_hist = 0
        for p in players:
            price = p['now_cost'] / 10.0
            slope, intercept = price_fit[p['element_type']]
            prior = max(0.5, slope * price + intercept)
            h = hist.get(p['code'])
            if h is not None and h > 0:
                xp = 0.7 * h + 0.3 * prior
                n_hist += 1
            else:
                xp = 0.85 * prior
            chance = p['chance_of_playing_next_round']
            if chance is not None and p['status'] in ('i', 'd', 's', 'n'):
                xp *= max(0, min(100, chance)) / 100.0
            xp *= diff_factor.get(team_diff.get(p['team_id']), 1.0)
            predictions[p['id']] = round(max(0.0, xp), 3)

        logger.info(
            f"DecisionSynthesis: cold-start predictions for GW{gameweek} — "
            f"{len(predictions)} players ({n_hist} with {season} history, "
            f"{len(predictions) - n_hist} on price prior)"
        )
        return predictions

    def _fallback_predictions(self, gameweek: int) -> Dict[int, float]:
        """
        Fallback predictions using simple form + fixture difficulty.
        Used when ML models aren't available.
        """
        logger.info("DecisionSynthesis: Using fallback predictions")
        print(f"📊 Fallback Predictions: Using form-based predictions for all players")

        players = self.db.execute_query("""
            SELECT p.id, p.element_type, p.form,
                   p.points_per_game, p.ict_index
            FROM players p
            WHERE p.status != 'u'
        """)

        predictions = {}
        for player in players:
            # Simple heuristic: form * 1.5 + points_per_game * 0.5
            form = float(player.get('form', 0) or 0)
            ppg = float(player.get('points_per_game', 0) or 0)

            xp = (form * 1.5 + ppg * 0.5) / 2.0
            predictions[player['id']] = max(0.0, xp)

        return predictions

    def _simple_prediction(self, player_id: int) -> float:
        """Simple form-based prediction for a single player."""
        player = self.db.execute_query("""
            SELECT form, points_per_game FROM players WHERE id = ?
        """, (player_id,))

        if player:
            form = float(player[0].get('form', 0) or 0)
            ppg = float(player[0].get('points_per_game', 0) or 0)
            return (form * 1.5 + ppg * 0.5) / 2.0

        return 2.0

    def _get_form_sequence_dicts(self, player_id: int, gameweek: int, seq_len: int = 6) -> List[Dict]:
        """
        Get recent gameweek stats for transformer model.

        Args:
            player_id: Player ID
            gameweek: Target gameweek (get history before this)
            seq_len: Number of gameweeks of history

        Returns:
            List of dicts with GW stats (most recent last)
        """
        try:
            # First get player_code for cross-season lookup
            player = self.db.execute_query("""
                SELECT code FROM players WHERE id = ?
            """, (player_id,))

            if not player:
                return []

            player_code = player[0]['code']

            # Get recent GW history from player_gameweek_history (current season)
            # and historical_gameweek_data (past seasons)
            rows = self.db.execute_query("""
                SELECT minutes, goals_scored, assists, clean_sheets,
                       goals_conceded, saves, bonus, bps,
                       influence, creativity, threat, ict_index,
                       expected_goals, expected_assists,
                       expected_goal_involvements, expected_goals_conceded,
                       yellow_cards, red_cards, own_goals, penalties_missed
                FROM player_gameweek_history
                WHERE player_id = ? AND gameweek < ?
                ORDER BY gameweek DESC
                LIMIT ?
            """, (player_id, gameweek, seq_len))

            if not rows:
                # Try historical data
                rows = self.db.execute_query("""
                    SELECT minutes, goals_scored, assists, clean_sheets,
                           goals_conceded, saves, bonus, bps,
                           influence, creativity, threat, ict_index,
                           expected_goals, expected_assists,
                           expected_goal_involvements, expected_goals_conceded,
                           yellow_cards, red_cards, own_goals, penalties_missed
                    FROM historical_gameweek_data
                    WHERE player_code = ?
                    ORDER BY season_id DESC, gameweek DESC
                    LIMIT ?
                """, (player_code, seq_len))

            if not rows:
                return []

            # Reverse to get chronological order (oldest first)
            return list(reversed([dict(row) for row in rows]))

        except Exception as e:
            logger.warning(f"Failed to get form sequence for player {player_id}: {e}")
            return []

    def _store_predictions(self, predictions: Dict[int, float], gameweek: int):
        """Store ML predictions to database (single batched write —
        one connection per row took >2 minutes per gameweek)."""
        # The GW's snapshot is REPLACED, not upserted: per-row upserts left
        # every player who dropped out of the prediction query (left the
        # league, status 'u') holding his last prediction — 61 departed
        # players still carried GW6+ xP up to 4.4 in Sep 2026, visible to
        # TC market-max and wildcard builds.
        try:
            with self.db.get_connection() as conn:
                conn.execute("DELETE FROM player_predictions WHERE gameweek = ?",
                             (gameweek,))
                conn.executemany("""
                    INSERT INTO player_predictions
                    (player_id, gameweek, predicted_points, model_version)
                    VALUES (?, ?, ?, 'synthesis_v1')
                """, [(pid, gameweek, xp) for pid, xp in predictions.items()])
                conn.commit()
            logger.info(f"DecisionSynthesis: Stored {len(predictions)} predictions to database")
        except Exception as e:
            logger.warning(f"DecisionSynthesis: Failed to store predictions: {e}")

    def gather_intelligence(self, gameweek: int) -> Dict:
        """
        Gather all intelligence from various services.

        Returns:
            Dict with all intelligence data
        """
        logger.info(f"DecisionSynthesis: Gathering intelligence for GW{gameweek}")

        intelligence = {
            'gameweek': gameweek,
            'timestamp': datetime.now().isoformat(),
            'league': None,
            'global_template': None,
            'fixtures': None,
            'chips': None
        }

        # League intelligence
        if self.config.get('league_id') and self.config.get('team_id'):
            try:
                intelligence['league'] = self._gather_league_intel(gameweek)
            except Exception as e:
                logger.warning(f"DecisionSynthesis: League intel failed: {e}")

        # Global template (from database if available)
        try:
            intelligence['global_template'] = self._gather_global_template(gameweek)
        except Exception as e:
            logger.warning(f"DecisionSynthesis: Global template failed: {e}")

        # Fixture analysis
        try:
            intelligence['fixtures'] = self._gather_fixture_intel(gameweek)
        except Exception as e:
            logger.warning(f"DecisionSynthesis: Fixture intel failed: {e}")

        # Chip strategy
        if self.config.get('team_id') and self.config.get('league_id'):
            try:
                intelligence['chips'] = self._gather_chip_intel(gameweek)
            except Exception as e:
                logger.warning(f"DecisionSynthesis: Chip intel failed: {e}")

        self.intelligence_cache = intelligence
        logger.info("DecisionSynthesis: Intelligence gathering complete")

        return intelligence

    def _gather_league_intel(self, gameweek: int) -> Dict:
        """Gather league competitive intelligence."""
        league_id = self.config['league_id']
        team_id = self.config['team_id']

        # Get standings
        standings = self.league_intel.db.execute_query("""
            SELECT entry_id, rank, total_points, event_points
            FROM league_standings_history
            WHERE league_id = ? AND gameweek = ?
            ORDER BY rank
        """, (league_id, gameweek))

        if not standings:
            return None

        # Find Ron's position
        ron_standing = next((s for s in standings if s['entry_id'] == team_id), None)
        leader = standings[0]

        if ron_standing:
            gap = ron_standing['total_points'] - leader['total_points']
            position = "leading" if gap >= 0 else "chasing"

            return {
                'rank': ron_standing['rank'],
                'total_points': ron_standing['total_points'],
                'gap_to_leader': gap,
                'position': position,
                'league_size': len(standings)
            }

        # Ron not in standings yet (new team)
        return {
            'rank': None,
            'total_points': 0,
            'gap_to_leader': -leader['total_points'],
            'position': 'chasing',
            'league_size': len(standings)
        }

    def _gather_global_template(self, gameweek: int) -> Dict:
        """
        Gather global elite template info.
        This would ideally come from recent track_global_rankings run.
        For now, we'll use a simplified version.
        """
        # Check if we have recent global rankings data
        # (In production, this would query a global_rankings table)

        # For now, return placeholder that indicates we should cover high ownership
        return {
            'template_threshold': 70.0,  # Consider 70%+ owned as "template"
            'differential_threshold': 30.0,  # <30% owned = differential
            'note': 'Use player ownership % from players table'
        }

    def _gather_fixture_intel(self, gameweek: int) -> Dict:
        """Gather fixture difficulty and swing analysis."""
        # Note: analyze_fixture_difficulty works per team, not range
        # For now, just return fixture swing analysis
        try:
            fixture_swings = self.fixture_optimizer.find_fixture_swings()
        except Exception as e:
            logger.warning(f"DecisionSynthesis: Fixture swings failed: {e}")
            fixture_swings = []

        return {
            'fixture_swings': fixture_swings,
            'focus_gw': gameweek
        }

    def _gather_chip_intel(self, gameweek: int) -> Dict:
        """Gather chip timing recommendations."""
        team_id = self.config['team_id']
        league_id = self.config['league_id']

        # Get chip recommendations
        recommendations = self.chip_analyzer.recommend_chip_timing(
            ron_entry_id=team_id,
            league_id=league_id,
            current_gw=gameweek,
            horizon=6
        )

        return recommendations

    def synthesize_recommendations(self, gameweek: int) -> Dict:
        """
        Main synthesis method: combines ML + intelligence → recommendations.

        Results are memoized within the process: the first call for a
        given gameweek does the full work (~9 min with ML inference);
        subsequent calls for the same gameweek return the cached dict
        immediately. Use `invalidate_cache()` to force a recompute after
        new data lands.

        Args:
            gameweek: Target gameweek

        Returns:
            Dict with comprehensive recommendations
        """
        if self._cached_recs_gw == gameweek and self._cached_recs is not None:
            logger.info(
                f"DecisionSynthesis: Using cached recommendations for GW{gameweek}"
            )
            return self._cached_recs

        logger.info(f"DecisionSynthesis: Synthesizing recommendations for GW{gameweek}")

        self.current_gw = gameweek

        # Step 1: Run ML predictions (itself DB-cached when fresh)
        self.ml_predictions = self.run_ml_predictions(gameweek)

        # Step 2: Gather intelligence
        intelligence = self.gather_intelligence(gameweek)

        # Step 3: Generate recommendations
        recommendations = {
            'gameweek': gameweek,
            'generated_at': datetime.now().isoformat(),
            'strategy': self._determine_strategy(intelligence),
            'top_players': self._rank_players_by_value(gameweek, intelligence, top_n=999),  # Return all ranked players
            'captain_recommendation': self._recommend_captain(gameweek, intelligence),
            'chip_recommendation': intelligence.get('chips', {}),
            'transfer_targets': self._identify_transfer_targets(gameweek, intelligence),
            'risks_to_cover': self._identify_template_risks(gameweek, intelligence)
        }

        logger.info("DecisionSynthesis: Recommendations complete")

        self._cached_recs_gw = gameweek
        self._cached_recs = recommendations
        return recommendations

    def invalidate_cache(self) -> None:
        """Clear cached recommendations (call after new data is collected)."""
        self._cached_recs_gw = None
        self._cached_recs = None
        self.ml_predictions = {}
        self.intelligence_cache = {}
        logger.info("DecisionSynthesis: Cache invalidated")

    def _load_cached_predictions(self, gameweek: int) -> Optional[Dict[int, float]]:
        """
        Return cached predictions from player_predictions if rows exist
        and the newest row is within the TTL. Returns None otherwise.
        """
        try:
            stats = self.db.execute_query(
                "SELECT COUNT(*) AS row_count, MAX(created_at) AS newest "
                "FROM player_predictions WHERE gameweek = ?",
                (gameweek,)
            )
        except Exception as exc:
            logger.warning(
                f"DecisionSynthesis: cached predictions freshness check failed: {exc}"
            )
            return None

        if not stats or not stats[0]['row_count']:
            return None

        newest_str = stats[0]['newest']
        if not newest_str:
            return None

        # SQLite stores created_at as 'YYYY-MM-DD HH:MM:SS' (local time).
        # Treat both newest and now as naive local times for the delta.
        try:
            newest = datetime.fromisoformat(str(newest_str).replace(' ', 'T'))
        except ValueError:
            logger.warning(
                f"DecisionSynthesis: unparseable created_at '{newest_str}', "
                "skipping DB cache"
            )
            return None

        from datetime import timedelta
        age = datetime.now() - newest
        if age >= timedelta(hours=self._predictions_cache_ttl_hours):
            logger.info(
                f"DecisionSynthesis: player_predictions for GW{gameweek} "
                f"are {age.total_seconds()/3600:.1f}h old, re-running ML"
            )
            return None

        # Load the predictions
        rows = self.db.execute_query(
            "SELECT player_id, predicted_points FROM player_predictions "
            "WHERE gameweek = ?",
            (gameweek,)
        )
        return {r['player_id']: float(r['predicted_points'] or 0.0) for r in rows}

    def _determine_strategy(self, intelligence: Dict) -> Dict:
        """Determine overall strategy based on competitive position."""
        league = intelligence.get('league')

        if not league:
            return {
                'risk_level': 'MODERATE',
                'approach': 'balanced',
                'reasoning': 'No league data - play balanced strategy'
            }

        gap = league.get('gap_to_leader', 0)
        position = league.get('position', 'chasing')

        if position == 'leading':
            return {
                'risk_level': 'LOW',
                'approach': 'defensive',
                'reasoning': f"Leading by {abs(gap)}pts - cover template, avoid risks"
            }

        elif abs(gap) > 200:
            return {
                'risk_level': 'BOLD',
                'approach': 'aggressive_differentials',
                'reasoning': f"Chasing {abs(gap)}pts - need differentials with high upside"
            }

        elif abs(gap) > 50:
            return {
                'risk_level': 'MODERATE-HIGH',
                'approach': 'balanced_differentials',
                'reasoning': f"Chasing {abs(gap)}pts - mix template + differentials"
            }

        else:
            return {
                'risk_level': 'MODERATE',
                'approach': 'balanced',
                'reasoning': f"Close race ({abs(gap)}pts) - balanced approach"
            }

    def _rank_players_by_value(self, gameweek: int, intelligence: Dict, top_n: int = 50) -> List[Dict]:
        """
        Rank all players by value considering ML + context.

        Value = ML expected points + fixture bonus + ownership context
        """
        players = self.db.execute_query("""
            SELECT id, web_name, element_type, team_id, now_cost,
                   selected_by_percent, form
            FROM players
            WHERE status != 'u'
        """)

        ranked = []

        for player in players:
            player_id = player['id']

            # ML prediction
            xp = self.ml_predictions.get(player_id, 2.0)

            # Price (for value calculation)
            price = player['now_cost'] / 10.0

            # Ownership
            ownership = float(player.get('selected_by_percent', 0) or 0)

            # Value score = xP / price (points per million)
            value_score = xp / price if price > 0 else 0

            # Ownership context
            is_template = ownership > 70.0
            is_differential = ownership < 30.0

            ranked.append({
                'player_id': player_id,
                'name': player['web_name'],
                'position': player['element_type'],
                'price': price,
                'xp': round(xp, 2),
                'ownership': ownership,
                'value_score': round(value_score, 3),
                'is_template': is_template,
                'is_differential': is_differential
            })

        # Sort by value score
        ranked.sort(key=lambda x: x['value_score'], reverse=True)

        return ranked[:top_n]

    def _recommend_captain(self, gameweek: int, intelligence: Dict) -> Dict:
        """Recommend captain based on ML + ownership + strategy."""
        strategy = self._determine_strategy(intelligence)

        # Get top predicted players
        top_players = sorted(
            [
                {'id': pid, 'xp': xp}
                for pid, xp in self.ml_predictions.items()
            ],
            key=lambda x: x['xp'],
            reverse=True
        )[:10]

        # Get player details
        recommendations = []
        for p in top_players:
            player = self.db.execute_query("""
                SELECT web_name, selected_by_percent, now_cost
                FROM players WHERE id = ?
            """, (p['id'],))

            if player:
                ownership = float(player[0].get('selected_by_percent', 0) or 0)
                recommendations.append({
                    'player_id': p['id'],
                    'name': player[0]['web_name'],
                    'xp': round(p['xp'], 2),
                    'ownership': ownership,
                    'safety': 'safe' if ownership > 50 else 'differential'
                })

        # Choose based on strategy
        if strategy['risk_level'] in ['LOW', 'MODERATE']:
            # Pick safe captain (high ownership)
            safe_picks = [r for r in recommendations if r['ownership'] > 50]
            primary = safe_picks[0] if safe_picks else recommendations[0]
            differential = [r for r in recommendations if r['ownership'] < 30]

            return {
                'primary': primary,
                'differential_option': differential[0] if differential else None,
                'recommendation': 'primary',
                'reasoning': f"{strategy['risk_level']} strategy - play it safe"
            }

        else:  # BOLD, MODERATE-HIGH
            # Consider differential
            differential = [r for r in recommendations if r['ownership'] < 30]
            safe = [r for r in recommendations if r['ownership'] > 50]

            return {
                'primary': safe[0] if safe else recommendations[0],
                'differential_option': differential[0] if differential else None,
                'recommendation': 'differential' if differential and strategy['risk_level'] == 'BOLD' else 'primary',
                'reasoning': f"{strategy['risk_level']} strategy - {'consider differential' if differential else 'no good differential available'}"
            }

    def _identify_transfer_targets(self, gameweek: int, intelligence: Dict) -> Dict:
        """Identify good transfer targets based on fixtures + ML."""
        # This is a simplified version - full implementation would analyze
        # fixture swings, price changes, form trends, etc.

        return {
            'targets_in': [],  # Would be populated with analysis
            'targets_out': [],
            'note': 'Full transfer analysis requires current team context'
        }

    def _identify_template_risks(self, gameweek: int, intelligence: Dict) -> List[Dict]:
        """Identify high-ownership players we might not have (template gaps)."""
        # Check for high ownership players
        template_players = self.db.execute_query("""
            SELECT id, web_name, selected_by_percent, now_cost
            FROM players
            WHERE CAST(selected_by_percent AS FLOAT) > 70.0
            AND status != 'u'
            ORDER BY CAST(selected_by_percent AS FLOAT) DESC
            LIMIT 10
        """)

        risks = []
        for p in template_players or []:
            xp = self.ml_predictions.get(p['id'], 0)
            risks.append({
                'player_id': p['id'],
                'name': p['web_name'],
                'ownership': float(p['selected_by_percent']),
                'xp': round(xp, 2),
                'price': p['now_cost'] / 10.0,
                'risk_level': 'HIGH' if xp > 6.0 else 'MODERATE'
            })

        return risks
