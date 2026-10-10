"""
Base class for Ron Clanker's agents.

Agents are plain objects called directly by the pipeline scripts. The
Redis event bus they once subscribed to was removed in October 2026
(ron_clanker-1l0d): no listener process ever ran, nothing read the
event history, and an unreachable Redis was able to fail team
selection.
"""

import logging

logger = logging.getLogger(__name__)


class BaseAgent:
    """Common identity for agents (name used in logs and decision rows)."""

    def __init__(self, agent_name: str):
        self.agent_name = agent_name

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}(name='{self.agent_name}')"
