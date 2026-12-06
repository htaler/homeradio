"""Curated station directory from github.com/deroverda/recommended-radio-streams (CC0).

The README is the source: it has the genre, a one-line description, the homepage and the
author's favourites, which the generated .m3u playlists leave out. Parsing follows the
repo's own .github/scripts/stream_parser.py and readme_to_m3u.py (CC0 too): entries tagged
"*(down)*" are skipped, and an entry with several streams becomes one station per stream.

A snapshot ships in the image (curated.json next to this file), so the list works offline
and on first start. "Update lists" fetches the current README into data/cache/curated.json.

    python3 directory.py            # refresh the bundled snapshot from GitHub
"""
import json
import re
import sys
import time
import urllib.request
from pathlib import Path

SOURCE = "https://github.com/deroverda/recommended-radio-streams"
README_URL = "https://raw.githubusercontent.com/deroverda/recommended-radio-streams/main/README.md"
BUNDLED = Path(__file__).resolve().parent / "curated.json"
MIN_STATIONS = 100          # a parse that finds fewer is treated as broken, not as "stations removed"

ENTRY_RE = re.compile(r'^-\s*(?P<fav>⭐\s*)?\[(?P<name>[^\]]+)\]\((?P<homepage>[^)]+)\):\s*(?P<desc>.*)$')
STREAM_RE = re.compile(r'\[(Stream|Channel\s*[12]|[12])\]\((?P<url>[^)]+)\)', re.I)
STREAM_CHAIN_RE = re.compile(
    r'(?<=[.!?*:"\'”’])\s*'
    r'(?:\[[^\]]+\]\([^)]+\)\s*/\s*)*\[[^\]]+\]\([^)]+\)\s*'
    r'(?:\*\(\s*down\b[^)]*\)\*?\s*)?$', re.I)
STREAM_LINK_RE = re.compile(r'\[(?P<label>[^\]]+)\]\((?P<url>[^)]+)\)')
HEADING_RE = re.compile(r'^(#{2,4})\s+(.*)')
DOWN_RE = re.compile(r'\*\(\s*down\b', re.I)
# Sections of the README that are about apps, directories or how-tos, not stations.
NOT_GENRES = {"Quick Start", "Contents", "Apps & Players", "Mobile", "Desktop", "Other",
              "The Station Directory", "Station Directories & Databases", "Finding Stream URLs",
              "How to find direct stream URLs", "Music Discovery & Non-Radio Listening", "Contributing"}


def _streams(line):
    m = STREAM_CHAIN_RE.search(line)
    if m:
        found = STREAM_LINK_RE.findall(m.group(0))
        if found:
            return found, line[:m.start()]
    found = STREAM_RE.findall(line)
    return found, STREAM_RE.sub("", line)


def _plain(md):
    md = re.sub(r'<a[^>]*>.*?</a>|<a[^>]*/?>', '', md)
    md = re.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', md)
    return re.sub(r'\s+', ' ', md.replace("*", "")).strip()


def _slug(text):
    s = re.sub(r'[^a-z0-9]+', '-', text.lower()).strip('-')
    return s or "station"


def parse(readme: str):
    """README text -> {"genres": [{"id", "name", "stations": [...]}, ...]}.
    Station: {"id", "name", "desc", "home", "fav", "url"}. Ids come from the name (not the URL),
    so a station that moves to a new stream URL keeps its id and stays pinned."""
    genres, seen = [], set()
    cur = None
    for raw in readme.splitlines():
        s = raw.strip()
        h = HEADING_RE.match(s)
        if h:
            title = _plain(h.group(2))
            cur = None if title in NOT_GENRES else {"id": _slug(title), "name": title, "stations": []}
            if cur:
                genres.append(cur)
            continue
        m = ENTRY_RE.match(s)
        if not (m and cur) or DOWN_RE.search(s):
            continue
        name = _plain(m.group("name"))
        found, desc_md = _streams(m.group("desc"))
        desc = _plain(desc_md).rstrip(" /")
        for label, url in found:
            url = url.strip()
            if not url.startswith(("http://", "https://")):
                continue
            label = _plain(label)
            multi = len(found) > 1
            sname = f"{name} · {label}" if multi else name
            sid = _slug(sname)
            if sid in seen:          # the same station listed under two genres: keep the first
                continue
            seen.add(sid)
            cur["stations"].append({"id": sid, "name": sname, "desc": desc, "home": m.group("homepage").strip(),
                                    "fav": bool(m.group("fav")), "url": url})
    genres = [g for g in genres if g["stations"]]
    return {"source": SOURCE, "genres": genres}


def count(d):
    return sum(len(g["stations"]) for g in d.get("genres", []))


def fetch():
    req = urllib.request.Request(README_URL, headers={"User-Agent": "home-radio/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        d = parse(r.read().decode("utf-8"))
    if count(d) < MIN_STATIONS:
        raise ValueError(f"the curated list parsed to only {count(d)} stations; keeping the current one")
    d["updated"] = int(time.time())
    return d


class Directory:
    def __init__(self, cache: Path):
        self.cache = cache
        self._data = None

    def data(self):
        if self._data is None:
            for f in (self.cache, BUNDLED):
                try:
                    self._data = json.loads(f.read_text())
                    break
                except Exception:
                    continue
            else:
                self._data = {"source": SOURCE, "genres": [], "updated": 0}
        return self._data

    def station(self, sid):
        for g in self.data()["genres"]:
            for s in g["stations"]:
                if s["id"] == sid:
                    return s
        return None

    def update(self):
        """Fetch the current list. -> {"added": [names], "removed": [names], "count": n}."""
        old = {s["id"]: s["name"] for g in self.data()["genres"] for s in g["stations"]}
        new_data = fetch()
        new = {s["id"]: s["name"] for g in new_data["genres"] for s in g["stations"]}
        self.cache.write_text(json.dumps(new_data, ensure_ascii=False))
        self._data = new_data
        return {"added": sorted(new[k] for k in new.keys() - old.keys()),
                "removed": sorted(old[k] for k in old.keys() - new.keys()),
                "count": len(new)}


if __name__ == "__main__":
    d = fetch()
    BUNDLED.write_text(json.dumps(d, ensure_ascii=False, indent=0))
    print(f"{count(d)} stations in {len(d['genres'])} genres -> {BUNDLED}", file=sys.stderr)
