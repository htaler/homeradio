"""Stations: AudioAddict networks (one listen key), built-in radios, pasted stations.

Everything here is blocking I/O; the web layer calls it through asyncio.to_thread.
The listen key never leaves this module except inside stream URLs handed to
speakers/ffmpeg - the browser only ever sees `network:channel` ids.
"""
import hashlib
import json
import random
import re
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from directory import Directory

UA = {"User-Agent": "home-radio/1.0"}
CACHE_MAX_AGE = 7 * 24 * 3600

# AudioAddict: the same premium listen key works on all of them.
NETWORKS = {
    "di": ("DI.FM", "di.fm"),
    "radiotunes": ("RadioTunes", "radiotunes.com"),
    "rockradio": ("Rock Radio", "rockradio.com"),
    "jazzradio": ("JazzRadio", "jazzradio.com"),
    "classicalradio": ("Classical Radio", "classicalradio.com"),
    "zenradio": ("Zen Radio", "zenradio.com"),
}

_RP = [(0, "Main Mix", "aac-320"), (1, "Mellow Mix", "mellow-320"), (2, "Rock Mix", "rock-320"),
       (3, "Global Mix", "global-320"), (42, "Serenity", "serenity")]
BUILTIN = [{"id": f"rp{c}", "name": f"Radio Paradise · {n}",
            "url": f"http://stream.radioparadise.com/{p}", "meta": ["rp", c]} for c, n, p in _RP] + [
    {"id": "r357", "name": "Radio 357", "url": "https://stream.radio357.pl/", "meta": ["icy"]},
    {"id": "nowyswiat", "name": "Radio Nowy Świat",
     "url": "https://stream.rcs.revma.com/ypqt40u0x1zuv", "meta": ["icy"]},
]

YOUTUBE_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")
AUDIO_TYPES = ("audio/", "application/ogg", "application/x-mpegurl", "application/vnd.apple.mpegurl")
EXT_TYPES = {".mp3": "audio/mpeg", ".aac": "audio/aac", ".m4a": "audio/mp4", ".ogg": "audio/ogg",
             ".opus": "audio/ogg", ".flac": "audio/flac", ".wav": "audio/wav",
             ".m3u8": "application/x-mpegURL"}


@dataclass
class Playable:
    """What a speaker needs to start playing."""
    name: str
    kind: str                                  # "radio" | "ytdl" (needs yt-dlp) | "queue" (library tracks)
    urls: list = field(default_factory=list)   # radio: candidate stream URLs (server fallback)
    page: str = ""                             # ytdl: page URL, re-resolved on every play
    meta: tuple = ()                           # how to find the current track
    tracks: list = field(default_factory=list) # queue: [{title, artist, album, path, input, ctype, art...}]
    start: int = 0                             # queue: index to begin at (the whole album stays in the queue)


# ---------- URL helpers ----------

def fix_mojibake(text):
    """Python decodes HTTP headers as Latin-1, but stations send icy-name in UTF-8
    ("CafÃ© del Mar"). Re-decode when the text round-trips; otherwise leave it alone,
    so already-correct names ("Café", "Nowy Świat") are untouched."""
    try:
        return text.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text


def decode_meta(raw: bytes):
    """ICY metadata has no declared charset: UTF-8 if it is valid, else Latin-1."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def resolve_url(url, depth=0):
    """-> (stream_url, content_type, icy_name, is_audio). Unwraps .pls/.m3u, detects HLS.
    Keeps the original URL for plain streams: tokenized redirect targets expire."""
    if depth > 3:
        raise ValueError("too many nested playlists")
    ext = Path(urllib.parse.urlparse(url).path).suffix.lower()
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=8) as r:
        ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        icy = fix_mojibake((r.headers.get("icy-name") or "").strip())
        icy = icy if len(icy) > 1 else ""   # Radio 357 sends "-"
        is_list = ext in (".pls", ".m3u", ".m3u8") or "mpegurl" in ctype or "scpls" in ctype
        if not is_list:
            is_audio = ctype.startswith(AUDIO_TYPES) or (ext in EXT_TYPES and not ctype.startswith("text/"))
            if not ctype.startswith(AUDIO_TYPES):
                ctype = EXT_TYPES.get(ext, "audio/mpeg")
            return url, ctype, icy, is_audio
        text = r.read(65536).decode("utf-8", "replace")
    if "#EXT-X-" in text:
        return url, "application/x-mpegURL", icy, True
    entries = re.findall(r"^File\d+=(\S+)", text, re.M) or \
        [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
    if not entries:
        raise ValueError("playlist is empty")
    return resolve_url(urllib.parse.urljoin(url, entries[0]), depth + 1)


def ytdl_info(url):
    """yt-dlp metadata for the best audio-only format (url, title, is_live, http_headers)."""
    p = subprocess.run(["yt-dlp", "-j", "-f", "bestaudio/best", "--no-playlist", "--no-warnings", url],
                       capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        msg = (p.stderr.strip().splitlines() or ["yt-dlp failed"])[-1]
        raise ValueError(msg.removeprefix("ERROR: "))
    return json.loads(p.stdout)


def _ytdl_title(url):
    info = ytdl_info(url)
    title = info.get("title") or url
    if info.get("is_live"):   # yt-dlp appends " 2026-11-11 16:14" to live titles
        title = re.sub(r" \d{4}-\d{2}-\d{2} \d{2}:\d{2}$", "", title)
    return title


def ytdl_playlist(url):
    """Flat playlist listing (titles, ids, durations) - fast, no per-video extraction."""
    p = subprocess.run(["yt-dlp", "-J", "--flat-playlist", "--no-warnings", url],
                       capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        msg = (p.stderr.strip().splitlines() or ["yt-dlp failed"])[-1]
        raise ValueError(msg.removeprefix("ERROR: "))
    return json.loads(p.stdout)


def is_yt_playlist(url):
    """A playlist-only link (YouTube Music albums are playlists). watch?v=..&list=.. stays a single video."""
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    return is_youtube(url) and "list" in q and "v" not in q


def _playlist_name(info):
    return re.sub(r"^Album - ", "", info.get("title") or "YouTube playlist")


def _yt_cover(info):
    """Best playlist thumbnail up to 720 px wide (YouTube Music albums: the album cover)."""
    th = [t for t in info.get("thumbnails") or [] if t.get("url")]
    if not th:
        return None
    small = [t for t in th if (t.get("width") or 0) <= 720]
    return max(small or th, key=lambda t: t.get("width") or 0)["url"]


def _yt_tracks(info, album, art=None):
    out = []
    for e in info.get("entries") or []:
        vid, title = e.get("id"), e.get("title") or ""
        if not vid or title in ("[Private video]", "[Deleted video]"):
            continue
        artist = re.sub(r" - Topic$", "", e.get("channel") or e.get("uploader") or "")
        out.append({"id": vid, "title": title, "artist": artist, "album": album,
                    "duration": e.get("duration") or 0, "path": f"/yt/track/{vid}", "art": art,
                    "ctype": "audio/mpeg", "plex": False, "input": f"yt:{vid}"})   # resolved lazily, per track
    return out


def is_youtube(url):
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in YOUTUBE_HOSTS)


def icy_title(url):
    try:
        req = urllib.request.Request(url, headers={**UA, "Icy-MetaData": "1"})
        with urllib.request.urlopen(req, timeout=5) as r:
            metaint = int(r.headers.get("icy-metaint") or 0)
            if not metaint:
                return None
            r.read(metaint)
            meta = decode_meta(r.read(r.read(1)[0] * 16))
        m = re.search(r"StreamTitle='(.*?)';", meta)
        return (m.group(1).strip() or None) if m else None
    except Exception:
        return None


def _get_json(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=6) as r:
        return json.load(r)


# ---------- catalog ----------

class Catalog:
    def __init__(self, data: Path, listen_key: str):
        self.data, self.key = data, listen_key
        (data / "cache").mkdir(parents=True, exist_ok=True)
        self.saved_file = data / "stations.json"
        self.pins_file = data / "pins.json"
        self.directory = Directory(data / "cache" / "curated.json")
        self._lock = threading.Lock()
        self._track_cache = {}
        self._pl_cache = {}    # url -> (fetched_at, yt-dlp playlist info): opening, then playing, lists once

    # --- AudioAddict ---
    def channels(self, net, force=False):
        cache = self.data / "cache" / f"{net}.json"
        if not force and cache.exists() and time.time() - cache.stat().st_mtime < CACHE_MAX_AGE:
            return json.loads(cache.read_text())
        try:
            data = [{"id": c["id"], "key": c["key"], "name": c["name"]}
                    for c in _get_json(f"http://listen.{NETWORKS[net][1]}/premium_high")]
            data.sort(key=lambda c: c["name"].lower())
            cache.write_text(json.dumps(data))
            return data
        except Exception:
            if force:
                raise
            return json.loads(cache.read_text()) if cache.exists() else []

    def aa_updated(self):
        files = [self.data / "cache" / f"{n}.json" for n in NETWORKS]
        return int(min((f.stat().st_mtime for f in files if f.exists()), default=0))

    def update_aa(self):
        """Re-fetch every network's channel list. -> {"added", "removed", "count", "errors"}."""
        if not self.key:
            raise ValueError("no AudioAddict listen key configured")
        added, removed, errors, total = [], [], [], 0
        for net, (name, _) in NETWORKS.items():
            cache = self.data / "cache" / f"{net}.json"
            old = {c["key"]: c["name"] for c in json.loads(cache.read_text())} if cache.exists() else {}
            try:
                new = {c["key"]: c["name"] for c in self.channels(net, force=True)}
            except Exception as e:
                errors.append(f"{name}: {e}")
                total += len(old)
                continue
            total += len(new)
            added += [f"{name} · {new[k]}" for k in sorted(new.keys() - old.keys())]
            removed += [f"{name} · {old[k]}" for k in sorted(old.keys() - new.keys())]
        return {"added": added, "removed": removed, "count": total, "errors": errors}

    def favorites(self):
        """DI.FM favorites from favorites.pls (exported from di.fm), matched by key or title."""
        f = self.data / "favorites.pls"
        if not f.exists():
            return []
        text = f.read_text()
        keys = set(re.findall(r"di\.fm:\d+/(\w+)\?", text))
        norm = lambda s: re.sub(r"[^a-z0-9]", "", s.lower().replace("&", "n"))
        titles = {norm(t) for t in re.findall(r"Title\d+=DI\.FM - (.+)", text)}
        return [{"net": "di", "key": c["key"], "name": c["name"]} for c in self.channels("di")
                if c["key"] in keys or norm(c["name"]) in titles]

    def networks(self):
        if not self.key:
            return []
        return [{"id": n, "name": name, "channels": [{"key": c["key"], "name": c["name"]} for c in self.channels(n)]}
                for n, (name, _) in NETWORKS.items()]

    # --- pasted stations ---
    def saved(self):
        try:
            items = json.loads(self.saved_file.read_text())
        except Exception:
            return []
        for s in items:     # names saved before the mojibake fix
            s["name"] = fix_mojibake(s["name"])
        return items

    def add_saved(self, url, name=None):
        url = url.strip()
        if not url.startswith(("http://", "https://")):
            raise ValueError("paste an http(s) link")
        with self._lock:
            for s in self.saved():
                if s["url"] == url:
                    return s
        entry = {"id": hashlib.sha1(url.encode()).hexdigest()[:10], "url": url}
        if is_yt_playlist(url):
            entry.update(kind="ytlist", name=name or _playlist_name(ytdl_playlist(url)))
        elif is_youtube(url):
            entry.update(kind="ytdl", name=name or _ytdl_title(url))
        else:
            try:
                _, _, icy, is_audio = resolve_url(url)
            except Exception:
                is_audio, icy = False, ""
            if is_audio:
                host = urllib.parse.urlparse(url).hostname
                entry.update(kind="radio", name=name or icy or host)
            else:   # a web page: SoundCloud, Bandcamp, Mixcloud... let yt-dlp try
                entry.update(kind="ytdl", name=name or _ytdl_title(url))
        with self._lock:
            items = self.saved()
            items.append(entry)
            self.saved_file.write_text(json.dumps(items, indent=1, ensure_ascii=False))
        return entry

    def delete_saved(self, sid):
        with self._lock:
            items = [s for s in self.saved() if s["id"] != sid]
            self.saved_file.write_text(json.dumps(items, indent=1, ensure_ascii=False))
        self.set_pins([p for p in self.pins() if p["key"] != f"saved/{sid}"])

    # --- YouTube playlists: listed like albums ---
    def yt_playlist(self, url):
        hit = self._pl_cache.get(url)
        if hit and time.time() - hit[0] < 600:
            return hit[1]
        info = ytdl_playlist(url)
        self._pl_cache[url] = (time.time(), info)
        return info

    def _saved_list(self, sid):
        s = next((s for s in self.saved() if s["id"] == sid and s["kind"] == "ytlist"), None)
        if not s:
            raise ValueError("this playlist is no longer saved")
        return s

    def yt_playlist_view(self, sid):
        """For the album-style dialog: cover, tracks, and the most common artist as the album artist."""
        s = self._saved_list(sid)
        info = self.yt_playlist(s["url"])
        tracks = [{"title": t["title"], "artist": t["artist"], "duration": t["duration"]}
                  for t in _yt_tracks(info, s["name"])]
        artists = [t["artist"] for t in tracks if t["artist"]]
        top = max(set(artists), key=artists.count) if artists else ""
        return {"id": sid, "title": s["name"], "artist": top if artists.count(top) * 2 > len(artists) else "Various artists",
                "cover": f"/yt/cover/{sid}" if _yt_cover(info) else None, "url": s["url"], "tracks": tracks}

    def yt_cover_url(self, sid):
        return _yt_cover(self.yt_playlist(self._saved_list(sid)["url"]))

    # --- "My stations": pinned sources, shared by every device ---
    # A pin is {"key": "aa/di/deephouse" | "builtin/rp0" | "saved/<id>" | "curated/<id>", "name"}.
    # The name is only a fallback label: the page shows the current name from the catalog.
    def pins(self):
        try:
            return json.loads(self.pins_file.read_text())
        except FileNotFoundError:
            return self._seed_pins()
        except Exception:
            return []

    def _seed_pins(self):
        """First start: what the old page showed up front - built-ins, saved links, DI.FM favourites."""
        pins = [{"key": f"builtin/{b['id']}", "name": b["name"]} for b in BUILTIN]
        pins += [{"key": f"saved/{s['id']}", "name": s["name"]} for s in self.saved()]
        try:
            pins += [{"key": f"aa/di/{f['key']}", "name": f"DI.FM · {f['name']}"} for f in self.favorites()]
        except Exception:
            pass
        self.set_pins(pins)
        return pins

    def set_pins(self, pins):
        clean, seen = [], set()
        for p in pins[:300]:
            key, name = str(p.get("key", "")), str(p.get("name", ""))[:200]
            if not re.fullmatch(r"(aa/\w+/[\w-]+|builtin/\w+|saved/\w+|curated/[\w-]+)", key) or key in seen:
                continue
            seen.add(key)
            clean.append({"key": key, "name": name})
        with self._lock:
            self.pins_file.write_text(json.dumps(clean, indent=1, ensure_ascii=False))
        return clean

    def add_pin(self, key, name):
        pins = self.pins()
        if not any(p["key"] == key for p in pins):
            self.set_pins(pins + [{"key": key, "name": name}])

    # --- source descriptor -> Playable ---
    def playable(self, src):
        t = src.get("type")
        if t == "aa":
            net, key = src["net"], src["key"]
            chan = next((c for c in self.channels(net) if c["key"] == key), None)
            if not chan:
                raise ValueError(f"unknown channel {net}:{key}")
            pls = f"http://listen.{NETWORKS[net][1]}/premium_high/{key}.pls?listen_key={self.key}"
            with urllib.request.urlopen(urllib.request.Request(pls, headers=UA), timeout=8) as r:
                urls = re.findall(r"^File\d+=(\S+)", r.read().decode(), re.M)
            if not urls:
                raise ValueError("no stream servers in playlist (is premium active?)")
            return Playable(f"{NETWORKS[net][0]} · {chan['name']}", "radio", urls=urls,
                            meta=("aa", net, chan["id"]))
        if t == "builtin":
            b = next(b for b in BUILTIN if b["id"] == src["id"])
            return Playable(b["name"], "radio", urls=[b["url"]], meta=tuple(b["meta"]))
        if t == "curated":
            s = self.directory.station(src.get("id", ""))
            if not s:
                raise ValueError("this station is no longer in the curated list")
            return Playable(s["name"], "radio", urls=[s["url"]], meta=("icy",))
        if t == "saved":
            s = next((s for s in self.saved() if s["id"] == src["id"]), None)
            if not s:
                raise ValueError("station no longer saved")
            if s["kind"] == "ytdl":
                return Playable(s["name"], "ytdl", page=s["url"])
            if s["kind"] == "ytlist":
                info = self.yt_playlist(s["url"])
                tracks = _yt_tracks(info, s["name"], f"/yt/cover/{s['id']}" if _yt_cover(info) else None)
                if not tracks:
                    raise ValueError("the playlist is empty")
                start = 0
                if src.get("shuffle"):
                    random.shuffle(tracks)
                else:
                    start = min(max(int(src.get("start") or 0), 0), len(tracks) - 1)
                return Playable(s["name"], "queue", tracks=tracks, start=start)
            return Playable(s["name"], "radio", urls=[s["url"]], meta=("icy",))
        raise ValueError(f"bad source {src!r}")

    # --- now playing ---
    def now_playing(self, p: Playable):
        if not p or not p.meta:
            return None
        ck = (p.meta, p.urls[0] if p.urls else "")
        hit = self._track_cache.get(ck)
        if hit and time.time() - hit[0] < 5:     # short: titles should follow the song closely
            return hit[1]
        text = None
        try:
            if p.meta[0] == "aa":
                cur = _get_json(f"https://api.audioaddict.com/v1/{p.meta[1]}/track_history/channel/{p.meta[2]}")[0]
                text = cur.get("track") or f"{cur.get('display_artist')} - {cur.get('display_title')}"
                if cur.get("type") != "track":
                    text = "(ad / jingle)"
            elif p.meta[0] == "rp":
                cur = _get_json(f"https://api.radioparadise.com/api/now_playing?chan={p.meta[1]}")
                text = f"{cur['artist']} - {cur['title']}"
            elif p.meta[0] == "icy":
                text = icy_title(p.urls[0])
        except Exception:
            pass
        self._track_cache[ck] = (time.time(), text)
        return text
