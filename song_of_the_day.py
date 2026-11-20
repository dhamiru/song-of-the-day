#!/usr/bin/env python3
"""
Finds your most played track on Last.fm for a given day (UK time) and adds it
to a Spotify playlist.

Environment variables:
    LASTFM_API_KEY, LASTFM_USER
    SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET, SPOTIFY_REFRESH_TOKEN
    SPOTIFY_PLAYLIST_ID
Optional:
    TARGET_DATE   YYYY-MM-DD (default: yesterday, UK time)
    DRY_RUN       "true" to do everything except add the track
"""

import os
import re
import sys
import time
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

import requests

TZ = ZoneInfo("Europe/London")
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


def pick_top(plays):
    """Most played track; ties go to whichever was scrobbled most recently."""
    stats = {}
    for p in plays:
        key = (p["artist"].casefold(), p["title"].casefold())
        s = stats.setdefault(
            key, {"artist": p["artist"], "title": p["title"], "count": 0, "last": 0}
        )
        s["count"] += 1
        s["last"] = max(s["last"], p["ts"])
    return max(stats.values(), key=lambda s: (s["count"], s["last"]))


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


def playlist_uris(headers, playlist_id):
    uris = set()
    url = f"{SPOTIFY_API}/playlists/{playlist_id}/items"
    params = {"limit": 50}
    while url:
        r = check(request("GET", url, headers=headers, params=params), "Reading playlist")
        data = r.json()
        for entry in data.get("items", []):
            obj = entry.get("item") or entry.get("track") or {}
            if obj.get("uri"):
                uris.add(obj["uri"])
        url = data.get("next")
        params = None  # the "next" URL already carries its own parameters
    return uris


# ---------- main ----------

def main():
    target = os.environ.get("TARGET_DATE", "").strip()
    if target:
        d = date.fromisoformat(target)
    else:
        d = datetime.now(TZ).date() - timedelta(days=1)
    dry_run = os.environ.get("DRY_RUN", "").strip().lower() == "true"

    start_ts, end_ts = day_window(d)
    plays = fetch_scrobbles(env("LASTFM_API_KEY"), env("LASTFM_USER"), start_ts, end_ts)
    print(f"{d}: found {len(plays)} scrobbles")
    if not plays:
        print("Nothing to add today.")
        return

    top = pick_top(plays)
    print(f"Top track: {top['artist']} - {top['title']} ({top['count']} plays)")

    headers = {"Authorization": f"Bearer {spotify_access_token()}"}
    track = find_track(headers, top["artist"], top["title"])
    if not track:
        sys.exit(f"Couldn't find '{top['artist']} - {top['title']}' on Spotify.")
    uri = track["uri"]
    print(f"Spotify match: {', '.join(a['name'] for a in track['artists'])} - {track['name']}")

    playlist_id = env("SPOTIFY_PLAYLIST_ID")
    if uri in playlist_uris(headers, playlist_id):
        print("Already in the playlist, skipping.")
        return

    if dry_run:
        print("Dry run: not adding to the playlist.")
        return

    check(
        request(
            "POST",
            f"{SPOTIFY_API}/playlists/{playlist_id}/items",
            headers=headers,
            json={"uris": [uri]},
        ),
        "Adding to playlist",
    )
    print("Added to the playlist.")


if __name__ == "__main__":
    main()
