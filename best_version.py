"""Find the highest-quality version of a song across the services OrpheusDL has set up.

Headless: no window needed, so Discus Desktop can run it as a background process.

Usage:
  python best_version.py "Artist - Title" [--platforms qobuz,tidal,...] [--download] [--output DIR]

Direct download (skips the search, fetches exactly what was shown):
  python best_version.py --platform qobuz --id 12345 --download [--output DIR]
prints {"platform", "id", "download": {"ok", "files", "output", "reason"?, "exit_code"}}.
"ok" is true only when a new audio file really appeared; otherwise "reason" says why
(for example the service's error.txt). With --download after a search, the next candidate
(up to 5) is tried when one fails, and "attempts" lists every try.

Prints one JSON object on stdout: {"query", "best", "candidates", "errors"}.
Each candidate has platform, id, name, artists, details, quality_rank, match and score,
and "best" is the top one (or null). With --download the best candidate is downloaded
through olipheus_cli.py, so the usual patches (MusicBrainz tags, YouTube best audio) apply.
Quality is judged from the label in the search result when there is one, otherwise from
how good the service usually is. Services without a login, and a crash of the downloader itself (with the last traceback line),
just show up under "errors".
"""
import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)


def find_orpheus_py():
    """ORPHEUS_PY if set, else orpheus.py next to this file, else the sibling OrpheusDL install."""
    candidates = [os.environ.get("ORPHEUS_PY"), os.path.join(HERE, "orpheus.py"),
                  os.path.join(os.path.dirname(HERE), "OrpheusDL", "orpheus.py")]
    return next((c for c in candidates if c and os.path.isfile(c)), None)

# "1. Song |ARTIST|Band| |PLATFORM|qobuz| [3:21] [2020]  |ID|123| |IMAGE|https://...|"
RESULT_RE = re.compile(r"^(\d+)\. (.*?) (?:\|ARTIST\|(.*?)\| )?\|PLATFORM\|(.*?)\|(.*)$")

# What a service usually delivers when the result carries no quality label (higher is better).
SERVICE_RANK = {
    "qobuz": 5, "tidal": 5, "deezer": 4, "applemusic": 4, "amazonmusic": 4, "beatport": 3,
    "spotify": 2, "soundcloud": 2, "youtube": 2, "internetarchive": 1,
}
# Label in the result text -> rank. First match wins, so list the best first.
LABEL_RANK = [
    (re.compile(r"hi-?res|24[- ]?bit|mqa|atmos|\b(?:96|192)\s?k?hz", re.I), 7),
    (re.compile(r"flac|lossless|\bcd\b|16[- ]?bit|alac|hifi", re.I), 6),
    (re.compile(r"\b320\b|aac\s?256|\bhigh\b", re.I), 4),
    (re.compile(r"opus|aac|\b256\b|\b192\b|vorbis", re.I), 3),
    (re.compile(r"mp3|\b128\b|\blow\b", re.I), 2),
]
_WORD = re.compile(r"[^a-z0-9]+")


def parse_search(output):
    results = []
    for line in output.splitlines():
        m = RESULT_RE.match(line.strip())
        if not m:
            continue
        index, name, artists, platform, rest = m.groups()
        tag = lambda key: (re.search(rf"\|{key}\|(.*?)\|", rest) or [None, None])[1]
        results.append({
            "index": int(index), "name": name, "artists": artists, "platform": platform,
            "id": tag("ID"), "details": re.sub(r"\|(ID|IMAGE)\|.*?\|", "", rest).strip(),
            "image_url": tag("IMAGE"),
        })
    return results


def _words(s):
    return {w for w in _WORD.split((s or "").lower()) if w}


def match_score(query, result):
    """0..1: how much of the query is covered by the result's title and artists."""
    q = _words(query)
    if not q:
        return 0.0
    return len(q & (_words(result.get("name")) | _words(result.get("artists")))) / len(q)


def quality_rank(result):
    if result.get("platform") in UPLOADER_PLATFORMS:
        # "FLAC", "Hi-Res", "320" in an upload's title are the uploader's claim, not the stream's quality.
        return SERVICE_RANK.get(result.get("platform", ""), 1)
    text = f'{result.get("name", "")} {result.get("details", "")}'
    for pattern, rank in LABEL_RANK:
        if pattern.search(text):
            return rank
    return SERVICE_RANK.get(result.get("platform", ""), 1)


# Other recordings of the song: strongly avoided on every service unless the query asks for them.
VARIANT_WORDS = ("remix", "mixed", "mix", "dub", "vip", "bootleg", "rework", "edit mix", "live", "cover", "karaoke", "instrumental", "acoustic", "demo", "mashup",
                 "slowed", "reverb", "sped up", "nightcore", "8d", "bass boosted", "reaction", "tutorial")
# Re-uploads of the right recording: mildly avoided.
UPLOAD_WORDS = ("lyrics", "lyric", "edit")
_VARIANT_RES = [(w, re.compile(rf"\b{re.escape(w)}\b", re.I)) for w in VARIANT_WORDS]
# Words that do not make it a different recording.
HARMLESS_WORDS = {"remaster", "remastered", "official", "audio", "video", "hd", "hq", "4k", "explicit", "clean",
                  "version", "original", "album", "single", "feat", "ft", "featuring", "with", "topic", "mono",
                  "stereo", "radio", "music", "the", "a", "an", "of", "and", "mv", "digital", "deluxe"}
_UPLOAD_RES = [(w, re.compile(rf"\b{re.escape(w)}\b", re.I)) for w in UPLOAD_WORDS]
_DURATION = re.compile(r"\[(?:(\d+):)?(\d{1,2}):(\d{2})\]")


def duration_s(result):
    m = _DURATION.search(result.get("details") or "")
    return int(m.group(1) or 0) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) if m else None


def title_adjust(query, result):
    """Score nudge: avoid other recordings (remix, live, cover...) and lyric/edit uploads, prefer official audio."""
    name = result.get("name") or ""
    text = re.sub(r"original mix", "original", f'{name} {result.get("details") or ""}', flags=re.I)
    adj = 0.0
    for _, rx in _VARIANT_RES:
        if rx.search(text) and not rx.search(query):
            adj -= 3.0
    adj = max(adj, -4.5)
    for _, rx in _UPLOAD_RES:
        if rx.search(name) and not rx.search(query):
            adj -= 0.5
    # Words in the title that the query did not ask for ("Motorbass Vice", "Harder Better Faster Stronger").
    wanted = _words(query)
    extra = {w for w in _words(name) if not w.isdigit() and w not in HARMLESS_WORDS and w not in wanted}
    adj -= min(0.3 * len(extra), 2.0)
    if re.search(r"\s/\s|\s&\s.*\s/\s", name) and "/" not in query:
        adj -= 1.0  # "A / B": a medley or a double title
    if re.search(r"official (audio|track)|\(audio\)|\[audio\]", name, re.I):
        adj += 0.3
    elif re.search(r"video|visuali[sz]er|\bmv\b", name, re.I) and not re.search(r"video|visuali[sz]er", query, re.I):
        adj -= 0.2
    if re.search(r"-\s*topic\s*$", result.get("artists") or "", re.I):
        adj += 0.4  # YouTube's auto-generated "Topic" channels carry the album audio
    return adj


# Services where the artist field is often the uploader, so the artist may sit in the title instead.
UPLOADER_PLATFORMS = {"youtube", "soundcloud", "internetarchive"}


def split_query(query):
    """"Artist - Title" -> (artist, title); (None, query) when there is no separator."""
    parts = re.split(r"\s+[-\u2013\u2014:]\s+", query.strip(), maxsplit=1)
    return (parts[0], parts[1]) if len(parts) == 2 and parts[0] and parts[1] else (None, query)


def artist_adjust(query, result):
    """-6 when the result is by someone else (covers, tributes); small bonus for the right artist."""
    artist, _ = split_query(query)
    wanted = _words(artist)
    if not wanted:
        return 0.0
    cover = len(wanted & _words(result.get("artists"))) / len(wanted)
    if cover < 0.5 and result.get("platform") in UPLOADER_PLATFORMS:
        cover = len(wanted & _words(result.get("name"))) / len(wanted)  # "Artist - Title" uploads
    return 0.3 if cover >= 0.5 else -6.0


def rank_candidates(query, results, min_match=0.75):
    """Keep results that match the query, best quality first. Title and length break near-ties."""
    kept = []
    for r in results:
        m = match_score(query, r)
        if m >= min_match:
            kept.append((r, m))
    durations = sorted(d for d in (duration_s(r) for r, _ in kept) if d)
    typical = durations[len(durations) // 2] if durations else None  # most uploads are the album length
    out = []
    for r, m in kept:
        q = quality_rank(r)
        d = duration_s(r)
        off = min(abs(d - typical) / typical, 1.0) if d and typical else 0.0
        out.append({**r, "match": round(m, 2), "quality_rank": q, "score": round(q + m + title_adjust(query, r) + artist_adjust(query, r) - 0.5 * off, 3)})
    return sorted(out, key=lambda c: c["score"], reverse=True)


AUDIO_EXT = {".flac", ".mp3", ".m4a", ".opus", ".ogg", ".wav", ".aac", ".alac", ".webm", ".mp4"}
SINGLE_SEARCH_TIMEOUT = 120  # when --platforms names the services: the caller chose to wait for them
SEARCH_TIMEOUT = 60  # seconds per service, so one slow service cannot lose the rest


NOT_CONFIGURED_RE = re.compile(r"not (?:been )?configured|no settings for|missing from settings", re.I)
AUTH_RE = re.compile(r"authentication is required|login (?:is )?required|not logged in|invalid (?:credentials|login)", re.I)


def run_orpheus(args, timeout, stop_on=AUTH_RE):
    """(exit code, output). A timeout returns code -1 and a short message instead of raising.
    The run is stopped as soon as a line matches stop_on (a missing login is not going to fix itself)."""
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "OLIPHEUS_KEEP_LOSSY": "1"}
    if find_orpheus_py():
        env["ORPHEUS_PY"] = find_orpheus_py()  # olipheus_cli.py reads this
    proc = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "olipheus_cli.py"), "--no-progress", *args],
        cwd=HERE, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
    )
    lines, hit = [], threading.Event()

    def pump():
        for line in proc.stdout:
            lines.append(line.rstrip("\n"))
            if stop_on and stop_on.search(line):
                hit.set()

    t = threading.Thread(target=pump, daemon=True)
    t.start()
    deadline = time.monotonic() + timeout
    while proc.poll() is None and not hit.is_set():
        if time.monotonic() > deadline:
            proc.kill()
            return -1, f"Timed out after {timeout} s"
        time.sleep(0.2)
    if hit.is_set() and proc.poll() is None:
        proc.kill()
    proc.wait()
    t.join(2)
    return proc.returncode, "\n".join(lines).strip()


# Not music sources: lyrics-only services and the template module.
EXCLUDE_DEFAULT = {"example", "musixmatch", "genius", "lrclib"}


def installed_platforms():
    """Module folders next to orpheus.py (each is a service)."""
    root = os.path.join(os.path.dirname(find_orpheus_py() or ""), "modules")
    try:
        return sorted(d for d in os.listdir(root) if os.path.isfile(os.path.join(root, d, "interface.py")))
    except OSError:
        return []


def error_lines(code, out, platform=None):
    """Problems worth showing: per-service errors, plus a crash or timeout (last line of the traceback)."""
    prefix = f"{platform}: " if platform else ""
    lines = [prefix + l for l in out.splitlines() if l.startswith("Error searching") or "Exception" in l]
    auth = next((l.strip() for l in out.splitlines() if AUTH_RE.search(l)), None)
    if auth:
        lines.append(f"{prefix}Login required: {auth}")
    elif code == -1:
        lines.append(prefix + out)
    elif "Traceback (most recent call last)" in out or code != 0:
        last = next((l for l in reversed(out.splitlines()) if l.strip()), "no output")
        msg = f"{prefix}Search failed (exit code {code}): {last.strip()}"
        if msg not in lines:
            lines.append(msg)
    return lines


def find_best(query, platforms=("all",)):
    if not find_orpheus_py():
        return {"query": query, "best": None, "candidates": [], "errors": [
            "orpheus.py not found: set ORPHEUS_PY, or put OrpheusDL beside this folder"]}
    skipped = []
    timeout = SEARCH_TIMEOUT if list(platforms) == ["all"] else SINGLE_SEARCH_TIMEOUT
    if list(platforms) == ["all"]:
        platforms = installed_platforms() or ["all"]
        platforms = [p for p in platforms if p not in EXCLUDE_DEFAULT] or platforms
    from concurrent.futures import ThreadPoolExecutor

    def one(platform):
        return platform, run_orpheus(["-ni", "search", platform, "track", query], timeout=SEARCH_TIMEOUT)

    results, errors, not_configured = [], [], []
    with ThreadPoolExecutor(max_workers=min(12, len(platforms))) as pool:
        for platform, (code, out) in pool.map(one, platforms):
            results += parse_search(out)
            if NOT_CONFIGURED_RE.search(out):
                not_configured.append(platform)  # nothing to fix here, so not an error
                continue
            errors += error_lines(code, out, platform if len(platforms) > 1 else None)
            if AUTH_RE.search(out):
                remember_login(platform, True)
                skipped.append(platform)
    candidates = rank_candidates(query, results)
    failed_now = login_failed_platforms() | set(skipped)
    for c in candidates:
        c["needs_login"] = c["platform"] in failed_now
    candidates.sort(key=lambda c: c["needs_login"])  # stable: services that can download come first
    shown = candidates[:8]
    for platform in {c["platform"] for c in candidates}:  # every service shows its best two, even when others score higher
        shown += [c for c in [c for c in candidates if c["platform"] == platform][:2] if c not in shown]
    shown.sort(key=lambda c: candidates.index(c))
    return {"query": query, "best": candidates[0] if candidates else None,
            "candidates": shown, "errors": errors, "needs_login": sorted(set(skipped)),
            "not_configured": sorted(set(not_configured))}


def default_output_dir():
    """The GUI's download folder, read from config/settings.json (only that one key)."""
    try:
        with open(os.path.join(HERE, "config", "settings.json"), encoding="utf-8") as f:
            return json.load(f)["global"]["general"]["download_path"]
    except (OSError, KeyError, ValueError, TypeError):
        return None


def _audio_files(folder):
    found = {}
    for root, _, names in os.walk(folder):
        for n in names:
            if os.path.splitext(n)[1].lower() in AUDIO_EXT:
                p = os.path.join(root, n)
                try:
                    found[p] = os.path.getmtime(p)
                except OSError:
                    pass
    return found


STATE = os.path.join(HERE, "config", "best_version_state.json")
LOGIN_MEMORY_S = 6 * 3600  # a service that refused our login is marked needs_login and ranked last for 6 hours


def _state():
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def login_failed_platforms():
    """Services that refused our login in the last few hours. They are ranked last, never skipped."""
    now = time.time()
    return {p for p, t in _state().get("login_failed", {}).items() if now - t < LOGIN_MEMORY_S}


def remember_login(platform, failed):
    state = _state()
    failed_map = state.setdefault("login_failed", {})
    if failed:
        failed_map[platform] = time.time()
    else:
        failed_map.pop(platform, None)
    try:
        os.makedirs(os.path.dirname(STATE), exist_ok=True)
        with open(STATE, "w", encoding="utf-8") as f:
            json.dump(state, f)
    except OSError:
        pass


def download_one(platform, media_id, output=None):
    """Download one track. ok is true only when a new audio file appeared; reason covers this run only."""
    folder = output or default_output_dir()
    if not folder:
        return {"ok": False, "files": [], "reason": "no output folder: pass --output or set the download path in OliPheus"}
    os.makedirs(folder, exist_ok=True)
    before = _audio_files(folder)
    error_sizes = {}
    for r, _, ns in os.walk(folder):
        if "error.txt" in ns:
            p = os.path.join(r, "error.txt")
            error_sizes[p] = os.path.getsize(p)
    started = time.time() - 2
    code, out = run_orpheus(["-o", folder, "download", platform, "track", media_id], timeout=3600)
    files = sorted(p for p, m in _audio_files(folder).items() if p not in before or m >= started)
    result = {"ok": bool(files), "exit_code": code, "files": files, "output": folder}
    if not files:
        new_text = ""
        for r, _, ns in os.walk(folder):
            if "error.txt" in ns:
                p = os.path.join(r, "error.txt")
                with open(p, encoding="utf-8", errors="replace") as f:
                    f.seek(min(error_sizes.get(p, 0), os.path.getsize(p)))
                    new_text += f.read()
        new_text = new_text.strip()[:300]
        reason = new_text or (error_lines(code, out) or [""])[-1].replace("Login required: ", "") or out[-300:] or "no audio file was written"
        result["reason"] = reason
        if AUTH_RE.search(new_text) or AUTH_RE.search(out):
            result["needs_login"] = True
            remember_login(platform, True)
    else:
        remember_login(platform, False)
    return result


def self_test():
    sample = ("1. Around the World |ARTIST|Daft Punk| |PLATFORM|deezer| [3:49] [1997]  |ID|1| |IMAGE|x|\n"
              "2. Around the World |ARTIST|Daft Punk| |PLATFORM|qobuz| [3:49] [1997] [FLAC 24-bit]  |ID|2|\n"
              "3. Around the World (Cover) |ARTIST|Someone| |PLATFORM|tidal| [3:49]  |ID|3|\n"
              "4. Random Song |ARTIST|Other| |PLATFORM|tidal| |ID|4|")
    ranked = rank_candidates("Daft Punk Around the World", parse_search(sample))
    assert [c["id"] for c in ranked][:2] == ["2", "1"], ranked  # hi-res label beats the service default
    assert all(c["id"] != "4" for c in ranked)  # unrelated song dropped
    assert quality_rank({"platform": "youtube", "details": ""}) == 2 and quality_rank({"platform": "qobuz", "details": ""}) == 5
    assert rank_candidates("nothing here", parse_search(sample)) == []
    crash = "Traceback (most recent call last):\n  File x\nModuleNotFoundError: No module named 'requests'"
    assert error_lines(1, crash) == ["Search failed (exit code 1): ModuleNotFoundError: No module named 'requests'"]
    assert error_lines(0, "Error searching qobuz: no login")[0].startswith("Error searching") and len(error_lines(0, "Error searching qobuz: no login")) == 1
    assert error_lines(0, "1. x |PLATFORM|a|") == []
    yt = lambda name, art, dur: f"1. {name} |ARTIST|{art}| |PLATFORM|youtube| [{dur}] |ID|{name[:3]}|"
    lines = "\n".join([yt("Around the World (Official Music Video)", "Daft Punk", "4:09"),
                       yt("Around the World (Official Audio)", "Daft Punk", "3:50"),
                       yt("Around the World (Lyrics)", "Lyrics Planet Daft Punk", "3:50"),
                       yt("Around the World (Bad Boy Edd Edit)", "Daft Punk", "6:10"),
                       yt("Around the World", "Daft Punk - Topic", "3:49")])
    ranked = rank_candidates("Daft Punk Around the World", parse_search(lines))
    assert ranked[0]["artists"].endswith("Topic") and "Official Audio" in ranked[1]["name"], [c["name"] for c in ranked]
    assert "Edit" in ranked[-1]["name"] or "Lyrics" in ranked[-1]["name"]
    lyr = parse_search(lines)[2]
    assert title_adjust("Around the World lyrics", lyr) == 0 and title_adjust("Around the World", lyr) < 0  # penalty only if not asked for
    apple = parse_search("1. Around the World (Remix) |ARTIST|Daft Punk| |PLATFORM|applemusic| [Mixed] [3:49] |ID|9|\n"
                         "2. Around the World |ARTIST|Daft Punk - Topic| |PLATFORM|youtube| [3:49] |ID|8|")
    assert rank_candidates("Daft Punk Around the World", apple)[0]["id"] == "8"  # remix on a better service loses
    import tempfile as _tf
    global STATE
    saved = STATE
    with _tf.TemporaryDirectory() as d:
        STATE = os.path.join(d, "config", "best_version_state.json")
        remember_login("qobuz", True)
        assert login_failed_platforms() == {"qobuz"}
        remember_login("qobuz", False)
        assert login_failed_platforms() == set()
    STATE = saved
    per = parse_search("\n".join(f"{i}. Around the World |ARTIST|Daft Punk| |PLATFORM|qobuz| [7:08] [FLAC] |ID|q{i}|" for i in range(1, 12))
                       + "\n12. Around the World (Official Video) |ARTIST|Daft Punk| |PLATFORM|youtube| [3:49] |ID|y1|")
    # find_best itself needs a real install; here check the selection rule on ranked data
    ranked = rank_candidates("Daft Punk Around the World", per)
    shown = ranked[:8] + [c for c in [c for c in ranked if c["platform"] == "youtube"][:2] if c not in ranked[:8]]
    assert any(c["platform"] == "youtube" for c in shown)
    assert error_lines(-1, "Timed out after 90 s", "qobuz") == ["qobuz: Timed out after 90 s"]
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        assert _audio_files(d) == {}
        open(os.path.join(d, "a.flac"), "wb").write(b"x")
        assert list(_audio_files(d)) == [os.path.join(d, "a.flac")]
    mix = parse_search("1. Around the World (Motorbass Vice Mix) |ARTIST|Daft Punk| |PLATFORM|qobuz| [7:50] |ID|1|\n"
                       "2. Around the World (Raw Dub) |ARTIST|Daft Punk| |PLATFORM|qobuz| [7:00] |ID|2|\n"
                       "3. Around the World (Extended Jam) |ARTIST|Daft Punk| |PLATFORM|qobuz| [8:00] |ID|4|\n"
                       "4. Around the World |ARTIST|Daft Punk| |PLATFORM|qobuz| [7:08] |ID|3|\n"
                       "5. Around the World (Remastered 2011) |ARTIST|Daft Punk| |PLATFORM|tidal| [7:08] |ID|5|")
    mix += parse_search("1. Around the World / Harder, Better, Faster, Stronger |ARTIST|Daft Punk| |PLATFORM|tidal| [5:43] |ID|6|")
    rk = rank_candidates("Daft Punk - Around the World", mix)
    assert [c["id"] for c in rk[:2]] != ["6", "3"] and {c["id"] for c in rk[:2]} == {"3", "5"}, [(c["id"], c["score"]) for c in rk]
    assert {c["id"] for c in rk[:2]} == {"3", "5"} and rk[2]["id"] == "4", [(c["id"], c["score"]) for c in rk]
    gz = parse_search("1. Feel Good Inc. |ARTIST|Gorillaz, De La Soul| |PLATFORM|applemusic| [3:41] |ID|1|\n"
                      "2. Feel Good Inc. |ARTIST|LAV8| |PLATFORM|tidal| [3:41] [Hi-Res] |ID|2|\n"
                      "3. Gorillaz - Feel Good Inc. |ARTIST|Some Uploader| |PLATFORM|youtube| [3:41] |ID|3|\n"
                      "4. Feel Good Inc. |ARTIST|Dorian Electra| |PLATFORM|deezer| [3:20] |ID|4|")
    g = rank_candidates("Gorillaz - Feel Good Inc.", gz)
    assert [c["id"] for c in g[:2]] == ["1", "3"], [(c["id"], c["score"]) for c in g]  # covers fall behind
    assert split_query("Daft Punk - Around the World") == ("Daft Punk", "Around the World") and split_query("Around")[0] is None
    claim = parse_search("1. Feel Good Inc. Extreme Quality FLAC file |ARTIST|Random| |PLATFORM|youtube| [3:41] |ID|1|\n"
                         "2. Feel Good Inc. (Official Video) |ARTIST|Gorillaz| |PLATFORM|youtube| [3:41] |ID|2|")
    assert quality_rank(claim[0]) == 2 and rank_candidates("Gorillaz - Feel Good Inc.", claim)[0]["id"] == "2"
    print("self-test ok")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("query", nargs="?")
    ap.add_argument("--platforms", default="all", help="comma-separated modules, default all installed")
    ap.add_argument("--download", action="store_true", help="download the best candidate (or --platform/--id)")
    ap.add_argument("--platform", help="direct download: service module name (skips the search)")
    ap.add_argument("--id", help="direct download: track id from an earlier search")
    ap.add_argument("--output", help="folder to download into")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        return self_test()
    sys.stdout.reconfigure(encoding="utf-8")
    if a.platform or a.id:
        if not (a.platform and a.id and a.download):
            ap.error("direct mode needs --platform, --id and --download")
        print(json.dumps({"platform": a.platform, "id": a.id, "download": download_one(a.platform.lower(), a.id, a.output)}, ensure_ascii=False))
        return
    if not a.query:
        ap.error("give a query")
    result = find_best(a.query, [p.strip().lower() for p in a.platforms.split(",") if p.strip()])
    if a.download:
        result["attempts"] = []
        for cand in result["candidates"][:5]:  # fall through to the next one when a service fails (not logged in...)
            d = download_one(cand["platform"], cand["id"], a.output)
            result["attempts"].append({"platform": cand["platform"], "id": cand["id"], "name": cand["name"], **d})
            if d["ok"]:
                result["download"] = {**d, "platform": cand["platform"], "id": cand["id"], "name": cand["name"]}
                break
        else:
            result["download"] = {"ok": False, "files": [], "reason": (result["attempts"][-1]["reason"] if result["attempts"] else "no matching result to download")}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
