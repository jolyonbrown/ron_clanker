-- Migration: drop tables whose only writer was removed (zdl-3, Oct 2026)
--
-- chips_used and agent_performance were written only by
-- agents/learning_agent.py, which was never instantiated and was deleted
-- with the event bus (zdl-1/2). Both were empty all of 2025-26 and
-- 2026-27. Chips played: FPL API (entry history) is the truth; chip
-- decisions + reasoning live in decisions (decision_type='chip_usage').
--
-- Run with: sqlite3 data/ron_clanker.db < data/migrations/0002_drop_unwritten_tables_2026_27.sql

BEGIN TRANSACTION;
DROP TABLE IF EXISTS chips_used;
DROP TABLE IF EXISTS agent_performance;
COMMIT;
