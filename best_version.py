"""Find the highest-quality version of a song across the services OrpheusDL has set up.

Headless: no window needed, so Discus Desktop can run it as a background process.

Usage:
  python best_version.py "Artist - Title" [--platforms qobuz,tidal,...] [--download] [--output DIR]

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

HERE = os.path.dirname(os.path.abspath(__file__))
ORPHEUS_PY = os.environ.get("ORPHEUS_PY", os.path.join(HERE, "orpheus.py"))
sys.path.insert(0, HERE)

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
    text = f'{result.get("name", "")} {result.get("details", "")}'
    for pattern, rank in LABEL_RANK:
        if pattern.search(text):
            return rank
    return SERVICE_RANK.get(result.get("platform", ""), 1)


def rank_candidates(query, results, min_match=0.75):
    """Keep results that match the query, best quality first (closer match breaks ties)."""
    out = []
    for r in results:
        m = match_score(query, r)
        if m >= min_match:
            q = quality_rank(r)
            out.append({**r, "match": round(m, 2), "quality_rank": q, "score": q + m})
    return sorted(out, key=lambda c: c["score"], reverse=True)


def run_orpheus(args, timeout):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    proc = subprocess.run(
        [sys.executable, os.path.join(HERE, "olipheus_cli.py"), "--no-progress", *args],
        cwd=HERE, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def error_lines(code, out):
    """Problems worth showing: per-service errors, plus a crash (exit code, traceback's last line)."""
    lines = [l for l in out.splitlines() if l.startswith("Error searching") or "Exception" in l]
    if "Traceback (most recent call last)" in out or code != 0:
        last = next((l for l in reversed(out.splitlines()) if l.strip()), "no output")
        msg = f"Search failed (exit code {code}): {last.strip()}"
        if msg not in lines:
            lines.append(msg)
    return lines


def find_best(query, platforms=("all",)):
    results, errors = [], []
    for platform in platforms:
        code, out = run_orpheus(["-ni", "search", platform, "track", query], timeout=180)
        results += parse_search(out)
        errors += error_lines(code, out)
    candidates = rank_candidates(query, results)
    return {"query": query, "best": candidates[0] if candidates else None,
            "candidates": candidates[:10], "errors": errors}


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
    print("self-test ok")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("query", nargs="?")
    ap.add_argument("--platforms", default="all", help="comma-separated modules, default all enabled")
    ap.add_argument("--download", action="store_true", help="download the best candidate")
    ap.add_argument("--output", help="folder to download into")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        return self_test()
    if not a.query:
        ap.error("give a query")
    sys.stdout.reconfigure(encoding="utf-8")
    result = find_best(a.query, [p.strip().lower() for p in a.platforms.split(",") if p.strip()])
    if a.download and result["best"]:
        b = result["best"]
        args = ["download", b["platform"], "track", b["id"]]
        if a.output:
            args = ["-o", a.output, *args]
        code, out = run_orpheus(args, timeout=3600)
        result["download"] = {"ok": code == 0, "exit_code": code, "log_tail": out[-2000:]}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
