"""Home radio: one web page to put any station on any speaker in the house."""
import asyncio
import json
import logging
import os
import re
import secrets
import socket
import threading
import time
from pathlib import Path

import aiohttp
from aiohttp import web

from catalog import BUILTIN, Catalog, Playable, resolve_url, ytdl_info
from players import Discovery, track_text
from plex import DIRECT, Plex
from station import BITRATE, METAINT, Station, icy_block
from ytfiles import YtFiles

HERE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("DATA", HERE.parent / "data"))
PORT = int(os.environ.get("PORT", "8780"))
log = logging.getLogger("radio")
CONFIG = DATA / "config.json"
DEFAULT_PLEX = "http://127.0.0.1:32400"
DEFAULT_RADIO = "Plex Radio"
LOCAL = f"http://127.0.0.1:{PORT}"      # our own URLs; speakers get the LAN address instead (lan_url)


def read_config():
    try:
        return json.loads(CONFIG.read_text())
    except FileNotFoundError:
        return {}


def write_config(cfg):
    """Atomic write that keeps the file's owner and mode: the container runs as root, but the
    user edits config.json from the NAS as themselves. A new file is private (600): it holds tokens."""
    tmp = CONFIG.with_name(".config.json.tmp")
    try:
        st = CONFIG.stat()
    except FileNotFoundError:
        st = None
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
    os.chmod(tmp, st.st_mode & 0o777 if st else 0o600)
    if st:
        try:
            os.chown(tmp, st.st_uid, st.st_gid)
        except OSError:
            pass                      # not root (local run): the file is ours anyway
    os.replace(tmp, CONFIG)


class Ctx:
    """Shared services handed to the speakers."""

    def __init__(self):
        self.catalog = Catalog(DATA, "")
        self.cliraop = os.environ.get("CLIRAOP", "cliraop")
        self.state_file = DATA / "state.json"
        self._state_lock = threading.Lock()
        try:
            self.state = json.loads(self.state_file.read_text())
        except Exception:
            self.state = {}
        self.plex = None
        self.apply_config(read_config())
        self.proxies = {}   # token -> (input_url, user_agent, created)
        self.yt = YtFiles(os.environ.get("YT_CACHE") or "/tmp/homeradio-yt")
        self.browser = {}   # key -> Playable, for "This device" playback

    def apply_config(self, cfg):
        """Use new settings at once (Settings page or start-up). -> the old Plex client, to be closed."""
        # Without an AudioAddict premium key the AudioAddict networks are hidden; everything else works.
        self.catalog.key = cfg.get("listen_key", "")
        self.hw_volume = int(cfg.get("airplay_max_volume", 80))   # cliraop -v, 0-100 -> -30..0 dB
        self.radio_name = (cfg.get("radio_name") or "").strip() or DEFAULT_RADIO
        self.radio_exclude = tuple(x.lower() for x in cfg.get("radio_exclude") or [] if x.strip())
        plex = cfg.get("plex") or {}
        old = self.plex
        self.plex = Plex(plex.get("url") or DEFAULT_PLEX, plex["token"]) if plex.get("token") else None
        return old

    # --- persisted per-speaker state ---
    def saved_volume(self, sid, default):
        return self.state.get("volume", {}).get(sid, default)

    def save_volume(self, sid, v):
        self._save("volume", sid, v)

    def _save(self, section, key, value):
        with self._state_lock:
            self.state.setdefault(section, {})[key] = value
            self.state_file.write_text(json.dumps(self.state, indent=1))

    # --- audio inputs ---
    def input_for(self, p, attempt=0):
        """-> (url ffmpeg should read, user agent, is_live). Blocking."""
        if p.urls and p.urls[0].startswith(LOCAL):   # our own Plex radio: nothing to resolve
            return p.urls[0], None, True
        if p.kind == "ytdl":
            vid = re.search(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})", p.page or "")
            if vid and (it := self.yt.get(vid[1])) and not it.error:
                return f"{LOCAL}/yt/file/{vid[1]}", None, False   # already on disk
            info = ytdl_info(p.page)   # re-resolved every time: googlevideo URLs expire
            ua = (info.get("http_headers") or {}).get("User-Agent")
            if info.get("is_live") or not info.get("id"):
                return info["url"], ua, bool(info.get("is_live"))  # live streams can't be downloaded
            self.yt.ensure(info["id"], info, title=p.name)
            return f"{LOCAL}/yt/file/{info['id']}", None, False
        url, _, _, _ = resolve_url(p.urls[attempt % len(p.urls)])
        return url, None, True

    def make_proxy(self, p):
        """Resolve now; -> token for /stream/<token>.mp3 (NAS transcodes to MP3)."""
        url, ua, _ = self.input_for(p)
        now = time.time()
        self.proxies = {k: v for k, v in self.proxies.items() if now - v[2] < 12 * 3600}
        token = secrets.token_urlsafe(8)
        self.proxies[token] = (url, ua, now)
        return token

    def proxy_url(self, p, toward_host):
        """Absolute NAS URL for a Cast speaker."""
        return f"{self.base_url(toward_host)}/stream/{self.make_proxy(p)}.mp3"

    def lan_url(self, url, toward_host):
        """Our own http://127.0.0.1 URL as a speaker on the LAN must call it."""
        return self.base_url(toward_host) + url[len(LOCAL):] if url.startswith(LOCAL) else url

    def station_track(self, p):
        """The Plex radio's song listeners hear now (None during a jingle)."""
        st = stations.get(p.meta[1]) if p and p.meta and p.meta[0] == "station" else None
        return st.track if st else None

    def station_now(self, p):
        """Plex radio extras for the page: cover and "Album · Year" of the song heard now."""
        t = self.station_track(p)
        if not t:
            return {}
        detail = " · ".join(str(x) for x in (t.get("album"), t.get("year")) if x)
        return {"art": f"/plex/thumb/{t['album_id']}" if t.get("thumb") and t.get("album_id") else None,
                "detail": detail or None}

    def now_playing(self, p):
        if p and p.meta and p.meta[0] == "station":
            st = stations.get(p.meta[1])
            return (st.title or None) if st else None
        return self.catalog.now_playing(p)

    @staticmethod
    def base_url(toward_host):
        """http://<our LAN IP>:PORT as seen from a given device."""
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect((toward_host, 8009))   # UDP connect sends nothing; picks the right interface
        ip = s.getsockname()[0]
        s.close()
        return f"http://{ip}:{PORT}"

    def track_input(self, t):
        """Queue track -> (url ffmpeg reads, user agent). YouTube tracks are downloaded by yt-dlp
        to a temporary file that ffmpeg reads through /yt/file (playable while still downloading)."""
        inp = t["input"]
        if not inp.startswith("yt:"):
            return inp, None
        vid = inp[3:]
        it = self.yt.ensure(vid, title=track_text(t))
        it.sized.wait(120)                        # until yt-dlp knows the size (or gave up)
        if it.error:
            raise ValueError(it.error)            # e.g. a video that went private: the queue skips it
        return f"{LOCAL}/yt/file/{vid}", None

    def prefetch(self, tracks):
        """Download the next two YouTube tracks in the background so track changes don't wait."""
        todo = [t for t in tracks[:2] if t["input"].startswith("yt:")]
        def run():
            for t in todo:
                try:
                    self.track_input(t)               # the next two songs go on disk ahead
                except Exception:
                    pass
        if todo:
            threading.Thread(target=run, daemon=True).start()

    async def playable(self, src):
        """Source descriptor -> Playable. Plex albums become a queue of tracks."""
        if src.get("type") == "builtin" and src.get("id") == "plexradio":
            if not self.plex:
                raise ValueError("Plex is not configured")
            st = stations["plex"]
            return Playable(st.name, "radio", urls=[f"{LOCAL}/radio/{st.id}.mp3"], meta=("station", st.id))
        if src.get("type") != "plex_album":
            return await asyncio.to_thread(self.catalog.playable, src)
        if not self.plex:
            raise ValueError("Plex is not configured")
        album = await self.plex.album(src.get("id", ""))
        shuffle = bool(src.get("shuffle"))
        tracks = Plex.order(album["tracks"], 0, shuffle)
        start = 0 if shuffle else min(max(int(src.get("start") or 0), 0), max(len(tracks) - 1, 0))
        items = [{"id": t["id"], "title": t["title"], "artist": t["artist"], "album": t["album"],
                  "duration": t["duration"], "path": f"/plex/track/{t['id']}",
                  "art": f"/plex/thumb/{t['album_id']}" if t["thumb"] else None,
                  "ctype": DIRECT.get(t["codec"], "audio/mpeg"), "plex": True,
                  "input": self.plex.part_url(t)}       # has the token: server-side only
                 for t in tracks]
        return Playable(f"{album['artist']} – {album['title']}", "queue", tracks=items, start=start)


PUBLIC_TRACK = ("id", "title", "artist", "album", "duration", "path", "art", "plex")


ctx = Ctx()
stations = {"plex": Station(ctx, jingles=os.environ.get("JINGLES") or DATA / "jingles")}
discovery = None
routes = web.RouteTableDef()


def speaker(req):
    sp = discovery.speakers.get(req.match_info["sid"])
    if not sp:
        raise web.HTTPNotFound(text="unknown speaker")
    return sp


def bad(msg):
    return web.json_response({"error": msg}, status=400)


@routes.get("/")
@routes.get("/plex")
@routes.get("/settings")
async def index(_):
    # One document for both views, so "This device" keeps playing while you switch.
    return web.FileResponse(HERE / "static" / "index.html", headers={"Cache-Control": "no-cache"})


# ---------- installable app (Dock / home screen icon) ----------

@routes.get("/manifest.webmanifest")
async def manifest(_):
    return web.FileResponse(HERE / "static" / "manifest.webmanifest",
                            headers={"Content-Type": "application/manifest+json", "Cache-Control": "no-cache"})


@routes.get("/sw.js")
async def service_worker(_):
    # Served from the root so its scope covers both / and /plex.
    return web.FileResponse(HERE / "static" / "sw.js",
                            headers={"Content-Type": "text/javascript", "Cache-Control": "no-cache"})


@routes.get("/apple-touch-icon.png")
@routes.get("/favicon.ico")
async def root_icon(req):
    # Safari and iOS ask for these at fixed root paths even with <link> tags present.
    name = "apple-touch-icon.png" if "apple" in req.path else "favicon-64.png"
    return web.FileResponse(HERE / "static" / "icons" / name, headers={"Cache-Control": "public, max-age=86400"})


routes.static("/icons", HERE / "static" / "icons")


@routes.get("/api/catalog")
async def api_catalog(_):
    c = ctx.catalog
    nets, favs = await asyncio.gather(asyncio.to_thread(c.networks), asyncio.to_thread(c.favorites))
    cur = c.directory.data()
    return web.json_response({"networks": nets, "favorites": favs,
                              "builtin": [{"id": b["id"], "name": b["name"]} for b in BUILTIN] +
                                         ([{"id": "plexradio", "name": stations["plex"].name}] if ctx.plex else []),
                              "saved": [{k: s[k] for k in ("id", "name", "kind", "url")} for s in c.saved()],
                              "curated": {"source": cur.get("source"), "updated": cur.get("updated", 0),
                                          "genres": cur.get("genres", [])},
                              "aa_updated": c.aa_updated(),
                              "pins": await asyncio.to_thread(c.pins),
                              "plex": ctx.plex is not None})


@routes.put("/api/pins")
async def api_pins(req):
    pins = (await req.json()).get("pins")
    if not isinstance(pins, list):
        return bad("pins must be a list")
    return web.json_response({"pins": await asyncio.to_thread(ctx.catalog.set_pins, pins)})


@routes.post("/api/catalog/update")
async def api_catalog_update(_):
    """Re-fetch both lists: AudioAddict's channels and the curated directory. Each reports what changed."""
    async def run(fn):
        try:
            return await asyncio.to_thread(fn)
        except Exception as e:
            return {"error": str(e)}
    aa, cur = await asyncio.gather(run(ctx.catalog.update_aa), run(ctx.catalog.directory.update))
    return web.json_response({"audioaddict": aa, "curated": cur})


@routes.get("/api/state")
async def api_state(_):
    sps = sorted(discovery.speakers.values(), key=lambda s: (not s.online, s.name.lower()))
    infos = [s.info() for s in sps]

    async def track(sp, info):
        if sp.status == "playing" and sp.playable and sp.playable.kind != "queue":
            info["track"] = await asyncio.to_thread(ctx.now_playing, sp.playable)
            info.update(ctx.station_now(sp.playable))
    await asyncio.gather(*(track(s, i) for s, i in zip(sps, infos)))
    return web.json_response({"speakers": infos})


@routes.post("/api/speakers/{sid}/play")
async def api_play(req):
    sp = speaker(req)
    src = (await req.json()).get("source") or {}
    try:
        p = await ctx.playable(src)
    except Exception as e:
        return bad(str(e))
    if p.kind == "queue":
        ctx.prefetch(p.tracks[p.start:])
    log.info("▶ %s: %s (%s)", sp.name, p.name, source_kind(p, src))
    watcher.seen[sp.id] = ("connecting", None)
    await asyncio.to_thread(sp.play, p, src)
    asyncio.create_task(watcher.soon(sp))
    ctx._save("last", sp.id, src)
    return web.json_response(sp.info())


@routes.post("/api/speakers/{sid}/stop")
async def api_stop(req):
    sp = speaker(req)
    if sp.status != "idle":
        log.info("■ %s: stopped", sp.name)
    watcher.seen[sp.id] = ("idle", None)
    await asyncio.to_thread(sp.stop)
    return web.json_response(sp.info())


@routes.post("/api/speakers/{sid}/control")
async def api_control(req):
    """Queue controls: next / prev / toggle (pause-resume)."""
    sp = speaker(req)
    action = (await req.json()).get("action")
    if action not in ("next", "prev", "toggle"):
        return bad("unknown action")
    try:
        await asyncio.to_thread(sp.control, action)
    except Exception as e:
        return bad(str(e))
    return web.json_response(sp.info())


@routes.post("/api/speakers/{sid}/volume")
async def api_volume(req):
    sp = speaker(req)
    v = max(0, min(100, int((await req.json())["volume"])))
    await asyncio.to_thread(sp.set_volume, v)
    return web.json_response(sp.info())


@routes.get("/api/speakers/{sid}/log")
async def api_log(req):
    return web.Response(text="\n".join(getattr(speaker(req), "log", [])))


@routes.post("/api/saved")
async def api_add_saved(req):
    body = await req.json()
    try:
        entry = await asyncio.to_thread(ctx.catalog.add_saved, body.get("url", ""), (body.get("name") or "").strip() or None)
    except Exception as e:
        return bad(f"Can't play that link: {e}")
    await asyncio.to_thread(ctx.catalog.add_pin, f"saved/{entry['id']}", entry["name"])   # new links go to My stations
    return web.json_response(entry)


@routes.delete("/api/saved/{id}")
async def api_del_saved(req):
    await asyncio.to_thread(ctx.catalog.delete_saved, req.match_info["id"])
    return web.json_response({"ok": True})


# ---------- "This device": the browser plays the stream itself ----------

@routes.post("/api/browser/play")
async def api_browser_play(req):
    """-> direct stream URLs for the browser (like a Cast speaker gets) + a key for fallback/track."""
    body = await req.json()
    src = body.get("source") or {}
    try:
        p = await ctx.playable(src)
    except Exception as e:
        return bad(str(e))
    if not body.get("retry"):                 # reconnects of a dropped stream aren't new plays
        log.info("▶ This device: %s (%s)", p.name, source_kind(p, src))
    if p.kind == "queue":
        ctx.prefetch(p.tracks[p.start:])
        return web.json_response({"name": p.name, "direct": [], "start": p.start,
                                  "queue": [{k: t.get(k) for k in PUBLIC_TRACK} for t in p.tracks]})
    key = secrets.token_urlsafe(6)
    ctx.browser[key] = p
    while len(ctx.browser) > 50:
        ctx.browser.pop(next(iter(ctx.browser)))

    def direct():
        if p.kind != "radio":
            return []                       # YouTube & co.: only via the NAS
        if p.urls[0].startswith(LOCAL):     # our Plex radio: same origin as the page
            return [{"url": p.urls[0][len(LOCAL):], "type": "audio/mpeg"}]
        if p.meta and p.meta[0] == "aa":    # .pls entries are already the streams
            return [{"url": u, "type": "audio/aac"} for u in p.urls]
        out = []
        for u in p.urls:
            try:
                url, ctype, _, _ = resolve_url(u)
                out.append({"url": url, "type": ctype})
            except Exception:
                pass
        return out
    return web.json_response({"key": key, "name": p.name, "direct": await asyncio.to_thread(direct)})


@routes.post("/api/browser/{key}/proxy")
async def api_browser_proxy(req):
    p = ctx.browser.get(req.match_info["key"])
    if not p:
        raise web.HTTPNotFound()
    try:
        token = await asyncio.to_thread(ctx.make_proxy, p)
    except Exception as e:
        return bad(f"Can't play: {e}")
    return web.json_response({"url": f"/stream/{token}.mp3"})


BROWSER_SEEN = {}    # browser play key -> last logged title


@routes.post("/api/browser/log")
async def api_browser_log(req):
    """The page reports what the server can't see: album/playlist track changes, pause, stop, end."""
    body = await req.json()
    event = body.get("event")
    text = " ".join(str(body.get("text") or "").split())[:200]     # one line, short
    if event == "track" and text:
        log.info("♪ This device: %s", text)
    elif event in ("stopped", "paused", "ended"):
        log.info("■ This device: %s", event)
    return web.json_response({})


@routes.get("/api/browser/{key}/track")
async def api_browser_track(req):
    key = req.match_info["key"]
    p = ctx.browser.get(key)
    track = await asyncio.to_thread(ctx.now_playing, p) if p else None
    if track and BROWSER_SEEN.get(key) != track:     # the page asks every few seconds: log changes only
        BROWSER_SEEN[key] = track
        while len(BROWSER_SEEN) > 50:
            BROWSER_SEEN.pop(next(iter(BROWSER_SEEN)))
        log.info("♪ This device: %s", track)
    return web.json_response({"track": track, **(ctx.station_now(p) if p else {})})


@routes.get("/radio/{sid}.mp3")
async def radio_stream(req):
    """Plex radio: a plain internet-radio MP3 stream. Paste the URL into VLC, a phone radio app,
    a car, or play it in Home Radio. ICY titles for clients that ask (Icy-MetaData: 1)."""
    st = stations.get(req.match_info["sid"])
    if not st or not ctx.plex:
        raise web.HTTPNotFound(text="no such station (is Plex configured?)")
    icy = req.headers.get("Icy-MetaData") == "1"
    hdr = {"Content-Type": "audio/mpeg", "Cache-Control": "no-cache, no-store", "icy-name": st.name,
           "icy-br": str(BITRATE), "icy-pub": "0", "Access-Control-Allow-Origin": "*"}
    if icy:
        hdr["icy-metaint"] = str(METAINT)
    resp = web.StreamResponse(headers=hdr)
    await resp.prepare(req)
    if req.method == "HEAD":
        return resp
    q = st.subscribe()
    sent_title, left = None, METAINT
    try:
        while (chunk := await q.get()) is not None:
            if not icy:
                await resp.write(chunk)
                continue
            while chunk:                       # audio bytes, with a metadata block every METAINT
                part, chunk = chunk[:left], chunk[left:]
                await resp.write(part)
                left -= len(part)
                if left == 0:
                    title = st.title or st.name
                    await resp.write(icy_block(title) if title != sent_title else b"\0")
                    sent_title, left = title, METAINT
    except ConnectionError:
        pass
    finally:
        st.unsubscribe(q)
    return resp


@routes.get("/stream/{token}")
async def stream(req):
    """MP3 transcode for Cast speakers (YouTube, or formats the speaker refuses)."""
    entry = ctx.proxies.get(req.match_info["token"].removesuffix(".mp3"))
    if not entry:
        raise web.HTTPNotFound()
    url, ua, _ = entry
    return await mp3_response(req, url, ua)


@routes.get("/yt/file/{vid}")
async def yt_file(req):
    """A downloaded (or still downloading) YouTube audio file, with Range, for our own ffmpeg."""
    if req.remote not in ("127.0.0.1", "::1"):
        raise web.HTTPForbidden()
    it = ctx.yt.get(req.match_info["vid"])
    if not it:
        raise web.HTTPNotFound()
    if it.done:
        return web.FileResponse(it.path, headers={"Content-Type": "application/octet-stream"})
    await asyncio.to_thread(it.sized.wait, 30)
    if it.error or not it.size:
        raise web.HTTPBadGateway(text=it.error or "download did not start")
    start, end = 0, it.size - 1
    m = re.fullmatch(r"bytes=(\d+)-(\d*)", req.headers.get("Range", ""))
    if m:
        start, end = int(m[1]), min(int(m[2] or end), end)
        if start > end:
            raise web.HTTPRequestRangeNotSatisfiable(headers={"Content-Range": f"bytes */{it.size}"})
    resp = web.StreamResponse(status=206 if m else 200, headers={
        "Content-Type": "application/octet-stream", "Accept-Ranges": "bytes",
        "Content-Length": str(end - start + 1),
        **({"Content-Range": f"bytes {start}-{end}/{it.size}"} if m else {})})
    it.readers += 1
    try:
        await resp.prepare(req)
        with open(it.path, "rb") as f:
            pos = start
            while pos <= end:
                avail = min(it.have, end + 1)
                if pos >= avail:
                    if it.error:
                        break
                    await asyncio.sleep(0.1)        # the download is far faster than playback
                    continue
                f.seek(pos)
                chunk = f.read(min(avail - pos, 1 << 16))
                await resp.write(chunk)
                pos += len(chunk)
                it.used = time.time()
    except ConnectionError:
        pass
    finally:
        it.readers -= 1
    return resp


@routes.get("/yt/track/{vid}")
async def yt_track(req):
    """One YouTube video as MP3 (YouTube playlists on Cast speakers and browsers)."""
    vid = req.match_info["vid"]
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
        raise web.HTTPNotFound()
    try:
        url, ua = await asyncio.to_thread(ctx.track_input, {"input": f"yt:{vid}"})
    except Exception as e:
        raise web.HTTPBadGateway(text=str(e))
    return await mp3_response(req, url, ua)



# ---------- YouTube playlists shown like albums ----------

@routes.get("/api/yt/playlist/{id}")
async def api_yt_playlist(req):
    try:
        return web.json_response(await asyncio.to_thread(ctx.catalog.yt_playlist_view, req.match_info["id"]))
    except Exception as e:
        return bad(str(e))


@routes.get("/yt/cover/{id}")
async def yt_cover(req):
    """Redirect to the playlist's YouTube thumbnail; speakers and the page use our URL, like Plex covers."""
    try:
        url = await asyncio.to_thread(ctx.catalog.yt_cover_url, req.match_info["id"])
    except Exception:
        url = None
    if not url:
        raise web.HTTPNotFound()
    raise web.HTTPFound(url, headers={"Cache-Control": "max-age=3600"})


# ---------- settings: keys can be set from the page; secrets are write-only ----------

def _hint(secret):
    return f"…{secret[-4:]}" if len(secret) > 8 else "set"


@routes.get("/api/settings")
async def api_settings(_):
    cfg = read_config()
    plex = cfg.get("plex") or {}
    key, token = cfg.get("listen_key") or "", plex.get("token") or ""
    # saving replaces the file (needs the folder); a read-only mount of the file itself fails too
    writable = os.access(DATA, os.W_OK) and (not CONFIG.exists() or os.access(CONFIG, os.W_OK))
    return web.json_response({
        "listen_key": {"set": bool(key), "hint": _hint(key) if key else ""},
        "plex": {"url": plex.get("url") or DEFAULT_PLEX, "token_set": bool(token),
                 "hint": _hint(token) if token else ""},
        "airplay_max_volume": int(cfg.get("airplay_max_volume", 80)),
        "radio_name": cfg.get("radio_name") or "", "radio_default": DEFAULT_RADIO,
        "radio_exclude": cfg.get("radio_exclude") or [],
        "writable": writable})


def _clean_url(u):
    u = (u or "").strip().rstrip("/")
    if not re.match(r"^https?://[^\s/]+", u):
        raise ValueError("The Plex address must start with http:// or https://")
    return u


@routes.put("/api/settings")
async def api_settings_save(req):
    """Body fields: absent or "" = keep; null = remove. Secrets are never sent back."""
    body = await req.json()
    cfg = read_config()
    try:
        if "listen_key" in body:
            k = body["listen_key"]
            if k is None:
                cfg.pop("listen_key", None)
            elif k.strip():
                if not re.fullmatch(r"[A-Za-z0-9]{8,64}", k.strip()):
                    return bad("That doesn't look like a listen key (letters and digits only)")
                cfg["listen_key"] = k.strip()
        if body.get("plex_remove"):
            cfg.pop("plex", None)
        else:
            plex = dict(cfg.get("plex") or {})
            if (body.get("plex_url") or "").strip():
                plex["url"] = _clean_url(body["plex_url"])
            if (body.get("plex_token") or "").strip():
                plex["token"] = body["plex_token"].strip()
            if plex:
                cfg["plex"] = plex
        if "radio_name" in body:                     # "" or null: back to the default name
            name = (body["radio_name"] or "").strip()
            if len(name) > 60:
                raise ValueError("The radio name is too long (60 characters at most)")
            if name:
                cfg["radio_name"] = name
            else:
                cfg.pop("radio_name", None)
        if "radio_exclude" in body:                  # list of path fragments; [] or null: none
            ex = [x.strip() for x in body["radio_exclude"] or [] if isinstance(x, str) and x.strip()]
            if len(ex) > 200 or any(len(x) > 300 for x in ex):
                raise ValueError("Too many exclusions (200 at most, 300 characters each)")
            if ex:
                cfg["radio_exclude"] = list(dict.fromkeys(ex))
            else:
                cfg.pop("radio_exclude", None)
        if body.get("airplay_max_volume") is not None:
            v = int(body["airplay_max_volume"])
            if not 0 <= v <= 100:
                return bad("AirPlay volume must be 0 to 100")
            cfg["airplay_max_volume"] = v
    except (ValueError, TypeError) as e:
        return bad(str(e))
    try:
        await asyncio.to_thread(write_config, cfg)
    except OSError as e:
        return bad(f"Couldn't save {CONFIG.name} ({e.strerror}). Is the data folder read-only?")
    old = ctx.apply_config(cfg)
    if old:
        await old.close()
    log.info("settings saved from the page")
    return await api_settings(req)


async def _test_plex(url, token):
    """-> "Music library found: N albums" or raise with a readable reason."""
    t = aiohttp.ClientTimeout(total=10)
    h = {"Accept": "application/json", "X-Plex-Token": token, "X-Plex-Client-Identifier": "home-radio"}
    async with aiohttp.ClientSession(timeout=t, headers=h) as s:
        async with s.get(f"{url}/library/sections") as r:
            if r.status == 401:
                raise ValueError("Plex refused the token (401)")
            r.raise_for_status()
            secs = (await r.json())["MediaContainer"].get("Directory", [])
        music = [d for d in secs if d.get("type") == "artist"]
        if not music:
            raise ValueError("Connected, but this Plex server has no music library")
        async with s.get(f"{url}/library/sections/{music[0]['key']}/all?type=9",
                         headers={"X-Plex-Container-Start": "0", "X-Plex-Container-Size": "0"}) as r:
            r.raise_for_status()
            n = (await r.json())["MediaContainer"].get("totalSize", "?")
    return f"Connected to Plex: “{music[0].get('title', 'Music')}”, {n} albums"


async def _test_aa(key):
    t = aiohttp.ClientTimeout(total=10)
    async with aiohttp.ClientSession(timeout=t) as s:
        async with s.get(f"http://listen.di.fm/premium_high/trance.pls?listen_key={key}") as r:
            if r.status == 403:
                raise ValueError("AudioAddict says the listen key is invalid (it needs a premium account)")
            r.raise_for_status()
    return "The listen key works: all six networks will show up"


@routes.post("/api/settings/test")
async def api_settings_test(req):
    """Try values without saving them. Empty fields fall back to the saved ones."""
    body = await req.json()
    cfg = read_config()
    try:
        if body.get("what") == "aa":
            key = (body.get("listen_key") or "").strip() or cfg.get("listen_key", "")
            if not key:
                return bad("Type a listen key first")
            msg = await _test_aa(key)
        else:
            plex = cfg.get("plex") or {}
            url = _clean_url(body.get("plex_url") or plex.get("url") or DEFAULT_PLEX)
            token = (body.get("plex_token") or "").strip() or plex.get("token", "")
            if not token:
                return bad("Type a Plex token first")
            msg = await _test_plex(url, token)
    except ValueError as e:
        return bad(str(e))
    except asyncio.TimeoutError:
        return bad("No answer within 10 s: check the address and that it's reachable from the server")
    except aiohttp.ClientResponseError as e:
        return bad(f"The server answered {e.status} {e.message}")
    except aiohttp.ClientError as e:
        return bad(f"Couldn't connect: {e}")
    return web.json_response({"ok": msg})

# ---------- Plex: this app is the middle man; the token never leaves the server ----------

def need_plex():
    if not ctx.plex:
        raise web.HTTPNotFound(text="Plex is not configured")
    return ctx.plex


@routes.get("/api/plex/albums")
async def api_plex_albums(_):
    try:
        return web.json_response(await need_plex().albums())
    except web.HTTPException:
        raise
    except Exception as e:
        return bad(f"Plex: {e}")


@routes.get("/api/plex/albums/{id}")
async def api_plex_album(req):
    try:
        a = await need_plex().album(req.match_info["id"])
    except web.HTTPException:
        raise
    except Exception as e:
        return bad(f"Plex: {e}")
    a["tracks"] = [{k: t[k] for k in ("id", "title", "artist", "index", "disc", "duration")} for t in a["tracks"]]
    return web.json_response(a)


@routes.get("/plex/thumb/{id}")
async def plex_thumb(req):
    plex = need_plex()
    try:
        size = max(64, min(1024, int(req.query.get("s", "300"))))
        url = plex.thumb_url(req.match_info["id"], size)
    except ValueError:
        raise web.HTTPNotFound()
    s = await plex.session()
    async with s.get(url) as up:
        if up.status != 200:
            raise web.HTTPNotFound()
        return web.Response(body=await up.read(), content_type=up.content_type,
                            headers={"Cache-Control": "public, max-age=604800"})


@routes.get("/plex/track/{id}")
async def plex_track(req):
    """Track audio for speakers and browsers. Direct codecs pass through with Range
    (seeking, Cast's partial requests); others (Musepack, MP2...) are transcoded to MP3."""
    plex = need_plex()
    try:
        tr = await plex.track(req.match_info["id"])
    except Exception:
        raise web.HTTPNotFound()
    if tr["codec"] not in DIRECT:
        return await mp3_response(req, plex.part_url(tr), None)
    s = await plex.session()
    fwd = {"Range": req.headers["Range"]} if "Range" in req.headers else {}
    async with s.get(plex.url + tr["part"], headers=fwd) as up:
        if up.status not in (200, 206):
            raise web.HTTPBadGateway(text=f"Plex answered {up.status}")
        resp = web.StreamResponse(status=up.status)
        for h in ("Content-Length", "Content-Range"):
            if h in up.headers:
                resp.headers[h] = up.headers[h]
        resp.headers["Accept-Ranges"] = "bytes"
        resp.content_type = DIRECT[tr["codec"]]
        await resp.prepare(req)
        if req.method != "HEAD":
            try:
                async for chunk in up.content.iter_chunked(65536):
                    await resp.write(chunk)
            except ConnectionError:
                pass
        return resp


async def mp3_response(req, url, ua):
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error"]
    if url.startswith("http"):
        cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "10"]
    if ua:
        cmd += ["-user_agent", ua]
    cmd += ["-i", url, "-vn", "-c:a", "libmp3lame", "-b:a", "256k", "-f", "mp3", "pipe:1"]
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.DEVNULL)
    resp = web.StreamResponse(headers={"Content-Type": "audio/mpeg", "Cache-Control": "no-cache"})
    try:
        await resp.prepare(req)
        while chunk := await proc.stdout.read(16384):
            await resp.write(chunk)
    except ConnectionError:
        pass
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    return resp


# ---------- what each speaker plays, in the log ----------

def source_kind(p, src):
    if p.meta and p.meta[0] == "station":
        return "Plex radio"
    if src.get("type") == "plex_album":
        return f"Plex album, {len(p.tracks)} tracks"
    if p.kind == "queue":
        yt = p.tracks and p.tracks[0].get("input", "").startswith("yt:")
        return f"{'YouTube playlist' if yt else 'queue'}, {len(p.tracks)} tracks"
    return "YouTube" if p.kind == "ytdl" else "radio"


class Watcher:
    """Every 10 s: log song changes (albums, YouTube playlists, radio titles) and the end of
    playback for each speaker. Cast speakers walk their queue by themselves, so this is the only
    place that sees their track changes. The Plex radio logs its own songs (station.py)."""
    EVERY = 10

    def __init__(self):
        self.seen = {}       # speaker id -> (status, now-playing text)
        self.lock = asyncio.Lock()    # the loop and soon() must not log the same change twice

    async def soon(self, sp):
        """Right after Play: log the first title within seconds, not at the next 10 s tick."""
        for delay in (2, 3, 5):      # AirPlay/Cast report "playing" 1-5 s after connecting
            await asyncio.sleep(delay)
            try:
                await self._check(sp)
            except Exception as e:
                log.debug("watcher %s: %s", sp.name, e)
                return
            if self.seen.get(sp.id, ("",))[0] != "connecting":
                return

    async def run(self, _app):
        task = asyncio.create_task(self._loop())
        yield
        task.cancel()

    async def _loop(self):
        while True:
            await asyncio.sleep(self.EVERY)
            for sp in list(discovery.speakers.values()):
                try:
                    await self._check(sp)
                except Exception as e:
                    log.debug("watcher %s: %s", sp.name, e)

    async def _check(self, sp):
        async with self.lock:
            await self._check_locked(sp)

    async def _check_locked(self, sp):
        info = await asyncio.to_thread(sp.info)    # Cast: also notices a finished album
        status, p = info["status"], sp.playable
        old_status, old_text = self.seen.get(sp.id, ("idle", None))
        text = old_text
        if status == "playing" and p:
            if p.kind == "queue":
                text = info.get("track")
            elif not (p.meta and p.meta[0] == "station"):
                text = await asyncio.to_thread(ctx.now_playing, p)
            if text and text != old_text:
                log.info("♪ %s: %s", sp.name, text)
        elif status == "idle" and old_status != "idle":
            log.info("■ %s: ended", sp.name)
            text = None
        if status in ("playing", "idle"):
            self.seen[sp.id] = (status, text)


watcher = Watcher()


# ---------- play history to Plex ----------

class PlexReporter:
    """Every 10 s: report the Plex track each player is on. A track change or stop sends
    'stopped' with the last position; within 15 s of the end counts as fully played
    (sampling every 10 s would otherwise miss Plex's 90 % mark on short tracks)."""
    EVERY, NEAR_END, BROWSER_STALE = 10, 15, 25

    def __init__(self):
        self.last = {}       # player id -> {"t": track, "pos": s, "client", "device"}
        self.browser = {}    # browser client id -> {"t", "pos", "state", "seen"}

    def players(self):
        for sp in list(discovery.speakers.values()):
            pr = sp.progress()
            yield sp.id, f"home-radio-{sp.id.replace(':', '-')}", sp.name, pr
        now = time.time()
        for cid, b in list(self.browser.items()):
            if now - b["seen"] > self.BROWSER_STALE:
                del self.browser[cid]
                pr = None
            else:
                pr = (b["t"], b["pos"], b["state"])
            yield f"browser:{cid}", f"home-radio-browser-{cid}", "Home Radio (browser)", pr

    async def tick(self):
        seen = set()
        for pid, client, device, pr in self.players():
            seen.add(pid)
            prev = self.last.get(pid)
            cur_t = pr[0] if pr else None
            if prev and (cur_t is None or cur_t["id"] != prev["t"]["id"]):
                await self._stopped(prev)
                self.last.pop(pid, None)
            if pr:
                t, pos, state = pr
                await ctx.plex.timeline(client, device, t["id"], state, pos, t["duration"])
                self.last[pid] = {"t": t, "pos": pos, "client": client, "device": device}
        for pid in [p for p in self.last if p not in seen]:     # speaker vanished
            await self._stopped(self.last.pop(pid))

    async def _stopped(self, prev):
        t, pos = prev["t"], prev["pos"]
        if t["duration"] and t["duration"] - pos <= self.NEAR_END:
            pos = t["duration"]
        await ctx.plex.timeline(prev["client"], prev["device"], t["id"], "stopped", pos, t["duration"])

    async def run(self, _app):
        async def loop():
            while True:
                await asyncio.sleep(self.EVERY)
                try:
                    await self.tick()
                except Exception as e:
                    log.warning("plex report: %s", e)
        task = asyncio.create_task(loop())
        yield
        task.cancel()


reporter = PlexReporter()


@routes.post("/api/plex/progress")
async def api_plex_progress(req):
    """'This device' reports its Plex track position (the server can't see the browser)."""
    b = await req.json()
    cid = re.sub(r"[^A-Za-z0-9]", "", str(b.get("client", "")))[:32]
    if not cid or not ctx.plex:
        return bad("bad report")
    try:
        t = await ctx.plex.track(b.get("track_id", ""))
    except Exception:
        return bad("unknown track")
    reporter.browser[cid] = {"t": {"id": t["id"], "duration": t["duration"]},
                             "pos": float(b.get("time") or 0),
                             "state": "paused" if b.get("state") == "paused" else "playing",
                             "seen": time.time()}
    return web.json_response({"ok": True})


def main():
    global discovery
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    discovery = Discovery(ctx)   # before the event loop exists: zeroconf gets its own thread
    app = web.Application()
    app.add_routes(routes)
    if ctx.plex:
        app.cleanup_ctx.append(reporter.run)
    app.cleanup_ctx.append(watcher.run)

    async def warm_stations(_):
        for st in stations.values():
            app["warm"] = asyncio.create_task(st.warm())   # in the background: don't delay startup
    app.on_startup.append(warm_stations)

    async def stop_stations(_):
        for st in stations.values():
            await st.close()
    app.on_shutdown.append(stop_stations)
    web.run_app(app, port=PORT, access_log=None, print=lambda *_: log.info("listening on :%s", PORT))


if __name__ == "__main__":
    main()
