"""Meant to be called by Windows Task Scheduler at 07:00 / 08:00 / 13:00.
Runs discover + download + transcribe + extract for whatever is new since last run.
"""
from .pipeline import run_once

if __name__ == "__main__":
    run_once()
