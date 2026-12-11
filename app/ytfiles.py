"""YouTube audio downloaded to a temporary folder before (and while) it plays.

Streaming from googlevideo at playback speed over one long request gets throttled: the input
can stall for seconds mid-song. yt-dlp downloads far faster than playback, so a song is on disk
within seconds, and a long mix stays ahead of playback.
Files are deleted an hour after last use, the folder is kept under MAX_BYTES, and it is
emptied when the server starts.
"""
import json
import logging
import shutil
import subprocess
import threading
import time
from pathlib import Path

log = logging.getLogger("radio.yt")

KEEP = 3600              # delete a file this long after it was last used
MAX_BYTES = 500 << 20    # and keep the folder under this (oldest unused files go first)


class Item:
    def __init__(self, path):
        self.path = path
        self.size = 0                 # total bytes (known once yt-dlp reports it)
        self.have = 0                 # bytes on disk so far
        self.done = False
        self.error = None
        self.used = time.time()
        self.readers = 0              # open /yt/file responses
        self.sized = threading.Event()
        self.title = ""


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

    def ensure(self, vid, info=None, title=None):
        """Start downloading vid unless it's on disk or on its way. -> Item. Doesn't block.
        info: yt-dlp's metadata if the caller already has it (saves a second ~5 s lookup)."""
        with self.lock:
            it = self.items.get(vid)
            if it and not it.error:
                it.used = time.time()
                return it
            it = self.items[vid] = Item(self.root / f"{vid}.audio")
            it.title = title or (info or {}).get("title") or ""
        threading.Thread(target=self._download, args=(it, vid, info), daemon=True).start()
        return it

    def get(self, vid):
        it = self.items.get(vid)
        if it:
            it.used = time.time()
        return it

    def _download(self, it, vid, info):
        """yt-dlp does the download itself: it knows how each YouTube client must be asked
        (plain Range requests to some of its addresses are refused). Its progress lines tell
        how much is on disk, so playback can start long before the end."""
        t0, tail = time.time(), []
        cmd = ["yt-dlp", "-f", "bestaudio/best", "--no-playlist", "--no-part", "--force-overwrites",
               "--quiet", "--no-warnings", "--progress", "--newline",
               "--progress-template", "download:@@ %(progress.downloaded_bytes)s %(progress.total_bytes)s",
               "-o", str(it.path)]
        if info:
            meta = self.root / f"{vid}.info.json"
            meta.write_text(json.dumps(info))
            cmd += ["--load-info-json", str(meta)]
        else:
            cmd.append(f"https://www.youtube.com/watch?v={vid}")
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            for line in proc.stdout:
                if line.startswith("@@ "):
                    _, done, total = line.split()
                    if total.isdigit() and not it.size:
                        it.size = int(total)
                        it.sized.set()
                    if it.path.exists():
                        it.have = it.path.stat().st_size
                elif line.strip():
                    tail = (tail + [line.strip()])[-3:]
            if proc.wait() != 0 or not it.path.exists():
                raise RuntimeError((tail or ["yt-dlp failed"])[-1].removeprefix("ERROR: "))
            it.size = it.have = it.path.stat().st_size
            it.done = True
            log.info("youtube %s: downloaded, %.1f MB in %.1fs", _name(vid, it), it.have / 1e6, time.time() - t0)
        except Exception as e:
            it.error = str(e) or type(e).__name__
            log.warning("youtube %s: download failed after %.1f MB: %s", _name(vid, it), it.have / 1e6, it.error)
        finally:
            it.sized.set()
            (self.root / f"{vid}.info.json").unlink(missing_ok=True)
            self.cleanup()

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
                log.info("youtube %s: deleted (%s), %.1f MB", _name(vid, it), why, it.have / 1e6)


def _name(vid, it):
    return f'"{it.title}" [{vid}]' if it.title else vid
