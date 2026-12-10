"""Plex radio: one shared MP3 stream (like an internet radio station) built from the Plex library.

    Plex tracks -> ffmpeg (decode, one per track) -> PCM -> one ffmpeg encoder -> MP3 -> every listener

One encoder for all listeners: 4 listeners cost 4x the upload bandwidth (each gets its own copy, as
with any internet radio) but the same CPU as one. Tracks are joined as raw PCM, so there are no gaps.
The station only runs while somebody listens; it stops shortly after the last listener leaves.
"""
import asyncio
import collections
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
MP3_BPS = BITRATE * 1000 // 8            # MP3 bytes per second (constant bitrate: byte = time)
BURST = MP3_BPS * 8                      # MP3 bytes a new listener gets at once (~8 s): quick start
HISTORY = MP3_BPS * 20                   # MP3 kept for listeners who rejoin at the start of the song
IDLE_STOP = 20                           # seconds without listeners before the station stops
NO_REPEAT = 500                          # tracks remembered to avoid repeats
ARTIST_GAP = 5                           # an artist doesn't come back within this many tracks
METAINT = 16000                          # ICY: metadata block every N audio bytes

# The mix, like Plexamp's Library Radio: Last.fm popularity, your star ratings, and recent plays
# held back. Each pick first draws a pool, then a random track from it (Plex shuffles server-side).
HIT = 100_000                            # Last.fm listeners (Plex's ratingCount) that make a "hit"
POOLS = {                                # name: (share of picks, Plex filter)
    "hits":      (0.50, f"&ratingCount>>={HIT}"),
    "loved":     (0.10, "&userRating>>=8"),        # 4-5 stars
    "discovery": (0.40, ""),                       # the whole library minus hits (see _fits)
}
FLOW = (3, 6)                            # sonic runs: this many similar tracks, then a jump elsewhere
NEIGHBOURS = 60                          # sonic neighbours considered for the next track
CLOSEST = 6                              # ...of which one of the closest few that fit is played
PREAMP = 5.0                             # dB on top of Plex's loudness gain (which aims at about -18 LUFS)
MAX_BOOST = 6.0                          # never raise a quiet track more than this (dB)
JINGLE_EXT = {".mp3", ".m4a", ".aac", ".ogg", ".opus", ".flac", ".wav"}
FRESH_DAYS = 7                           # a track played in Plex within this many days is held back
MIN_SECONDS = 60                         # skips intros, trailers, skits


class Station:
    def __init__(self, ctx, sid="plex", name="Plex · Library shuffle", jingles=None):
        self.ctx, self.id, self.name = ctx, sid, name
        self.jingles = Path(jingles) if jingles else None   # folder of short audio clips; optional
        self._last_jingle = None
        self._clock, self._written = 0.0, 0
        self.listeners = set()           # asyncio.Queue per connected client
        self.history = collections.deque()   # (stream position, MP3 chunk): the last HISTORY bytes
        self._mp3_pos = 0                       # MP3 bytes produced since the station started
        self.title = ""                  # "Artist - Title" as listeners hear it now
        self.track = None
        self._task = None
        self._stop_at = None
        self._recent_ids = collections.deque(maxlen=NO_REPEAT)
        self._recent_songs = collections.deque(maxlen=NO_REPEAT)   # same song on another album
        self._recent_artists = collections.deque(maxlen=ARTIST_GAP)
        self._pools = {name: [] for name in POOLS}
        self._flow_left = 0                    # tracks left in the current sonic run
        self._last_id = None                   # the last track picked (the flow continues from it)

    # ---------- listeners ----------
    def subscribe(self, start_at=None):
        """A new listener. Normally it gets the last few seconds at once (quick start). With from_song
        start_at="song" it starts at the beginning of the song heard now: a Cast screen reconnects
        on every song change (to show the new title) and must not repeat or skip audio. "now" starts
        where the clock is: no head start, so the speaker is barely behind (its first reconnect
        then cuts only a moment of the previous song)."""
        q = asyncio.Queue(maxsize=1024)  # ~1-2 min of small pipe reads; a client that far behind is dropped
        start = self._mp3_pos - BURST
        if start_at == "song" and self.track and "at" in self.track:
            start = int(self.track["at"] * MP3_BPS)
        elif start_at == "now" and self._task and not self._task.done():
            start = int((time.monotonic() - self._clock) * MP3_BPS)
        head = self._history_from(start)
        if head:
            q.put_nowait(head)
        self.listeners.add(q)
        self._stop_at = None
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())
        return q

    def _history_from(self, pos):
        """Stream bytes from absolute position pos (as far back as kept), from an MP3 frame start."""
        out, first = [], None
        for at, chunk in self.history:
            if at + len(chunk) <= pos:
                continue
            if first is None:
                first = max(pos - at, 0)
                chunk = chunk[first:]
            out.append(chunk)
        data = b"".join(out)
        for i in range(min(len(data) - 1, 4096)):          # resync: MP3 frame header 0xFFE.
            if data[i] == 0xFF and data[i + 1] & 0xE0 == 0xE0:
                return data[i:]
        return data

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
        self._recent_artists.append(t["artist"].lower())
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
            if fallback is None and t["id"] not in self._recent_ids:
                fallback = t
        else:
            t = fallback or t                       # very small library: take what there is
        return t

    def _fits(self, t, pool):
        if t["id"] in self._recent_ids or _song(t) in self._recent_songs:
            return False
        if t["artist"].lower() in self._recent_artists or t["duration"] < MIN_SECONDS:
            return False
        if t["rating"] and t["rating"] <= 4:                 # 1-2 stars: you don't want it
            return False
        if t["last_played"] and time.time() - t["last_played"] < FRESH_DAYS * 86400:
            return False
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
            self.history.clear()
            self._mp3_pos = 0
            self.title, self.track, self._last_id, self._flow_left = "", None, None, 0
            log.info("station %s stopped", self.id)

    async def _broadcast(self, enc):
        while chunk := await enc.stdout.read(8192):
            self.history.append((self._mp3_pos, chunk))
            self._mp3_pos += len(chunk)
            while self.history and self.history[0][0] + len(self.history[0][1]) < self._mp3_pos - HISTORY:
                self.history.popleft()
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
        while not self._idle():
            t = await self._next_track()
            how = f"flow {t['distance']:.2f}" if t.get("distance") is not None else "jump"
            log.info("station %s: next %s - %s [%s, %s] (listeners %d)", self.id, t["artist"], t["title"],
                     t["popularity"], how, len(self.listeners))
            if t.get("jump") and await self._jingle(enc) is None:
                return
            t["at"] = self._written / PCM_BPS        # where the song starts in the stream (seconds)
            self._at_ear(self._now, t)               # listeners hear it once the encoder's lead has played out
            played = await self._pipe(enc, ["-reconnect", "1", "-reconnect_delay_max", "5",
                                            "-i", self.ctx.plex.part_url(t), *await self._level(t)])
            if played is None:
                return
            if played < 1:                            # unreadable file: skip, but don't spin
                fails += 1
                if fails >= 5:
                    raise RuntimeError("five tracks in a row failed to decode")
                continue
            fails = 0
            self._at_ear(lambda t=t, d=played: asyncio.ensure_future(self._played(t, d)))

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
        # 2 s of silence after it: a radio-like pause, and where a Cast screen's reconnect lands
        return await self._pipe(enc, ["-i", str(f), "-af", "loudnorm=I=-14:TP=-1.5:LRA=11,apad=pad_dur=2"])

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


def _song(t):
    """Same song on a compilation or a reissue: compare artist + title, minus "(Remastered)" etc."""
    title = re.sub(r"\s*[(\[].*?[)\]]", "", t["title"]).strip().lower()
    return t["artist"].lower(), title


def icy_block(title):
    """One ICY metadata block: length byte (x16) + StreamTitle, NUL-padded."""
    text = f"StreamTitle='{title.replace(chr(39), '`')}';".encode()[:255 * 16]
    n = -(-len(text) // 16)
    return bytes([n]) + text.ljust(n * 16, b"\0")
