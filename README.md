<p align="center"><img src="assets/header.png" alt="Home Radio: radio, Plex and YouTube on the speakers you already own" width="100%"></p>

# Home Radio

A small self-hosted web app that puts internet radio, your **Plex music library** and YouTube audio on the speakers in your house: **Google Cast** devices, **AirPlay** receivers, or the browser you're holding. One Docker container on a NAS or home server, one web page, no accounts, no cloud. Playback keeps going when your phone is off: the server is the player.

| Speakers and My stations | Browse 16 genres |
|:---:|:---:|
| <img src="assets/radio.png" alt="Radio view: four speakers, two of them playing, and the pinned stations" width="420"> | <img src="assets/browse.png" alt="The Jazz &amp; Blues genre with station descriptions" width="420"> |

More: [Plex albums and phone screenshots](#screenshots).

## Features

- **Speakers found automatically** over mDNS: Google Cast (Nest/Google speakers, smart displays, TVs) and AirPlay (RAOP) receivers.
- **My stations, one search, browse**: the stations you actually play are pinned at the top (shared by every device in the house). Everything else is one diacritics-insensitive search away, or browsed by source and genre with one-line descriptions. No 100-item dropdowns. While a station plays, **☆ Add to My stations** on the speaker card pins it in one tap.
- **AudioAddict premium**: one listen key unlocks 382 channels on six networks (DI.FM, RadioTunes, Rock Radio, JazzRadio, Classical Radio, Zen Radio), with your DI.FM favorites marked (optional).
- **470 curated stations in 16 genres** from [recommended-radio-streams](https://github.com/deroverda/recommended-radio-streams) (underground electronic, freeform, jazz, ambient and more), with descriptions, homepages and the curator's picks. A snapshot ships with the app; **Update lists** fetches the current list and AudioAddict's channels and shows what's new and what's gone.
- **Built-in stations**: Radio Paradise (Main, Mellow, Rock, Global, Serenity), Radio 357, Radio Nowy Świat.
- **Plex albums** (optional): a separate Albums view (`/plex`) with your whole music library as a cover wall: search (diacritics-insensitive), sort, Play / Shuffle / play from a track, ⏮ ⏯ ⏭ on every speaker type. Built for libraries with thousands of albums.
- **Plex radio**: your library as a real internet-radio stream at `/radio/plex.mp3`. It's a smart shuffle: about a quarter of the songs are well known (Last.fm popularity), the rest are deep cuts and your 4–5★ tracks. With Plex sonic analysis it plays short runs of songs that sound alike, then jumps somewhere new. Volume is evened out between songs. Paste the link into VLC, a phone radio app or a car, or pick it under Built-in. Everyone hears the same song, with titles in the stream. It runs only while someone listens. It can play your own [jingles](#jingles-plex-radio-only) too. [More about Plex radio](#plex-radio).
- **Plex play history**: every player reports to Plex like a Plexamp client would. Tracks show under "Now Playing" in Plex, and play counts and history stay correct.
- **Paste any link**: a stream URL, `.pls`/`.m3u`, a YouTube video or live stream, a **YouTube / YouTube Music playlist or album** (opens like a Plex album: cover and track list, play from any track or shuffle), or anything else [yt-dlp](https://github.com/yt-dlp/yt-dlp) understands. Plays audio only. Only the **link** (and a name) is saved for one-tap replay. YouTube audio is downloaded by yt-dlp to a temporary folder just before it plays (playback starts while the download runs; the next two songs of a playlist are fetched ahead), because YouTube throttles slow streaming and songs would stall mid-way. The files are deleted an hour after last use, the folder stays under 500 MB, and it's emptied whenever the server starts. Set `YT_CACHE` to move it (default `/tmp/homeradio-yt` inside the container). Live streams are streamed as before.
- **Now playing**: track titles from the AudioAddict and Radio Paradise APIs, or ICY stream metadata.
- **"This device"**: play in the browser itself. Radio streams go straight from the station to the browser, and the server only steps in for YouTube and formats the browser can't play. Lock-screen controls via the Media Session API.
- **Installable app**: an **⬇ Install app** button adds Home Radio to the Dock or home screen with its own icon and window (Safari *Add to Dock*, Chrome *Create shortcut → Open as window*, iOS *Add to Home Screen*). Over HTTPS, Chrome and Edge show their one-click install prompt instead. The service worker has no fetch handler, so streams never pass through it.
- Per-speaker volume and stop; several speakers can play different things at once.
- **No audio is kept**: everything is streamed and decoded in memory, apart from the temporary YouTube files above. The data folder holds only settings, links and cached station lists.

## Screenshots

**Plex albums**: the cover wall

<img src="assets/albums.jpg" alt="Albums view: player bar, search, sorting and a wall of album covers" width="100%">

**An open album**: play it all, shuffle, or start from any track

<img src="assets/album.jpg" alt="An open album with Play, Shuffle and the track list" width="100%">

**On a phone**

<p align="center">
  <img src="assets/phone.png" alt="Radio view on a phone" width="300">
  &nbsp;&nbsp;
  <img src="assets/phone-albums.jpg" alt="Albums view on a phone" width="300">
</p>

<sub>The speakers are made up; the albums are a random pick from a real Plex library. Cover art belongs to its respective owners.</sub>

## Why AirPlay goes through cliraop

Many AirPlay 2 receivers that aren't Apple devices (in my case a Belkin SOUNDFORM Connect adapter) accept a connection from open-source AirPlay 2 senders (pyatv, OwnTone) and then play **silence**. The same receivers play fine over plain **AirPlay 1 (RAOP)**. So the AirPlay path here is:

```
ffmpeg (any source → 44.1 kHz s16le PCM) → Python (software volume) → cliraop → receiver
```

[cliraop](https://github.com/philippe44/libraop) is built from source in the Dockerfile, from a pinned commit plus [`cliraop-home-radio.patch`](cliraop-home-radio.patch), which fixes four problems:

1. **Partial pipe reads corrupt audio.** `read()` on a pipe can return a byte count that isn't a multiple of a frame. The remainder was dropped, which misaligned the 16-bit samples and produced loud noise, mostly in the first seconds of a stream.
2. **Busy-wait.** The loop polled the player with no sleep, so it used 100% of a CPU core for the whole stream. With the patch the container uses about 1–2% CPU while streaming.
3. **Never exits on EOF.** With the patch it plays out its buffer, disconnects and exits.
4. **`raopcl_disconnect` hangs** (the RTP threads are joined before they're told to stop). This is upstream [#61](https://github.com/philippe44/libraop/issues/61).

1 and 2 are reported upstream with a patch: [philippe44/libraop#63](https://github.com/philippe44/libraop/issues/63).

An album on AirPlay is **one** cliraop session: the server runs one ffmpeg per track into the same pipe, so tracks play **gapless** with no reconnects. Pause remembers the position and resumes with `ffmpeg -ss`.

Volume for AirPlay is applied in software, scaling the PCM samples, so moving the slider never reconnects the stream. You hear the change after the receiver's ~1.25 s buffer. cliraop's own volume is fixed at `airplay_max_volume`.

Google Cast speakers get the station's stream URL directly, as a phone would send it. YouTube, and anything a speaker refuses, is converted to MP3 by the server and served at `/stream/<token>.mp3`. Albums use the speaker's native queue, so it moves to the next track by itself.

## Plex

The server is the middle man between Plex and the speakers. **The Plex token never leaves the server:**
- speakers and browsers only get `/plex/track/<id>` and `/plex/thumb/<id>` URLs on this app;
- clients only send numeric `ratingKey`s, never Plex paths.

MP3, FLAC and AAC pass through untouched, with HTTP Range support for seeking. Other formats (Musepack, MP2…) are converted to MP3 on the fly. Covers Plex can't convert show a placeholder.

**Play history**: the server reports each player's Plex track to `/:/timeline` every 10 s ("Now Playing" in Plex), then sends `stopped` on a track change. Plex counts the play itself at ≥90%; a track left within 15 s of its end counts as played, so short tracks aren't missed between samples. Each speaker shows up in Plex as its own device. "This device" reports through the page.

### Plex radio

Plex radio turns your music library into an internet radio station. It appears as soon as Plex is set up. Two ways to listen:
- in Home Radio, pick it under **Built-in**, on any speaker or on "This device";
- in VLC, a phone radio app or anything else that plays internet radio, open `http://<server-ip>:8780/radio/plex.mp3`.

The station's name (default "Plex Radio") and its **Never play** list are on the **Settings** page, under *Plex radio*.

**How it works:** one ffmpeg per track decodes to raw PCM, and a single MP3 encoder (192 kbit/s) turns the joined PCM into one stream, so tracks follow each other without gaps. The server sends that stream to every listener and inserts ICY titles for clients that ask for them.

**How it picks songs:**
- Each run of 3–6 songs starts from one of three groups: hits (≥100k Last.fm listeners, Plex's `ratingCount`), your 4–5★ tracks, or anything else. The share is 35/10/55.
- The rest of the run comes from the current song's sonic neighbours (`/library/metadata/{id}/nearest`), keeping the same mix where it can. Without sonic analysis, every song is a fresh pick.
- Skipped: 1–2★ tracks, anything played in Plex within 7 days, tracks under a minute, the last 500 songs (including the same song on another album), and an artist heard within the last 3 hours.
- Christmas songs play only in December. Outside December the station skips tracks on albums or tracks with a Holiday/Christmas genre in Plex, plus anything with a Christmas word in the song or album title (English, Polish and a few German ones, e.g. "Christmas", "Jingle Bells", "Cicha noc", "kolęda"). It's not perfect, but it catches most of them.
- Stand-up and spoken word never play. The station skips albums with Plex's "Comedy/Spoken" genre or a stand-up / spoken-word / humor style, unless the album also has a music style (song parody, novelty, comedy rock), so comedy music like "Weird Al" Yankovic still plays.
- **Never play** (Settings → Plex radio): one entry per line. A song is skipped whenever its file path contains an entry, capitals ignored, so an entry can be a folder, an artist, an album or a single word, e.g. `Audiobooks` or `/Soundtracks/`. It applies from the next song.

**Sound and playback:**
- Volume: Plex's loudness analysis (`gain`) plus 5 dB, boosts capped at 6 dB, with a limiter. The stream lands around −14 LUFS.
- The station starts with the first listener. Everyone who tunes in after that joins the same broadcast and hears the same song at the same point, give or take a few seconds of buffering, like on a real radio station. It stops 20 s after the last listener leaves.
- CPU cost is the same for one listener or ten. Each listener needs about 0.2 Mbit/s of bandwidth.
- Plays are reported to Plex as one device, "Home Radio station".
- Cast speakers with a screen show the station's name and the Home Radio logo: they don't take title changes in the middle of a live stream, and reconnecting at each song leaves a gap. The page, the phone's lock screen and radio apps show every song.

#### Jingles (Plex radio only)

Plex radio can play short audio clips between songs, like a real station. **Jingles only work on Plex radio**: you won't hear them on other stations, Plex albums, YouTube or pasted links.

Put your clips (mp3, m4a, ogg, flac, wav) in the jingles folder. A random one plays when the stream starts and before every jump to a new run of songs, never the same one twice in a row, loudness-matched to the music. New clips are picked up without a restart.

There's no jingles option on the Settings page, only the folder. By default that's `jingles` inside your data folder, e.g. `/share/Container/home-radio/data/jingles/` on QNAP. Create it if it doesn't exist.

To keep the clips somewhere else, mount that folder and point `JINGLES` at it. Add the two marked lines to your `compose.yml` or NAS app, then recreate the container:

```yaml
    environment:
      - TZ=UTC
      - JINGLES=/jingles                         # add: the folder as the container sees it
    volumes:
      - /share/Container/home-radio/data:/data
      - /share/Music/jingles:/jingles:ro         # add: your folder : /jingles (read-only is enough)
```

To turn jingles off, empty the folder.

## Running it

Home Radio runs as one Docker container from a ready image, `ghcr.io/htaler/homeradio:latest`. GitHub Actions builds it on every push to `main` ([`.github/workflows/image.yml`](.github/workflows/image.yml)), so your server only downloads it and never compiles anything.

Requirements: a Linux **x86_64** machine with Docker, on the same LAN as the speakers. The container needs **host networking**: without it the page still works, but no speakers are found (mDNS discovery doesn't cross Docker's bridge network). Docker Desktop on Windows and macOS runs containers in a VM, so there the speakers usually aren't found either; playback in the browser ("This device") still works.

Your settings live outside the container, in a folder on the server mapped to `/data` (see [Configuration](#configuration-settings-page-or-dataconfigjson)). Deleting or updating the container never touches them.

### Option A: a NAS app (QNAP Container Station, Synology Container Manager, Portainer)

1. Create a folder for the settings, e.g. `/share/Container/home-radio/data` on QNAP or `/volume1/docker/home-radio/data` on Synology.
2. Leave it empty: you'll enter your keys on the app's **Settings** page.
3. Create a new application (QNAP: *Applications → Create*; Synology: *Project → Create*; Portainer: *Stacks → Add stack*) and paste:

```yaml
services:
  radio:
    image: ghcr.io/htaler/homeradio:latest
    container_name: home-radio
    network_mode: host          # required: speaker discovery and speakers fetching the stream
    restart: unless-stopped
    pull_policy: always         # recreating the app fetches the newest image
    environment:
      - TZ=UTC                  # your timezone, e.g. Europe/Berlin
    volumes:
      - /share/Container/home-radio/data:/data   # your settings folder : /data (keep the right side)
    logging:
      driver: json-file
      options:
        max-size: "1m"
        max-file: "3"
```

Change the left side of the `volumes` line to the full path of your folder. A relative path such as `./data` would point into the NAS app's own folder, so the app would start without your settings.

**To update:** wait for the build on GitHub to finish (the *Actions* tab), then *Recreate* the app (on QNAP; *Rebuild* or *Pull and redeploy* elsewhere). Thanks to `pull_policy: always` it fetches the newest image. Old images stay on disk; delete them now and then under *Images*.

### Option B: the command line

```sh
git clone https://github.com/htaler/homeradio.git
cd homeradio
mkdir data
cp config.example.json data/config.json   # optional: or use the Settings page
chmod 600 data/config.json
docker compose up -d
```

To update, get the current repo first, then either build the image on your machine or download the ready one:

```sh
git pull
docker compose up -d --build                    # build it here (always works, takes a few minutes)
# or
docker compose pull && docker compose up -d     # download the image GitHub built (faster, no compiling)
```

`git pull` matters either way: it brings the current `compose.yml` too. A clone made before December 7, 2026 names a local image (`home-radio:1`) that exists in no registry, so `docker compose pull` fails there until you `git pull`.

Either way, open `http://<server-ip>:8780`; the albums are at `/plex`.

### Configuration: Settings page or `data/config.json`

The easiest way is the **Settings** page (top right): paste your AudioAddict listen key and your Plex address and token, use **Test** to check them, then **Save**. Changes apply at once, without a restart. The page never shows a saved key again, only its last four characters, and saves it to `data/config.json`.

Anyone on your network who can open the page can change these settings, the same as everything else in the app. If the data folder is read-only for the container, the page says so and you edit `config.json` by hand instead (then restart the container). The keys:

| key | meaning |
|---|---|
| `listen_key` | AudioAddict **premium** listen key (find it in your account settings on di.fm). Leave it out to hide the six networks; everything else works. |
| `airplay_max_volume` | cliraop volume, 0–100 (maps to −30…0 dB on the receiver). The page's slider scales below this. Default 80. |
| `plex.url` | Plex Media Server address as seen from the container. With host networking on the same machine: `http://127.0.0.1:32400`. |
| `plex.token` | Your Plex token. Leave the `plex` block out to hide the Albums view. |
| `radio_name` | Name of the Plex radio station. Default "Plex Radio". |
| `radio_exclude` | Plex radio's **Never play** list: an array of text fragments matched against file paths. |

**Getting the Plex token:** in Plex Web, open any item → ⋯ → *Get Info* → *View XML*. The token is the `X-Plex-Token=` value in the address bar. On the Plex server machine it's also `PlexOnlineToken` in `Preferences.xml`.

⚠️ **The Plex token is admin-level access to your whole Plex server**, not just music. Keep `data/config.json` at `chmod 600`, and never put the server on the internet.

Optional: put a DI.FM playlist export as `data/favorites.pls` to pin those channels at the top of the DI.FM list.

`data/` also holds `stations.json` (your pasted links), `pins.json` (My stations; filled on first start from the built-ins, your links and DI.FM favorites), `state.json` (per-speaker volume and last station) and a weekly channel-list cache.

### Local development (macOS/Linux)

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
# needs ffmpeg and yt-dlp's JS runtime (deno) on PATH, and a cliraop binary for AirPlay
CLIRAOP=/path/to/cliraop PATH="$PWD/.venv/bin:$PATH" .venv/bin/python app/app.py
```

Environment variables: `DATA` (default `./data`), `PORT` (default `8780`), `CLIRAOP` (default `cliraop`), `YT_CACHE` (temporary YouTube files, default `/tmp/homeradio-yt`), `JINGLES` (Plex radio jingles, default `jingles` in the data folder).

## Notes and limitations

- **No authentication.** Anyone on your LAN can use it. Don't expose it to the internet. With "This device", the browser receives AudioAddict stream URLs, which contain your listen key.
- **YouTube breaks from time to time.** The fix is almost always a newer yt-dlp: bump it in `requirements.txt` and rebuild. Public albums and playlists (including YouTube Music) work without logging in. Private playlists would need account cookies, which this app doesn't use. Note that YouTube's terms only allow playback through its own player.
- **AirPlay receivers that require pairing or a password** (Apple TV, a Mac's AirPlay Receiver set to "Current User") are listed but won't play through cliraop.
- **Playback state is in memory.** A container restart stops playback; nothing resumes automatically.
- **Google Cast:** the server never calls `disconnect()` on a Cast device. Some (e.g. the Lenovo Smart Clock) stop the stream when a sender closes its connection.

## How it's built

One Python process ([aiohttp](https://docs.aiohttp.org/)), no workers or queues:

- `app/app.py`: HTTP API, the MP3 transcoding endpoints, browser playback endpoints, the Plex play reporter.
- `app/catalog.py`: AudioAddict channel lists, built-in and saved stations, URL resolution (`.pls`/`.m3u`/HLS/yt-dlp, YouTube playlists), now-playing lookups.
- `app/directory.py`: the curated station list: parses the recommended-radio-streams README (same rules as that repo's own playlist generator), bundled snapshot `app/curated.json`, updates with a diff. `python3 app/directory.py` refreshes the snapshot.
- `app/station.py`: Plex radio, the shared MP3 stream.
- `app/ytfiles.py`: YouTube audio downloaded by yt-dlp to a temporary folder, cleaned up after an hour.
- `app/plex.py`: Plex library (album list, tracks), the token-holding proxy, play reporting.
- `app/players.py`: mDNS discovery (zeroconf), Cast speakers ([pychromecast](https://github.com/home-assistant-libs/pychromecast), one persistent connection each, native queue for albums), AirPlay speakers (ffmpeg → volume → cliraop, gapless album queue, with a watchdog that restarts on stalls and backs off).
- `app/static/index.html`: the whole UI (Radio and Albums views in one document, so browser playback survives switching), vanilla JS, no build step.

## Credits

[libraop/cliraop](https://github.com/philippe44/libraop) by philippe44 (MIT) · [pychromecast](https://github.com/home-assistant-libs/pychromecast) · [python-zeroconf](https://github.com/python-zeroconf/python-zeroconf) · [yt-dlp](https://github.com/yt-dlp/yt-dlp) · [FFmpeg](https://ffmpeg.org/) · [aiohttp](https://github.com/aio-libs/aiohttp) · curated stations from [recommended-radio-streams](https://github.com/deroverda/recommended-radio-streams) by deroverda (CC0)

Not affiliated with AudioAddict, Plex, Radio Paradise or any station. You need your own premium subscription for the AudioAddict networks. Plex works with a free Plex account; no Plex Pass needed.

## License

MIT
