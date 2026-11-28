"""OliPheus additions applied on top of OrpheusDL at runtime.

apply() wraps get_track_info on services with thin metadata (YouTube, SoundCloud)
and fills in title, artist, album, track number and date from
MusicBrainz when a confident match exists. Lyrics, filenames and tags all come
from that track info, so they all benefit.

Used by gui.py and olipheus_cli.py (which Claude's MCP server runs).
"""
import json
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = "OliPheus/2.0.3 ( https://github.com/StoutCrow/OliPheus )"
MB_URL = "https://musicbrainz.org/ws/2/recording?fmt=json&limit=5&query="
# Not internetarchive: its items carry their own tags, and live recordings could be
# matched to the studio version of the song.
ENRICH_MODULES = ("youtube", "soundcloud")
MIN_SCORE = 90

# MusicBrainz allows about 1 request per second per client.
_mb_lock = threading.Lock()
_mb_last = [0.0]

_NOISE = re.compile(
    r"\s*[\(\[][^\)\]]*(official|video|audio|lyric|visuali[sz]er|hd|hq|4k|remaster|explicit|clean|mv)[^\)\]]*[\)\]]",
    re.IGNORECASE,
)
_UPLOADER_NOISE = re.compile(r"\s*(-\s*topic|vevo|official|archive|music|records?)\s*$", re.IGNORECASE)


def _norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def parse_title(title, uploader):
    """Guess (artist, title) from a video title like 'Artist - Song (Official Video)'."""
    t = _NOISE.sub("", title or "").strip()
    for sep in (" - ", " – ", " — ", ": ", " ~ "):
        if sep in t:
            artist, song = t.split(sep, 1)
            return artist.strip(), song.strip()
    artist = uploader or ""
    for _ in range(2):  # 'X Official Music' -> 'X'
        artist = _UPLOADER_NOISE.sub("", artist).strip()
    return artist, t


def _mb_get(query, retry=True):
    with _mb_lock:
        wait = 1.1 - (time.monotonic() - _mb_last[0])
        if wait > 0:
            time.sleep(wait)
        _mb_last[0] = time.monotonic()
    req = urllib.request.Request(MB_URL + urllib.parse.quote(query), headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return json.load(r).get("recordings", [])
    except urllib.error.HTTPError as e:
        if e.code == 503 and retry:  # MusicBrainz is busy or rate-limiting: one slower retry
            time.sleep(3)
            return _mb_get(query, retry=False)
        raise


def _q(s):
    return '"' + s.replace("\\", "").replace('"', "") + '"'


def best_match(artist, title, duration_s, recordings):
    """Pick a recording only if score, title and duration all agree. A wrong tag is worse than none."""
    want = _norm(title)
    # Same score: prefer recordings that are on a release, so album and track number can be filled.
    recordings = sorted(recordings, key=lambda r: (-r.get("score", 0), not r.get("releases")))
    for rec in recordings:
        if rec.get("score", 0) < MIN_SCORE:
            continue
        got = _norm(rec.get("title"))
        # Exact, or the video title is the song plus a little extra ('... radio edit'), not a short word inside it.
        if not got or not (got == want or (got in want and len(got) * 2 >= len(want))):
            continue
        length = rec.get("length")
        if duration_s and length:
            tolerance = max(6, duration_s * 0.05)
            if abs(length / 1000 - duration_s) > tolerance:
                continue
        credit_names = [c.get("name") for c in rec.get("artist-credit", []) if isinstance(c, dict)]
        if artist and not any(_norm(artist) in _norm(n) or _norm(n) in _norm(artist) for n in credit_names):
            # Artist from the title disagrees with MusicBrainz: only accept if we had no real artist.
            continue
        return rec
    return None


def lookup(artist, title, duration_s):
    if not title:
        return None
    query = f"recording:{_q(title)}" + (f" AND artist:{_q(artist)}" if artist else "")
    rec = best_match(artist, title, duration_s, _mb_get(query))
    if rec is None and artist and duration_s and len(_norm(title)) >= 12:
        # Uploader names are often not the artist; retry on a long, exact title plus duration.
        rec = best_match("", title, duration_s, _mb_get(f"recording:{_q(title)}"))
        if rec and _norm(rec.get("title")) != _norm(title):
            rec = None
    return rec


def _pick_release(rec):
    releases = rec.get("releases") or []
    official = [r for r in releases if r.get("status") == "Official"] or releases
    return min(official, key=lambda r: r.get("date") or "9999") if official else None


def enrich(track_info):
    """Fill track_info in place from MusicBrainz. Never raises."""
    try:
        artists = track_info.artists or []
        artist, title = parse_title(track_info.name, artists[0] if artists else "")
        rec = lookup(artist, title, track_info.duration)
        if not rec:
            return False
        names = [c["name"] for c in rec.get("artist-credit", []) if isinstance(c, dict) and c.get("name")]
        track_info.name = rec.get("title") or track_info.name
        if names:
            track_info.artists = names
            track_info.tags.album_artist = names[0]
        release = _pick_release(rec)
        if release:
            track_info.album = release.get("title") or track_info.album
            date = release.get("date") or ""
            if date:
                track_info.tags.release_date = date if len(date) == 10 else track_info.tags.release_date
                track_info.release_year = int(date[:4])
            media = (release.get("media") or [{}])[0]
            tracks = media.get("track") or [{}]
            if str(tracks[0].get("number", "")).isdigit():
                track_info.tags.track_number = int(tracks[0]["number"])
            if media.get("track-count"):
                track_info.tags.total_tracks = media["track-count"]
        track_info.tags.extra_tags = dict(track_info.tags.extra_tags or {}, MUSICBRAINZ_TRACKID=rec.get("id", ""))
        print(f"        MusicBrainz: {', '.join(names)} - {track_info.name}" + (f" ({track_info.album})" if release else ""))
        return True
    except Exception as e:  # network, parsing, anything: keep the original metadata
        print(f"        MusicBrainz: no match ({type(e).__name__})")
        return False


def _wrap(cls):
    original = cls.get_track_info
    if getattr(original, "_olipheus", False):
        return

    def get_track_info(self, *args, **kwargs):
        info = original(self, *args, **kwargs)
        if info is not None and not getattr(info, "error", None):
            enrich(info)
        return info

    get_track_info._olipheus = True
    cls.get_track_info = get_track_info


def apply():
    import importlib
    for name in ENRICH_MODULES:
        try:
            _wrap(importlib.import_module(f"modules.{name}.interface").ModuleInterface)
        except Exception:
            pass  # module not installed


if __name__ == "__main__":
    assert parse_title("Kevin MacLeod: Monkeys Spinning Monkeys", "Kevin MacLeod Archive") == ("Kevin MacLeod", "Monkeys Spinning Monkeys")
    assert parse_title("Daft Punk - Around The World (Official Music Video Remastered)", "Daft Punk") == ("Daft Punk", "Around The World")
    assert parse_title("Around the World (Radio Edit)", "Daft Punk - Topic") == ("Daft Punk", "Around the World (Radio Edit)")
    recs = [{"score": 100, "title": "Monkeys Spinning Monkeys", "length": 125016, "artist-credit": [{"name": "Kevin MacLeod"}]}]
    assert best_match("Kevin MacLeod", "Monkeys Spinning Monkeys", 130, recs)
    assert best_match("Kevin MacLeod", "Monkeys Spinning Monkeys", 200, recs) is None  # duration off
    assert best_match("Someone Else", "Monkeys Spinning Monkeys", 130, recs) is None  # artist off
    assert best_match("Kevin MacLeod", "Other Song", 130, recs) is None  # title off
    short = [{"score": 100, "title": "Love", "length": 130000, "artist-credit": [{"name": "Kevin MacLeod"}]}]
    assert best_match("Kevin MacLeod", "Love Me Do Remastered 2009", 130, short) is None  # short word inside
    edit = [{"score": 100, "title": "Around the World", "length": 240000, "artist-credit": [{"name": "Daft Punk"}]}]
    assert best_match("Daft Punk", "Around the World (Radio Edit)", 238, edit)  # song plus a suffix
    print("self-test ok")
