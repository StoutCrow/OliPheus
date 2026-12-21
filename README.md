# Discus Downloader

Discus Downloader is a fork of [OrpheusDL GUI](https://github.com/bascurtiz/OrpheusDL-GUI) by Bas Curtiz. It keeps the same features and the same settings folder, and adds the changes below. All credit for the original GUI, OrpheusDL and its modules goes to their authors.

## What is different from OrpheusDL GUI

| Area | OrpheusDL GUI 2.0.3 | Discus Downloader |
|---|---|---|
| Automation | GUI only | `orpheus_mcp.py`: an MCP server, so Claude can search and download for you (see [Use with Claude](#use-with-claude-mcp-server)) |
| Login safety | `config/settings.json` was not ignored by git (inline-comment bug), and `loginstorage.bin` was not covered | All of `config/` is ignored, so logins cannot be committed |
| Startup patch bug | A missing `CTkRadioButton` import stopped the CheckBox and ComboBox redraw fixes from loading | Import fixed; all patches apply |
| Look | Blue accent on every button hover and on result headers; uppercase section labels | Accent only on the main action (Download, Search, Save); neutral hovers; sentence-case labels |
| Dependencies | Tested on older Python | Runs on Python 3.14 with the latest packages (customtkinter 6) |
| Name | OrpheusDL GUI | Discus Downloader (window title and About tab; About links to this fork and to upstream) |
| Free source | — | **Internet Archive** module: search and download archive.org audio from curated free-music collections only: the Live Music Archive (bands that allow taping; stream-only shows excluded) and Netlabels / Free Music Archive items with a Creative Commons licence. Open community uploads are excluded, because uploaders there can mislabel commercial albums as free. Often FLAC, sometimes 24-bit. No login. |
| Metadata | YouTube and SoundCloud files tagged with the uploader's channel name | Title, artist, album, track number and date filled from [MusicBrainz](https://musicbrainz.org) when a confident match exists (score, title, artist and length must agree) |
| Search results | Mixed order; quality shown only by some services | Each result labelled Hi-res, Lossless or Lossy; among similarly relevant results the best source comes first |
| Portable players | Hi-res FLAC saved as is | Optional **FLAC as 16-bit/44.1 kHz** setting (Settings, codec conversion): hi-res FLAC is dithered down to CD quality for players that cannot play 24-bit or 96 kHz files |
| MP3 player folder | — | Optional **MP3 player folder** setting (Settings, codec conversion): each newly downloaded track and its `.lrc` lyrics are also copied there, in the same subfolders, so a Syncthing folder can send only those to your player |
| Missing tags and lyrics | — | `fill_metadata.py <folder> --backup <dir>` fills only empty tags (genre from MusicBrainz, spelled like your existing genres; album, track number, year, album artist) and saves time-synced LRCLIB lyrics as `.lrc` next to each track. MP3s keep their ID3 version; each file is backed up before its tags change; results are cached in `config/` |
| Best version of a song | — | `best_version.py "Artist - Title" [--download]` searches your services, ranks matches by quality (the result's label, else the service's usual quality) and prints JSON; it needs no window, so other apps can run it |
| Genre playlists | — | `player_playlists.py <folder>` writes one `Genre - <name>.m3u` per genre tag at the top of a player folder (relative paths, album order) and removes ones whose genre is gone |
| Syncthing | Tracks are written straight into the download folder, so a synced folder can send half-downloaded files | Each download is written as `~syncthing~<name>.olipheus.tmp` (a name Syncthing never syncs) and renamed when complete, so synced devices only receive whole tracks. No Syncthing setup needed |
| Apple Music | Breaks with gamdl 4.x (`No module named 'gamdl.downloader'`) | `requirements-gui.txt` pins `gamdl==3.9.1` |
| Updates | Checks upstream releases, whose installers replace the app with OrpheusDL GUI | Checks [Discus Downloader releases](https://github.com/StoutCrow/OliPheus/releases) |

Unchanged on purpose: the settings folder and the single-instance lock still use the upstream names, so Discus Downloader and OrpheusDL GUI share settings. The Discus Desktop shell app (C#) is separate; this Python app is its download engine. File and module names that start with `olipheus` (`olipheus_patches.py`, `olipheus_cli.py`, `olipheus_modules/`) and the `.olipheus.tmp` temp-file suffix keep their old names too, so existing setups and merges keep working. The GitHub repository is still named `OliPheus`; links use that name until the repository is renamed.

## Original project

- Upstream: https://github.com/bascurtiz/OrpheusDL-GUI
- Trailer: https://youtu.be/RAXsW67SjGU
- Upstream installers (these install OrpheusDL GUI, without the changes above): [Releases page](https://github.com/bascurtiz/OrpheusDL-GUI/releases)

<img src="https://raw.githubusercontent.com/bascurtiz/OrpheusDL-GUI/main/animated.gif" alt="OrpheusDL GUI overview">

## How to install

Discus Downloader runs from source:
0. Make sure [OrpheusDL](https://github.com/bascurtiz/OrpheusDL) is installed
1. Clone this repository (`git clone https://github.com/StoutCrow/OliPheus`) or download the ZIP file.
2. Ensure all files from this repository are placed in the same folder where your `orpheus.py` is located.
3. Update your package list: `sudo apt update`
4. Install the Python virtual environment and Tkinter packages: `sudo apt install python3-venv python3-tk`
5. Create a virtual environment: `python3 -m venv venv`
6. Activate the virtual environment: `source venv/bin/activate`
7. Install the required dependencies: `pip3 install -r requirements-gui.txt`, then the two extras the GUI needs to start: `pip3 install --no-deps --target vendor/librespot git+https://github.com/kokarare1212/librespot-python` and `pip3 install unplayplay==0.0.9`
   - For the Internet Archive module, copy `olipheus_modules/internetarchive` into OrpheusDL's `modules` folder (or link it there).
   - For synced lyrics on every service, set Settings > Global > Module defaults > Lyrics to `lrclib`.
8. Ensure **FFmpeg** is installed (usually includes `ffplay`).
   - Ubuntu/Debian: `sudo apt install ffmpeg`
   - Fedora: `sudo dnf install ffmpeg`
   - Arch: `sudo pacman -S ffmpeg`
9. Run the GUI: `python3 gui.py`<br>
<br>

## Use with Claude (MCP server)

`orpheus_mcp.py` is an MCP server with two tools, `search` and `download`. It runs `orpheus.py` through `olipheus_cli.py` (which applies the same MusicBrainz cleanup as the GUI) from the same folder, so it uses the same `config/settings.json` and logins as the GUI.

1. Install the MCP SDK: `pip install -r requirements-mcp.txt`
2. Add it to your MCP client. For Claude Code, put a `.mcp.json` in this folder:
   ```json
   { "mcpServers": { "orpheusdl": { "command": "python", "args": ["orpheus_mcp.py"] } } }
   ```
   Use the full path to your venv's Python if you use one. If `orpheus.py` is in another folder, add `"env": { "ORPHEUS_PY": "<path to orpheus.py>" }`.
3. Log in to your services in the GUI first. Then ask Claude, for example: "Search Qobuz for Kind of Blue and download the album in hi-fi."

<br>

## Compatibility

### Operating Systems

| OS            | Tested |
|---------------|--------|
| Windows 10    | ✅     |
| Windows 11    | ✅     |
| macOS 11.4+   | ✅     |
| Linux Ubuntu 24 | ✅     |

### Platforms

| Platform     | Tested | Platform     | Tested | Platform     | Tested | Platform     | Tested |
|--------------|--------|--------------|--------|--------------|--------|--------------|--------|
| Apple Music  | ✅     | Beatport     | ✅     | Beatsource   | ✅     | Bugs         | \*     |
| Deezer       | ✅     | Genius       | \*     | Idagio       | \*     | ~~JioSaavn~~ | ❌     |
| KKBOX        | \*     | Musixmatch   | \*     | Napster      | \*     | Nugs.net     | \*     |
| Qobuz        | ✅     | SoundCloud   | ✅     | Spotify      | ✅     | Tidal        | ✅     |
| YouTube      | ✅     |              |        |              |        |              |        |

\* *If this platform isn't working properly and you have a valid subscription you can share, please open an issue or contact me. I'm willing to debug!* 

<br>

<img src="badge.svg" width="189" alt="Badge">
