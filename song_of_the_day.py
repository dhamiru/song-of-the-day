#!/usr/bin/env python3
"""
Finds your most played track on ListenBrainz for a given day (UK time) and adds
it to a Spotify playlist.

Cooldown: a song that was chosen can't be chosen again for the next 14 days.
If the day's top song is on cooldown, the next most played song is tried, and
so on, so a day with scrobbles is never skipped. If every song played that day
is on cooldown, the one chosen longest ago is used.

For each song tried, in order: (1) search Spotify; (2) if it isn't there, check
local_files.txt, your list of local files (one "Artist - Title" per line). A
local file can't be added through the Spotify API, so it is recorded in
history.json as a manual pick, nothing is added to the playlist, and a push
notification is sent via ntfy.sh so you can add it by hand; (3) if it's in
neither place, move on to the next most played song.

Picks are remembered in history.json (the workflow commits it back to the repo).

Environment variables:
    LISTENBRAINZ_USER
    SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET, SPOTIFY_REFRESH_TOKEN
    SPOTIFY_PLAYLIST_ID
Optional:
    LISTENBRAINZ_TOKEN  only needed if your ListenBrainz profile is private
    NTFY_TOPIC    ntfy.sh topic for "add this one manually" push notifications
    TARGET_DATE   YYYY-MM-DD (default: yesterday, UK time)
    DRY_RUN       "true" to do everything except add the track
    HISTORY_FILE  path to the history file (default: history.json)
    LOCAL_FILES   path to the local files list (default: local_files.txt)
"""

import json
import os
import re
import sys
import time
import unicodedata
from datetime import date, datetime, time as dtime, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests

TZ = ZoneInfo("Europe/London")
COOLDOWN_DAYS = 14
HISTORY_FILE = os.environ.get("HISTORY_FILE", "history.json")
LISTENBRAINZ_API = "https://api.listenbrainz.org/1"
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


# ---------- ListenBrainz ----------

def day_window(d):
    """Midnight-to-midnight UK time as Unix timestamps (inclusive start, inclusive end)."""
    start = datetime.combine(d, dtime.min, tzinfo=TZ)
    end = datetime.combine(d + timedelta(days=1), dtime.min, tzinfo=TZ)
    return int(start.timestamp()), int(end.timestamp()) - 1


def lb_get(url, headers, params, patient=False):
    """
    GET from ListenBrainz that survives rate limits, bot-check pages and dropped connections.

    ListenBrainz sometimes answers shared cloud IPs (such as GitHub's) with a
    "Verifying your browser" HTML page (HTTP 200), or cuts the connection
    outright. Those, 429s and 5xx errors are retried with growing waits.
    `patient` allows much longer waits (for the long backfill job; the daily
    job has a 5 minute cap).
    """
    waits = [15, 30, 60, 120, 240, 300, 300] if patient else [10, 20, 40, 80]
    for attempt in range(len(waits) + 1):
        r = None
        try:
            r = requests.get(url, headers=headers, params=params, timeout=30)
        except requests.RequestException as e:
            reason = f"connection problem ({type(e).__name__})"
        else:
            is_json = "json" in r.headers.get("Content-Type", "").lower()
            if r.status_code == 404 or (r.ok and is_json):
                return r
            if r.status_code == 429:
                reason = "rate limited"
            elif r.status_code >= 500:
                reason = f"server error {r.status_code}"
            elif r.ok and not is_json:
                reason = "bot-check page instead of data"
            else:
                return r  # 400/401/403 etc: let the caller report it
        if attempt == len(waits):
            break
        wait = waits[attempt]
        hinted = r is not None and (r.headers.get("Retry-After") or r.headers.get("X-RateLimit-Reset-In"))
        if r is not None and r.status_code == 429 and hinted and hinted.isdigit():
            wait = max(wait, min(int(hinted) + 1, 300))
        print(f"ListenBrainz: {reason}. Waiting {wait}s then retrying "
              f"({attempt + 1}/{len(waits)})...", flush=True)
        time.sleep(wait)
    sys.exit(
        "ListenBrainz kept refusing or dropping the request. GitHub's servers may be "
        "blocked. Try again later, or fetch the listens on your own computer with "
        "export_listens.py."
    )


def fetch_scrobbles(user, start_ts, end_ts, patient=False, progress=False):
    """
    Every listen in [start_ts, end_ts] from ListenBrainz.

    The API returns listens newest-first and `max_ts` is exclusive, so we page
    backwards from the end of the window until we pass its start.
    """
    headers = {"User-Agent": "song-of-the-day (github.com/dhamiru/song-of-the-day)"}
    token = os.environ.get("LISTENBRAINZ_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Token {token}"

    plays = []
    max_ts = end_ts + 1
    pause = 1.0 if patient else 0.2
    while True:
        r = lb_get(
            f"{LISTENBRAINZ_API}/user/{quote(user, safe='')}/listens",
            headers,
            {"max_ts": max_ts, "count": 100},
            patient=patient,
        )
        if r.status_code == 404:
            sys.exit(f"ListenBrainz user '{user}' not found. Check LISTENBRAINZ_USER.")
        check(r, "ListenBrainz listens")
        try:
            listens = r.json()["payload"]["listens"]
        except (ValueError, KeyError):
            sys.exit(f"ListenBrainz returned something unexpected: {r.text[:300]}")
        if not listens:
            return plays  # no older listens exist

        for item in listens:
            ts = item["listened_at"]
            if ts < start_ts:
                return plays  # past the start of the window
            meta = item["track_metadata"]
            plays.append(
                {"artist": meta["artist_name"], "title": meta["track_name"], "ts": ts}
            )
        if progress:
            print(f"  ...{len(plays)} listens read so far", flush=True)

        max_ts = listens[-1]["listened_at"]
        time.sleep(pause)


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


# ---------- local files ----------

LOCAL_FILES = os.environ.get("LOCAL_FILES") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "local_files.txt"
)
AUDIO_EXTENSIONS = (
    ".mp3", ".m4a", ".mp4", ".aac", ".flac", ".wav", ".aif", ".aiff",
    ".ogg", ".opus", ".wma", ".alac",
)


def loose(text):
    """Compare-friendly form: lower case, no accents, no spaces or punctuation."""
    text = unicodedata.normalize("NFKD", text.casefold())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[\W_]+", "", text)


class LocalFiles:
    """
    Your local files, from local_files.txt: one song per line as "Artist - Title".
    A trailing file extension (.mp3 etc.) is ignored, so a plain directory
    listing works. Blank lines and lines starting with # are skipped.
    """

    def __init__(self, lines=()):
        self.entries = []  # (loose artist or None, loose title)
        self.count = 0
        self.title_only = 0
        for raw in lines:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.lower().endswith(AUDIO_EXTENSIONS):
                line = line[: line.rfind(".")]
            line = line.replace(" \u2013 ", " - ").replace(" \u2014 ", " - ")
            parts = line.split(" - ")
            self.count += 1
            if len(parts) < 2:
                if loose(line):
                    self.entries.append((None, loose(line)))
                    self.title_only += 1
                continue
            # Either side of any " - " might be the split ("A - B - C" is A / "B - C" or "A - B" / C).
            for i in range(1, len(parts)):
                artist, title = " - ".join(parts[:i]), " - ".join(parts[i:])
                if loose(artist) and loose(title):
                    self.entries.append((loose(artist), loose(title)))

    def matches(self, cand):
        """True if this played song is one of your local files."""
        artist, title = loose(cand["artist"]), loose(cand["title"])
        if not title:
            return False
        for local_artist, local_title in self.entries:
            if local_title != title:
                continue
            if local_artist is None or not artist:
                return True
            if local_artist == artist or local_artist in artist or artist in local_artist:
                return True
        return False


def load_local_files(path=None):
    """Read the local files list; an absent or unreadable file just means an empty list."""
    path = path or LOCAL_FILES
    if not os.path.exists(path):
        print("No local_files.txt found, so songs missing from Spotify will be skipped.")
        return LocalFiles()
    try:
        with open(path, encoding="utf-8-sig") as f:
            local = LocalFiles(f.read().splitlines())
    except (OSError, UnicodeDecodeError) as e:
        print(f"Couldn't read the local files list ({e}), so ignoring it.")
        return LocalFiles()
    print(f"Local files list: {local.count} songs.")
    if local.title_only:
        print(
            f"  Note: {local.title_only} line(s) have no 'Artist - Title' form and "
            "will match on the title alone."
        )
    return local


def choose_for_day(d, ranked, last_chosen, find, local=None):
    """
    Walk the ranked list and take the first track that is off cooldown and can
    be used. For each one: first look on Spotify (`find(candidate)` returns a
    Spotify track or None); if it isn't there but it is one of your local files
    (`local.matches`), use it as a manual pick; otherwise move on to the next.

    Returns (candidate, spotify_track, forced, skipped_notes).
      - spotify_track is None with a candidate: a local file to add by hand.
      - candidate is None: nothing usable was found at all.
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
        if local is not None and local.matches(cand):
            return cand, None, False, skipped
        skipped.append(f"{label}: not on Spotify or in your local files list")

    # Everything is on cooldown (or unusable): reuse whichever was chosen longest ago.
    by_age = sorted(
        ranked, key=lambda c: last_chosen.get(key_of(c["artist"], c["title"]), date.min)
    )
    for cand in by_age:
        track = find(cand)
        if track:
            return cand, track, True, skipped
        if local is not None and local.matches(cand):
            return cand, None, True, skipped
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


# ---------- notifications ----------

def notify(title, message):
    """Push a notification through ntfy.sh. Never raises: a failed ping must not fail the run."""
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        print("NTFY_TOPIC is not set, so no push notification was sent.")
        return
    try:
        r = requests.post(
            f"https://ntfy.sh/{quote(topic, safe='')}",
            data=message.encode("utf-8"),
            headers={"Title": title, "Priority": "high", "Tags": "musical_note"},
            timeout=15,
        )
        if r.ok:
            print("Sent push notification.")
        else:
            print(f"ntfy returned {r.status_code}; notification not sent.")
    except requests.RequestException as e:
        print(f"Could not reach ntfy ({e}); notification not sent.")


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
    plays = fetch_scrobbles(env("LISTENBRAINZ_USER"), start_ts, end_ts)
    print(f"{d}: found {len(plays)} listens")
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

    local = load_local_files()
    cand, track, forced, skipped = choose_for_day(
        d, ranked, last_chosen, find, local=local
    )
    for note in skipped:
        print(f"Skipped: {note}")
    if not cand:
        sys.exit(
            "None of that day's songs were usable: each was on cooldown, or not on "
            "Spotify or in your local files list."
        )
    if forced:
        print("Every song that day was on cooldown, so using the one chosen longest ago.")

    print(f"Chosen: {cand['artist']} - {cand['title']} ({cand['count']} plays)")

    if track is None:
        label = f"{cand['artist']} - {cand['title']}"
        print(
            "Not on Spotify, but it's in your local files list. Spotify's API can't "
            "add local files, so add it to the playlist by hand."
        )
        if dry_run:
            print("Dry run: not saving history or sending a notification.")
            return
        history[d.isoformat()] = {
            "artist": cand["artist"],
            "title": cand["title"],
            "uri": None,
            "manual": True,
        }
        save_history(history)
        notify("Song of the Day: add manually", f"{label} ({d.isoformat()})")
        return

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
