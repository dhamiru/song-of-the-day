#!/usr/bin/env python3
"""
Backfill: for each day in a range, picks the day's most played ListenBrainz track
(UK time), applying the same 14-day cooldown as the daily job, and adds the
picks to the Spotify playlist in date order. Also writes them to history.json
so the daily job continues with the right cooldowns.

Uses the functions in song_of_the_day.py, so keep both files in the same folder.

The playlist should be EMPTY before a real run, otherwise songs end up in it
twice. The script refuses to run on a non-empty playlist unless told otherwise.

Environment variables (same secrets as the daily job):
    LISTENBRAINZ_USER
    SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET, SPOTIFY_REFRESH_TOKEN
    SPOTIFY_PLAYLIST_ID
Optional:
    BACKFILL_FROM       YYYY-MM-DD (default 2026-01-01)
    BACKFILL_TO         YYYY-MM-DD (default: yesterday, UK time)
    DRY_RUN             "true" to print everything but not add anything
    ALLOW_NON_EMPTY     "true" to run even if the playlist already has songs
"""

import json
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


def flag(name):
    return os.environ.get(name, "").strip().lower() == "true"


def load_export(path, start, end, start_ts, end_ts):
    """
    Listens from listens_export.json (made by export_listens.py), or None if the
    file is missing, unreadable, or doesn't cover the requested dates.
    """
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            ex = json.load(f)
        covers = ex["from"] <= start.isoformat() and end.isoformat() <= ex["to"]
        plays = [p for p in ex["plays"] if start_ts <= p["ts"] <= end_ts]
    except (OSError, ValueError, KeyError, TypeError):
        print("Couldn't read listens_export.json, so reading from ListenBrainz instead.\n")
        return None
    if not covers:
        print(
            f"listens_export.json covers {ex.get('from')} to {ex.get('to')}, which doesn't "
            f"include {start} to {end}, so reading from ListenBrainz instead.\n"
        )
        return None
    print(f"Using listens_export.json (exported {ex.get('exported_at')}) instead of ListenBrainz.\n")
    return plays


def describe_position(d, slots, local=False):
    """
    Where a song for date `d` belongs in the finished playlist (1 = top).

    `slots` is the playlist in date order: one dict per day that has a song, with
    "date", "label" and "local" (True if it's a local file to be added by hand).
    `local=True` means `d` already has its own slot (a local file from this run).
    Returns (position, text) and works for any date, with or without neighbours.
    """
    idx = sum(1 for s in slots if s["date"] < d)
    prev = slots[idx - 1] if idx > 0 else None
    nxt_i = idx + 1 if local else idx
    nxt = slots[nxt_i] if nxt_i < len(slots) else None

    def name(s):
        text = f'"{s["label"]}"'
        if s["local"]:
            text += " (local file)"
        if s["date"] == d and not local:
            text += " (this day's pick)"
        return text

    position = idx + 1
    if prev and nxt:
        text = f"after {name(prev)} (#{idx}), before {name(nxt)}"
    elif prev:
        text = f"at the end, after {name(prev)} (#{idx})"
    elif nxt:
        text = f"at the very top, before {name(nxt)}"
    else:
        text = "the playlist has no other songs from this run"
    return position, text


POSITION_NOTE = (
    "Positions are in the finished playlist (1 = top). Add the local files in date order, "
    "top to bottom, so the numbers stay right. If the playlist already had other songs "
    "before this run, add that many to every number."
)


def unique_song_lines(rows):
    """'Artist - Title' lines for the songs in rows, each song once, in order."""
    seen, lines = set(), []
    for _d, cand in rows:
        k = sotd.key_of(cand["artist"], cand["title"])
        if k not in seen:
            seen.add(k)
            lines.append(f"{cand['artist']} - {cand['title']}")
    return lines


def write_step_summary(manual, unmatched, missing, slots):
    """Show the lists on the workflow run's summary page (no-op outside GitHub)."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return

    def esc(text):
        return str(text).replace("|", "\\|")

    def table(rows, local=False):
        out = ["| Date | Song | Plays | Position | Where |", "|---|---|---|---|---|"]
        for d, cand in rows:
            pos, where = describe_position(d, slots, local=local)
            out.append(
                f"| {d} | {esc(cand['artist'])} - {esc(cand['title'])} | {cand['count']} "
                f"| {pos} | {esc(where)} |"
            )
        return out

    lines = ["## Local files to add by hand", ""]
    if manual:
        lines += [
            f"{len(manual)} day(s) where the winning song is one of your local files. "
            "Nothing was added to the playlist for these days.",
            "",
            POSITION_NOTE,
            "",
        ] + table(manual, local=True)
    else:
        lines.append("None.")
    lines += ["", "## Not on Spotify or in your local files list", ""]
    if unmatched:
        lines += [
            f"{len(unmatched)} song(s) were skipped. If any are local files, add them "
            "to local_files.txt (as `Artist - Title`) and run again. The positions show "
            "where each would go if you added it by hand instead.",
            "",
        ] + table(unmatched)
        lines += [
            "",
            "Paste-ready lines for local_files.txt (only the ones that really are local files):",
            "",
            "```",
        ] + unique_song_lines(unmatched) + ["```"]
    else:
        lines.append("None.")
    lines += ["", "## Days with no song", ""]
    if missing:
        lines += [
            "Nothing usable was found for these days. Where a song for each would go:",
            "",
            "| Date | Position | Where |",
            "|---|---|---|",
        ]
        for d in missing:
            pos, where = describe_position(d, slots)
            lines.append(f"| {d} | {pos} | {esc(where)} |")
    else:
        lines.append("None.")
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except OSError:
        pass


def main():
    start = date.fromisoformat(os.environ.get("BACKFILL_FROM", "").strip() or "2026-01-01")
    end_text = os.environ.get("BACKFILL_TO", "").strip()
    end = (
        date.fromisoformat(end_text)
        if end_text
        else datetime.now(sotd.TZ).date() - timedelta(days=1)
    )
    dry_run = flag("DRY_RUN")
    if start > end:
        sys.exit(f"Start date {start} is after end date {end}.")

    user = sotd.env("LISTENBRAINZ_USER")
    playlist_id = sotd.env("SPOTIFY_PLAYLIST_ID")
    state = {}

    # Safety check: a non-empty playlist means songs would be added twice.
    if not sotd.playlist_is_empty(get_headers(state), playlist_id):
        message = (
            "The playlist already has songs in it, so a backfill would add them twice.\n"
            "Remove all songs from the playlist first, or set ALLOW_NON_EMPTY to true."
        )
        if flag("ALLOW_NON_EMPTY"):
            print("Warning: playlist is not empty, continuing anyway.\n")
        elif dry_run:
            print(f"Warning: {message}\n(A real run would stop here.)\n")
        else:
            sys.exit(message)

    # Keep history outside the range; the range itself is rebuilt.
    history = sotd.load_history()
    new_history = {
        ds: e for ds, e in history.items() if not (start <= date.fromisoformat(ds) <= end)
    }
    last_chosen = sotd.last_chosen_before(new_history, start)

    # Phase 1: read the whole range from ListenBrainz in one pass (far fewer
    # requests than one per day), then split it into days.
    print(f"Phase 1: reading ListenBrainz for {start} to {end}\n")
    range_start_ts, _ = sotd.day_window(start)
    _, range_end_ts = sotd.day_window(end)
    export_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "listens_export.json")
    all_plays = load_export(export_path, start, end, range_start_ts, range_end_ts)
    if all_plays is None:
        all_plays = sotd.fetch_scrobbles(
            user, range_start_ts, range_end_ts, patient=True, progress=True
        )
    print(f"\nRead {len(all_plays)} listens in total.\n")
    days = []
    d = start
    while d <= end:
        start_ts, end_ts = sotd.day_window(d)
        plays = [p for p in all_plays if start_ts <= p["ts"] <= end_ts]
        if plays:
            days.append((d, sotd.rank_tracks(plays)))
        print(f"{d}  {len(plays)} listens")
        d += timedelta(days=1)
    if not days:
        print("\nNo scrobbles in that range.")
        return

    # Phase 2: choose each day's song in date order, applying the cooldown.
    # For each song: Spotify first, then your local files list, then the next song.
    print("\nPhase 2: choosing songs and matching them on Spotify\n")
    local = sotd.load_local_files()
    print()
    cache = {}
    day_misses = []  # songs tried and not found on Spotify, for the day being processed

    def find(cand):
        k = sotd.key_of(cand["artist"], cand["title"])
        if k not in cache:
            cache[k] = sotd.find_track(get_headers(state), cand["artist"], cand["title"])
            time.sleep(0.3)
        if cache[k] is None:
            day_misses.append(cand)
        return cache[k]

    to_add = []
    missing = []
    slots = []      # the finished playlist in date order (see describe_position)
    manual = []     # local files to add by hand: (date, song)
    unmatched = []  # skipped: not on Spotify and not in the local list: (date, song)
    forced_days = 0
    for d, ranked in days:
        day_misses.clear()
        cand, track, forced, skipped = sotd.choose_for_day(
            d, ranked, last_chosen, find, local=local
        )
        seen = set()
        for m in day_misses:
            k = sotd.key_of(m["artist"], m["title"])
            last = last_chosen.get(k)
            on_cooldown = last is not None and (d - last).days <= sotd.COOLDOWN_DAYS
            if m is cand or on_cooldown or k in seen:
                continue
            seen.add(k)
            unmatched.append((d, m))
        if not cand:
            missing.append(d)
            print(f"{d}  NOTHING USABLE")
            for note in skipped:
                print(f"            skipped: {note}")
            continue
        last_chosen[sotd.key_of(cand["artist"], cand["title"])] = d
        label = f"{cand['artist']} - {cand['title']} ({cand['count']} plays)"
        slots.append(
            {"date": d, "label": f"{cand['artist']} - {cand['title']}", "local": track is None}
        )
        if track is None:
            manual.append((d, cand))
            new_history[d.isoformat()] = {
                "artist": cand["artist"],
                "title": cand["title"],
                "uri": None,
                "manual": True,
            }
            print(f"{d}  {label}  LOCAL FILE: add by hand")
        else:
            to_add.append(track["uri"])
            new_history[d.isoformat()] = {
                "artist": cand["artist"],
                "title": cand["title"],
                "uri": track["uri"],
            }
            tag = "  (all on cooldown, reused oldest)" if forced else ""
            print(f"{d}  {label}{tag}")
        if forced:
            forced_days += 1
        for note in skipped:
            print(f"            skipped: {note}")

    print("\nSummary")
    print(f"  Days with scrobbles:                {len(days)}")
    print(f"  Will add to the playlist:           {len(to_add)} tracks")
    print(f"  Local files to add by hand:         {len(manual)}")
    print(f"  Days where everything was cooldown: {forced_days}")
    print(f"  Days with nothing usable:           {len(missing)}")

    print(f"\nLOCAL FILES TO ADD BY HAND ({len(manual)})")
    if not manual:
        print("  None.")
    else:
        print(f"  {POSITION_NOTE}")
    for d, cand in manual:
        pos, where = describe_position(d, slots, local=True)
        print(f"  {d}  {cand['artist']} - {cand['title']} ({cand['count']} plays)")
        print(f"              -> position {pos}: {where}")

    print(f"\nNOT ON SPOTIFY OR IN YOUR LOCAL FILES LIST ({len(unmatched)})")
    if unmatched:
        print("  If any of these are local files, add them to local_files.txt and run again.")
        print("  Positions below are where each would go if you added it by hand instead.")
    else:
        print("  None.")
    for d, cand in unmatched:
        pos, where = describe_position(d, slots)
        print(f"  {d}  {cand['artist']} - {cand['title']} ({cand['count']} plays)")
        print(f"              -> position {pos}: {where}")

    print(f"\nDAYS WITH NO SONG ({len(missing)})")
    if not missing:
        print("  None.")
    for d in missing:
        pos, where = describe_position(d, slots)
        print(f"  {d}  a song for this day would go at position {pos}: {where}")

    paste_lines = unique_song_lines(unmatched)
    if paste_lines:
        print("\n  Paste-ready lines for local_files.txt (only the ones that really are local files):")
        for line in paste_lines:
            print(f"    {line}")
    write_step_summary(manual, unmatched, missing, slots)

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

    sotd.save_history(new_history)
    print("\nDone. History saved.")


if __name__ == "__main__":
    main()
