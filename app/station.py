"""Plex radio: one shared MP3 stream (like an internet radio station) built from the Plex library.

    Plex tracks -> ffmpeg (decode, one per track) -> PCM -> one ffmpeg encoder -> MP3 -> every listener

One encoder for all listeners: 4 listeners cost 4x the upload bandwidth (each gets its own copy, as
with any internet radio) but the same CPU as one. Tracks are joined as raw PCM, so there are no gaps.
The station only runs while somebody listens; it stops shortly after the last listener leaves.
"""
import asyncio
import collections
import logging
import time

log = logging.getLogger("radio.station")

RATE, CH = 44100, 2
PCM_BPS = RATE * CH * 2                  # bytes of PCM per second
BITRATE = 192                            # kbit/s MP3
LEAD = 4.0                               # seconds the encoder runs ahead of the clock (a new listener's burst)
BURST = BITRATE * 1000 // 8 * 8          # MP3 bytes a new listener gets at once (~8 s): quick start
IDLE_STOP = 20                           # seconds without listeners before the station stops
NO_REPEAT = 500                          # tracks remembered to avoid repeats
ARTIST_GAP = 5                           # an artist doesn't come back within this many tracks
METAINT = 16000                          # ICY: metadata block every N audio bytes


class Station:
    def __init__(self, ctx, sid="plex", name="Plex · Library shuffle"):
        self.ctx, self.id, self.name = ctx, sid, name
        self.listeners = set()           # asyncio.Queue per connected client
        self.burst = collections.deque() # recent MP3 chunks for new listeners
        self._burst_len = 0
        self.title = ""                  # "Artist - Title" as listeners hear it now
        self.track = None
        self._task = None
        self._stop_at = None
        self._recent_ids = collections.deque(maxlen=NO_REPEAT)
        self._recent_artists = collections.deque(maxlen=ARTIST_GAP)
        self._pool = []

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
        for _ in range(10):
            if not self._pool:
                self._pool = await plex.random_tracks(100)
                if not self._pool:
                    raise RuntimeError("the Plex library has no tracks")
            t = self._pool.pop()
            if t["id"] in self._recent_ids or t["artist"].lower() in self._recent_artists:
                continue
            break
        self._recent_ids.append(t["id"])
        self._recent_artists.append(t["artist"].lower())
        return t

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
            self.title, self.track = "", None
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
        """Decode track after track into the encoder, paced to real time."""
        clock, written = time.monotonic(), 0
        loop = asyncio.get_running_loop()
        fails = 0
        while True:
            if self._stop_at and time.monotonic() > self._stop_at and not self.listeners:
                return
            t = await self._next_track()
            log.info("station %s: next %s - %s (listeners %d)", self.id, t["artist"], t["title"], len(self.listeners))
            dec = await asyncio.create_subprocess_exec(
                "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                "-reconnect", "1", "-reconnect_delay_max", "5",
                "-i", self.ctx.plex.part_url(t), "-vn", "-f", "s16le", "-ar", str(RATE), "-ac", str(CH), "pipe:1",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            # listeners hear this track once the encoder's lead has played out
            loop.call_later(max(0.0, written / PCM_BPS - (time.monotonic() - clock)), self._now, t)
            started, rem = written, b""
            try:
                while data := await dec.stdout.read(65536):
                    data = rem + data
                    n = len(data) & ~3               # whole stereo frames only
                    rem = data[n:]
                    enc.stdin.write(data[:n])
                    await enc.stdin.drain()
                    written += n
                    ahead = written / PCM_BPS - (time.monotonic() - clock)
                    if ahead > LEAD:
                        await asyncio.sleep(ahead - LEAD)
                    if self._stop_at and time.monotonic() > self._stop_at and not self.listeners:
                        return
            finally:
                await _reap(dec)
            played = (written - started) / PCM_BPS
            if played < 1:                            # unreadable file: skip, but don't spin
                fails += 1
                if fails >= 5:
                    raise RuntimeError("five tracks in a row failed to decode")
                continue
            fails = 0
            loop.call_later(max(0.0, written / PCM_BPS - (time.monotonic() - clock)),
                            lambda t=t, d=played: asyncio.ensure_future(self._played(t, d)))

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


def icy_block(title):
    """One ICY metadata block: length byte (x16) + StreamTitle, NUL-padded."""
    text = f"StreamTitle='{title.replace(chr(39), '`')}';".encode()[:255 * 16]
    n = -(-len(text) // 16)
    return bytes([n]) + text.ljust(n * 16, b"\0")
