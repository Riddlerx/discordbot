import asyncio
import html as html_lib
import glob
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import aiohttp
import yt_dlp
from yt_dlp.postprocessor.common import PostProcessor

TEMP_DIR = os.path.join(tempfile.gettempdir(), "discord_music")
DEFAULT_COOKIE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.txt")
DEFAULT_USER_AGENT = os.getenv(
    "USER_AGENT",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/143.0.0.0",
)
os.makedirs(TEMP_DIR, exist_ok=True)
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
_INFO_CACHE_TTL = 86400
_INFO_CACHE_MAX_KEYS = 512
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


YDL_CLIENT_FALLBACKS = [
    # NOTE: an empty player_client list (yt-dlp's default client selection) was
    # tried first and reliably failed on this datacenter IP with "The page needs
    # to be reloaded", costing ~3.5s on every single search before falling back.
    # mweb is the client that reliably works here, so try it first.
    ["mweb"],
    ["android"],
    ["ios"],
    ["tv"],
    ["web", "web_creator"],
]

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


async def read_cached_info(keys: list[str | None]) -> dict | None:
    now = time.monotonic()
    async with _info_cache_lock:
        for key in keys:
            cached = _info_cache.get(key)
            if cached and now - cached[0] < _INFO_CACHE_TTL:
                _info_cache.pop(key)
                _info_cache[key] = (now, cached[1])
                return clone_info(cached[1])
    return None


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


def cleanup_stale_audio_files(max_age_seconds: int = 86400):
    """Keep recently used files and evict oldest completed downloads first."""
    now = time.time()
    with _AUDIO_CACHE_LOCK, os.scandir(TEMP_DIR) as entries:
        files = []
        for entry in entries:
            try:
                if entry.is_file(follow_symlinks=False):
                    stat = entry.stat(follow_symlinks=False)
                    files.append((stat.st_mtime, stat.st_size, entry.path))
                elif entry.name.startswith("download-") and entry.is_dir(follow_symlinks=False):
                    if now - entry.stat(follow_symlinks=False).st_mtime > 86400:
                        shutil.rmtree(entry.path, ignore_errors=True)
            except FileNotFoundError:
                continue
        total = sum(size for _, size, _ in files)
        for modified, size, path in sorted(files):
            age = now - modified
            if age < 30 or (age <= max_age_seconds and total <= _AUDIO_CACHE_BYTES):
                break
            try:
                os.unlink(path)
                total -= size
            except OSError as exc:
                logger.debug("Could not evict cached audio %s: %s", path, exc)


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


def _playable_reject_reason(info: dict | None) -> str:
    """Why is_playable_video_info() rejected this entry? For logging only."""
    if not info:
        return "entry is None"
    if not info.get("id"):
        return "missing id"
    if info.get("_type") in {"channel", "playlist", "multi_video"}:
        return f"type={info.get('_type')!r}"
    video_id = str(info.get("id", ""))
    if info.get("channel_id") == info.get("id") and video_id.startswith("UC"):
        return "id == channel_id (channel, not video)"
    if video_id.startswith("UC") and not info.get("duration"):
        return "UC-prefixed id with no duration"
    if not (info.get("url") or info.get("webpage_url") or info.get("original_url")):
        return "no url/webpage_url/original_url"
    return "unknown"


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
) -> tuple[dict, str]:
    original_query = query
    if not refresh:
        cached = await read_cached_info([normalize_query(query)])
        if cached and cached.get("id"):
            existing_path = get_audio_path(cached["id"], cached.get("ext"))
            if existing_path:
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

        if not query.lower().endswith("audio") and not query.lower().endswith("lyrics"):
            query = f"{query} audio"

    normalized = normalize_query(query)

    if not refresh and is_spotify:
        cached = await read_cached_info([normalized])
        if cached and cached.get("id"):
            existing_path = get_audio_path(cached["id"], cached.get("ext"))
            if existing_path:
                await store_cached_info(cached, original_query)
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

        def do_extract():
            selected: dict | None = None
            search_query = query
            # Skip auto-appending "audio" if the user is already being specific about the version
            # or if they are already looking for a cover/piano version.
            if not is_url_query(query) and not re.search(r"\b(audio|lyrics|song|official|music|mv|video|original|origin|cover|piano|remix)\b", query, re.I):
                search_query = f"{query} audio"

            def track_found(info: dict):
                nonlocal selected
                if selected and selected.get("id") != info.get("id"):
                    raise RuntimeError("The selected track could not be downloaded.")
                if selected is None:
                    selected = {key: info[key] for key in _CACHE_INFO_FIELDS if key in info}
                    if on_track_found is not None:
                        loop.call_soon_threadsafe(on_track_found, clone_info(selected))

            def extract_with_options(extract_query: str, *, should_download: bool, playlist_items: str = "1", player_clients: list[str] | None = None):
                opts = build_ydl_options(YDL_OPTIONS_FAST)
                opts["skip_download"] = not should_download
                opts["playlist_items"] = playlist_items
                if player_clients:
                    opts.setdefault("extractor_args", {}).setdefault("youtube", {})["player_client"] = player_clients
                direct_url = is_url_query(extract_query)
                if direct_url:
                    opts["default_search"] = "auto"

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
                                "url" if direct_url else "search", player_clients, outcome, extraction_elapsed, download_phase,
                            )

            def normalize_extracted_info(info: dict | None) -> dict:
                if info and "entries" in info:
                    info = first_playable_video(info["entries"])
                    if not info:
                        raise Exception("No playable video results found.")
                if not is_playable_video_info(info):
                    raise Exception("Could not extract playable video info.")
                return info

            def result_from_info(info: dict) -> tuple[dict, str]:
                if download:
                    path = get_audio_path(info["id"], info.get("ext"))
                    if not path:
                        raise FileNotFoundError(f"Download finished but file not found for {info.get('id')}")
                    cleanup_stale_audio_files()
                    return info, path
                return info, info["url"]

            def try_extract(client_idx: int = 0):
                clients = YDL_CLIENT_FALLBACKS[client_idx]
                target = (resolved_track_url(selected) if selected else None) or (query if is_url_query(query) else search_query)
                logger.info("Trying yt-dlp with player_client=%s query=%r", clients, target)
                try:
                    info = normalize_extracted_info(
                        extract_with_options(target, should_download=download, player_clients=clients)
                    )
                    return result_from_info(info)
                except FileNotFoundError as exc:
                    logger.warning("yt-dlp no audio file query=%r: %s", query, exc)
                    if selected or is_url_query(query):
                        raise
                    return try_fallback_search(clients=clients, client_idx=client_idx)
                except Exception as exc:
                    err_msg = str(exc)
                    if "403" in err_msg or "Forbidden" in err_msg or "page needs to be reloaded" in err_msg or "not a bot" in err_msg or "format is not available" in err_msg:
                        if client_idx < len(YDL_CLIENT_FALLBACKS) - 1 and (not selected or is_url_query(target) or resolved_track_url(selected)):
                            logger.warning("yt-dlp %s with client=%s query=%r, trying next client", exc, clients, query)
                            return try_extract(client_idx + 1)
                        raise
                    if selected or is_url_query(query):
                        raise
                    if "Sign in to confirm your age" in err_msg or "confirm your age" in err_msg:
                        retry_query = f"{query} lyrics" if "lyrics" not in query.lower() else f"{query} audio"
                        logger.info("Age restriction detected for %r. Retrying with: %r", query, retry_query)
                        return try_fallback_search(custom_query=retry_query, clients=clients, client_idx=client_idx)
                    logger.warning("yt-dlp result not playable query=%r: %s", query, exc)
                    return try_fallback_search(clients=clients, client_idx=client_idx)

            def try_fallback_search(custom_query: str = None, clients: list[str] | None = None, client_idx: int = 0):
                target_query = custom_query or search_query
                # Must pass the same player client: omitting it falls back to
                # yt-dlp's default client, which is blocked on this datacenter IP
                # ("The page needs to be reloaded") and returns nothing playable.
                search_info = extract_with_options(
                    f"ytsearch5:{target_query}",
                    should_download=False,
                    playlist_items="1:5",
                    player_clients=clients,
                )
                entries = search_info.get("entries") if search_info else None
                info = first_playable_video(entries)
                if not info:
                    # Log why each candidate was rejected; this is opaque otherwise.
                    sample = [e for e in (entries or []) if e][:5]
                    if not sample:
                        logger.warning("yt-dlp search returned no entries query=%r client=%s", target_query, clients)
                    else:
                        reasons = [f"{e.get('id') or e.get('title')!r}: {_playable_reject_reason(e)}" for e in sample]
                        logger.warning(
                            "yt-dlp search returned %d entries, none playable query=%r client=%s | %s",
                            len(entries or []), target_query, clients, "; ".join(reasons),
                        )
                    # This client produced nothing usable; try the next one before
                    # giving up, since some clients return unusable entries for a query.
                    if client_idx < len(YDL_CLIENT_FALLBACKS) - 1:
                        nxt = YDL_CLIENT_FALLBACKS[client_idx + 1]
                        logger.warning("No playable results with client=%s query=%r, trying next client %s", clients, target_query, nxt)
                        return try_fallback_search(custom_query=custom_query, clients=nxt, client_idx=client_idx + 1)
                    raise Exception("No playable video results found.")
                video_query = resolved_track_url(info) or info.get("original_url")
                if not video_query:
                    video_query = info.get("url")
                if not video_query:
                    raise Exception("Search result is missing a playable URL.")
                info = normalize_extracted_info(
                    extract_with_options(video_query, should_download=download, player_clients=clients)
                )
                return result_from_info(info)

            return try_extract()

        async with _extract_semaphore:
            info, result_path = await loop.run_in_executor(_ydl_executor, do_extract)

        if download:
            await store_cached_info(info, query, original_query if is_spotify else None)

        future.set_result((clone_info(info), result_path))
        return info, result_path
    except asyncio.CancelledError:
        future.cancel()
        raise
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
        # Use the same client as real searches; the default one is blocked from
        # this IP and just logs a bogus "page needs to be reloaded" at startup.
        opts.setdefault("extractor_args", {}).setdefault("youtube", {})["player_client"] = YDL_CLIENT_FALLBACKS[0]
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl._ies = ydl._ies 
            if warmup_youtube:
                try:
                    ydl.extract_info("ytsearch1:test", download=False)
                except Exception:
                    pass

    await loop.run_in_executor(_ydl_executor, do_warmup)
    elapsed_ms = (time.perf_counter() - start) * 1000
    logger.info("Music extractors warmed and challenge solvers ready in %.0fms", elapsed_ms)
