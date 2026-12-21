"""Fill missing tags and add synced lyrics for the tracks in a music folder.

Usage: python fill_metadata.py <folder> [--backup DIR] [--dry-run] [--limit N]

Only empty fields are filled; tags that already have a value are never changed.
  genre        MusicBrainz: the top-voted genre of the recording, else its release group,
               else its artist. Spelled like a genre already used in the folder when one
               matches (MusicBrainz "hip hop" becomes your "Hip-Hop").
  album, date, tracknumber
               From the matched MusicBrainz release, only when the file has no album, or
               the release has the same album name.
  albumartist  Copied from artist.
  lyrics       Time-synced lyrics from LRCLIB, saved as "<track name>.lrc" next to the
               track. Plain (unsynced) lyrics are counted but not saved.
MP3 and FLAC only. MP3s keep their ID3 version (players often read only v2.3).
Each file is copied to --backup before its tags change. Results are cached in
config/metadata_cache.json, so a rerun only retries what is new.
"""
import argparse
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # also works under python -I
sys.stdout.reconfigure(errors="replace")  # Windows consoles cannot print every character in track names
import mutagen  # noqa: E402
from mutagen.id3 import ID3  # noqa: E402

import olipheus_patches as oli  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "config", "metadata_cache.json")
AUDIO = {".mp3", ".flac"}
LRCLIB = "https://lrclib.net/api/"

# " - 2012 - Remaster", " - Remastered 2011", " - Live at ...", " - Mono", " - Radio Edit" ...
_TITLE_NOISE = re.compile(
    r"\s+-\s+(?:\d{4}\b.*|.*\bremaster.*|live\b.*|mono\b.*|stereo\b.*|single version.*|radio edit.*|.*\bversion\b.*)$",
    re.IGNORECASE,
)


def clean_title(title):
    t = oli._NOISE.sub("", title or "").strip()
    return _TITLE_NOISE.sub("", t).strip() or (title or "").strip()


def first_artist(artist):
    a = re.split(r"\s*;\s*|\s+(?:feat\.?|ft\.?|featuring)\s+", artist or "", flags=re.IGNORECASE)[0]
    return a.strip()


def genre_key(g):
    return re.sub(r"[^a-z0-9]", "", g.lower())


def _get_json(url, rate_limited):
    """GET JSON. MusicBrainz calls share Discus Downloader's 1-per-second limit. None on 404."""
    if rate_limited:
        with oli._mb_lock:
            wait = 1.1 - (time.monotonic() - oli._mb_last[0])
            if wait > 0:
                time.sleep(wait)
            oli._mb_last[0] = time.monotonic()
    req = urllib.request.Request(url, headers={"User-Agent": oli.USER_AGENT})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code in (429, 503) and attempt < 2:
                time.sleep(10 * (attempt + 1))
                continue
            raise
        except (urllib.error.URLError, TimeoutError):
            if attempt < 2:
                time.sleep(2)
                continue
            raise


def mb_lookup(artist, title, duration):
    """olipheus_patches.lookup with a longer back-off: MusicBrainz answers 503 when busy."""
    for wait in (5, 15, 30, None):
        try:
            return oli.lookup(artist, title, duration)
        except urllib.error.HTTPError as e:
            if e.code != 503 or wait is None:
                raise
            time.sleep(wait)


def top_genre(entity):
    genres = sorted((entity or {}).get("genres") or [], key=lambda g: -g.get("count", 0))
    return genres[0]["name"] if genres and genres[0].get("count", 0) > 0 else None


class Filler:
    def __init__(self, folder, backup, dry_run):
        self.folder, self.backup, self.dry_run = folder, backup, dry_run
        self.cache = json.load(open(CACHE, encoding="utf-8")) if os.path.isfile(CACHE) else {}
        self.artist_genre = self.cache.setdefault("_artist_genre", {})
        self.known = {}  # genre key -> spelling already used in the folder
        self.stats = dict(files=0, genre=0, other_tags=0, lrc=0, plain_only=0, instrumental=0,
                          no_lyrics=0, no_match=0, errors=0)

    def save_cache(self):
        if self.dry_run:
            return
        tmp = CACHE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.cache, f)
        os.replace(tmp, CACHE)

    def tracks(self):
        for root, dirs, files in os.walk(self.folder):
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            for name in sorted(files):
                if os.path.splitext(name)[1].lower() in AUDIO and not name.startswith("~syncthing~"):
                    yield os.path.join(root, name)

    def learn_genres(self, paths):
        for p in paths:
            try:
                for g in mutagen.File(p, easy=True).tags.get("genre") or []:
                    for part in re.split(r"[;\x00]", g):
                        if part.strip():
                            self.known.setdefault(genre_key(part), part.strip())
            except Exception:
                pass

    def spell(self, genre):
        return self.known.get(genre_key(genre)) or genre.title()

    # --- MusicBrainz -------------------------------------------------------
    def find_genre(self, rec):
        mb = "https://musicbrainz.org/ws/2/"
        g = top_genre(_get_json(f"{mb}recording/{rec['id']}?fmt=json&inc=genres", True))
        if g:
            return g
        releases = rec.get("releases") or []
        rg = (releases[0].get("release-group") or {}).get("id") if releases else None
        if rg:
            g = top_genre(_get_json(f"{mb}release-group/{rg}?fmt=json&inc=genres", True))
            if g:
                return g
        credits = [c for c in rec.get("artist-credit") or [] if isinstance(c, dict) and c.get("artist")]
        if credits:
            aid = credits[0]["artist"]["id"]
            if aid not in self.artist_genre:
                self.artist_genre[aid] = top_genre(_get_json(f"{mb}artist/{aid}?fmt=json&inc=genres", True))
            return self.artist_genre[aid]
        return None

    # --- LRCLIB ------------------------------------------------------------
    def find_lyrics(self, artist, title, album, duration):
        params = {"artist_name": artist, "track_name": title, "duration": int(round(duration))}
        tries = [dict(params, album_name=album)] if album else []
        tries.append(params)
        for p in tries:
            r = _get_json(LRCLIB + "get?" + urllib.parse.urlencode(p), False)
            if r:
                return r
        hits = _get_json(LRCLIB + "search?" + urllib.parse.urlencode({"artist_name": artist, "track_name": title}), False) or []
        close = [h for h in hits if h.get("duration") and abs(h["duration"] - duration) <= 3]
        close.sort(key=lambda h: (not h.get("syncedLyrics"), abs(h["duration"] - duration)))
        return close[0] if close else None

    # --- one track -----------------------------------------------------------
    def process(self, path):
        rel = os.path.relpath(path, self.folder)
        entry = self.cache.setdefault(rel, {})
        audio = mutagen.File(path, easy=True)
        tags = audio.tags
        get = lambda k: (tags.get(k) or [""])[0].strip()
        artist, title, album = get("artist"), get("title"), get("album")
        if not title or not artist:
            m = re.match(r"(.+?), ([^,]+)$", os.path.splitext(os.path.basename(path))[0])  # "Song, Artist"
            title, artist = (title or (m.group(1) if m else "")), (artist or (m.group(2) if m else ""))
        q_artist, q_title, duration = first_artist(artist), clean_title(title), audio.info.length
        updates = {}

        if not get("albumartist") and artist:
            updates["albumartist"] = artist
        needs_mb = not get("genre") or not album or not get("tracknumber") or not get("date")
        if needs_mb and "mb" not in entry:
            rec = mb_lookup(q_artist, q_title, duration) if q_title else None
            entry["mb"] = None
            if rec:
                release = oli._pick_release(rec) or {}
                media = (release.get("media") or [{}])[0]
                number = str(((media.get("track") or [{}])[0]).get("number", ""))
                entry["mb"] = {"genre": self.find_genre(rec) if not get("genre") else None,
                               "album": release.get("title"), "date": release.get("date"),
                               "track": number if number.isdigit() else None}
        mb = entry.get("mb")
        if needs_mb and not mb:
            self.stats["no_match"] += 1
        if mb:
            if not get("genre") and mb.get("genre"):
                updates["genre"] = self.spell(mb["genre"])
            same_album = not album or oli._norm(album) == oli._norm(mb.get("album") or "")
            if not album and mb.get("album"):
                updates["album"] = mb["album"]
            if same_album and not get("tracknumber") and mb.get("track"):
                updates["tracknumber"] = mb["track"]
            if same_album and not get("date") and mb.get("date"):
                updates["date"] = mb["date"]

        if updates:
            self.write_tags(path, audio, updates)
            self.stats["genre"] += "genre" in updates
            self.stats["other_tags"] += bool(set(updates) - {"genre"})
            print(f"  tags  {rel}: " + ", ".join(f"{k}={v}" for k, v in updates.items()), flush=True)

        lrc = os.path.splitext(path)[0] + ".lrc"
        if not os.path.isfile(lrc) and q_title and q_artist:
            if "lyrics" not in entry:
                hit = self.find_lyrics(q_artist, q_title, album or updates.get("album"), duration)
                entry["lyrics"] = ("instrumental" if hit and hit.get("instrumental") else
                                   "synced" if hit and hit.get("syncedLyrics") else
                                   "plain" if hit and hit.get("plainLyrics") else "none")
                entry["lrc"] = hit.get("syncedLyrics") if entry["lyrics"] == "synced" else None
            state = entry["lyrics"]
            if state == "synced" and entry.get("lrc"):
                if not self.dry_run:
                    tmp = oli.staging_path(lrc)
                    with open(tmp, "w", encoding="utf-8") as f:  # same as OrpheusDL's own .lrc files
                        f.write(entry["lrc"])
                    os.replace(tmp, lrc)
                self.stats["lrc"] += 1
            else:
                self.stats[{"plain": "plain_only", "instrumental": "instrumental"}.get(state, "no_lyrics")] += 1

    def write_tags(self, path, audio, updates):
        if self.dry_run:
            return
        if self.backup:
            dest = os.path.join(self.backup, os.path.relpath(path, self.folder))
            if not os.path.exists(dest):
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                shutil.copy2(path, dest)
        for k, v in updates.items():
            audio.tags[k] = [v]
        if path.lower().endswith(".mp3"):
            version = ID3(path).version[1]
            audio.save(v2_version=3 if version == 3 else 4, v23_sep=";")
        else:
            audio.save()

    def run(self, limit=None):
        paths = list(self.tracks())
        self.learn_genres(paths)
        for i, p in enumerate(paths[:limit] if limit else paths, 1):
            self.stats["files"] += 1
            try:
                self.process(p)
            except Exception as e:
                self.stats["errors"] += 1
                print(f"  error {os.path.relpath(p, self.folder)}: {type(e).__name__}: {e}", flush=True)
            if i % 25 == 0:
                self.save_cache()
                print(f"[{i}/{len(paths)}] {self.stats}", flush=True)
        self.save_cache()
        return self.stats


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folder")
    ap.add_argument("--backup", help="copy each file here before changing its tags")
    ap.add_argument("--dry-run", action="store_true", help="look everything up, change nothing")
    ap.add_argument("--limit", type=int)
    a = ap.parse_args()
    if not os.path.isdir(a.folder):
        sys.exit(f"Not a folder: {a.folder}")
    print("Done:", Filler(os.path.abspath(a.folder), a.backup, a.dry_run).run(a.limit))
