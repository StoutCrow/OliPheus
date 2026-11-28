"""OrpheusDL module for the Internet Archive (archive.org), part of OliPheus.

Only openly licensed audio is offered: items with a Creative Commons or public-domain
licence, plus the Live Music Archive (collection etree, taper-friendly bands).
An item is an album; its original audio files are the tracks. FLAC is preferred,
then MP3, then Ogg Vorbis. No login needed.
"""
import re
import urllib.parse

import requests

from utils.models import *

USER_AGENT = "OliPheus/2.0.3 ( https://github.com/StoutCrow/OliPheus )"
OPEN_FILTER = "(licenseurl:*creativecommons.org* OR licenseurl:*publicdomain* OR collection:etree)"
FORMATS = {  # IA format name -> (codec, preference; lower is better)
    "Flac": (CodecEnum.FLAC, 0),
    "24bit Flac": (CodecEnum.FLAC, 0),
    "VBR MP3": (CodecEnum.MP3, 1),
    "MP3": (CodecEnum.MP3, 1),
    "128Kbps MP3": (CodecEnum.MP3, 2),
    "64Kbps MP3": (CodecEnum.MP3, 3),
    "Ogg Vorbis": (CodecEnum.VORBIS, 4),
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


def licence_label(meta):
    url = (meta.get("licenseurl") or "").lower()
    if "publicdomain" in url:
        return "Public domain"
    m = re.search(r"licenses/([a-z\-]+)/([\d.]+)", url)
    if m:
        return f"CC {m.group(1).upper()} {m.group(2)}"
    collections = meta.get("collection") or []
    if "etree" in (collections if isinstance(collections, list) else [collections]):
        return "Live Music Archive"
    return None


def pick_tracks(files):
    """Original audio files, one per song, best format first. Returns [(file, codec)] in album order."""
    best = {}
    for f in files:
        fmt = FORMATS.get(f.get("format"))
        if not fmt or f.get("source") != "original" or f.get("private") == "true":
            continue
        stem = f["name"].rsplit(".", 1)[0]
        if stem not in best or fmt[1] < best[stem][1][1]:
            best[stem] = (f, fmt)

    def order(item):
        f = item[0]
        n = str(f.get("track") or "").split("/")[0]
        return (0, int(n), f["name"]) if n.isdigit() and int(n) > 0 else (1, 0, f["name"])

    return [(f, fmt[0]) for f, fmt in sorted(best.values(), key=order)]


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
        terms = re.sub(r'[():"\\]', " ", query).strip()
        q = f"(title:({terms}) OR creator:({terms})) AND mediatype:audio AND -collection:podcasts AND {OPEN_FILTER}"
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
            if not licence_label(data["metadata"]):
                raise self.module_controller.module_error(
                    f"{identifier} is not openly licensed (no Creative Commons, public-domain or Live Music Archive tag), so OliPheus skips it.")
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
            # archive.org searches items, not songs: list the songs of the best-matching items.
            out = []
            for d in self._search(query, 3):
                try:
                    item = self._item(d["identifier"])
                except Exception:
                    continue
                meta = item["metadata"]
                for f, codec in pick_tracks(item["files"]):
                    out.append(SearchResult(
                        result_id=d["identifier"] + SEP + urllib.parse.quote(f["name"], safe=""),
                        name=f.get("title") or f["name"].rsplit(".", 1)[0],
                        artists=[f.get("artist") or f.get("creator") or _first(meta.get("creator")) or "Unknown"],
                        year=str(_year(meta) or ""),
                        duration=int(float(f["length"])) if re.match(r"^[\d.]+$", str(f.get("length") or "")) else None,
                        image_url=f"https://archive.org/services/img/{d['identifier']}",
                        additional=[codec_data[codec].pretty_name, licence_label(meta)],
                    ))
                    if len(out) >= limit:
                        return out
            return out
        return []

    def _album_result(self, d):
        flac = "Flac" in (d.get("format") or []) or "24bit Flac" in (d.get("format") or [])
        return SearchResult(
            result_id=d["identifier"],
            name=d.get("title") or d["identifier"],
            artists=[_first(d.get("creator")) or "Unknown"],
            year=str(_year(d) or ""),
            image_url=f"https://archive.org/services/img/{d['identifier']}",
            additional=["FLAC" if flac else "MP3", licence_label(d)],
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
            bit_depth=None if codec is not CodecEnum.FLAC else 16,
            sample_rate=None,
            download_extra_kwargs={"file_url": f"https://archive.org/download/{urllib.parse.quote(identifier)}/{urllib.parse.quote(name)}"},
        )

    def get_track_download(self, file_url, **kwargs):
        return TrackDownloadInfo(download_type=DownloadEnum.URL, file_url=file_url, file_url_headers={"User-Agent": USER_AGENT})
