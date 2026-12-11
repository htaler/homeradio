"""YouTube audio downloaded to a temporary folder before (and while) it plays.

Streaming from googlevideo at playback speed over one long request gets throttled: the input
can stall for seconds mid-song. Fetching in Range chunks (as yt-dlp does) runs at full line
speed, so a song is on disk in about a second, and a long mix stays far ahead of playback.
Files are deleted an hour after last use, the folder is kept under MAX_BYTES, and it is
emptied when the server starts.
"""
import logging
import re
import shutil
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

log = logging.getLogger("radio.yt")

CHUNK = 2 << 20          # bytes per Range request
KEEP = 3600              # delete a file this long after it was last used
MAX_BYTES = 500 << 20    # and keep the folder under this (oldest unused files go first)


class Item:
    def __init__(self, path):
        self.path = path
        self.size = 0                 # total bytes (known after the first chunk)
        self.have = 0                 # bytes on disk so far
        self.done = False
        self.error = None
        self.used = time.time()
        self.readers = 0              # open /yt/file responses
        self.sized = threading.Event()


class YtFiles:
    def __init__(self, root):
        self.root = Path(root)
        shutil.rmtree(self.root, ignore_errors=True)    # leftovers from before a restart
        self.root.mkdir(parents=True, exist_ok=True)
        self.items = {}               # video id -> Item
        self.lock = threading.Lock()
        threading.Thread(target=self._sweep, daemon=True).start()

    def _sweep(self):
        """Remove files an hour after last use even if nothing new is downloaded."""
        while True:
            time.sleep(600)
            try:
                self.cleanup()
            except Exception as e:
                log.warning("youtube cleanup: %s", e)

    def ensure(self, vid, url, ua, refresh=None):
        """Start downloading vid unless it's on disk or on its way. -> Item. Doesn't block.
        refresh() -> (url, ua): a fresh address if YouTube refuses this one (403)."""
        with self.lock:
            it = self.items.get(vid)
            if it and not it.error:
                it.used = time.time()
                return it
            it = self.items[vid] = Item(self.root / f"{vid}.audio")
        threading.Thread(target=self._download, args=(it, url, ua, refresh), daemon=True).start()
        return it

    def get(self, vid):
        it = self.items.get(vid)
        if it:
            it.used = time.time()
        return it

    def _download(self, it, url, ua, refresh=None):
        t0 = time.time()
        try:
            with open(it.path, "wb") as f:
                while not it.size or it.have < it.size:
                    end = it.have + CHUNK - 1
                    if it.size:
                        end = min(end, it.size - 1)
                    try:
                        data, total = self._chunk(url, ua, it.have, end)
                    except urllib.error.HTTPError as e:
                        if e.code not in (401, 403, 410) or not refresh:
                            raise
                        log.info("youtube %s: address refused (%s), asking for a new one", it.path.stem, e.code)
                        url, ua = refresh()
                        refresh = None                    # once: a second refusal is a real error
                        continue
                    if not it.size:
                        it.size = total or 0
                        it.sized.set()
                    if not data:
                        break
                    f.write(data)
                    f.flush()
                    it.have += len(data)
                    if not total and len(data) < CHUNK:   # server didn't say the size: short read = end
                        break
            it.size = it.have
            it.done = True
            log.info("youtube %s: %.1f MB in %.1fs", it.path.stem, it.have / 1e6, time.time() - t0)
        except Exception as e:
            it.error = str(e) or type(e).__name__
            log.warning("youtube %s: download failed after %.1f MB: %s", it.path.stem, it.have / 1e6, it.error)
        finally:
            it.sized.set()
            self.cleanup()

    @staticmethod
    def _chunk(url, ua, start, end):
        """One Range request, retried. -> (bytes, total size or None)."""
        for attempt in range(4):
            try:
                req = urllib.request.Request(url, headers={"Range": f"bytes={start}-{end}",
                                                          **({"User-Agent": ua} if ua else {})})
                with urllib.request.urlopen(req, timeout=20) as r:
                    m = re.search(r"/(\d+)$", r.headers.get("Content-Range", ""))
                    return r.read(), int(m.group(1)) if m else None
            except urllib.error.HTTPError as e:
                if e.code == 416:                 # asked past the end
                    return b"", start
                if e.code in (401, 403, 404, 410):  # expired or gone: retrying won't help
                    raise
                err = e
            except Exception as e:
                err = e
            time.sleep(1 + 2 * attempt)
        raise err

    def cleanup(self):
        now = time.time()
        with self.lock:
            idle = sorted((it.used, vid) for vid, it in self.items.items()
                          if (it.done or it.error) and not it.readers)
            total = sum(it.have for it in self.items.values())
            for used, vid in idle:
                if now - used < KEEP and total <= MAX_BYTES:
                    continue
                why = f"unused for {(now - used) / 60:.0f} min" if now - used >= KEEP else \
                    f"folder over {MAX_BYTES >> 20} MB"
                it = self.items.pop(vid)
                total -= it.have
                it.path.unlink(missing_ok=True)
                log.info("youtube %s: deleted (%s), %.1f MB", vid, why, it.have / 1e6)
