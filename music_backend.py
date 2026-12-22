import asyncio
import html as html_lib
import glob
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import closing, contextmanager, nullcontext
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import aiohttp
import yt_dlp
from yt_dlp.extractor.youtube import YoutubeIE
from yt_dlp.postprocessor.common import PostProcessor

_CACHE_ROOT = os.path.join(os.path.expanduser("~"), ".cache", "discordbot", "music")
os.makedirs(_CACHE_ROOT, mode=0o700, exist_ok=True)
_CACHE_DB = os.path.join(_CACHE_ROOT, "tracks.sqlite3")
TEMP_DIR = os.path.join(_CACHE_ROOT, "audio")
DEFAULT_COOKIE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.txt")
DEFAULT_USER_AGENT = os.getenv(
    "USER_AGENT",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/143.0.0.0",
)
os.makedirs(TEMP_DIR, mode=0o700, exist_ok=True)
logger = logging.getLogger("discordbot.music")
_AUDIO_EXTENSIONS = ("opus", "m4a", "webm", "mp4", "mp3", "ogg", "wav", "aac", "flac", "mkv", "mka", "3gp")
_AUDIO_CACHE_BYTES = max(1, int(os.getenv("MUSIC_CACHE_MAX_MB", "256"))) * 1024 * 1024
_AUDIO_CACHE_LOCK = threading.RLock()


class DownloadTimingPP(PostProcessor):
    """Mark when yt-dlp has selected a format and is about to download it."""

    def __init__(self, track_found):
        super().__init__()
        self.started_at: float | None = None
        self.track_found = track_found

    def run(self, information):
        if self.started_at is None:
            self.started_at = time.perf_counter()
            self.track_found(information)
        return [], information


YDL_OPTIONS_FAST = {
    "format": "bestaudio/best[ext=mp4]/18/best",
    "noplaylist": True,
    "default_search": "ytsearch1",
    "quiet": True,
    "no_warnings": True,
    "no_color": True,
    # More retries for high-latency / flaky connections
    "retries": 10,
    "fragment_retries": 15,
    # Download fragments in parallel — critical on high-latency links to hide RTT
    "concurrent_fragment_downloads": 8,
    "nocheckcertificate": True,
    "youtube_include_dash_manifest": True,
    "youtube_include_hls_manifest": True,
    "skip_download": False,
    "writethumbnail": False,
    "writesubtitles": False,
    "writeautomaticsub": False,
    "getcomments": False,
    "cachedir": os.path.join(tempfile.gettempdir(), "yt_dlp_cache"),
    "user_agent": DEFAULT_USER_AGENT,
    "proxy": None,
    "extractor_args": {
        "youtube": {
            "player_skip": [],
        }
    },
    "lazy_playlist": True,
    "playlist_items": "1",
    "noprogress": True,
    "no_part": True,
    "updatetime": False,  # Keep local cache timestamps for eviction.
    # 512KB buffer — critical for high-latency (cross-Pacific) connections
    # The default 16KB causes FFmpeg buffer starvation and audible stuttering
    "buffersize": 524288,
    "sleep_interval": 0,
    "max_sleep_interval": 0,
    "outtmpl": os.path.join(TEMP_DIR, "%(id)s.%(ext)s"),
}

# 3 workers so multiple songs can be queued/prefetched without blocking each other
_ydl_executor = ThreadPoolExecutor(max_workers=5, thread_name_prefix="yt-dlp")
# Allow 2 concurrent extractions (e.g. current + prefetch running in parallel)
_extract_semaphore = asyncio.Semaphore(3)
_info_cache: dict[str, tuple[float, dict]] = {}
_info_cache_lock = asyncio.Lock()
_inflight_queries: dict[str, asyncio.Future] = {}
_inflight_queries_lock = asyncio.Lock()
_INFO_CACHE_TTL = max(1, int(os.getenv("MUSIC_CACHE_MAX_DAYS", "7"))) * 86400
_INFO_CACHE_MAX_KEYS = 512
_DISK_MAX_KEYS = max(4096, _AUDIO_CACHE_BYTES // (256 * 1024))
_CACHE_INFO_FIELDS = ("id", "title", "duration", "thumbnail", "uploader", "webpage_url", "extractor_key", "ie_key", "ext")


def normalize_query(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip()
    return value if is_url_query(value) else value.casefold()


def clone_info(info: dict) -> dict:
    return dict(info)


def track_label(info: dict | None) -> str:
    if not info:
        return "unknown"
    title = info.get("title") or "unknown"
    video_id = info.get("id") or "unknown"
    return f"{title} [{video_id}]"


async def extract_spotify_metadata(url: str) -> list[str] | str | None:
    """Extract song title and artist from a Spotify URL."""
    try:
        if "spotify.link" in url:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, allow_redirects=True, timeout=10) as resp:
                    url = str(resp.url)
                    logger.info("Redirected spotify.link to: %s", url)

        embed_url = url
        if "/embed/" not in url:
            embed_url = url.replace("open.spotify.com/track/", "open.spotify.com/embed/track/")
            embed_url = embed_url.replace("open.spotify.com/playlist/", "open.spotify.com/embed/playlist/")
            embed_url = embed_url.replace("open.spotify.com/album/", "open.spotify.com/embed/album/")
        if "?" in embed_url:
            embed_url = embed_url.split("?")[0]

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Accept-Language": "en-US,en;q=0.9",
        }
        async with aiohttp.ClientSession(headers=headers) as session:
            async with session.get(embed_url, timeout=10) as response:
                if response.status != 200:
                    logger.warning("Spotify metadata request failed with status %d for %s", response.status, embed_url)
                    return None
                html = await response.text()

                is_collection = "/playlist/" in embed_url or "/album/" in embed_url
                tracks = []

                t_matches = re.findall(r'\"title\":\"([^\"]+)\".*?\"artists\":\[\{.*?\"name\":\"([^\"]+)\"', html)
                for t_name, a_name in t_matches:
                    t, a = html_lib.unescape(t_name).strip(), html_lib.unescape(a_name).strip()
                    if t.lower() not in ("spotify", "playlist", "album"):
                        tracks.append(f"{t} {a}")

                if not tracks:
                    ts_matches = re.findall(r'\"title\":\"([^\"]+)\",\"subtitle\":\"([^\"]+)\"', html)
                    for t_name, s_name in ts_matches:
                        t, s = html_lib.unescape(t_name).strip(), html_lib.unescape(s_name).strip()
                        if t.lower() not in ("spotify", "playlist", "album"):
                            tracks.append(f"{t} {s}")

                if not tracks:
                    na_matches = re.findall(r'\"name\":\"([^\"]+)\",\"artists\":\[\{.*?\"name\":\"([^\"]+)\"', html)
                    for t_name, a_name in na_matches:
                        t, a = html_lib.unescape(t_name).strip(), html_lib.unescape(a_name).strip()
                        if t.lower() not in ("spotify", "playlist", "album"):
                            tracks.append(f"{t} {a}")

                if tracks:
                    if is_collection:
                        logger.info("Extracted %d tracks from Spotify collection: %s", len(tracks), url)
                        return tracks
                    return tracks[0]

                og_title = re.search(r'property="og:title"\s+content="([^"]+)"', html)
                if og_title:
                    title = html_lib.unescape(og_title.group(1).replace(" | Spotify", "").strip())
                    if title.lower() not in ("spotify", "playlist", "album"):
                        og_desc = re.search(r'property="og:description"\s+content="([^"]+)"', html)
                        if og_desc:
                            desc = html_lib.unescape(og_desc.group(1))
                            artist = desc.split(" · ")[0] if " · " in desc else ""
                            return f"{title} {artist}".strip()
                        return title

                snippet = html[:500].replace("\n", " ")
                logger.warning("Spotify extraction failed for %s. Snippet: %s", embed_url, snippet)
                return None
    except Exception as exc:
        logger.warning("Failed to extract Spotify metadata from %s: %s", url, exc)
        return None


def get_yt_dlp_auth_config() -> dict:
    use_cookies = os.getenv("YTDLP_USE_COOKIES", "false").strip().lower() in ("1", "true", "yes", "on")
    if not use_cookies:
        return {}

    cookies_path = os.getenv("YTDLP_COOKIES") or os.getenv("YOUTUBE_COOKIES_PATH")
    cookies_from_browser = os.getenv("YTDLP_COOKIES_FROM_BROWSER")
    auth_options: dict = {}

    # Browser profile authentication is prioritized over file-based cookies
    if cookies_from_browser:
        auth_options["cookiesfrombrowser"] = (cookies_from_browser,)
    elif cookies_path:
        if os.path.exists(cookies_path):
            if os.access(cookies_path, os.R_OK):
                auth_options["cookiefile"] = cookies_path
            else:
                logger.error("Configured yt-dlp cookie file is NOT READABLE: %s (Check permissions!)", cookies_path)
        else:
            logger.info("Configured yt-dlp cookie file does not exist; continuing without cookies: %s", cookies_path)
    elif os.path.exists(DEFAULT_COOKIE_FILE):
        if os.access(DEFAULT_COOKIE_FILE, os.R_OK):
            auth_options["cookiefile"] = DEFAULT_COOKIE_FILE
        else:
            logger.warning("Default yt-dlp cookie file is NOT READABLE: %s", DEFAULT_COOKIE_FILE)

    return auth_options


class TrackUnavailable(Exception):
    """An expected failure to find playable audio."""


def build_ydl_options(base_options: dict) -> dict:
    auth_cfg = get_yt_dlp_auth_config()
    options = {
        **deepcopy(base_options),
        **auth_cfg,
    }

    force_ipv4 = os.getenv("YTDLP_FORCE_IPV4")
    if force_ipv4 is not None:
        options["force_ipv4"] = force_ipv4.lower() in ("1", "true", "yes", "on")

    js_runtime = os.getenv("YTDLP_JS_RUNTIME")
    if js_runtime:
        options["js_runtimes"] = {js_runtime: {}}

    remote_components = os.getenv("YTDLP_REMOTE_COMPONENTS")
    if remote_components:
        options["remote_components"] = [remote_components]

    if auth_cfg.get("cookiefile"):
        logger.info("Using yt-dlp cookies from %s", auth_cfg["cookiefile"])
    elif auth_cfg.get("cookiesfrombrowser"):
        logger.info("Using yt-dlp cookies from browser profile: %s", auth_cfg["cookiesfrombrowser"][0])

    return options


@contextmanager
def _cache_db():
    with closing(sqlite3.connect(_CACHE_DB, timeout=1)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS tracks (key BLOB PRIMARY KEY, video TEXT, metadata TEXT, used REAL)")
        db.execute("CREATE INDEX IF NOT EXISTS tracks_video ON tracks(video)")
        db.execute("CREATE TABLE IF NOT EXISTS reuse (video TEXT PRIMARY KEY, hits INTEGER NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS totals (event TEXT PRIMARY KEY, count INTEGER NOT NULL)")
        yield db


def _record_lookup(video=None):
    """Count once per cache hit or fresh extraction, not per alias or retry."""
    try:
        with _cache_db() as db:
            db.execute("INSERT INTO totals VALUES (?, 1) ON CONFLICT(event) DO UPDATE SET count=count+1",
                       ("hits" if video else "misses",))
            if video:
                db.execute("INSERT INTO reuse VALUES (?, 1) ON CONFLICT(video) DO UPDATE SET hits=hits+1", (video,))
                db.execute("UPDATE tracks SET used = ? WHERE video = ?", (time.time(), video))
    except sqlite3.Error as exc:
        logger.warning("Could not record cache lookup: %s", exc)


def _disk_cache(keys, info=None):
    """Index local YouTube audio, never session data or expiring stream URLs."""
    hashes = [hashlib.sha256(key.encode()).digest() for key in keys if key]
    if not hashes:
        return None
    try:
        with _cache_db() as db:
            now = time.time()
            if info is not None:
                video = info.get("id", "")
                if not re.fullmatch(r"[a-zA-Z0-9_-]{11}", video) or not YoutubeIE.suitable(info.get("webpage_url") or ""):
                    return None
                metadata = {k: info[k] for k in _CACHE_INFO_FIELDS if k in info}
                metadata["webpage_url"] = f"https://www.youtube.com/watch?v={video}"
                payload = json.dumps(metadata)
                db.executemany("INSERT OR REPLACE INTO tracks VALUES (?, ?, ?, ?)",
                               [(key, video, payload, now) for key in hashes])
                db.execute("DELETE FROM tracks WHERE used < ?", (now - _INFO_CACHE_TTL,))
                db.execute("DELETE FROM tracks WHERE rowid IN (SELECT rowid FROM tracks ORDER BY used DESC LIMIT -1 OFFSET ?)",
                           (_DISK_MAX_KEYS,))
                return None
            for key in hashes:
                row = db.execute("SELECT video, metadata FROM tracks WHERE key = ? AND used >= ?",
                                 (key, now - _INFO_CACHE_TTL)).fetchone()
                if row:
                    video, payload = row
                    cached = json.loads(payload)
                    if not get_audio_path(video, cached.get("ext")):
                        db.execute("DELETE FROM tracks WHERE video = ?", (video,))
                        continue
                    return cached
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        logger.warning("Skipping persistent music cache: %s", exc)
    return None


async def read_cached_info(keys: list[str | None]) -> dict | None:
    now = time.monotonic()
    async with _info_cache_lock:
        for key in keys:
            cached = _info_cache.get(key)
            if cached and now - cached[0] < _INFO_CACHE_TTL:
                _info_cache.pop(key)
                _info_cache[key] = (now, cached[1])
                return clone_info(cached[1])
    return await asyncio.to_thread(_disk_cache, keys)


async def store_cached_info(info: dict, *keys: str | None):
    now = time.monotonic()
    cached_info = {key: info[key] for key in _CACHE_INFO_FIELDS if key in info}
    cache_keys = {normalize_query(key) for key in keys}
    cache_keys.update(
        {
            normalize_query(info.get("id")),
            normalize_query(info.get("webpage_url")),
            normalize_query(info.get("title")),
        }
    )
    async with _info_cache_lock:
        expired = [key for key, (ts, _) in _info_cache.items() if now - ts >= _INFO_CACHE_TTL]
        for key in expired:
            _info_cache.pop(key, None)
        for key in cache_keys:
            if key:
                _info_cache.pop(key, None)
                _info_cache[key] = (now, cached_info)
        while len(_info_cache) > _INFO_CACHE_MAX_KEYS:
            _info_cache.pop(next(iter(_info_cache)))
    await asyncio.to_thread(_disk_cache, cache_keys, cached_info)


def get_audio_path(video_id: str, extension: str | None = None) -> str | None:
    if not video_id or os.path.basename(video_id) != video_id:
        return None
    extensions = (extension, *_AUDIO_EXTENSIONS) if extension and extension.isalnum() else _AUDIO_EXTENSIONS
    with _AUDIO_CACHE_LOCK:
        for candidate in extensions:
            path = os.path.join(TEMP_DIR, f"{video_id}.{candidate}")
            try:
                if os.path.isfile(path) and os.path.getsize(path) > 0:
                    os.utime(path, None)
                    return path
            except FileNotFoundError:
                continue
    return None


def cleanup_all():
    for path in glob.glob(os.path.join(TEMP_DIR, "*")):
        try:
            os.remove(path)
        except Exception:
            pass


def _audio_files():
    with os.scandir(TEMP_DIR) as entries:
        for entry in entries:
            video, ext = os.path.splitext(entry.name)
            if ext[1:].lower() not in _AUDIO_EXTENSIONS:
                continue
            try:
                if entry.is_file(follow_symlinks=False):
                    stat = entry.stat(follow_symlinks=False)
                    yield video, stat.st_mtime, stat.st_size, entry.path
            except FileNotFoundError:
                continue


def cache_stats():
    """Bot-wide aggregates only: never expose other servers' titles or queries."""
    with _AUDIO_CACHE_LOCK:
        files = list(_audio_files())
    with _cache_db() as db:
        totals = dict(db.execute("SELECT event, count FROM totals"))
    return {
        "songs": len({item[0] for item in files}),
        "bytes": sum(item[2] for item in files),
        "limit": _AUDIO_CACHE_BYTES,
        "days": _INFO_CACHE_TTL // 86400,
        "hits": totals.get("hits", 0),
        "misses": totals.get("misses", 0),
        "evictions": totals.get("evictions", 0),
    }


def cleanup_stale_audio_files(max_age_seconds: int = _INFO_CACHE_TTL, *, protected=()):
    """Enforce idle expiry first, then prefer recent, frequently reused tracks."""
    now = time.time()
    with os.scandir(TEMP_DIR) as entries:
        for entry in entries:
            if entry.name.startswith("download-") and entry.is_dir(follow_symlinks=False):
                try:
                    if now - entry.stat(follow_symlinks=False).st_mtime > 86400:
                        shutil.rmtree(entry.path, ignore_errors=True)
                except FileNotFoundError:
                    continue
    try:
        with _cache_db() as db:
            hits = dict(db.execute("SELECT video, hits FROM reuse"))
    except sqlite3.Error as exc:
        logger.warning("Cache popularity unavailable; using file ages: %s", exc)
        hits = {}

    def priority(item):
        video, modified, _, _ = item
        # A bounded bonus keeps old favorites from crowding out new songs forever.
        bonus = min(hits.get(video, 0), 8) * max_age_seconds / 16
        return (now - modified <= max_age_seconds, modified + bonus)

    removed = []
    with _AUDIO_CACHE_LOCK:
        files = list(_audio_files())
        total = sum(item[2] for item in files)
        for video, modified, size, path in sorted(files, key=priority):
            age = now - modified
            if age <= max_age_seconds and total <= _AUDIO_CACHE_BYTES:
                break
            if age < 30 or path in protected:
                continue
            try:
                os.unlink(path)
                removed.append(video)
                total -= size
            except OSError as exc:
                logger.debug("Could not evict cached audio %s: %s", path, exc)
        remaining = {video for video, *_ in _audio_files()} if removed or hits else set()
    obsolete = (set(removed) | hits.keys()) - remaining
    if removed or obsolete:
        try:
            with _cache_db() as db:
                db.executemany("DELETE FROM tracks WHERE video = ?", [(v,) for v in obsolete])
                db.executemany("DELETE FROM reuse WHERE video = ?", [(v,) for v in obsolete])
                db.execute("INSERT INTO totals VALUES ('evictions', ?) ON CONFLICT(event) DO UPDATE SET count=count+excluded.count",
                           (len(removed),))
        except sqlite3.Error as exc:
            logger.warning("Could not prune music index: %s", exc)


def is_url_query(query: str) -> bool:
    return query.startswith(("http://", "https://"))


def resolved_track_url(info: dict) -> str | None:
    webpage = info.get("webpage_url")
    if webpage and is_url_query(webpage):
        return webpage
    extractor = info.get("extractor_key") or info.get("ie_key") or ""
    if extractor.casefold() == "youtube" and info.get("id"):
        return f"https://www.youtube.com/watch?v={info['id']}"
    return None


def is_playable_video_info(info: dict | None) -> bool:
    if not info or not info.get("id"):
        return False
    if info.get("_type") in {"channel", "playlist", "multi_video"}:
        return False

    video_id = str(info.get("id", ""))
    if info.get("channel_id") == info.get("id") and video_id.startswith("UC"):
        return False
    if video_id.startswith("UC") and not info.get("duration"):
        return False

    # yt-dlp search results can be flat entries with only an 11-char YouTube id.
    if info.get("ie_key") == "Youtube" and len(video_id) == 11:
        return True

    return bool(info.get("url") or info.get("webpage_url") or info.get("original_url"))


def first_playable_video(entries) -> dict | None:
    for entry in entries or []:
        if is_playable_video_info(entry):
            return entry
    return None


async def search_and_download(
    query: str, *, refresh: bool = False, download: bool = True,
    on_track_found: Callable[[dict], None] | None = None,
    on_candidate: Callable[[str], None] | None = None,
) -> tuple[dict, str]:
    original_query = query
    if not refresh:
        cached = await read_cached_info([normalize_query(query)])
        if cached and cached.get("id"):
            existing_path = get_audio_path(cached["id"], cached.get("ext"))
            if existing_path:
                await asyncio.to_thread(_record_lookup, cached["id"])
                logger.info("yt-dlp timing cache=hit video_id=%s", cached["id"])
                return cached, existing_path

    is_spotify = "open.spotify.com" in query
    if is_spotify:
        metadata = await extract_spotify_metadata(query)
        if isinstance(metadata, list):
            query = metadata[0] if metadata else query
        elif metadata:
            query = metadata
        else:
            raise Exception("Could not extract song info from this Spotify link. Please try searching for the song name instead.")

    normalized = normalize_query(query)

    if not refresh and is_spotify:
        cached = await read_cached_info([normalized])
        if cached and cached.get("id"):
            existing_path = get_audio_path(cached["id"], cached.get("ext"))
            if existing_path:
                await store_cached_info(cached, original_query)
                await asyncio.to_thread(_record_lookup, cached["id"])
                logger.info("yt-dlp timing cache=hit video_id=%s", cached["id"])
                return cached, existing_path

    inflight_key = f"refresh:{normalized}:{download}" if refresh else f"{normalized or query}:{download}"
    future: asyncio.Future | None = None
    is_owner = False
    async with _inflight_queries_lock:
        future = _inflight_queries.get(inflight_key)
        if future is None:
            future = asyncio.get_running_loop().create_future()
            _inflight_queries[inflight_key] = future
            is_owner = True

    if not is_owner:
        result = await asyncio.shield(future)
        return clone_info(result[0]), result[1]

    try:
        loop = asyncio.get_running_loop()

        reused = None

        def do_extract():
            try:
                return resolve()
            finally:
                if not refresh:
                    _record_lookup(reused)

        def resolve():
            selected: dict | None = None

            def track_found(info: dict):
                nonlocal selected
                if selected and selected.get("id") != info.get("id"):
                    raise RuntimeError("The selected track could not be downloaded.")
                if selected is None:
                    selected = {key: info[key] for key in _CACHE_INFO_FIELDS if key in info}
                    if on_track_found is not None:
                        loop.call_soon_threadsafe(on_track_found, clone_info(selected))

            def extract_with_options(extract_query: str, *, flat_search: bool = False, client: str | None = None):
                opts = build_ydl_options(YDL_OPTIONS_FAST)
                should_download = download and not flat_search
                opts["skip_download"] = not should_download
                if flat_search:
                    opts.update(extract_flat=True, lazy_playlist=False, playlist_items="1:5")
                else:
                    opts["default_search"] = "auto"
                    if client:
                        opts["extractor_args"]["youtube"]["player_client"] = [client]

                started_at = time.perf_counter()
                timing = DownloadTimingPP(track_found) if should_download else None
                outcome = "error"
                staging = tempfile.TemporaryDirectory(prefix="download-", dir=TEMP_DIR) if should_download else nullcontext()
                with staging as staging_dir:
                    if staging_dir:
                        opts["outtmpl"] = "%(id)s.%(ext)s"
                        opts["paths"] = {"home": TEMP_DIR, "temp": staging_dir}
                    with yt_dlp.YoutubeDL(opts) as ydl:
                        try:
                            if timing is not None:
                                ydl.add_post_processor(timing, when="before_dl")
                            info = ydl.extract_info(extract_query, download=should_download)
                            outcome = "ok"
                            return info
                        finally:
                            finished_at = time.perf_counter()
                            download_started = timing.started_at if timing is not None else None
                            extraction_elapsed = (download_started if download_started is not None else finished_at) - started_at
                            download_phase = f"{finished_at - download_started:.2f}s" if download_started is not None else "none"
                            logger.info(
                                "yt-dlp timing input=%s client=%s outcome=%s extraction=%.2fs download_phase=%s",
                                "search" if flat_search else "url", client or "default", outcome, extraction_elapsed, download_phase,
                            )

            def result_from_info(info: dict) -> tuple[dict, str]:
                if download:
                    path = get_audio_path(info["id"], info.get("ext"))
                    if not path:
                        raise FileNotFoundError(f"Download finished but file not found for {info.get('id')}")
                    return info, path
                return info, info["url"]

            def extract_track_once(url: str, client: str | None = None):
                info = extract_with_options(url, client=client)
                if info and "entries" in info:
                    info = first_playable_video(info["entries"])
                if not is_playable_video_info(info):
                    raise TrackUnavailable("No playable audio found.")
                return result_from_info(info)

            def extract_track(url: str):
                client = os.getenv("YTDLP_PLAYER_CLIENT", "").strip().lower()
                if client and client != "default" and YoutubeIE.suitable(url):
                    try:
                        return extract_track_once(url, client)
                    except (yt_dlp.utils.DownloadError, TrackUnavailable):
                        # Don't restart a download that's already been announced.
                        if selected is not None:
                            raise
                        logger.info("YouTube client %s failed; retrying same URL with defaults", client)
                return extract_track_once(url)

            def local_video(video, title=None):
                nonlocal reused
                if refresh or not download or not re.fullmatch(r"[a-zA-Z0-9_-]{11}", video or ""):
                    return None
                path = get_audio_path(video)
                if not path:
                    return None
                canonical = f"https://www.youtube.com/watch?v={video}"
                cached = _disk_cache([canonical])
                if not cached or cached.get("id") != video:
                    if not title:
                        return None
                    cached = {"id": video, "title": title, "webpage_url": canonical,
                              "extractor_key": "Youtube", "ext": os.path.splitext(path)[1][1:]}
                reused = video
                logger.info("yt-dlp timing cache=hit match=video_id video_id=%s", video)
                return cached, path

            if is_url_query(query):
                if YoutubeIE.suitable(query):
                    local = local_video(YoutubeIE.get_temp_id(query))
                    if local:
                        return local
                return extract_track(query)

            # Resolve one candidate at a time, in YouTube's original ranking.
            results = extract_with_options(f"ytsearch5:{query}", flat_search=True)
            seen = set()
            for entry in (results or {}).get("entries") or []:
                if not is_playable_video_info(entry) or entry["id"] in seen:
                    continue
                seen.add(entry["id"])
                url = resolved_track_url(entry) or entry.get("url")
                if not url or not is_url_query(url):
                    continue
                local = local_video(entry["id"], entry.get("title"))
                if local:
                    return local
                if on_candidate:
                    loop.call_soon_threadsafe(on_candidate, entry.get("title") or query)
                try:
                    return extract_track(url)
                except (yt_dlp.utils.DownloadError, TrackUnavailable) as exc:
                    # Never change songs after the queue has announced a selection.
                    if selected is not None:
                        raise
                    logger.info("Skipping unavailable result %s: %s", entry["id"], exc)
            raise TrackUnavailable("No playable results found. Try a more specific title or a direct link.")

        async with _extract_semaphore:
            info, result_path = await loop.run_in_executor(_ydl_executor, do_extract)

        if download:
            await store_cached_info(info, query, original_query if is_spotify else None)

        future.set_result((clone_info(info), result_path))
        return info, result_path
    except asyncio.CancelledError:
        future.cancel()
        raise
    except yt_dlp.utils.DownloadError as exc:
        logger.warning("yt-dlp could not load track: %s", exc)
        error = TrackUnavailable("This track is unavailable. Try another link or search by title.")
        future.set_exception(error)
        future.exception()
        raise error from exc
    except Exception as exc:
        logger.warning("yt-dlp extraction failed query=%r refresh=%s download=%s: %s", query, refresh, download, exc)
        future.set_exception(exc)
        future.exception()
        raise
    finally:
        async with _inflight_queries_lock:
            if _inflight_queries.get(inflight_key) is future:
                _inflight_queries.pop(inflight_key, None)



async def resolve_track_info(query: str) -> dict:
    """Resolve a user query to playable metadata without downloading audio."""
    info, _ = await search_and_download(query, download=False)
    return info

def parse_cookies_for_ffmpeg(cookiefile: str) -> str:
    if not cookiefile or not os.path.exists(cookiefile):
        return ""

    cookies = []
    try:
        with open(cookiefile, "r") as f:
            for line in f:
                if not line.strip() or line.startswith("#"):
                    continue
                parts = line.split("	")
                if len(parts) >= 7:
                    cookies.append(f"{parts[5]}={parts[6].strip()}")
        return "; ".join(cookies)
    except Exception as exc:
        logger.warning("Failed to parse cookies for FFmpeg: %s", exc)
        return ""


async def warmup_extractors(*, warmup_youtube: bool, delay_seconds: int = 5):
    await asyncio.sleep(delay_seconds)
    loop = asyncio.get_running_loop()
    start = time.perf_counter()
    
    def do_warmup():
        opts = build_ydl_options(YDL_OPTIONS_FAST)
        opts['quiet'] = True
        with yt_dlp.YoutubeDL(opts) as ydl:
            if warmup_youtube:
                ydl.extract_info("ytsearch1:test", download=False)

    await loop.run_in_executor(_ydl_executor, do_warmup)
    elapsed_ms = (time.perf_counter() - start) * 1000
    logger.info("Music extractor startup completed in %.0fms", elapsed_ms)
