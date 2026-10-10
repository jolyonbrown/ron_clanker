"""
Scout Agent - "The Scout"

Monitors external sources for intelligence: injury news, team news, rotation
risks, press conferences, etc.

The Scout's Responsibilities:
- Monitor websites (Premier Injuries, BBC Sport, etc.)
- Monitor YouTube transcripts (FPL content creators)
- Monitor email newsletters (LazyFPL, etc.)
- Classify intelligence (confirmed, rumored, speculation)
- Assign confidence scores (0-1)
- Match player names to FPL IDs
- Publish intelligence events for other agents

This gives Ron early competitive advantage on injuries, rotation, and team news.
"""

import logging
from typing import Dict, List, Any, Optional
from datetime import datetime
from dataclasses import dataclass
import re

from agents.base_agent import BaseAgent
from data.database import Database
from agents.data_collector import DataCollector

logger = logging.getLogger(__name__)


@dataclass
class IntelligenceItem:
    """A piece of intelligence gathered from external sources."""
    type: str  # "INJURY", "ROTATION", "SUSPENSION", "LINEUP_LEAK", "PRESS_CONFERENCE"
    player_id: Optional[int]  # FPL player ID (None if not matched yet)
    player_name: str
    details: str  # The intelligence text
    confidence: float  # 0-1 score
    severity: str  # "CRITICAL", "HIGH", "MEDIUM", "LOW"
    source: str  # Where this came from
    timestamp: datetime
    actionable: bool  # Should we act on this?
    raw_data: Optional[Dict] = None  # Original scraped data


class ScoutAgent(BaseAgent):
    """
    The Scout - Intelligence Gathering Agent

    Monitors external sources for team news, injuries, rotation risks.

    Sources (Phase 2):
    - RSS feeds: BBC Sport, Sky Sports (fastest, most reliable)
    - YouTube transcripts: FPL content creators (FPL Harry, etc.)
    - Website scraping: Premier Injuries, BBC Sport (backup)

    Future:
    - Email parsing: LazyFPL newsletters
    - Twitter alternatives: Nitter RSS, manual webhooks

    Intelligence Pipeline:
    1. Monitor sources (scheduled every 30 mins)
    2. Extract raw intelligence
    3. Classify and score confidence
    4. Match players to FPL IDs
    5. Publish high-confidence intelligence events
    6. Track source reliability over time (like Ellie)

    Subscribes to:
    - PRICE_CHECK: Trigger during daily monitoring
    - GAMEWEEK_PLANNING: Check for late team news

    Publishes:
    - INJURY_INTELLIGENCE: Player injury detected
    - ROTATION_RISK: Rotation warning
    - SUSPENSION_INTELLIGENCE: Suspension detected
    - LINEUP_LEAK: Early team news
    - PRESS_CONFERENCE_UPDATE: Manager quotes
    """

    def __init__(
        self,
        database: Database = None,
        data_collector: DataCollector = None
    ):
        """
        Initialize The Scout.

        Args:
            database: Optional database instance
            data_collector: Optional data collector for player matching
        """
        super().__init__(agent_name="scout")
        self.db = database or Database()
        self.data_collector = data_collector or DataCollector()

        # Components
        from intelligence.website_monitor import WebsiteMonitor
        from intelligence.rss_monitor import RSSMonitor
        from intelligence.youtube_monitor import YouTubeMonitor
        from intelligence.intelligence_classifier import IntelligenceClassifier

        self.website_monitor = WebsiteMonitor()
        self.rss_monitor = RSSMonitor()
        self.youtube_monitor = YouTubeMonitor()
        self.classifier = IntelligenceClassifier()  # Will be loaded with players on start

        # Player name cache for fuzzy matching
        self._player_cache: Dict[str, int] = {}

        logger.info("Scout (Intelligence Agent) initialized")

    async def gather_intelligence(self) -> List[Dict[str, Any]]:
        """
        Gather intelligence from all sources and return as list of dicts.

        This is the public method used by scripts for daily intelligence gathering.

        Returns:
            List of intelligence items as dictionaries
        """
        logger.info("Scout: Gathering intelligence from all sources")

        try:
            # Check RSS feeds (fastest and most reliable)
            rss_intel = await self.rss_monitor.check_all(max_age_hours=24)
            logger.info(f"Scout: Found {len(rss_intel)} items from RSS feeds")

            # Check website sources (with polite delays)
            async with self.website_monitor as monitor:
                website_intel = await monitor.check_all()
            logger.info(f"Scout: Found {len(website_intel)} items from websites")

            # Check YouTube videos (if any configured)
            youtube_intel = await self.youtube_monitor.check_all(max_age_hours=24)
            logger.info(f"Scout: Found {len(youtube_intel)} items from YouTube")

            # Combine all raw intelligence
            raw_intelligence = rss_intel + website_intel + youtube_intel

            # Convert raw intelligence to IntelligenceItems using classifier
            all_intelligence: List[Dict[str, Any]] = []

            for raw in raw_intelligence:
                # Classify intelligence (confidence, severity, player matching)
                classified = self.classifier.classify(
                    raw,
                    base_confidence=raw.get('base_reliability', 0.8)
                )

                # Build intelligence dict
                intel_dict = {
                    'type': raw['type'],
                    'player_id': classified.player_id,
                    'player_name': classified.matched_name or raw['player_name'],
                    'details': raw['details'],
                    'confidence': classified.confidence,
                    'severity': classified.severity,
                    'source': raw['source'],
                    'timestamp': raw['timestamp'],
                    'actionable': classified.actionable,
                }
                all_intelligence.append(intel_dict)

            logger.info(f"Scout: Processed {len(all_intelligence)} total intelligence items")
            return all_intelligence

        except Exception as e:
            logger.error(f"Scout: Error gathering intelligence: {e}")
            return []

    async def load_player_cache(self) -> None:
        """
        Load player names from database for fuzzy matching.

        Should be called on startup.
        """
        try:
            players = self.db.execute_query(
                "SELECT id, web_name, first_name, second_name FROM players"
            )

            for player in players:
                # Add all name variations to cache
                self._player_cache[player['web_name'].lower()] = player['id']

                full_name = f"{player['first_name']} {player['second_name']}".lower()
                self._player_cache[full_name] = player['id']

                # Just surname
                self._player_cache[player['second_name'].lower()] = player['id']

            # Update classifier with player cache
            from intelligence.intelligence_classifier import IntelligenceClassifier
            self.classifier = IntelligenceClassifier(self._player_cache)

            logger.info(f"Scout: Loaded {len(players)} players into cache and classifier")

        except Exception as e:
            logger.error(f"Scout: Error loading player cache: {e}")


def get_scout() -> ScoutAgent:
    """Get singleton Scout agent instance."""
    return ScoutAgent()
