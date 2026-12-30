#!/usr/bin/env python3
"""Decide whether the daily workflow should publish today's edition.

Target is 5:00 AM America/New_York. Delayed scheduled runs still publish,
but only once per Eastern calendar day. Manual runs always publish/rebuild.
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
ROOT = Path(__file__).resolve().parent.parent
STATE_PATH = ROOT / "data" / "state.json"


def load_last_date(path: Path) -> str | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return data.get("last_published_date")


def decide(
    *,
    event_name: str,
    now: datetime | None = None,
    last_published_date: str | None = None,
) -> tuple[bool, str]:
    now = now or datetime.now(NY)
    if now.tzinfo is None:
        now = now.replace(tzinfo=NY)
    else:
        now = now.astimezone(NY)
    today = now.strftime("%Y-%m-%d")

    if event_name == "workflow_dispatch":
        return True, "manual run"

    # Before 5 AM ET the early DST cron should wait.
    if now.hour < 5:
        return False, f"before 5 AM ET (hour={now.hour:02d})"

    if last_published_date == today:
        return False, f"edition already published for {today}"

    return True, f"publish {today} at {now.strftime('%-I:%M %p ET')}"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--event", default=os.environ.get("GITHUB_EVENT_NAME", "workflow_dispatch"))
    parser.add_argument("--state", default=str(STATE_PATH))
    args = parser.parse_args()
    last = load_last_date(Path(args.state))
    publish, reason = decide(event_name=args.event, last_published_date=last)
    print(reason)
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"publish={'true' if publish else 'false'}\n")
            fh.write(f"reason={reason}\n")
    else:
        print("publish=" + ("true" if publish else "false"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
