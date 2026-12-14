"""Plex radio: one shared MP3 stream (like an internet radio station) built from the Plex library.

    Plex tracks -> ffmpeg (decode, one per track) -> PCM -> one ffmpeg encoder -> MP3 -> every listener

One encoder for all listeners: 4 listeners cost 4x the upload bandwidth (each gets its own copy, as
with any internet radio) but the same CPU as one. Tracks are joined as raw PCM, so there are no gaps.
The station only runs while somebody listens; it stops shortly after the last listener leaves.
"""
import asyncio
import collections
import datetime
import logging
import random
import re
import time
from pathlib import Path

log = logging.getLogger("radio.station")

RATE, CH = 44100, 2
PCM_BPS = RATE * CH * 2                  # bytes of PCM per second
BITRATE = 192                            # kbit/s MP3
LEAD = 4.0                               # seconds the encoder runs ahead of the clock (a new listener's burst)
BURST = BITRATE * 1000 // 8 * 8          # MP3 bytes a new listener gets at once (~8 s): quick start
IDLE_STOP = 20                           # seconds without listeners before the station stops
NO_REPEAT = 500                          # tracks remembered to avoid repeats
ARTIST_HOURS = 3                         # an artist doesn't come back within this many hours (~45 songs)
METAINT = 16000                          # ICY: metadata block every N audio bytes

# The mix, like Plexamp's Library Radio: Last.fm popularity, your star ratings, and recent plays
# held back. Each pick first draws a pool, then a random track from it (Plex shuffles server-side).
HIT = 100_000                            # Last.fm listeners (Plex's ratingCount) that make a "hit"
POOLS = {                                # name: (share of picks, Plex filter)
    "hits":      (0.35, f"&ratingCount>>={HIT}"),
    "loved":     (0.10, "&userRating>>=8"),        # 4-5 stars
    "discovery": (0.55, ""),                       # the whole library minus hits (see _fits)
}
FLOW = (3, 6)                            # sonic runs: this many similar tracks, then a jump elsewhere
NEIGHBOURS = 60                          # sonic neighbours considered for the next track
CLOSEST = 6                              # ...of which one of the closest few that fit is played
PREAMP = 5.0                             # dB on top of Plex's loudness gain (which aims at about -18 LUFS)
MAX_BOOST = 6.0                          # never raise a quiet track more than this (dB)
JINGLE_EXT = {".mp3", ".m4a", ".aac", ".ogg", ".opus", ".flac", ".wav"}
# Christmas songs (title or album), played in December only. Plex has no such tag, so: words.
XMAS = re.compile("|".join([
    r"christmas", r"x-?mas\b", r"\bsanta (claus|baby)", r"\bsanta'?s\b", r"jingle bell", r"sleigh", r"rudolph",
    r"mistletoe", r"silent night", r"holy night", r"\bno[eë]l\b(?! gallagher)", r"nativity", r"let it snow",
    r"winter wonderland", r"deck the hall", r"frosty the", r"little drummer boy", r"feliz navidad",
    r"joy to the world", r"hark the herald", r"away in a manger", r"come all ye faithful", r"reindeer",
    r"\byule", r"weihnacht", r"stille nacht", r"tannenbaum",
    r"kol[eę]d", r"bo[zż]e narodzeni", r"bo[zż]ego narodzenia", r"cicha noc", r"w[sś]r[oó]d nocnej ciszy",
    r"b[oó]g si[eę] rodzi", r"lulaj[zż]e", r"pada [sś]nieg", r"gwiazdk", r"miko[lł]aj", r"wigili",
    r"pastora[lł]k", r"w betlejem", r"przybie[zż]eli", r"anio[lł] pasterzom", r"jezus malusie",
    r"gore gwiazda", r"[sś]wi[eę]ta,? [sś]wi[eę]ta"]), re.I)
HOLIDAY_GENRES = r"holiday|christmas|xmas"   # Plex genres (album or track) treated as Christmas
# stand-up and spoken word (Plex genre "Comedy/Spoken", AllMusic styles) is skipped,
# unless the album also has a music style: Weird Al, comedy rock and Zappa stay
SPOKEN_TAGS = r"comedy/spoken|spoken word|stand-?up|humou?r|political comedy|audiobook|speech|interview"
MUSIC_COMEDY = r"parody|novelty|comedy rock|music comedy|comedy rap|country comedy"
FRESH_DAYS = 7                           # a track played in Plex within this many days is held back
MIN_SECONDS = 60                         # skips intros, trailers, skits


class Station:
    def __init__(self, ctx, sid="plex", jingles=None):
        self.ctx, self.id = ctx, sid
        self.jingles = Path(jingles) if jingles else None   # folder of short audio clips; optional
        self._last_jingle = None
        self._clock, self._written = 0.0, 0
        self._warned = 0.0
        self.listeners = set()           # asyncio.Queue per connected client
        self.burst = collections.deque() # recent MP3 chunks for new listeners
        self._burst_len = 0
        self.title = ""                  # "Artist - Title" as listeners hear it now
        self.track = None
        self._task = None
        self._stop_at = None
        self._recent_ids = collections.deque(maxlen=NO_REPEAT)
        self._recent_songs = collections.deque(maxlen=NO_REPEAT)   # same song on another album
        self._recent_artists = {}               # artist key -> when last picked (time.time())
        self._pools = {name: [] for name in POOLS}
        self._holiday = (0.0, set(), set())   # (fetched at, album ids, track ids) with a Holiday genre
        self._spoken = (0.0, set())           # (fetched at, album ids): stand-up and spoken word
        self._flow_left = 0                    # tracks left in the current sonic run
        self._last_id = None                   # the last track picked (the flow continues from it)

    @property
    def name(self):
        return self.ctx.radio_name              # Settings page, config.json "radio_name"

    # ---------- listeners ----------
    def subscribe(self):
        q = asyncio.Queue(maxsize=1024)  # ~1-2 min of small pipe reads; a client that far behind is dropped
        if self.burst:
            q.put_nowait(b"".join(self.burst))
        self.listeners.add(q)
        self._stop_at = None
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())
        return q

    def unsubscribe(self, q):
        self.listeners.discard(q)
        log.info("station %s: listener left, %d remain", self.id, len(self.listeners))
        if not self.listeners:
            self._stop_at = time.monotonic() + IDLE_STOP

    def info(self):
        return {"id": self.id, "name": self.name, "running": bool(self._task and not self._task.done()),
                "listeners": len(self.listeners), "title": self.title}

    async def close(self):
        if self._task:
            self._task.cancel()

    # ---------- track picking ----------
    async def _next_track(self):
        plex = self.ctx.plex
        if plex is None:
            raise RuntimeError("Plex is not configured")
        if datetime.date.today().month != 12 and time.time() - self._holiday[0] > 6 * 3600:
            try:
                self._holiday = (time.time(), *await plex.genre_ids(HOLIDAY_GENRES))
            except Exception:
                self._holiday = (time.time(), *self._holiday[1:])
        if time.time() - self._spoken[0] > 6 * 3600:
            await self._refresh_spoken(plex)
        t = await self._flow_track(plex) if self._flow_left > 0 and self._last_id else None
        if t:
            self._flow_left -= 1
        else:
            t = await self._jump_track(plex)
            t["jump"] = self.jingles is not None      # a jingle marks the new direction
            self._flow_left = random.randint(*FLOW)
        self._last_id = t["id"]
        self._recent_ids.append(t["id"])
        self._recent_songs.append(_song(t))
        now = time.time()
        self._recent_artists[_artist(t)] = now
        self._recent_artists = {a: at for a, at in self._recent_artists.items() if now - at < ARTIST_HOURS * 3600}
        return t

    async def _flow_track(self, plex):
        """A sonic neighbour of the track playing now, keeping the hits / discovery mix."""
        try:
            near = await plex.nearest(self._last_id, NEIGHBOURS)
        except Exception:                           # no sonic analysis (or no Plex Pass): just jump
            return None
        fits = [c for c in near if self._fits(c, "flow")]
        if not fits:
            return None
        kind = random.choices(list(POOLS), [v[0] for v in POOLS.values()])[0]
        want = {"hits": lambda c: c["popularity"] >= HIT, "loved": lambda c: (c["rating"] or 0) >= 8,
                "discovery": lambda c: c["popularity"] < HIT}[kind]
        pick = [c for c in fits if want(c)] or fits
        return random.choice(pick[:CLOSEST])

    async def _jump_track(self, plex):
        """A fresh start: a track from one of the pools (hits, loved, discovery)."""
        names, shares = list(POOLS), [POOLS[n][0] for n in POOLS]
        fallback = None
        for _ in range(30):
            name = random.choices(names, shares)[0]
            pool = self._pools[name]
            if not pool:
                pool += await plex.random_tracks(100, POOLS[name][1])
                if not pool:                       # e.g. nothing rated yet: don't draw it again
                    shares[names.index(name)] = 0
                    if not any(shares):
                        raise RuntimeError("the Plex library has no tracks")
                    continue
            t = pool.pop()
            if self._fits(t, name):
                break
            if fallback is None and t["id"] not in self._recent_ids and not self._excluded(t):
                fallback = t
        else:
            if fallback is None:                    # exclusions never give way
                raise RuntimeError("no track to play: check Settings > Plex radio > Never play")
            t = fallback                            # very small library: take what there is
        return t

    def _excluded(self, t):
        """Settings > Plex radio > Never play: a fragment of the file path, any case."""
        path = t.get("file", "").lower()
        return any(x in path for x in self.ctx.radio_exclude)

    def _fits(self, t, pool):
        if self._excluded(t):
            return False
        if t["id"] in self._recent_ids or _song(t) in self._recent_songs:
            return False
        if time.time() - self._recent_artists.get(_artist(t), 0) < ARTIST_HOURS * 3600 or t["duration"] < MIN_SECONDS:
            return False
        if t["album_id"] in self._spoken[1]:                 # stand-up, spoken word
            return False
        if t["rating"] and t["rating"] <= 4:                 # 1-2 stars: you don't want it
            return False
        if t["last_played"] and time.time() - t["last_played"] < FRESH_DAYS * 86400:
            return False
        if datetime.date.today().month != 12 and (
                XMAS.search(f"{t['title']} | {t['album']}") or t["id"] in self._holiday[2]
                or t["album_id"] in self._holiday[1]):
            return False                                     # Christmas songs in December only
        return not (pool == "discovery" and t["popularity"] >= HIT)

    # ---------- the pipeline ----------
    async def _run(self):
        enc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
            "-f", "s16le", "-ar", str(RATE), "-ac", str(CH), "-i", "pipe:0",
            "-c:a", "libmp3lame", "-b:a", f"{BITRATE}k", "-f", "mp3", "pipe:1",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        log.info("station %s started", self.id)
        out = asyncio.create_task(self._broadcast(enc))
        try:
            await self._feed(enc)
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("station %s failed", self.id)
        finally:
            out.cancel()
            await _reap(enc)
            for q in list(self.listeners):   # wake the handlers: the stream is over
                try:
                    q.put_nowait(None)
                except asyncio.QueueFull:
                    pass
            self.burst.clear()
            self._burst_len = 0
            self.title, self.track, self._last_id, self._flow_left = "", None, None, 0
            log.info("station %s stopped", self.id)

    async def _broadcast(self, enc):
        while chunk := await enc.stdout.read(8192):
            self.burst.append(chunk)
            self._burst_len += len(chunk)
            while self._burst_len - len(self.burst[0]) > BURST:
                self._burst_len -= len(self.burst.popleft())
            for q in list(self.listeners):
                try:
                    q.put_nowait(chunk)
                except asyncio.QueueFull:          # stuck client: cut it off
                    self.listeners.discard(q)
                    while not q.empty():
                        q.get_nowait()
                    q.put_nowait(None)

    async def _feed(self, enc):
        """Track after track (and a jingle before each jump) into the encoder, paced to real time."""
        self._clock, self._written = time.monotonic(), 0
        fails = 0
        nxt = asyncio.create_task(self._prepare())
        try:
            while not self._idle():
                t, level = await nxt
                # pick the following track now, while this one plays: Plex can take 10-30 s to answer
                # (sonic neighbours on a busy NAS), and only LEAD seconds of audio are buffered
                nxt = asyncio.create_task(self._prepare())
                how = f"flow {t['distance']:.2f}" if t.get("distance") is not None else "jump"
                if t.get("jump") and await self._jingle(enc) is None:   # the jingle goes before the song it introduces
                    return
                log.info("station %s: next %s - %s [%s, %s] (listeners %d)", self.id, t["artist"], t["title"],
                         t["popularity"], how, len(self.listeners))
                self._at_ear(self._now, t)           # listeners hear it once the encoder's lead has played out
                played = await self._pipe(enc, ["-reconnect", "1", "-reconnect_delay_max", "5",
                                                "-i", self.ctx.plex.part_url(t), *level])
                if played is None:
                    return
                if played < 1:                            # unreadable file: skip, but don't spin
                    fails += 1
                    if fails >= 5:
                        raise RuntimeError("five tracks in a row failed to decode")
                    continue
                fails = 0
                self._at_ear(lambda t=t, d=played: asyncio.ensure_future(self._played(t, d)))
        finally:
            nxt.cancel()

    async def _prepare(self):
        """The next track and its volume filter: everything that waits on Plex."""
        t = await self._next_track()
        return t, await self._level(t)

    async def _refresh_spoken(self, plex):
        try:
            self._spoken = (time.time(), await plex.spoken_album_ids(SPOKEN_TAGS, MUSIC_COMEDY))
            log.info("station %s: skipping %d spoken-word albums", self.id, len(self._spoken[1]))
        except Exception as e:
            log.warning("station %s: spoken-word lookup failed: %s", self.id, e)
            self._spoken = (time.time(), self._spoken[1])

    async def warm(self):
        """Fill the empty pools ahead of the first listener (each Plex query can take ~10 s)."""
        plex = self.ctx.plex
        if plex is None:
            return
        empty = [n for n in POOLS if not self._pools[n]]
        got = await asyncio.gather(*(plex.random_tracks(100, POOLS[n][1]) for n in empty),
                                   self._refresh_spoken(plex), return_exceptions=True)
        for n, r in zip(empty, got):
            if isinstance(r, list) and not self._pools[n]:
                self._pools[n] += r
        log.info("station %s: pools ready (%s)", self.id, ", ".join(f"{n} {len(self._pools[n])}" for n in POOLS))

    def _idle(self):
        return bool(self._stop_at and time.monotonic() > self._stop_at and not self.listeners)

    def _at_ear(self, fn, *args):
        """Run fn when what was just written to the encoder reaches listeners' ears."""
        delay = self._written / PCM_BPS - (time.monotonic() - self._clock)
        asyncio.get_running_loop().call_later(max(0.0, delay), fn, *args)

    async def _pipe(self, enc, ffmpeg_input):
        """Decode one input (ffmpeg input args) into the encoder as PCM, paced to the clock.
        -> seconds of audio written, or None when the station went idle meanwhile."""
        dec = await asyncio.create_subprocess_exec(
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", *ffmpeg_input,
            "-vn", "-f", "s16le", "-ar", str(RATE), "-ac", str(CH), "pipe:1",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        started, rem = self._written, b""
        try:
            while data := await dec.stdout.read(65536):
                data = rem + data
                n = len(data) & ~3                   # whole stereo frames only
                rem = data[n:]
                enc.stdin.write(data[:n])
                await enc.stdin.drain()
                self._written += n
                ahead = self._written / PCM_BPS - (time.monotonic() - self._clock)
                if ahead > LEAD:
                    await asyncio.sleep(ahead - LEAD)
                elif ahead < 1.5 and self._written > PCM_BPS * 10 and time.monotonic() - self._warned > 5:
                    self._warned = time.monotonic()     # diagnostics: Plex isn't delivering fast enough
                    log.warning("station %s: running low, %.1fs of audio ready", self.id, ahead)
                if self._idle():
                    return None
        finally:
            await _reap(dec)
        return (self._written - started) / PCM_BPS

    async def _jingle(self, enc):
        """A random jingle from the jingles folder (never the same twice in a row), loudness-matched
        to the music. -> seconds played (0 without jingles), or None when the station went idle."""
        try:
            files = [f for f in self.jingles.iterdir() if f.suffix.lower() in JINGLE_EXT and not f.name.startswith(".")]
        except OSError:
            return 0
        if len(files) > 1:
            files = [f for f in files if f.name != self._last_jingle] or files
        if not files:
            return 0
        f = random.choice(files)
        self._last_jingle = f.name
        self._at_ear(self._on_air, f.stem)
        return await self._pipe(enc, ["-i", str(f), "-af", "loudnorm=I=-14:TP=-1.5:LRA=11"])

    def _on_air(self, jingle):
        self.track, self.title = None, self.name
        log.info("station %s: jingle %s", self.id, jingle)

    async def _level(self, t):
        """Even out volume between tracks with Plex's loudness analysis: its gain plus PREAMP,
        boosts capped, and a limiter so a raised quiet track never clips."""
        try:
            lo = await self.ctx.plex.loudness(t["id"])
        except Exception:
            lo = None
        if not lo:
            return []                               # not analysed: play as is
        db = min(lo[0] + PREAMP, MAX_BOOST)
        t["gain"] = round(db, 1)
        return ["-af", f"volume={db:.2f}dB,alimiter=limit=0.95:level=false"]

    def _now(self, t):
        self.track = t
        self.title = f"{t['artist']} - {t['title']}" if t["artist"] else t["title"]
        if self.ctx.plex:
            asyncio.ensure_future(self._report(t, "playing", 0))

    async def _played(self, t, dur):
        await self._report(t, "stopped", dur)        # >= 90 % at 'stopped': Plex counts the play

    async def _report(self, t, state, pos):
        try:
            await self.ctx.plex.timeline(f"home-radio-station-{self.id}", "Home Radio station",
                                         t["id"], state, pos, t["duration"] or pos)
        except Exception:
            pass


async def _reap(proc):
    """Kill and wait. wait() alone can hang: asyncio also waits for the pipes to close, and a
    stdout nobody reads any more never reaches EOF. communicate() drains it."""
    if proc.returncode is None:
        proc.kill()
    try:
        await asyncio.wait_for(proc.communicate(), 5)
    except (Exception, asyncio.TimeoutError):
        pass


def _artist(t):
    """Artist as a comparison key: Plex may hold "The Prodigy" and "Prodigy" as two artists."""
    name = re.sub(r"^the\s+", "", t["artist"].lower().strip())
    return re.sub(r"[^\w]+", "", name)


def _song(t):
    """Same song on a compilation or a reissue: compare artist + title, minus "(Remastered)" etc."""
    title = re.sub(r"\s*[(\[].*?[)\]]", "", t["title"]).strip().lower()
    return _artist(t), title


def icy_block(title):
    """One ICY metadata block: length byte (x16) + StreamTitle, NUL-padded."""
    text = f"StreamTitle='{title.replace(chr(39), '`')}';".encode()[:255 * 16]
    n = -(-len(text) // 16)
    return bytes([n]) + text.ljust(n * 16, b"\0")
