"""OrpheusDL module for the Internet Archive (archive.org), part of Discus Downloader.

Only curated free music is offered: Netlabels and Free Music Archive items with a
Creative Commons licence, and the Live Music Archive (etree; bands that allow taping),
minus stream-only items. See OPEN_FILTER and is_open().
An item is an album; its original audio files are the tracks. FLAC is preferred,
then MP3, then Ogg Vorbis. No login needed.
"""
import re
import urllib.parse

import requests

from utils.models import *

USER_AGENT = "DiscusDownloader/2.0.4 ( https://github.com/StoutCrow/OliPheus )"
# Only curated free-music collections. Open "community" uploads are excluded: there the uploader
# picks the licence, and commercial albums show up marked Creative Commons. The Live Music Archive
# (etree) holds bands that allow taping and trading; its stream_only items (e.g. Grateful Dead
# soundboards) may be streamed but not downloaded, so they are excluded too.
TRUSTED_CC_COLLECTIONS = {"netlabels", "freemusicarchive"}
LIVE_MUSIC_ARCHIVE = "etree"
OPEN_FILTER = (
    "(mediatype:audio OR mediatype:etree) AND -collection:stream_only AND "
    "((collection:(netlabels OR freemusicarchive) AND licenseurl:*creativecommons.org*) OR collection:etree)"
)
MAX_CACHED_ITEMS = 64
FORMATS = {  # IA format name -> (codec, preference; lower is better)
    "24bit Flac": (CodecEnum.FLAC, 0),
    "Flac": (CodecEnum.FLAC, 1),
    "VBR MP3": (CodecEnum.MP3, 2),
    "MP3": (CodecEnum.MP3, 2),
    "128Kbps MP3": (CodecEnum.MP3, 3),
    "64Kbps MP3": (CodecEnum.MP3, 4),
    "Ogg Vorbis": (CodecEnum.VORBIS, 5),
}
SEP = "::"  # track id = identifier::quoted file name (quoted, so no '/' ends up in the id)

module_information = ModuleInformation(
    service_name="Internet Archive",
    module_supported_modes=ModuleModes.download,
    global_settings={},
    session_settings={},
    netlocation_constant="archive\\.org",
    login_behaviour=ManualEnum.manual,
    url_decoding=ManualEnum.manual,
    test_url="https://archive.org/details/Jazz_Sampler-9619",
)


def _collections(meta):
    c = meta.get("collection") or []
    return set(c if isinstance(c, list) else [c])


def is_open(meta):
    """True only for items Discus Downloader may download: see OPEN_FILTER (same rules, checked per item)."""
    cols = _collections(meta)
    if "stream_only" in cols:
        return False
    if LIVE_MUSIC_ARCHIVE in cols:
        return True
    return bool(cols & TRUSTED_CC_COLLECTIONS) and (licence_label(meta) or "").startswith(("CC ", "Public"))


def licence_label(meta):
    """Short licence name for display, or None when there is none."""
    url = _first(meta.get("licenseurl")) or ""
    host = urllib.parse.urlparse(url.strip().lower()).netloc
    if host in ("creativecommons.org", "www.creativecommons.org"):
        path = urllib.parse.urlparse(url.lower()).path
        if path.startswith("/publicdomain/"):
            return "Public domain"
        m = re.match(r"/licenses/([a-z\-]+)/([\d.]+)", path)
        if m:
            return f"CC {m.group(1).upper()} {m.group(2)}"
    if LIVE_MUSIC_ARCHIVE in _collections(meta):
        return "Live Music Archive"
    return None


def pick_tracks(files):
    """The item's songs in its single best audio format, in album order. Returns [(file, codec)].

    One format per item, so a show uploaded as both 24-bit and 16-bit FLAC is not listed twice.
    Originals are preferred; derivatives are used only when no original is a supported format
    (e.g. live shows uploaded as SHN with FLAC made from them).
    """
    usable = [f for f in files if f.get("format") in FORMATS and f.get("private") != "true"]
    pool = [f for f in usable if f.get("source") == "original"] or usable
    if not pool:
        return []
    best = min(FORMATS[f["format"]][1] for f in pool)
    chosen = [f for f in pool if FORMATS[f["format"]][1] == best]

    def order(f):
        n = str(f.get("track") or "").split("/")[0]
        return (0, int(n), f["name"]) if n.isdigit() and int(n) > 0 else (1, 0, f["name"])

    return [(f, FORMATS[f["format"]][0]) for f in sorted(chosen, key=order)]


def _first(v):
    return (v[0] if v else None) if isinstance(v, list) else v


def _year(meta):
    m = re.match(r"\d{4}", str(meta.get("year") or meta.get("date") or ""))
    return int(m.group()) if m else None


class ModuleInterface:
    def __init__(self, module_controller: ModuleController):
        self.module_controller = module_controller
        self.http = requests.Session()
        self.http.headers["User-Agent"] = USER_AGENT
        self._items = {}

    # ---- archive.org API ----
    def _search(self, query, rows, fields=("identifier", "title", "creator", "year", "date", "licenseurl", "format", "collection")):
        words = query.split() if isinstance(query, str) else query
        # Quote each word so user text (AND, -x, AC/DC, ...) is never read as search syntax.
        words = [re.sub(r'["\\]', "", w) for w in words]
        words = [w for w in words if re.search(r"\w", w)]
        if not words:
            return []
        # Every word must appear in the item's title or creator.
        match = " AND ".join(f'(title:"{w}" OR creator:"{w}")' for w in words)
        q = f"{match} AND {OPEN_FILTER}"
        params = [("q", q), ("rows", str(rows)), ("output", "json"), ("sort[]", "downloads desc")] + [("fl[]", f) for f in fields]
        r = self.http.get("https://archive.org/advancedsearch.php", params=params, timeout=20)
        r.raise_for_status()
        return r.json()["response"]["docs"]

    def _item(self, identifier):
        if identifier not in self._items:
            r = self.http.get(f"https://archive.org/metadata/{urllib.parse.quote(identifier)}", timeout=20)
            r.raise_for_status()
            data = r.json()
            if not data.get("metadata"):
                raise self.module_controller.module_error(f"Internet Archive item not found: {identifier}")
            if not is_open(data["metadata"]):
                raise self.module_controller.module_error(
                    f"{identifier} is not in a free-music collection Discus Downloader trusts (Live Music Archive, "
                    "Netlabels or Free Music Archive with a Creative Commons licence), or is stream-only, so it is skipped.")
            if len(self._items) >= MAX_CACHED_ITEMS:
                self._items.clear()  # live shows can have large metadata; keep a long GUI session's memory flat
            self._items[identifier] = data
        return self._items[identifier]

    # ---- OrpheusDL interface ----
    def custom_url_parse(self, link):
        parts = [p for p in urllib.parse.urlparse(link).path.split("/") if p]
        if len(parts) >= 2 and parts[0] in ("details", "download"):
            identifier = parts[1]
            if parts[0] == "download" and len(parts) >= 3:
                name = urllib.parse.unquote("/".join(parts[2:]))
                return MediaIdentification(DownloadTypeEnum.track, identifier + SEP + urllib.parse.quote(name, safe=""))
            return MediaIdentification(DownloadTypeEnum.album, identifier)
        raise self.module_controller.module_error(f"Not an archive.org item link: {link}")

    def search(self, query_type: DownloadTypeEnum, query: str, track_info: TrackInfo = None, limit: int = 10):
        if query_type is DownloadTypeEnum.album:
            return [self._album_result(d) for d in self._search(query, limit)]
        if query_type is DownloadTypeEnum.artist:
            seen, out = set(), []
            for d in self._search(query, 50, fields=("creator",)):
                name = _first(d.get("creator"))
                if name and name.lower() not in seen:
                    seen.add(name.lower())
                    out.append(SearchResult(result_id=name, name=name))
            return out[:limit]
        if query_type is DownloadTypeEnum.track:
            # archive.org searches items, not songs. Find items using the leading words
            # (e.g. 'kevin macleod'), then keep songs whose title has the rest ('canon').
            # At most 3 tries (all words, first two, first one) to keep 'All' searches fast.
            words = query.split()
            for k in sorted({len(words), min(2, len(words)), 1} - {0}, reverse=True):
                out = self._track_results(self._search(words[:k], 3), [w.lower() for w in words[k:]], limit)
                if out:
                    return out
            return []
        return []

    def _track_results(self, docs, rest, limit):
        """Songs from these items whose title contains every word in rest."""
        out = []
        for d in docs:
            try:
                item = self._item(d["identifier"])
            except Exception:
                continue
            meta = item["metadata"]
            for f, codec in pick_tracks(item["files"]):
                song = (f.get("title") or f["name"]).lower()
                if rest and not all(w in song for w in rest):
                    continue
                out.append(SearchResult(
                    result_id=d["identifier"] + SEP + urllib.parse.quote(f["name"], safe=""),
                    name=f.get("title") or f["name"].rsplit(".", 1)[0],
                    artists=[f.get("artist") or f.get("creator") or _first(meta.get("creator")) or "Unknown"],
                    year=str(_year(meta) or ""),
                    duration=int(float(f["length"])) if re.match(r"^[\d.]+$", str(f.get("length") or "")) else None,
                    image_url=f"https://archive.org/services/img/{d['identifier']}",
                    additional=["FLAC 24-bit" if f["format"] == "24bit Flac" else codec_data[codec].pretty_name, licence_label(meta)],
                ))
                if len(out) >= limit:
                    return out
        return out

    def _album_result(self, d):
        formats = d.get("format") or []
        fmt = "FLAC 24-bit" if "24bit Flac" in formats else "FLAC" if "Flac" in formats else "MP3"
        return SearchResult(
            result_id=d["identifier"],
            name=d.get("title") or d["identifier"],
            artists=[_first(d.get("creator")) or "Unknown"],
            year=str(_year(d) or ""),
            image_url=f"https://archive.org/services/img/{d['identifier']}",
            additional=[fmt, licence_label(d)],
            extra_kwargs={"data": {d["identifier"]: d}},
        )

    def get_album_info(self, album_id: str, data=None, **kwargs) -> AlbumInfo:
        item = self._item(album_id)
        meta = item["metadata"]
        tracks = [album_id + SEP + urllib.parse.quote(f["name"], safe="") for f, _ in pick_tracks(item["files"])]
        if not tracks:
            raise self.module_controller.module_error(f"{album_id} has no downloadable audio files.")
        return AlbumInfo(
            name=_first(meta.get("title")) or album_id,
            artist=_first(meta.get("creator")) or _first(meta.get("artist")) or "Unknown",
            tracks=tracks,
            release_year=_year(meta),
            cover_url=f"https://archive.org/services/img/{album_id}",
            all_track_cover_jpg_url=f"https://archive.org/services/img/{album_id}",
            description=licence_label(meta),
        )

    def get_artist_info(self, artist_id: str, get_credited_albums: bool = False, **kwargs) -> ArtistInfo:
        docs = self._search(f'"{artist_id}"', 100, fields=("identifier", "creator"))
        albums = [d["identifier"] for d in docs if (_first(d.get("creator")) or "").lower() == artist_id.lower()]
        return ArtistInfo(name=artist_id, albums=albums)

    def get_track_info(self, track_id: str, quality_tier: QualityEnum, codec_options: CodecOptions, data=None, **kwargs) -> TrackInfo:
        identifier, quoted = track_id.split(SEP, 1)
        name = urllib.parse.unquote(quoted)
        item = self._item(identifier)
        meta = item["metadata"]
        tracks = pick_tracks(item["files"])
        index = next((i for i, (f, _) in enumerate(tracks) if f["name"] == name), None)
        if index is None:
            raise self.module_controller.module_error(f"{name} is not an original audio file in {identifier}.")
        f, codec = tracks[index]
        artist = f.get("artist") or f.get("creator") or _first(meta.get("creator")) or "Unknown"
        length = str(f.get("length") or "")
        return TrackInfo(
            name=f.get("title") or name.rsplit("/", 1)[-1].rsplit(".", 1)[0],
            album=f.get("album") or _first(meta.get("title")) or identifier,
            album_id=identifier,
            artists=[artist],
            tags=Tags(
                album_artist=_first(meta.get("creator")) or artist,
                track_number=index + 1,
                total_tracks=len(tracks),
                release_date=str(meta.get("date") or "")[:10] if re.match(r"\d{4}-\d{2}-\d{2}", str(meta.get("date") or "")) else None,
                copyright=meta.get("licenseurl"),
                track_url=f"https://archive.org/details/{identifier}",
            ),
            codec=codec,
            cover_url=f"https://archive.org/services/img/{identifier}",
            release_year=_year(meta),
            duration=int(float(length)) if re.match(r"^[\d.]+$", length) else None,
            id=track_id,
            bit_depth=24 if f["format"] == "24bit Flac" else 16 if codec is CodecEnum.FLAC else None,
            sample_rate=None,
            download_extra_kwargs={"file_url": f"https://archive.org/download/{urllib.parse.quote(identifier)}/{urllib.parse.quote(name)}"},
        )

    def get_track_download(self, file_url, **kwargs):
        return TrackDownloadInfo(download_type=DownloadEnum.URL, file_url=file_url, file_url_headers={"User-Agent": USER_AGENT})
