"""Build one playlist per genre for an MP3 player folder.

Usage: python player_playlists.py <player folder>

Reads the genre tag of every track in the folder and writes "Genre - <name>.m3u" files
at its top level, with paths relative to that folder (what portable players follow).
Tracks are ordered by artist, album, disc and track number. Genre playlists from an
earlier run whose genre no longer exists are removed. Other playlists are not touched.
"""
import os
import re
import sys

import mutagen

PREFIX = "Genre - "
AUDIO = {".mp3", ".flac", ".m4a", ".ogg", ".opus", ".wma", ".wav", ".aac"}


def _first(tags, key):
    v = tags.get(key) if tags else None
    return str(v[0]).strip() if v else ""


def _number(text):
    m = re.match(r"\s*(\d+)", text or "")
    return int(m.group(1)) if m else 0


def split_genres(values):
    out = []
    for v in values or []:
        out += [g.strip() for g in re.split(r"[;\x00]", str(v)) if g.strip()]
    return out


def safe_name(name):
    return re.sub(r'[\\/:*?"<>|]', "-", name).strip(" .") or "Unknown"


def read_track(path):
    try:
        f = mutagen.File(path, easy=True)
    except Exception:
        return None
    tags = f.tags if f is not None else None
    if not tags:
        return None
    return {
        "genres": split_genres(tags.get("genre")),
        "sort": (
            (_first(tags, "albumartist") or _first(tags, "artist")).lower(),
            _first(tags, "album").lower(),
            _number(_first(tags, "discnumber")),
            _number(_first(tags, "tracknumber")),
            _first(tags, "title").lower(),
        ),
    }


def encode(text):
    """Plain Windows-1252 when possible (widest player support), otherwise UTF-8 with BOM."""
    try:
        return text.encode("cp1252")
    except UnicodeEncodeError:
        return text.encode("utf-8-sig")


MIN_SONGS = 2  # a genre with fewer songs is folded into its parent genre, or "Other"
WORD_ALIASES = {"alt": "alternative", "rnb": "rb"}


def genre_key(name):
    """'Alt. Rock' and 'Alternative Rock' -> 'alternativerock'; 'Hip Hop' and 'Hip-Hop' -> 'hiphop'."""
    return "".join(WORD_ALIASES.get(w, w) for w in re.findall(r"[a-z0-9]+", name.lower()))


def tidy(genres):
    """Merge spellings of one genre, then fold small genres into a parent ('Bedroom Pop' -> 'Pop').

    genres: {name: [(sort key, rel path)]}. Returns {display name: set of (sort key, rel path)}.
    """
    merged = {}  # key -> {display: items}
    for name, items in genres.items():
        merged.setdefault(genre_key(name), {}).setdefault(name, []).extend(items)
    groups = {}
    for key, variants in merged.items():
        display = max(variants, key=lambda v: (len(variants[v]), not v.islower()))  # most-used spelling
        groups[key] = (display, set().union(*map(set, variants.values())))
    big = {k for k, (_, items) in groups.items() if len({rel for _, rel in items}) >= MIN_SONGS}
    out = {}
    for key, (display, items) in groups.items():
        if key not in big:
            parents = [p for p in big if p != key and key.endswith(p)]
            display = groups[max(parents, key=len)][0] if parents else "Other"
        out.setdefault(display, set()).update(items)
    return out


def build(folder):
    genres = {}  # lower-case genre -> (display name, [(sort key, relative path)])
    untagged = 0
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in files:
            if os.path.splitext(name)[1].lower() not in AUDIO or name.startswith("~syncthing~"):
                continue
            path = os.path.join(root, name)
            track = read_track(path)
            if not track or not track["genres"]:
                untagged += 1
                continue
            rel = os.path.relpath(path, folder)
            for g in track["genres"]:
                display, items = genres.setdefault(g.lower(), (g, []))
                if display.islower() and not g.islower():
                    genres[g.lower()] = (g, items)  # prefer "Rock" over "rock" for the file name
                items.append((track["sort"], rel))

    playlists = tidy({display: items for display, items in genres.values()})
    written = set()
    for display, items in playlists.items():
        fname = PREFIX + safe_name(display) + ".m3u"
        lines = list(dict.fromkeys(rel for _, rel in sorted(items)))
        data = encode("\r\n".join(lines) + "\r\n")
        target = os.path.join(folder, fname)
        if not (os.path.isfile(target) and open(target, "rb").read() == data):
            with open(target, "wb") as out:  # only rewrite when changed, so the sync copies nothing new
                out.write(data)
        written.add(fname.lower())

    for name in os.listdir(folder):
        if name.startswith(PREFIX) and name.lower().endswith(".m3u") and name.lower() not in written:
            os.remove(os.path.join(folder, name))
    return {display: len(items) for display, items in playlists.items()}, untagged


def _self_test():
    s = lambda *rels: [((r,), r) for r in rels]
    got = tidy({"Alt. Rock": s("a", "b"), "Alternative Rock": s("c", "d", "e"), "Hip Hop": s("f"),
                "Hip-Hop": s("g", "h"), "Alternative Hip Hop": s("i"), "Bedroom Pop": s("j"),
                "Pop": s("k", "l"), "Trap Metal": s("m")})
    names = {k: sorted(r for _, r in v) for k, v in got.items()}
    assert names == {"Alternative Rock": ["a", "b", "c", "d", "e"], "Hip-Hop": ["f", "g", "h", "i"],
                     "Pop": ["j", "k", "l"], "Other": ["m"]}, names
    print("self-test ok")


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        sys.exit(_self_test())
    if len(sys.argv) != 2 or not os.path.isdir(sys.argv[1]):
        sys.exit(__doc__)
    counts, untagged = build(sys.argv[1])
    print(f"Genre playlists: {len(counts)} written; {untagged} track(s) have no genre tag.")
