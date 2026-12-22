"""Discus Downloader additions applied on top of OrpheusDL at runtime.

apply() wraps get_track_info on services with thin metadata (YouTube, SoundCloud)
and fills in title, artist, album, track number and date from
MusicBrainz when a confident match exists. Lyrics, filenames and tags all come
from that track info, so they all benefit. It also refreshes SoundCloud's rotating
public client_id on a 401, and files album-less tracks as their own single.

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

USER_AGENT = "DiscusDownloader/2.0.4 ( https://github.com/StoutCrow/OliPheus )"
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


_NOT_STUDIO = {"compilation", "live", "remix", "dj-mix", "mixtape/street", "demo", "soundtrack", "spokenword"}


def _pick_release(rec):
    """Earliest official studio album, single or EP. None when only compilations, live or remix releases
    are known, so the album is left empty rather than wrong."""
    def studio(r):
        group = r.get("release-group") or {}
        secondary = {str(t).lower() for t in group.get("secondary-types") or []}
        primary = str(group.get("primary-type") or "").lower()
        return r.get("status") == "Official" and not secondary & _NOT_STUDIO and primary in ("album", "single", "ep")
    good = [r for r in rec.get("releases") or [] if studio(r)]
    return min(good, key=lambda r: r.get("date") or "9999") if good else None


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


FLAC_16_KEY = "flac_16bit_44khz"


def staging_path(path):
    """Where a file is written until it is complete. Syncthing never syncs ~syncthing~*.tmp
    files (it treats them as its own temp files), so devices never get half-written tracks."""
    import os
    folder, name = os.path.split(path)
    return os.path.join(folder, f"~syncthing~{name}.olipheus.tmp")


def _staged_download(original):
    """Wrap OrpheusDL's download_file: write to staging_path(), rename when the download completes."""
    import os
    if getattr(original, "_olipheus", False):
        return original

    def download_file(url, file_location, *args, **kwargs):
        if kwargs.get("skip_if_exists", True) and os.path.isfile(file_location):
            return original(url, file_location, *args, **kwargs)  # existing file: let it skip
        tmp = staging_path(file_location)
        if os.path.isfile(tmp):
            os.remove(tmp)  # left over from a crash; never rename a stale partial
        try:
            result = original(url, tmp, *args, **kwargs)
            if os.path.isfile(tmp):
                os.replace(tmp, file_location)
        finally:
            if os.path.isfile(tmp):
                os.remove(tmp)
        return file_location if result == tmp else result

    download_file._olipheus = True
    return download_file


def _staged_download_async(original):
    """Same as _staged_download for download_file_async, which returns (path, bytes)."""
    import os
    if getattr(original, "_olipheus", False):
        return original

    async def download_file_async(session, url, file_location, *args, **kwargs):
        if kwargs.get("skip_if_exists", True) and os.path.isfile(file_location):
            return await original(session, url, file_location, *args, **kwargs)
        tmp = staging_path(file_location)
        if os.path.isfile(tmp):
            os.remove(tmp)
        try:
            result = await original(session, url, tmp, *args, **kwargs)
            if os.path.isfile(tmp):
                os.replace(tmp, file_location)
        finally:
            if os.path.isfile(tmp):
                os.remove(tmp)
        if isinstance(result, tuple) and result and result[0] == tmp:
            return (file_location, *result[1:])
        return file_location if result == tmp else result

    download_file_async._olipheus = True
    return download_file_async


def needs_cd_quality(bits, rate):
    """True when a FLAC is above 16-bit/44.1 kHz (some portable players cannot play it)."""
    return (bits or 16) > 16 or (rate or 44100) > 44100


def to_cd_quality(path, ffmpeg="ffmpeg", compression_level=5):
    """Rewrite a FLAC in place as 16-bit/44.1 kHz with dither. Returns True if it changed."""
    import os
    import subprocess
    from mutagen.flac import FLAC
    info = FLAC(path).info
    if not needs_cd_quality(info.bits_per_sample, info.sample_rate):
        return False
    tmp = staging_path(path)
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", path, "-map", "0:a",
           "-af", "aresample=out_sample_rate=44100:out_sample_fmt=s16:dither_method=triangular",
           "-c:a", "flac", "-sample_fmt", "s16", "-compression_level", str(compression_level), "-f", "flac", tmp]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=600)
        os.replace(tmp, path)  # tags and cover are written after this step
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    print(f"        Converted to 16-bit/44.1 kHz (was {info.bits_per_sample}-bit/{info.sample_rate / 1000:g} kHz)")
    return True


def _wrap_conversion(cls):
    original = cls._convert_file_if_needed
    if getattr(original, "_olipheus", False):
        return

    def _convert_file_if_needed(self, file_path, track_info, d_print):
        import os
        settings = (self.global_settings or {}).get("codec_conversion")
        keep = os.environ.get("OLIPHEUS_KEEP_LOSSY") and isinstance(settings, dict)
        if keep:  # best_version.py: never turn a lossy stream into a bigger lossless-looking file
            had = settings.get("enable_undesirable_conversions")
            settings["enable_undesirable_conversions"] = False
        try:
            result = original(self, file_path, track_info, d_print)
        finally:
            if keep:
                settings["enable_undesirable_conversions"] = had
        conv = (self.global_settings or {}).get("codec_conversion", {}) or {}
        path = result[0]
        if conv.get(FLAC_16_KEY) and path and str(path).lower().endswith(".flac"):
            try:
                level = (conv.get("conversion_flags", {}).get("flac", {}) or {}).get("compression_level", 5)
                to_cd_quality(path, (conv.get("ffmpeg_path") or "ffmpeg").strip() or "ffmpeg", level)
            except Exception as e:  # keep the original hi-res file rather than lose the track
                print(f"        16-bit conversion failed, kept original: {e}")
        return result

    _convert_file_if_needed._olipheus = True
    cls._convert_file_if_needed = _convert_file_if_needed


PLAYER_KEY = "player_copy_path"


def copy_to_player(path, base, player_dir):
    """Copy a finished track (and its .lrc) into player_dir, keeping its folders below base."""
    import os
    import shutil
    try:
        rel = os.path.relpath(path, base) if base else os.path.basename(path)
    except ValueError:  # different drive
        rel = os.path.basename(path)
    if rel.startswith(".."):
        rel = os.path.basename(path)
    copied = []
    for src in (path, os.path.splitext(path)[0] + ".lrc"):
        if not os.path.isfile(src):
            continue
        dest = os.path.join(player_dir, os.path.dirname(rel), os.path.basename(src))
        if os.path.abspath(dest) == os.path.abspath(src):
            continue  # player folder is the download folder
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        tmp = staging_path(dest)  # Syncthing-safe, like downloads
        shutil.copy2(src, tmp)
        os.replace(tmp, dest)
        copied.append(dest)
    return copied


def _maybe_copy_to_player(downloader, result, quiet=False):
    import os
    path = result[0] if isinstance(result, tuple) and result else result
    conv = (downloader.global_settings or {}).get("codec_conversion", {}) or {}
    player_dir = (conv.get(PLAYER_KEY) or "").strip()
    if not player_dir or not isinstance(path, str) or not os.path.isfile(path):
        return  # off, skipped or failed track
    try:
        if copy_to_player(path, downloader.path, player_dir) and not quiet:
            print(f"        Copied to player folder: {player_dir}")
    except Exception as e:  # never fail the download over the copy
        print(f"        Could not copy to player folder: {e}")


def _wrap_player_copy(cls):
    sync, async_ = cls.download_track, cls._download_track_async
    if getattr(sync, "_olipheus", False):
        return

    def download_track(self, *args, **kwargs):
        result = sync(self, *args, **kwargs)
        _maybe_copy_to_player(self, result)
        return result

    async def _download_track_async(self, *args, **kwargs):
        result = await async_(self, *args, **kwargs)
        _maybe_copy_to_player(self, result, quiet=True)  # album mode: keep the progress list clean
        return result

    download_track._olipheus = True
    cls.download_track = download_track
    cls._download_track_async = _download_track_async


def _add_setting_default(cls):
    # OrpheusDL rewrites settings.json from its defaults and drops unknown keys.
    original = cls.update_module_storage
    if getattr(original, "_olipheus", False):
        return

    def update_module_storage(self):
        conv = self.default_global_settings.setdefault("codec_conversion", {})
        conv.setdefault(FLAC_16_KEY, False)
        conv.setdefault(PLAYER_KEY, "")
        return original(self)

    update_module_storage._olipheus = True
    cls.update_module_storage = update_module_storage


def _album_fallback(original):
    # A path template with {album} crashed for tracks with no album (YouTube with no
    # MusicBrainz match): file those as their own single instead.
    if getattr(original, "_olipheus", False):
        return original

    def _format_path_template(template, tags, setting_name):
        if "{album}" in template and not tags.get("album"):
            tags = {**tags, "album": tags.get("name", "")}
        return original(template, tags, setting_name)

    _format_path_template._olipheus = True
    return _format_path_template


def fetch_soundcloud_client_id(session, headers):
    """Scrape the current public web client_id from soundcloud.com's JS bundles."""
    page = session.get("https://soundcloud.com/", headers=headers).text
    for src in reversed(re.findall(r'<script[^>]+src="(https://a-v2\.sndcdn\.com/assets/[^"]+\.js)"', page)):
        m = re.search(r'client_id\s*[:=]\s*"([0-9A-Za-z]{32})"', session.get(src).text)
        if m:
            return m.group(1)
    return None


def _wrap_soundcloud(cls):
    # The module ships a hardcoded client_id that SoundCloud rotates; on a 401, fetch
    # the current one and retry once.
    original = cls._get
    if getattr(original, "_olipheus", False):
        return

    def _get(self, url, params=None):
        try:
            return original(self, url, params)
        except Exception as e:
            if "(401)" not in str(e):
                raise
            new_id = fetch_soundcloud_client_id(self.s, self._headers())
            if not new_id or new_id == self.client_id:
                raise
            if params is not None and params.get("client_id") == self.client_id:
                params["client_id"] = new_id
            self.client_id = new_id
            return original(self, url, params)

    _get._olipheus = True
    cls._get = _get


# YouTube: best audio stream, kept as delivered
# yt-dlp's default sort ranks the codec before the bitrate, so "bestaudio" can return a
# lower-bitrate stream just because of its codec. For the top quality tier (opus) pick the
# highest bitrate (Opus kept when within 20%) and save the stream untouched, not re-encoded.
OPUS_TOLERANCE = 0.8  # Opus counts as equal when within 20% of the best bitrate: it sounds better per kbit


def pick_youtube_audio(formats):
    """Highest-bitrate audio-only format, but an Opus stream within the tolerance wins."""
    audio = [f for f in formats if f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")]
    if not audio:
        return None
    rate = lambda f: f.get("abr") or f.get("tbr") or 0
    best = max(audio, key=lambda f: (rate(f), f.get("asr") or 0))
    opus = [f for f in audio if str(f.get("acodec", "")).startswith("opus") and rate(f) >= rate(best) * OPUS_TOLERANCE]
    return max(opus, key=rate) if opus else best


def _youtube_format_selector(ctx):
    chosen = pick_youtube_audio(ctx.get("formats") or [])
    if chosen:
        yield chosen


def youtube_best_audio_opts(preferred_codec):
    """yt-dlp options for the highest-quality native audio, or None for tiers that name a codec."""
    if preferred_codec != "opus":
        return None
    return {
        "format": _youtube_format_selector,
        "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "best"}],  # remux only
    }


def _wrap_youtube_api(cls, get_yt_dlp):
    original = cls.download_audio
    if getattr(original, "_olipheus", False):
        return

    def download_audio(self, video_id, output_path, preferred_codec="opus"):
        best = youtube_best_audio_opts(preferred_codec)
        if best is None:
            return original(self, video_id, output_path, preferred_codec=preferred_codec)
        import os
        try:
            with self._managed_options() as opts:
                opts.update(best, outtmpl=output_path + ".%(ext)s", add_metadata=True, keepvideo=False)
                with get_yt_dlp().YoutubeDL(opts) as ydl:
                    ydl.download([f"https://www.youtube.com/watch?v={video_id}"])
            for ext in ("opus", "m4a", "mp3", "webm", "ogg"):
                if os.path.isfile(f"{output_path}.{ext}"):
                    return f"{output_path}.{ext}"
        except Exception as e:
            print(f"        YouTube: best-audio download failed ({type(e).__name__}), using the standard path")
        return original(self, video_id, output_path, preferred_codec=preferred_codec)

    download_audio._olipheus = True
    cls.download_audio = download_audio


def apply():
    import importlib
    for name in ENRICH_MODULES:
        try:
            _wrap(importlib.import_module(f"modules.{name}.interface").ModuleInterface)
        except Exception:
            pass  # module not installed
    try:
        _wrap_soundcloud(importlib.import_module("modules.soundcloud.soundcloud_api").SoundCloudWebAPI)
    except Exception:
        pass  # module not installed
    try:
        yt = importlib.import_module("modules.youtube.youtube_api")
        _wrap_youtube_api(yt.YouTubeAPI, yt._get_yt_dlp)
    except Exception:
        pass  # module not installed
    from orpheus.core import Orpheus
    from orpheus import music_downloader
    import utils.utils
    music_downloader._format_path_template = _album_fallback(music_downloader._format_path_template)
    _add_setting_default(Orpheus)
    _wrap_conversion(music_downloader.Downloader)
    _wrap_player_copy(music_downloader.Downloader)
    # Sync path uses music_downloader's own imported name; the async path imports from utils.utils at call time.
    music_downloader.download_file = _staged_download(music_downloader.download_file)
    utils.utils.download_file_async = _staged_download_async(utils.utils.download_file_async)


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
    best = youtube_best_audio_opts("opus")
    assert best["postprocessors"][0]["preferredcodec"] == "best"
    yt = lambda c, r: {"vcodec": "none", "acodec": c, "abr": r}
    assert pick_youtube_audio([yt("mp4a.40.2", 129), yt("opus", 80)])["acodec"] == "mp4a.40.2"  # far higher AAC wins
    assert pick_youtube_audio([yt("mp4a.40.2", 129), yt("opus", 110)])["acodec"] == "opus"  # close: Opus wins
    assert pick_youtube_audio([{"vcodec": "avc1", "acodec": "mp4a", "abr": 999}]) is None
    assert youtube_best_audio_opts("aac") is None and youtube_best_audio_opts("mp3") is None  # lower tiers unchanged
    rg = lambda sec, prim="Album": {"status": "Official", "release-group": {"primary-type": prim, "secondary-types": sec}}
    comp = dict(rg(["Compilation"]), date="1996", title="Ultimix 4")
    studio_ = dict(rg([]), date="1997", title="Homework")
    assert _pick_release({"releases": [comp, studio_]})["title"] == "Homework"  # studio beats an earlier compilation
    assert _pick_release({"releases": [comp]}) is None  # unsure: leave the album empty
    assert needs_cd_quality(24, 96000) and needs_cd_quality(24, 44100) and needs_cd_quality(16, 48000)
    assert not needs_cd_quality(16, 44100) and not needs_cd_quality(None, None)

    import asyncio, os, tempfile
    with tempfile.TemporaryDirectory() as d:
        target = os.path.join(d, "Song.flac")
        seen = []

        def fake(url, loc, skip_if_exists=True):
            if skip_if_exists and os.path.isfile(loc):
                return None  # like OrpheusDL's download_file
            seen.append(os.path.basename(loc))
            assert not os.path.exists(target)  # real name absent while writing
            open(loc, "wb").write(b"audio")
            return loc

        assert _staged_download(fake)("u", target, skip_if_exists=True) == target
        assert seen == ["~syncthing~Song.flac.olipheus.tmp"] and open(target, "rb").read() == b"audio"
        assert _staged_download(fake)("u", target, skip_if_exists=True) is None and len(seen) == 1  # skipped

        def broken(url, loc, **kw):
            open(loc, "wb").write(b"half")
            raise IOError("network")
        try:
            _staged_download(broken)("u", os.path.join(d, "B.flac"), skip_if_exists=True)
        except IOError:
            pass
        assert os.listdir(d) == ["Song.flac"]  # no partial, no leftover temp

        async def fake_async(session, url, loc, **kw):
            open(loc, "wb").write(b"x")
            return (loc, 1)
        assert asyncio.run(_staged_download_async(fake_async)(None, "u", os.path.join(d, "A.flac"))) == (os.path.join(d, "A.flac"), 1)

        lib, player = os.path.join(d, "lib"), os.path.join(d, "player")
        os.makedirs(os.path.join(lib, "Tidal", "Album"))
        song = os.path.join(lib, "Tidal", "Album", "01. Song.flac")
        open(song, "wb").write(b"audio")
        open(song[:-5] + ".lrc", "w").write("[00:01]hi")
        copied = copy_to_player(song, lib, player)
        assert copied == [os.path.join(player, "Tidal", "Album", "01. Song.flac"), os.path.join(player, "Tidal", "Album", "01. Song.lrc")]
        assert copy_to_player(song, os.path.join(d, "elsewhere"), player)[0] == os.path.join(player, "01. Song.flac")  # outside base
        assert copy_to_player(song, lib, lib) == []  # player folder = library: nothing to do
        assert not any(n.startswith("~syncthing~") for _, _, fs in os.walk(player) for n in fs)
    print("self-test ok")
