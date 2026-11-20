#!/usr/bin/env python3
"""
Backfill: adds each day's most played Last.fm track (UK time) to the Spotify
playlist for a range of past days, in date order. A song that wins on several
days is added once per day.

Uses the functions in song_of_the_day.py, so keep both files in the same folder.

Environment variables (same secrets as the daily job):
    LASTFM_API_KEY, LASTFM_USER
    SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET, SPOTIFY_REFRESH_TOKEN
    SPOTIFY_PLAYLIST_ID
Optional:
    BACKFILL_FROM   YYYY-MM-DD (default 2026-01-01)
    BACKFILL_TO     YYYY-MM-DD (default: yesterday, UK time)
    DRY_RUN         "true" to print everything but not add anything
"""

import os
import sys
import time
from datetime import date, datetime, timedelta

import song_of_the_day as sotd


def get_headers(state):
    """Spotify access tokens last an hour, so refresh every 45 minutes."""
    if "headers" not in state or time.time() - state["time"] > 45 * 60:
        state["headers"] = {"Authorization": f"Bearer {sotd.spotify_access_token()}"}
        state["time"] = time.time()
    return state["headers"]


def main():
    start = date.fromisoformat(os.environ.get("BACKFILL_FROM", "").strip() or "2026-01-01")
    end_text = os.environ.get("BACKFILL_TO", "").strip()
    end = (
        date.fromisoformat(end_text)
        if end_text
        else datetime.now(sotd.TZ).date() - timedelta(days=1)
    )
    dry_run = os.environ.get("DRY_RUN", "").strip().lower() == "true"
    if start > end:
        sys.exit(f"Start date {start} is after end date {end}.")

    api_key = sotd.env("LASTFM_API_KEY")
    user = sotd.env("LASTFM_USER")
    playlist_id = sotd.env("SPOTIFY_PLAYLIST_ID")

    # Phase 1: top track for each day, from Last.fm
    print(f"Phase 1: reading Last.fm for {start} to {end}\n")
    days = []
    d = start
    while d <= end:
        start_ts, end_ts = sotd.day_window(d)
        plays = sotd.fetch_scrobbles(api_key, user, start_ts, end_ts)
        if plays:
            top = sotd.pick_top(plays)
            days.append((d, top))
            print(f"{d}  {top['artist']} - {top['title']} ({top['count']} plays)")
        else:
            print(f"{d}  no scrobbles")
        time.sleep(0.25)  # be polite to the Last.fm API
        d += timedelta(days=1)

    print(f"\n{len(days)} days with scrobbles.")
    if not days:
        return

    # Phase 2: find each unique song on Spotify once
    state = {}
    cache = {}
    print("\nPhase 2: matching songs on Spotify\n")
    for _, top in days:
        key = (top["artist"].casefold(), top["title"].casefold())
        if key in cache:
            continue
        cache[key] = sotd.find_track(get_headers(state), top["artist"], top["title"])
        status = "ok" if cache[key] else "NOT FOUND"
        print(f"[{status}] {top['artist']} - {top['title']}")
        time.sleep(0.3)

    # Phase 3: build the list in date order (repeats are kept)
    to_add = []
    missing = []
    for d, top in days:
        key = (top["artist"].casefold(), top["title"].casefold())
        track = cache[key]
        if not track:
            missing.append(f"{d}  {top['artist']} - {top['title']}")
            continue
        to_add.append(track["uri"])

    print("\nSummary")
    print(f"  Will add:             {len(to_add)} tracks (repeats included)")
    print(f"  Not found on Spotify: {len(missing)} days")
    for line in missing:
        print(f"    {line}")

    if dry_run:
        print("\nDry run: nothing was added.")
        return

    for i in range(0, len(to_add), 100):
        batch = to_add[i : i + 100]
        sotd.check(
            sotd.request(
                "POST",
                f"{sotd.SPOTIFY_API}/playlists/{playlist_id}/items",
                headers=get_headers(state),
                json={"uris": batch},
            ),
            "Adding to playlist",
        )
        print(f"Added {len(batch)} tracks")
        time.sleep(1)
    print("\nDone.")


if __name__ == "__main__":
    main()
