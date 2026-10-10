"""
Ron Clanker's FPL Management System - agents.

The live pipeline uses RonManager (decisions), ScoutAgent (daily intel)
and DataCollector (FPL API sync). Imports stay lazy: importing one agent
must not drag in the others.
"""
