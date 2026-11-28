"""MCP server that lets Claude (or any MCP client) search and download with OrpheusDL.

It runs the OrpheusDL CLI (orpheus.py) as a subprocess from this folder, so it uses
the same config/settings.json and logins as the GUI.

Setup: pip install -r requirements-mcp.txt, then register this file with your MCP
client (see .mcp.json). Set ORPHEUS_PY if orpheus.py is not next to this file.
"""
import os
import re
import subprocess
import sys

from mcp.server.mcpserver import MCPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ORPHEUS_PY = os.environ.get("ORPHEUS_PY", os.path.join(HERE, "orpheus.py"))
SEARCH_TYPES = ("track", "album", "playlist", "artist")
# Search result line format printed by orpheus.py, e.g.
# "1. Song |ARTIST|Band| |PLATFORM|qobuz| [3:21] [2020]  |ID|123| |IMAGE|https://...|"
RESULT_RE = re.compile(r"^(\d+)\. (.*?) (?:\|ARTIST\|(.*?)\| )?\|PLATFORM\|(.*?)\|(.*)$")

mcp = MCPServer("orpheusdl")


def run_orpheus(args: list[str], timeout: int) -> tuple[int, str]:
    if not os.path.isfile(ORPHEUS_PY):
        raise RuntimeError(f"orpheus.py not found at {ORPHEUS_PY}. Set the ORPHEUS_PY environment variable.")
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    proc = subprocess.run(
        # olipheus_cli.py applies the same patches as the GUI, then runs orpheus.py.
        [sys.executable, os.path.join(HERE, "olipheus_cli.py"), "--no-progress", *args],
        cwd=HERE, env=env, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
    )
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def parse_search(output: str) -> list[dict]:
    results = []
    for line in output.splitlines():
        m = RESULT_RE.match(line.strip())
        if not m:
            continue
        index, name, artists, platform, rest = m.groups()
        tag = lambda key: (re.search(rf"\|{key}\|(.*?)\|", rest) or [None, None])[1]
        details = re.sub(r"\|(ID|IMAGE)\|.*?\|", "", rest).strip()
        results.append({
            "index": int(index), "name": name, "artists": artists, "platform": platform,
            "id": tag("ID"), "details": details, "image_url": tag("IMAGE"),
        })
    return results


@mcp.tool()
def search(query: str, platform: str = "all", media_type: str = "track") -> dict:
    """Search music services through OrpheusDL.

    platform: a module name such as qobuz, tidal, deezer, spotify, applemusic, beatport,
    soundcloud, youtube, amazonmusic, or "all" for every enabled service.
    media_type: track, album, playlist or artist.
    Returns results with platform, media type and id: pass those to download().
    """
    media_type = media_type.lower()
    if media_type not in SEARCH_TYPES:
        raise ValueError(f"media_type must be one of {', '.join(SEARCH_TYPES)}")
    code, out = run_orpheus(["-ni", "search", platform.lower(), media_type, query], timeout=180)
    results = parse_search(out)
    for r in results:
        r["media_type"] = media_type
    # Errors per service (missing login etc.) are kept so the caller can explain them.
    errors = [l for l in out.splitlines() if l.startswith("Error searching") or "Exception" in l]
    if not results:
        return {"results": [], "errors": errors, "output": out[-3000:]}
    return {"results": results, "errors": errors}


@mcp.tool()
def download(
    url: str = "",
    platform: str = "",
    media_type: str = "",
    media_id: str = "",
    quality: str = "",
    output_path: str = "",
) -> dict:
    """Download music with OrpheusDL.

    Give either a share URL (url), or platform + media_type + media_id from search().
    quality (optional): overrides the configured quality for this run,
    e.g. hifi, lossless, high, low, atmos.
    output_path (optional): folder to save into; default is the GUI's download path.
    Blocks until the download finishes (up to 1 hour) and returns the end of the log.
    """
    if url:
        args = [url]
    elif platform and media_type and media_id:
        args = ["download", platform.lower(), media_type.lower(), media_id]
    else:
        raise ValueError("Give url, or platform + media_type + media_id.")
    if quality:
        args = ["-q", quality, *args]
    if output_path:
        args = ["-o", output_path, *args]
    # shortcut: synchronous call capped at 1h; switch to a background job + status tool if clients time out.
    code, out = run_orpheus(args, timeout=3600)
    return {"ok": code == 0, "exit_code": code, "log_tail": out[-4000:]}


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        sample = ("1. Song Name |ARTIST|Band A, Band B| |PLATFORM|qobuz| [3:21] [2020]  |ID|12345| |IMAGE|https://x/y.jpg|\n"
                  "2. Some Artist |PLATFORM|tidal| |ID|999|\nSearching... Please wait.")
        r = parse_search(sample)
        assert len(r) == 2, r
        assert r[0] == {"index": 1, "name": "Song Name", "artists": "Band A, Band B", "platform": "qobuz",
                        "id": "12345", "details": "[3:21] [2020]", "image_url": "https://x/y.jpg"}, r[0]
        assert r[1]["artists"] is None and r[1]["id"] == "999" and r[1]["image_url"] is None, r[1]
        print("self-test ok")
    else:
        mcp.run()
