#!/usr/bin/env python3
"""
Finds your most played track on Last.fm for a given day (UK time) and adds it
to a Spotify playlist.

Cooldown: a song that was chosen can't be chosen again for the next 14 days.
If the day's top song is on cooldown, the next most played song is tried, and
so on, so a day with scrobbles is never skipped. If every song played that day
is on cooldown, the one chosen longest ago is used.

Picks are remembered in history.json (the workflow commits it back to the repo).

Environment variables:
    LASTFM_API_KEY, LASTFM_USER
    SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET, SPOTIFY_REFRESH_TOKEN
    SPOTIFY_PLAYLIST_ID
Optional:
    TARGET_DATE   YYYY-MM-DD (default: yesterday, UK time)
    DRY_RUN       "true" to do everything except add the track
    HISTORY_FILE  path to the history file (default: history.json)
"""

import json
import os
import re
import sys
import time
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

import requests

TZ = ZoneInfo("Europe/London")
COOLDOWN_DAYS = 14
HISTORY_FILE = os.environ.get("HISTORY_FILE", "history.json")
LASTFM_URL = "https://ws.audioscrobbler.com/2.0/"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_API = "https://api.spotify.com/v1"


def env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        sys.exit(f"Missing required environment variable: {name}")
    return value


def request(method, url, **kwargs):
    """requests wrapper with simple retry on 429 / 5xx."""
    r = None
    for attempt in range(4):
        r = requests.request(method, url, timeout=30, **kwargs)
        if r.status_code == 429:
            wait = int(r.headers.get("Retry-After", "5"))
            if wait > 60:
                sys.exit(f"Rate limited for {wait}s. Try again later.")
            time.sleep(wait + 1)
            continue
        if r.status_code >= 500:
            time.sleep(2**attempt)
            continue
        return r
    return r


def check(r, what):
    if not r.ok:
        sys.exit(f"{what} failed ({r.status_code}): {r.text[:500]}")
    return r


# ---------- Last.fm ----------

def day_window(d):
    """Midnight-to-midnight UK time as Unix timestamps (inclusive start, inclusive end)."""
    start = datetime.combine(d, dtime.min, tzinfo=TZ)
    end = datetime.combine(d + timedelta(days=1), dtime.min, tzinfo=TZ)
    return int(start.timestamp()), int(end.timestamp()) - 1


def fetch_scrobbles(api_key, user, start_ts, end_ts):
    plays = []
    page = 1
    while True:
        r = request(
            "GET",
            LASTFM_URL,
            params={
                "method": "user.getrecenttracks",
                "user": user,
                "api_key": api_key,
                "from": start_ts,
                "to": end_ts,
                "limit": 200,
                "page": page,
                "format": "json",
            },
        )
        try:
            data = r.json()
        except ValueError:
            sys.exit(f"Last.fm returned something unexpected ({r.status_code}): {r.text[:300]}")
        if "error" in data:
            sys.exit(f"Last.fm error {data['error']}: {data.get('message')}")

        recent = data["recenttracks"]
        tracks = recent.get("track", [])
        if isinstance(tracks, dict):  # a single result comes back as an object
            tracks = [tracks]

        for t in tracks:
            if t.get("@attr", {}).get("nowplaying") == "true":
                continue  # currently playing, not scrobbled yet
            uts = t.get("date", {}).get("uts")
            if not uts:
                continue
            plays.append(
                {"artist": t["artist"]["#text"], "title": t["name"], "ts": int(uts)}
            )

        total_pages = int(recent.get("@attr", {}).get("totalPages", 1))
        if page >= total_pages:
            break
        page += 1
    return plays


def key_of(artist, title):
    return (artist.casefold(), title.casefold())


def rank_tracks(plays):
    """All tracks played, best first: most plays, ties broken by most recent scrobble."""
    stats = {}
    for p in plays:
        s = stats.setdefault(
            key_of(p["artist"], p["title"]),
            {"artist": p["artist"], "title": p["title"], "count": 0, "last": 0},
        )
        s["count"] += 1
        s["last"] = max(s["last"], p["ts"])
    return sorted(stats.values(), key=lambda s: (s["count"], s["last"]), reverse=True)


# ---------- history and cooldown ----------

def load_history():
    try:
        with open(HISTORY_FILE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_history(history):
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(dict(sorted(history.items())), f, indent=2, ensure_ascii=False)
        f.write("\n")


def last_chosen_before(history, d):
    """Map of track key -> the most recent date before d that it was chosen."""
    last = {}
    for ds, entry in history.items():
        chosen_on = date.fromisoformat(ds)
        if chosen_on < d:
            k = key_of(entry["artist"], entry["title"])
            if k not in last or chosen_on > last[k]:
                last[k] = chosen_on
    return last


def choose_for_day(d, ranked, last_chosen, find):
    """
    Walk the ranked list and take the first track that is off cooldown and exists
    on Spotify. `find(candidate)` returns a Spotify track or None.
    Returns (candidate, spotify_track, forced, skipped_notes); candidate is None
    if nothing could be matched on Spotify at all.
    """
    skipped = []
    for cand in ranked:
        last = last_chosen.get(key_of(cand["artist"], cand["title"]))
        label = f"{cand['artist']} - {cand['title']} ({cand['count']} plays)"
        if last is not None and (d - last).days <= COOLDOWN_DAYS:
            skipped.append(f"{label}: on cooldown, chosen on {last}")
            continue
        track = find(cand)
        if track:
            return cand, track, False, skipped
        skipped.append(f"{label}: not found on Spotify")

    # Everything is on cooldown (or missing from Spotify): reuse whichever was chosen longest ago.
    by_age = sorted(
        ranked, key=lambda c: last_chosen.get(key_of(c["artist"], c["title"]), date.min)
    )
    for cand in by_age:
        track = find(cand)
        if track:
            return cand, track, True, skipped
    return None, None, False, skipped


# ---------- Spotify ----------

def spotify_access_token():
    r = request(
        "POST",
        SPOTIFY_TOKEN_URL,
        data={
            "grant_type": "refresh_token",
            "refresh_token": env("SPOTIFY_REFRESH_TOKEN"),
        },
        auth=(env("SPOTIFY_CLIENT_ID"), env("SPOTIFY_CLIENT_SECRET")),
    )
    if r.status_code != 200:
        try:
            err = r.json().get("error")
        except ValueError:
            err = None
        if err == "invalid_grant":
            sys.exit(
                "Spotify refresh token has expired or been revoked (they last 6 months).\n"
                "Run get_refresh_token.py again and update the SPOTIFY_REFRESH_TOKEN secret."
            )
        sys.exit(f"Spotify token refresh failed ({r.status_code}): {r.text[:300]}")
    return r.json()["access_token"]


def norm(s):
    return re.sub(r"[^a-z0-9]+", " ", s.casefold()).strip()


def find_track(headers, artist, title):
    """Search Spotify; prefer exact title + artist, then looser matches."""
    queries = [f'track:"{title}" artist:"{artist}"', f"{title} {artist}"]
    for q in queries:
        r = check(
            request(
                "GET",
                f"{SPOTIFY_API}/search",
                headers=headers,
                params={"q": q, "type": "track", "limit": 10},  # 10 is the max now
            ),
            "Spotify search",
        )
        items = r.json().get("tracks", {}).get("items", [])

        def artist_matches(it):
            return any(norm(a["name"]) == norm(artist) for a in it["artists"])

        for it in items:  # exact title and artist
            if norm(it["name"]) == norm(title) and artist_matches(it):
                return it
        for it in items:  # e.g. "Song - Remastered 2011"
            if norm(title) in norm(it["name"]) and artist_matches(it):
                return it
    return None


def playlist_is_empty(headers, playlist_id):
    r = check(
        request(
            "GET",
            f"{SPOTIFY_API}/playlists/{playlist_id}/items",
            headers=headers,
            params={"limit": 1},
        ),
        "Reading playlist",
    )
    return not r.json().get("items")


# ---------- main ----------

def main():
    target = os.environ.get("TARGET_DATE", "").strip()
    if target:
        d = date.fromisoformat(target)
    else:
        d = datetime.now(TZ).date() - timedelta(days=1)
    dry_run = os.environ.get("DRY_RUN", "").strip().lower() == "true"

    history = load_history()
    if d.isoformat() in history:
        e = history[d.isoformat()]
        print(f"{d} is already done ({e['artist']} - {e['title']}). Nothing to do.")
        return

    start_ts, end_ts = day_window(d)
    plays = fetch_scrobbles(env("LASTFM_API_KEY"), env("LASTFM_USER"), start_ts, end_ts)
    print(f"{d}: found {len(plays)} scrobbles")
    if not plays:
        print("Nothing to add today.")
        return

    ranked = rank_tracks(plays)
    last_chosen = last_chosen_before(history, d)
    headers = {"Authorization": f"Bearer {spotify_access_token()}"}

    cache = {}

    def find(cand):
        k = key_of(cand["artist"], cand["title"])
        if k not in cache:
            cache[k] = find_track(headers, cand["artist"], cand["title"])
        return cache[k]

    cand, track, forced, skipped = choose_for_day(d, ranked, last_chosen, find)
    for note in skipped:
        print(f"Skipped: {note}")
    if not cand:
        sys.exit("Couldn't find any of that day's songs on Spotify.")
    if forced:
        print("Every song that day was on cooldown, so using the one chosen longest ago.")

    print(f"Chosen: {cand['artist']} - {cand['title']} ({cand['count']} plays)")
    print(f"Spotify match: {', '.join(a['name'] for a in track['artists'])} - {track['name']}")

    if dry_run:
        print("Dry run: not adding to the playlist.")
        return

    check(
        request(
            "POST",
            f"{SPOTIFY_API}/playlists/{env('SPOTIFY_PLAYLIST_ID')}/items",
            headers=headers,
            json={"uris": [track["uri"]]},
        ),
        "Adding to playlist",
    )
    history[d.isoformat()] = {
        "artist": cand["artist"],
        "title": cand["title"],
        "uri": track["uri"],
    }
    save_history(history)
    print("Added to the playlist.")


if __name__ == "__main__":
    main()
