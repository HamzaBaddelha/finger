"""Offline, deterministic schedule preview. Never calls Jisr or Redis."""
import json
from datetime import datetime

from agent.config import Settings
from agent.service import run


if __name__ == "__main__":
    settings = Settings(dry_run=True)
    for action, timestamp in [
        ("check_in", "2026-12-26T09:30:00+03:00"),
        ("check_out", "2026-12-26T18:00:00+03:00"),
        ("check_in", "2027-01-01T09:30:00+03:00"),
    ]:
        print(json.dumps(run(action, settings, now=datetime.fromisoformat(timestamp))))
