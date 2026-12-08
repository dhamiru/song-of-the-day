#!/usr/bin/env python3
"""
Download your ListenBrainz listens for a date range into listens_export.json.

Run this on YOUR OWN computer (ListenBrainz sometimes blocks GitHub's servers),
then commit and push the file. backfill.py uses it automatically instead of
contacting ListenBrainz. Delete the file afterwards.

Usage:
    python3 export_listens.py LISTENBRAINZ_USERNAME 2026-09-04 2026-12-07

Needs the `requests` package (pip3 install requests) and song_of_the_day.py
in the same folder. No passwords or tokens are needed.
"""

import json
import sys
from datetime import date, datetime, timezone

import song_of_the_day as sotd


def main():
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    user = sys.argv[1]
    first, last = date.fromisoformat(sys.argv[2]), date.fromisoformat(sys.argv[3])
    if first > last:
        sys.exit("The start date is after the end date.")

    start_ts, _ = sotd.day_window(first)
    _, end_ts = sotd.day_window(last)
    print(f"Reading listens for {user}, {first} to {last} (UK time)...")
    plays = sotd.fetch_scrobbles(user, start_ts, end_ts, patient=True, progress=True)

    out = {
        "user": user,
        "from": first.isoformat(),
        "to": last.isoformat(),
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "plays": plays,
    }
    with open("listens_export.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)
    print(f"\nSaved {len(plays)} listens to listens_export.json")


if __name__ == "__main__":
    main()
