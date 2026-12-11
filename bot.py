#!/usr/bin/env python3
from __future__ import annotations
import aiohttp
import discord
from discord import app_commands
import asyncio
import ipaddress
import logging
import math
import os
import re
import shutil
import socket
import signal
import subprocess
import io
import sys
import tempfile
import json
import sqlite3
import itertools
from dataclasses import dataclass
from http.cookiejar import MozillaCookieJar
from html import unescape as html_unescape
from pathlib import Path
from time import monotonic, time
from urllib.parse import parse_qsl, urlencode, unquote, urlparse, urlsplit, urlunparse
from dotenv import load_dotenv
from cove_attribution import friend_post_content, friend_target_post_content, with_attribution

load_dotenv()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("cove")

try:
    import curl_cffi  # noqa: F401
    CURL_CFFI_AVAILABLE = True
except ImportError:
    CURL_CFFI_AVAILABLE = False
    log.error(
        "[cove] curl_cffi is not installed - yt-dlp impersonation is unavailable. "
        "Reddit downloads will run without --impersonate and may be blocked. "
        "Fix: pip install curl_cffi (in the same environment as yt-dlp)."
    )


# Run yt-dlp from the same interpreter (and venv) as the bot. A bare "yt-dlp" resolves via PATH and can
# pick up a global install that lacks curl_cffi, which breaks --impersonate.
YTDLP_CMD = [sys.executable, "-m", "yt_dlp"]


# yt-dlp logs a 403 on an optional manifest (e.g. Reddit's HLS m3u8) as a WARNING and falls back to another
# format, so that line alone doesn't mean the download failed.
_MANIFEST_403_RE = re.compile(r"Failed to download (?:m3u8|MPD|DASH|HLS)[^\n]*HTTP Error 403", re.IGNORECASE)


def _has_fatal_403(out: str) -> bool:
    return any(
        "HTTP Error 403" in line and not _MANIFEST_403_RE.search(line)
        for line in out.splitlines()
    )


def reddit_impersonation_args() -> list[str]:
    return ["--impersonate", "chrome"] if CURL_CFFI_AVAILABLE else []


def _require_int_env(name: str, *, allow_zero: bool = True, default: str | None = None) -> int:
    raw = os.getenv(name, default)
    if raw is None or raw == "":
        if default is None:
            sys.exit(f"[Cove] Required env var {name} is missing.")
        raw = default
    try:
        value = int(raw)
    except ValueError:
        sys.exit(f"[Cove] Env var {name} must be an integer (got: {raw!r}).")
    if not allow_zero and value == 0:
        sys.exit(f"[Cove] Env var {name} must be non-zero.")
    return value


def _parse_friend_guild_ids() -> set[int]:
    guild_ids = set()
    for raw_id in os.getenv("FRIEND_GUILD_IDS", "").split(","):
        token = raw_id.strip()
        if not token:
            continue
        try:
            guild_id = int(token)
        except ValueError:
            sys.exit("[Cove] Env var FRIEND_GUILD_IDS must contain only non-negative integers.")
        if guild_id < 0:
            sys.exit("[Cove] Env var FRIEND_GUILD_IDS must contain only non-negative integers.")
        if guild_id:
            guild_ids.add(guild_id)
    return guild_ids


def _env_bool(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


def _resolve_data_dir() -> str:
    raw = os.getenv("COVE_DATA_DIR", "")
    if not raw.strip():
        return os.path.dirname(os.path.abspath(__file__))
    value = raw
    if not os.path.isabs(value):
        sys.exit(f"[Cove] COVE_DATA_DIR must be an absolute path (got: {value!r}).")
    if not os.path.isdir(value):
        try:
            os.stat(value)
        except FileNotFoundError:
            sys.exit(f"[Cove] COVE_DATA_DIR does not exist: {value!r}. Cove will not create it.")
        except OSError as e:
            sys.exit(f"[Cove] COVE_DATA_DIR cannot be accessed: {value!r} ({e}).")
        sys.exit(f"[Cove] COVE_DATA_DIR exists but is not a directory: {value!r}.")
    try:
        with tempfile.NamedTemporaryFile(dir=value, delete=True) as probe:
            probe.write(b"cove")
    except OSError as e:
        sys.exit(f"[Cove] COVE_DATA_DIR is not writable: {value!r} ({e}).")
    return value


TOKEN           = os.getenv("DISCORD_TOKEN")
if not TOKEN:
    sys.exit("[Cove] Required env var DISCORD_TOKEN is missing.")

GUILD_ID        = _require_int_env("GUILD_ID", allow_zero=False)
FRIEND_GUILD_ID = _require_int_env("FRIEND_GUILD_ID", allow_zero=True, default="0")
EFFECTIVE_FRIEND_GUILD_IDS: frozenset[int] = frozenset(
    _parse_friend_guild_ids() | ({FRIEND_GUILD_ID} if FRIEND_GUILD_ID else set())
)

_WHITELIST_RAW = os.getenv("WHITELIST_USER_IDS", "")
WHITELIST_IDS = {
    int(uid.strip())
    for uid in _WHITELIST_RAW.split(",")
    if uid.strip().isdigit()
}

_DATA_DIR = _resolve_data_dir()
COOKIES_FILE  = os.path.join(_DATA_DIR, "cookies.txt")
COOKIES_EXIST = os.path.exists(COOKIES_FILE)
if COOKIES_EXIST:
    try:
        os.chmod(COOKIES_FILE, 0o600)
    except OSError as e:
        log.warning("[Cove] Could not restrict cookies.txt permissions: %s", e)

AUDIO_KBPS           = 128
MAX_DURATION_SECONDS = 600
# --trim-filenames counts chars and only trims before the second-to-last dot; B caps bytes before sanitizing.
# Sanitizing can triple ASCII punctuation bytes, so 70*3 + extension/suffixes stays below NAME_MAX=255.
YTDLP_OUTPUT_NAME    = "%(title).70B.%(ext)s"
NYO_EMOJI            = "<:NYO:1312902725750624316>"

MAX_CONCURRENT_JOBS    = _require_int_env("MAX_CONCURRENT_JOBS", default="8")
MAX_QUEUED_JOBS        = _require_int_env("MAX_QUEUED_JOBS", default="16")
SUBPROCESS_TIMEOUT     = _require_int_env("SUBPROCESS_TIMEOUT", default="900")
REDDIT_YTDLP_TIMEOUT   = _require_int_env("REDDIT_YTDLP_TIMEOUT", allow_zero=False, default="90")
DELETE_TTL_SECONDS     = _require_int_env("DELETE_TTL_SECONDS", default="21600")
FRIEND_POST_TTL_SECONDS = _require_int_env("FRIEND_POST_TTL_SECONDS", default="86400")
YT_DLP_FRAGMENTS       = _require_int_env("YT_DLP_FRAGMENTS", default="16")
MAX_FILESIZE_MB        = _require_int_env("MAX_FILESIZE_MB", default="500")
MAX_TEMP_USAGE_MB      = _require_int_env("MAX_TEMP_USAGE_MB", default="0")
MIN_TEMP_FREE_MB       = _require_int_env("MIN_TEMP_FREE_MB", default="0")
TEMP_JOB_RESERVE_MB    = _require_int_env("TEMP_JOB_RESERVE_MB", default="0")
for _temp_config_name, _temp_config_value in (
    ("MAX_TEMP_USAGE_MB", MAX_TEMP_USAGE_MB),
    ("MIN_TEMP_FREE_MB", MIN_TEMP_FREE_MB),
    ("TEMP_JOB_RESERVE_MB", TEMP_JOB_RESERVE_MB),
):
    if _temp_config_value < 0:
        sys.exit(f"[Cove] Env var {_temp_config_name} must be non-negative.")
TEMP_JOB_AMPLIFICATION_FACTOR = 2.2
MAX_URL_LENGTH         = _require_int_env("MAX_URL_LENGTH", allow_zero=False, default="2048")
NEET_TTL_SECONDS       = _require_int_env("NEET_TTL_SECONDS", allow_zero=False, default="600")
FAST_SOURCE_MODE       = _env_bool("FAST_SOURCE_MODE", "0")
USE_NVENC              = _env_bool("USE_NVENC", "0")
USER_RATE_LIMIT        = _require_int_env("USER_RATE_LIMIT", default="10")
USER_RATE_WINDOW       = _require_int_env("USER_RATE_WINDOW", default="60")
YT_DLP_MIN_VERSION     = os.getenv("YT_DLP_MIN_VERSION", "2024.01.01")
USE_HEVC               = _env_bool("USE_HEVC", "0")
USE_HWACCEL            = _env_bool("USE_HWACCEL", "1")
NVENC_MAX_SESSIONS     = _require_int_env("NVENC_MAX_SESSIONS", default="5")
PROCESS_NICE           = _require_int_env("PROCESS_NICE", default="10")
FFMPEG_TIMEOUT         = _require_int_env("FFMPEG_TIMEOUT", default="300")
USE_ARIA2C_ENV         = _env_bool("USE_ARIA2C", "1")
PERSISTENT_CACHE       = _env_bool("PERSISTENT_CACHE", "1")
ADMIN_HEALTH_COMMAND   = _env_bool("ADMIN_HEALTH_COMMAND", "1")
REDDIT_PRECHECK_TIMEOUT = _require_int_env("REDDIT_PRECHECK_TIMEOUT", allow_zero=False, default="3")

JOB_SEMAPHORE = asyncio.Semaphore(MAX_CONCURRENT_JOBS)
_temp_reserved_mb = 0
ENCODE_SEMAPHORE = asyncio.Semaphore(NVENC_MAX_SESSIONS)
GIF_SEMAPHORE = asyncio.Semaphore(max(1, MAX_CONCURRENT_JOBS // 2))

YT_DLP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

BOOST_TIER_LIMITS_MB = {
    0: 19.5,
    1: 19.5,
    2: 49.0,
    3: 99.0,
}

GIF_MAX_DURATION = 10.0

AUTO_DOWNLOAD_DOMAINS = {
    "twitter.com",
    "x.com",
    "reddit.com",
    "redd.it",
    "tiktok.com",
    "instagram.com",
    "streamable.com",
    "threads.net",
    "threads.com",
    "vimeo.com",
    "arazu.io",
    "twitch.tv",
    "clips.twitch.tv",
}

BLACKLISTED_DOMAINS = {
    "kkinstagram.com",
    "instagram7.com",
    "oginstagram.com",
    "vxinstagram.com",
    "zzinstagram.com",
    "fixupx.com",
    "fxtwitter.com",
    "vxtwitter.com",
    "twittpr.com",
}

FIXUP_DOMAINS = {
    "fixupx.com",
    "fxtwitter.com",
    "vxtwitter.com",
    "twittpr.com",
}

TWITTER_DOMAINS = {
    "x.com",
    "twitter.com",
}

THREADS_DOMAINS = {
    "threads.net",
    "threads.com",
}

VIDEO_DOMAINS = {
    "v.redd.it",
    "youtube.com",
    "youtu.be",
    "streamable.com",
    "gfycat.com",
    "redgifs.com",
    "clips.twitch.tv",
    "twitch.tv",
    "vimeo.com",
}

NO_VIDEO_PHRASES = (
    "No video could be found",
    "no video",
    "is not a video",
    "does not have a video",
    "no media",
)

DEFINITE_TRANSIENT_FAILURE_PHRASES = (
    "HTTP Error 429",
    "Too Many Requests",
    "Connection timed out",
    "connect timeout",
    "timed out",
    "TransportError",
)

TLS_FAILURE_SIGNALS = (
    "certificate_verify_failed",
    "certificate verify failed",
    "certificateverifyerror",
    "ssl certificate problem",
    "certificate has expired",
    "self signed certificate",
    "self-signed certificate",
    "[ssl:",
)

TRANSIENT_DOWNLOAD_MESSAGE = (
    "Download temporarily failed due to a network or rate-limit issue. Try again shortly."
)

REDDIT_NO_MEDIA_PHRASES = (
    "no media",
    "no video",
    "is not a video",
    "does not have a video",
)

INSTAGRAM_UNAVAILABLE_PHRASES = (
    "empty media response",
    "this content isn't available",
    "content is not available",
    "content unavailable",
    "not available",
    "unavailable",
    "private",
    "login required",
    "you need to log in",
    "sign in",
    "restricted",
    "age-restricted",
    "under 13",
    "has set limits",
    "was deleted",
    "has been deleted",
    "post may have been deleted",
    "account may have been banned",
    "HTTP Error 403",
    "HTTP Error 404",
)

INSTAGRAM_IMAGE_NO_VIDEO_PHRASES = (
    "no video formats found",
    "no video could be found",
    "is not a video",
    "does not have a video",
)

INSTAGRAM_IMAGE_MARKER = "[INSTAGRAM_IMAGE]"
INSTAGRAM_LINK_MARKER = "[INSTAGRAM_LINK]"
INFLIGHT_MARKER = "[INFLIGHT]"
REDDIT_GIF_MARKER = "[REDDIT_GIF]"
REDDIT_IMAGE_MARKER = "[REDDIT_IMAGE]"
REDDIT_VXREDDIT_MARKER = "[REDDIT_VXREDDIT]"
REDDIT_GALLERY_MARKER = "[REDDIT_GALLERY]"
REDDIT_GALLERY_MAX_IMAGES = 20
GALLERY_IMAGE_TIMEOUT = 10
GALLERY_FILE_EXTENSIONS = {"jpg", "jpeg", "png", "webp", "heic", "gif"}
INSTAGRAM_IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp", "heic"}
INSTAGRAM_VIDEO_EXTENSIONS = {"mp4", "m4v", "mov", "webm"}
INSTAGRAM_APP_ID = "936619743392459"
# Threads shares Instagram's media backend but requires the Barcelona (Threads)
# app id and its own api host to resolve a post's media info.
THREADS_APP_ID = "238260118697367"
INSTAGRAM_GALLERY_TIMEOUT = 10
INSTAGRAM_GALLERY_MAX_IMAGES = 20
INSTAGRAM_SHORTCODE_ALPHABET = (
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
)
INSTAGRAM_CONTENT_PATH_PREFIXES = {"p", "reel", "reels", "tv", "stories", "share"}
REDDIT_IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}
REDDIT_IMAGE_HOSTS = {"i.redd.it", "preview.redd.it"}

REDDIT_SILENT_URL_PATTERNS = (
    "i.redd.it",
    "reddit.com/media",
)

TMP_BASE = "/dev/shm" if os.path.isdir("/dev/shm") else None

URL_RE         = re.compile(r"https?://[^\s]+")
REDDIT_RE      = re.compile(r'href="(https?://(?:old\.)?reddit\.com/r/[^/]+/comments/[^"]+)"')
REDDIT_POST_RE = re.compile(r'reddit\.com/r/[^/]+/comments/')
REDDIT_SHORT_RE = re.compile(r'reddit\.com/r/([^/]+)/s/([^/?#]+)')

REDDIT_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

FORMAT_DEFAULT = (
    "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]"
    "/bestvideo[height<=1080]+bestaudio"
    "/best[height<=1080]"
    "/best"
)
FORMAT_FAST = (
    "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]"
    "/bestvideo[height<=720][ext=mp4]+bestaudio"
    "/best[height<=720][ext=mp4]"
    "/best[height<=720]"
    "/best"
)
FORMAT_REDDIT = (
    "bestvideo[height<=1080][ext=mp4][protocol!=m3u8][protocol!=m3u8_native]+bestaudio[ext=m4a][protocol!=m3u8][protocol!=m3u8_native]"
    "/bestvideo[height<=1080][protocol!=m3u8][protocol!=m3u8_native]+bestaudio[protocol!=m3u8][protocol!=m3u8_native]"
    "/best[height<=1080][protocol!=m3u8][protocol!=m3u8_native]"
    "/best[protocol!=m3u8][protocol!=m3u8_native]"
)
FORMAT_REDDIT_FAST = (
    "bestvideo[height<=720][ext=mp4][protocol!=m3u8][protocol!=m3u8_native]+bestaudio[ext=m4a][protocol!=m3u8][protocol!=m3u8_native]"
    "/bestvideo[height<=720][protocol!=m3u8][protocol!=m3u8_native]+bestaudio[protocol!=m3u8][protocol!=m3u8_native]"
    "/best[height<=720][protocol!=m3u8][protocol!=m3u8_native]"
    "/best[protocol!=m3u8][protocol!=m3u8_native]"
)

# YouTube download quality. Controlled at runtime by the /quality admin command
# (persisted to runtime_settings.json) and seeded on first run by the
# YOUTUBE_QUALITY env var. 360p is a single progressive stream (itag 18) and is
# fast; 480p/720p/1080p use separate video+audio streams which are sharper but
# slower, because YouTube throttles its standalone audio stream (~30 KiB/s).
# Applies to YouTube video downloads only; non-YouTube sites and /audio are
# unaffected.
YOUTUBE_DEFAULT_QUALITY = "1080"
YOUTUBE_QUALITY_FORMATS = {
    "360": "18/best[ext=mp4][height<=360]/best[height<=360]/best",
    "480": (
        "bestvideo[height<=480][ext=mp4]+bestaudio[ext=m4a]"
        "/bestvideo[height<=480]+bestaudio/best[height<=480][ext=mp4]/best[height<=480]/best"
    ),
    "720": (
        "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]"
        "/bestvideo[height<=720]+bestaudio/best[height<=720][ext=mp4]/best[height<=720]/best"
    ),
    "1080": (
        "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]"
        "/bestvideo[height<=1080]+bestaudio/best[height<=1080]/best"
    ),
    "1440": (
        "bestvideo[height<=1440][ext=mp4]+bestaudio[ext=m4a]"
        "/bestvideo[height<=1440]+bestaudio/best[height<=1440]/best"
    ),
    "2160": (
        "bestvideo[height<=2160][ext=mp4]+bestaudio[ext=m4a]"
        "/bestvideo[height<=2160]+bestaudio/best[height<=2160]/best"
    ),
}

_deletable: dict[int, tuple[int, float]] = {}
_friend_posts: dict[int, tuple[int, float]] = {}
_friend_neet_skip_users: dict[tuple[int, int], float] = {}
_processed_source_messages: dict[int, float] = {}
_user_request_times: dict[int, list[float]] = {}
_active_tasks: set[asyncio.Task] = set()
_client_run_task: asyncio.Task | None = None
_shutdown_requested: bool = False
_shutting_down: bool = False
_http_session: aiohttp.ClientSession | None = None
_reddit_cookie_header_cache: tuple[float, str | None, float] | None = None

# (value, expires_at_monotonic) — TTL caches for Reddit pre-checks.
# Shortlinks resolve deterministically and never change; has_video can shift
# if a post is edited, so it gets a shorter TTL.
_reddit_shortlink_cache: dict[str, tuple[str, float]] = {}
_reddit_has_video_cache: dict[str, tuple[bool, float]] = {}
_reddit_gallery_cache: dict[str, tuple[tuple[str, ...], float]] = {}
_instagram_probe_cache: dict[str, tuple[tuple[bool, int | None, str | None], float]] = {}
_instagram_mirror_cache: dict[str, tuple[tuple[str | None, str | None], float]] = {}
_twitter_probe_cache: dict[str, tuple[bool, float]] = {}
SHORTLINK_CACHE_TTL = 24 * 3600
HAS_VIDEO_CACHE_TTL = 3600
INSTAGRAM_PROBE_CACHE_TTL = 3600
INSTAGRAM_PROBE_UNAVAIL_TTL = 2 * 60
TWITTER_PROBE_CACHE_TTL = 10 * 60
FXTWITTER_API_TIMEOUT = 8
INSTAGRAM_MIRROR_PROBE_TIMEOUT = 8
INSTAGRAM_MIRROR_CACHE_TTL = 10 * 60
INSTAGRAM_MIRROR_RECHECK_DELAY = 1.5
PROBE_FAILURE_CACHE_TTL = 2 * 60
# Embed-proxy mirrors tried in order; first one that reports media wins.
# oginstagram is the offload backend itself; zzinstagram fronts the same one
# and vxinstagram runs its own, so one backend outage does not kill the chain.
# instagram7.com no longer resolves (NXDOMAIN as of 2026-10-09).
INSTAGRAM_MIRROR_HOSTS = ("oginstagram.com", "zzinstagram.com", "vxinstagram.com")
INSTAGRAM_MIRROR_HOST = INSTAGRAM_MIRROR_HOSTS[0]
INSTAGRAM_MIRROR_DISCORD_UA = "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)"
CACHE_MAX_ENTRIES = 512
MAX_HTTP_RESPONSE_BYTES = 1024 * 1024
MAX_SUBPROCESS_OUTPUT_BYTES = 512 * 1024
_ytdlp_version_status: tuple[bool, str] = (False, "yt-dlp version has not been checked yet.")
_ytdlp_admin_warning_sent = False
_cookie_warning_sent_at: float = 0
COOKIE_WARNING_COOLDOWN = 6 * 3600
_queued_jobs = 0


@dataclass
class WorkJob:
    job_id: int
    kind: str
    state: str
    created_at: float
    started_at: float | None = None


_work_jobs: dict[int, WorkJob] = {}
_next_work_job_id = itertools.count(1)


def _register_work_job(kind: str) -> int:
    job_id = next(_next_work_job_id)
    _work_jobs[job_id] = WorkJob(job_id, kind, "queued", monotonic())
    return job_id

# yt-dlp info.json cache: keyed by canonical URL, TTL in seconds.
_ytdlp_info_cache: dict[str, tuple[dict, float]] = {}
YT_DLP_INFO_CACHE_TTL = 1800


def _cache_get(cache: dict, key: str):
    entry = cache.get(key)
    if entry is None:
        return None
    value, expires = entry
    if monotonic() >= expires:
        cache.pop(key, None)
        return None
    return value


def _cache_set(cache: dict, key: str, value, ttl: float) -> None:
    if len(cache) >= CACHE_MAX_ENTRIES:
        now = monotonic()
        expired = [k for k, (_, exp) in cache.items() if exp <= now]
        for k in expired:
            del cache[k]
        if len(cache) >= CACHE_MAX_ENTRIES:
            to_drop = len(cache) - CACHE_MAX_ENTRIES * 3 // 4
            for k in list(cache)[:to_drop]:
                cache.pop(k, None)
    cache[key] = (value, monotonic() + ttl)


def _get_cached_ytdlp_info(url: str) -> dict | None:
    key = canonical_url_for_key(url)
    entry = _ytdlp_info_cache.get(key)
    if entry is None:
        return None
    info, expires = entry
    if monotonic() >= expires:
        _ytdlp_info_cache.pop(key, None)
        return None
    return info


def _set_cached_ytdlp_info(url: str, info: dict) -> None:
    _cache_set(_ytdlp_info_cache, canonical_url_for_key(url), info, YT_DLP_INFO_CACHE_TTL)


# Resolved reddit URL -> original arazu URL, so a Reddit 403 can retry the
# arazu mirror directly (arazu hosts the file itself; v.redd.it often 403s).
_arazu_fallback_urls: dict[str, str] = {}
_ARAZU_FALLBACK_MAX = 256


def _remember_arazu_fallback(reddit_url: str, arazu_url: str) -> None:
    if len(_arazu_fallback_urls) >= _ARAZU_FALLBACK_MAX:
        _arazu_fallback_urls.pop(next(iter(_arazu_fallback_urls)), None)
    _arazu_fallback_urls[canonical_url_for_key(reddit_url)] = arazu_url


def _read_info_json_from_tmp(tmp: str) -> dict | None:
    info_files = list(Path(tmp).glob("*.info.json"))
    if not info_files:
        return None
    try:
        with open(info_files[0], "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return None


async def _run_ytdlp_with_info_cache(
    url: str,
    cmd: list[str],
    tmp: str,
    timeout: int,
    *,
    kind: str = "video",
    use_cache: bool = True,
) -> tuple[int, str]:
    """Run yt-dlp, using cached info.json when available.

    If a cached info.json fails for any reason (expired signed URLs surface as
    403/401/404/410 or extractor-specific errors), it is invalidated and yt-dlp
    is retried with a fresh extraction. Successful fresh downloads cache their
    info.json.
    """
    if use_cache:
        cached_info = _get_cached_ytdlp_info(url)
        if cached_info is not None:
            try:
                cached_path = str(Path(tmp) / "cached_info.json")
                with open(cached_path, "w", encoding="utf-8") as f:
                    json.dump(cached_info, f)
                cached_cmd = cmd + ["--load-info-json", cached_path]
                log.info("[yt-dlp %s] Using cached info.json", kind)
                code, out = await run_subprocess_timeout(cached_cmd, timeout)
                if code == 0:
                    return code, out
                log.warning(
                    "[yt-dlp %s] Cached info.json failed (exit %d); invalidating and retrying fresh extraction",
                    kind, code,
                )
                _ytdlp_info_cache.pop(canonical_url_for_key(url), None)
            except Exception:
                log.exception("[yt-dlp %s] Failed to use cached info.json", kind)

    fresh_cmd = cmd + ["--write-info-json"]
    code, out = await run_subprocess_timeout(fresh_cmd, timeout)
    if code != 0 and "HTTP Error 403" in out:
        fallback_url = _arazu_fallback_urls.get(canonical_url_for_key(url))
        if fallback_url:
            log.warning(
                "[yt-dlp %s] Reddit gave 403; retrying directly from arazu: %s",
                kind, fallback_url,
            )
            for stale in Path(tmp).glob("*.info.json"):
                stale.unlink(missing_ok=True)
            fb_cmd = [fallback_url if arg == url else arg for arg in cmd]
            fb_cmd += ["--write-info-json"]
            code, out = await run_subprocess_timeout(fb_cmd, timeout)
            if code == 0:
                info = _read_info_json_from_tmp(tmp)
                if info is not None:
                    _set_cached_ytdlp_info(fallback_url, info)
                    _set_cached_ytdlp_info(url, info)
            return code, out
    if code == 0:
        info = _read_info_json_from_tmp(tmp)
        if info is not None:
            _set_cached_ytdlp_info(url, info)
    return code, out


_InflightKey = tuple[str, str, int | None, float, str | None, float | None, float | None]
_inflight_urls: set[_InflightKey] = set()
WorkKey = tuple[str, str, float, str | None, float | None, float | None]


class SharedJob:
    def __init__(self, task: asyncio.Task, job_id: int):
        self.task = task
        self.job_id = job_id
        self.subscribers = 0


_shared_jobs: dict[WorkKey, SharedJob] = {}
SOURCE_MESSAGE_DEDUP_TTL_SECONDS = max(DELETE_TTL_SECONDS, FRIEND_POST_TTL_SECONDS)


def _parse_log_markers(log_text: str) -> tuple[bool, str | None, str | None]:
    novideo = False
    toobig = None
    error = None
    for line in log_text.splitlines():
        stripped = line.strip()
        if stripped == "[NOVIDEO]":
            novideo = True
        elif not toobig and stripped.startswith("[TOOBIG]"):
            toobig = stripped.replace("[TOOBIG] ", "")
        elif not error and stripped.startswith("[ERROR]"):
            error = stripped.replace("[ERROR] ", "")
    return novideo, toobig, error


def canonical_url_for_key(url: str) -> str:
    parsed = urlparse(url.strip())
    scheme = parsed.scheme.lower() or "https"
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host == "old.reddit.com":
        host = "reddit.com"
    if host == "youtu.be":
        path_parts = [part for part in parsed.path.split("/") if part]
        if path_parts:
            keep = [("v", path_parts[0])]
        else:
            keep = []
        query = urlencode(keep)
        return urlunparse(("https", "youtube.com", "/watch", "", query, ""))

    path = re.sub(r"/+", "/", parsed.path).rstrip("/")
    if host_matches(host, {"reddit.com", "redd.it"}):
        # Reddit paths are case-insensitive; most other hosts (e.g. Instagram
        # shortcodes) are case-sensitive, so preserve case elsewhere.
        path = path.lower()
    query_items = []
    allowed_query_keys = {"v", "list", "t", "start"}
    for key, value in parse_qsl(parsed.query, keep_blank_values=False):
        lowered = key.lower()
        if lowered.startswith("utm_") or lowered in {"fbclid", "igsh", "si", "share_id"}:
            continue
        if host_matches(host, {"youtube.com"}) and lowered not in allowed_query_keys:
            continue
        query_items.append((lowered, value))
    query = urlencode(query_items)
    return urlunparse((scheme, host, path, "", query, ""))


def _inflight_key(
    kind: str,
    url: str,
    guild: discord.Guild | None,
    *,
    youtube_quality: str | None = None,
    clip_start: float | None = None,
    clip_end: float | None = None,
) -> _InflightKey:
    quality = None
    if kind in {"video", "clip", "gif"} and host_matches(hostname_for(url), {"youtube.com", "youtu.be"}):
        quality = youtube_quality if youtube_quality is not None else get_youtube_quality()
    return (
        kind,
        canonical_url_for_key(url),
        guild.id if guild is not None else None,
        get_target_mb(guild),
        quality,
        clip_start if kind == "clip" else None,
        clip_end if kind == "clip" else None,
    )


def _work_key(request_key: _InflightKey) -> WorkKey:
    # Delivery is guild-specific, but equivalent media work is not.
    kind, url, _guild_id, target_mb, quality, clip_start, clip_end = request_key
    return kind, url, target_mb, quality, clip_start, clip_end

CACHE_DB_PATH = os.path.join(_DATA_DIR, "cache.db")
_cache_db_conn: sqlite3.Connection | None = None


def _get_cache_db() -> sqlite3.Connection | None:
    global _cache_db_conn
    if _cache_db_conn is not None:
        return _cache_db_conn
    if not PERSISTENT_CACHE:
        return None
    try:
        conn = sqlite3.connect(CACHE_DB_PATH, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        _cache_db_conn = conn
        return conn
    except Exception as e:
        log.warning("[cache] Could not open DB: %s", e)
        return None


def _init_persistent_cache() -> None:
    conn = _get_cache_db()
    if conn is None:
        return
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS url_cache (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            cache_type TEXT NOT NULL,
            expires_at REAL NOT NULL
        )""")
        conn.execute("DELETE FROM url_cache WHERE expires_at <= ?", (time(),))
        now_mono = monotonic()
        now_wall = time()
        for row in conn.execute("SELECT key, value, cache_type, expires_at FROM url_cache"):
            key, value, cache_type, expires_at = row
            remaining = expires_at - now_wall
            if remaining <= 0:
                continue
            mono_expires = now_mono + remaining
            if cache_type == "shortlink":
                _reddit_shortlink_cache[key] = (value, mono_expires)
            elif cache_type == "has_video":
                _reddit_has_video_cache[key] = (value == "1", mono_expires)
        conn.commit()
        log.info(
            "[Cove] Loaded %d shortlink + %d has_video entries from persistent cache",
            len(_reddit_shortlink_cache), len(_reddit_has_video_cache),
        )
    except Exception as e:
        log.warning("[Cove] Could not load persistent cache: %s", e)


_cache_write_queue: list[tuple[str, str, str, float]] = []


def _flush_cache_writes() -> None:
    conn = _get_cache_db()
    if conn is None or not _cache_write_queue:
        return
    batch = _cache_write_queue[:]
    del _cache_write_queue[:len(batch)]
    try:
        conn.executemany(
            "INSERT OR REPLACE INTO url_cache (key, value, cache_type, expires_at) VALUES (?, ?, ?, ?)",
            batch,
        )
        conn.commit()
    except Exception as e:
        log.warning("[cache] Failed to flush %d writes: %s", len(batch), e)


async def _persist_cache_entry_async(key: str, value, cache_type: str, ttl: float) -> None:
    if not PERSISTENT_CACHE:
        return
    str_value = str(int(value)) if isinstance(value, bool) else str(value)
    _cache_write_queue.append((key, str_value, cache_type, time() + ttl))


_init_persistent_cache()


def _get_http_session() -> aiohttp.ClientSession:
    global _http_session
    if _http_session is None or _http_session.closed:
        _http_session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=15),
            headers={"User-Agent": REDDIT_UA},
            connector=aiohttp.TCPConnector(limit=30, limit_per_host=10),
        )
    return _http_session


async def read_capped_body(resp: aiohttp.ClientResponse, cap: int = MAX_HTTP_RESPONSE_BYTES) -> bytes:
    # StreamReader.read(n) returns whatever is already buffered (often just the
    # first network chunk), not n bytes. Loop until EOF or the cap is reached so
    # markup further down the page is not silently truncated away.
    chunks: list[bytes] = []
    total = 0
    while total < cap:
        chunk = await resp.content.read(cap - total)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


_COOKIE_HEADER_TTL = 60


def reddit_cookie_header() -> str | None:
    global _reddit_cookie_header_cache
    if not COOKIES_EXIST:
        return None
    try:
        now = monotonic()
        if _reddit_cookie_header_cache:
            cached_mtime, cached_header, cached_at = _reddit_cookie_header_cache
            if now - cached_at < _COOKIE_HEADER_TTL:
                return cached_header

        mtime = os.path.getmtime(COOKIES_FILE)
        if _reddit_cookie_header_cache and _reddit_cookie_header_cache[0] == mtime:
            _reddit_cookie_header_cache = (mtime, _reddit_cookie_header_cache[1], now)
            return _reddit_cookie_header_cache[1]

        jar = MozillaCookieJar(COOKIES_FILE)
        jar.load(ignore_discard=True, ignore_expires=True)
        values = []
        for cookie in jar:
            domain = cookie.domain.lower().lstrip(".")
            if domain.startswith("#httponly_"):
                domain = domain[len("#httponly_"):]
            if domain == "reddit.com" or domain.endswith(".reddit.com"):
                values.append(f"{cookie.name}={cookie.value}")
        header = "; ".join(values) or None
        _reddit_cookie_header_cache = (mtime, header, now)
        return header
    except Exception as e:
        log.warning("[reddit] Could not load cookies.txt for API request: %s", e)
        _reddit_cookie_header_cache = None
        return None


_instagram_cookie_header_cache: tuple[float, str | None, float] | None = None


def instagram_cookie_header() -> str | None:
    global _instagram_cookie_header_cache
    if not COOKIES_EXIST:
        return None
    try:
        now = monotonic()
        if _instagram_cookie_header_cache:
            cached_mtime, cached_header, cached_at = _instagram_cookie_header_cache
            if now - cached_at < _COOKIE_HEADER_TTL:
                return cached_header

        mtime = os.path.getmtime(COOKIES_FILE)
        if _instagram_cookie_header_cache and _instagram_cookie_header_cache[0] == mtime:
            _instagram_cookie_header_cache = (mtime, _instagram_cookie_header_cache[1], now)
            return _instagram_cookie_header_cache[1]

        jar = MozillaCookieJar(COOKIES_FILE)
        jar.load(ignore_discard=True, ignore_expires=True)
        values = []
        for cookie in jar:
            domain = cookie.domain.lower().lstrip(".")
            if domain.startswith("#httponly_"):
                domain = domain[len("#httponly_"):]
            if domain == "instagram.com" or domain.endswith(".instagram.com"):
                values.append(f"{cookie.name}={cookie.value}")
        header = "; ".join(values) or None
        _instagram_cookie_header_cache = (mtime, header, now)
        return header
    except Exception as e:
        log.warning("[instagram] Could not load cookies.txt for API request: %s", e)
        _instagram_cookie_header_cache = None
        return None


def reddit_json_headers() -> dict[str, str]:
    headers = {"User-Agent": REDDIT_UA, "Accept": "application/json"}
    cookie_header = reddit_cookie_header()
    if cookie_header:
        headers["Cookie"] = cookie_header
    return headers


_curl_session = None


def _get_curl_session():
    global _curl_session
    if _curl_session is None:
        from curl_cffi.requests import AsyncSession
        _curl_session = AsyncSession(impersonate="chrome")
    return _curl_session


async def _reddit_api_get_json(api_url: str, timeout_seconds: int) -> tuple[int | None, object | None]:
    """GET a Reddit JSON API URL, impersonating Chrome via curl_cffi when available.

    Reddit 403s plain aiohttp requests based on TLS fingerprint even with valid
    cookies, so curl_cffi is required for these calls to succeed.
    Returns (status, parsed_json). parsed_json is None on any non-200 or non-JSON response.
    """
    headers = reddit_json_headers()
    if CURL_CFFI_AVAILABLE:
        try:
            session = _get_curl_session()
            resp = await session.get(api_url, headers=headers, timeout=timeout_seconds, stream=True)
            try:
                if resp.status_code != 200:
                    return resp.status_code, None
                content_type = resp.headers.get("Content-Type", "")
                if "json" not in content_type and "text" not in content_type:
                    log.warning("[security] Reddit API returned unexpected Content-Type: %s", content_type)
                    return resp.status_code, None
                chunks = []
                total = 0
                async for chunk in resp.aiter_content():
                    total += len(chunk)
                    if total > MAX_HTTP_RESPONSE_BYTES:
                        raise ValueError(f"response exceeded {MAX_HTTP_RESPONSE_BYTES} bytes")
                    chunks.append(chunk)
            finally:
                await resp.aclose()
            return resp.status_code, json.loads(b"".join(chunks).decode(errors="replace"))
        except Exception as e:
            log.warning("[reddit-api] curl_cffi request failed (%s), falling back to aiohttp.", e)
    session = _get_http_session()
    async with session.get(
        api_url,
        headers=headers,
        timeout=aiohttp.ClientTimeout(total=timeout_seconds),
    ) as resp:
        if resp.status != 200:
            return resp.status, None
        content_type = resp.headers.get("Content-Type", "")
        if "json" not in content_type and "text" not in content_type:
            log.warning("[security] Reddit API returned unexpected Content-Type: %s", content_type)
            return resp.status, None
        body = await read_limited_response(resp, MAX_HTTP_RESPONSE_BYTES)
        return resp.status, json.loads(body.decode(errors="replace"))


async def read_limited_response(resp: aiohttp.ClientResponse, limit: int) -> bytes:
    chunks = []
    total = 0
    async for chunk in resp.content.iter_chunked(64 * 1024):
        total += len(chunk)
        if total > limit:
            raise ValueError(f"response exceeded {limit} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


async def _close_http_session() -> None:
    global _http_session, _curl_session
    if _http_session is not None and not _http_session.closed:
        try:
            await _http_session.close()
        except Exception as e:
            log.warning("[Cove] Failed to close HTTP session: %s", e)
    _http_session = None
    if _curl_session is not None:
        try:
            await _curl_session.close()
        except Exception as e:
            log.warning("[Cove] Failed to close curl session: %s", e)
    _curl_session = None


def _on_task_done(task: asyncio.Task) -> None:
    _active_tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("Background task crashed: %s", exc, exc_info=exc)


def spawn_tracked(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _active_tasks.add(task)
    task.add_done_callback(_on_task_done)
    return task


def _request_shutdown() -> None:
    global _shutdown_requested, _shutting_down
    if _shutdown_requested:
        return
    _shutdown_requested = True
    _shutting_down = True
    task = _client_run_task
    if (
        task is not None
        and not task.done()
        and client._close_future is None
    ):
        task.cancel()


class PipelineTimer:
    def __init__(self, label: str):
        self.label = label
        self.started_at = monotonic()
        self.last_at = self.started_at

    def mark(self, phase: str) -> None:
        now = monotonic()
        log.info(
            "[timing] %s phase=%s elapsed=%.2fs total=%.2fs",
            self.label,
            phase,
            now - self.last_at,
            now - self.started_at,
        )
        self.last_at = now

    def elapsed(self) -> float:
        return monotonic() - self.started_at

    def elapsed_str(self) -> str:
        secs = self.elapsed()
        if secs < 60:
            return f"{secs:.1f}s"
        return f"{int(secs // 60)}m{int(secs % 60)}s"


def _try_reserve_job_slot() -> bool:
    global _queued_jobs
    if _shutting_down:
        return False
    if _queued_jobs >= MAX_CONCURRENT_JOBS + MAX_QUEUED_JOBS:
        return False
    _queued_jobs += 1
    return True


def _release_job_slot() -> None:
    global _queued_jobs
    _queued_jobs = max(0, _queued_jobs - 1)


def _job_queue_status() -> tuple[int, int]:
    running = max(0, min(MAX_CONCURRENT_JOBS, MAX_CONCURRENT_JOBS - JOB_SEMAPHORE._value))
    waiting = max(0, _queued_jobs - running)
    return running, waiting


def prune_deletable() -> None:
    now = monotonic()
    expired = [mid for mid, (_, expires_at) in _deletable.items() if expires_at <= now]
    for mid in expired:
        _deletable.pop(mid, None)


def prune_friend_posts() -> None:
    now = monotonic()
    expired = [mid for mid, (_, expires_at) in _friend_posts.items() if expires_at <= now]
    for mid in expired:
        _friend_posts.pop(mid, None)


def prune_neet_skips() -> None:
    now = monotonic()
    expired = [key for key, expires_at in _friend_neet_skip_users.items() if expires_at <= now]
    for key in expired:
        _friend_neet_skip_users.pop(key, None)


def prune_processed_source_messages() -> None:
    now = monotonic()
    expired = [mid for mid, expires_at in _processed_source_messages.items() if expires_at <= now]
    for mid in expired:
        _processed_source_messages.pop(mid, None)


def mark_source_message_processing(message_id: int) -> bool:
    prune_processed_source_messages()
    if message_id in _processed_source_messages:
        return False
    _processed_source_messages[message_id] = monotonic() + SOURCE_MESSAGE_DEDUP_TTL_SECONDS
    return True


_user_rate_last_sweep: float = 0


def _check_user_rate_limit(user_id: int) -> bool:
    global _user_rate_last_sweep
    now = monotonic()
    if now - _user_rate_last_sweep > 300:
        cutoff = now - USER_RATE_WINDOW
        stale = [uid for uid, ts in _user_request_times.items() if not ts or ts[-1] < cutoff]
        for uid in stale:
            del _user_request_times[uid]
        _user_rate_last_sweep = now
    times = _user_request_times.get(user_id, [])
    times = [t for t in times if now - t < USER_RATE_WINDOW]
    if len(times) >= USER_RATE_LIMIT:
        _user_request_times[user_id] = times
        return False
    times.append(now)
    _user_request_times[user_id] = times
    return True


# Registration time per active job dir. Entries protect a dir from the orphan
# sweeper (directory mtime does not refresh while a single file is appended to,
# so dir age alone cannot distinguish active from orphaned). After
# ACTIVE_TMPDIR_MAX_AGE, protection is extended only while files inside are
# still being written (file mtimes, unlike the dir mtime, do refresh on
# writes), so a crashed job cannot shield its dir forever but a long-running
# multi-phase job keeps its protection.
_active_tmpdirs: dict[str, float] = {}
ACTIVE_TMPDIR_MAX_AGE = 3600.0


def _tmpdir_recently_active(path: str, cutoff: float) -> bool:
    try:
        newest = os.stat(path).st_mtime
        with os.scandir(path) as entries:
            for entry in entries:
                try:
                    newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
                except OSError:
                    continue
        return newest > cutoff
    except OSError:
        return False


def _make_job_tmpdir(prefix: str = "cove_") -> str:
    tmp = tempfile.mkdtemp(prefix=prefix, dir=TMP_BASE)
    os.chmod(tmp, 0o700)
    _active_tmpdirs[tmp] = time()
    return tmp


def _sweep_orphaned_tmpdirs(min_age_seconds: float = 900) -> None:
    root = Path(TMP_BASE or tempfile.gettempdir())
    now = time()
    cutoff = now - min_age_seconds
    for entry, registered_at in list(_active_tmpdirs.items()):
        if not os.path.isdir(entry):
            _active_tmpdirs.pop(entry, None)
            continue
        if now - registered_at > ACTIVE_TMPDIR_MAX_AGE:
            if _tmpdir_recently_active(entry, cutoff):
                # Files are still being written; extend protection.
                _active_tmpdirs[entry] = now
            else:
                _active_tmpdirs.pop(entry, None)
    try:
        for path in root.glob("cove_*"):
            if not path.is_dir():
                continue
            if str(path) in _active_tmpdirs:
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            if stat.st_mtime <= cutoff:
                try:
                    shutil.rmtree(path)
                    log.info("[Cove] Removed orphan temp dir: %s", path)
                except OSError as e:
                    log.warning("[Cove] Failed to remove orphan temp dir %s: %s", path, e)
    except OSError as e:
        log.warning("[Cove] Temp sweep failed: %s", e)


# ── Hostname helpers ────────────────────────────────────────────────────────────

def hostname_for(url: str) -> str:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""
    if host.startswith("www."):
        host = host[4:]
    return host


def host_matches(host: str, domains: set[str]) -> bool:
    return host in domains or any(host.endswith(f".{d}") for d in domains)


RUNTIME_SETTINGS_PATH = os.path.join(_DATA_DIR, "runtime_settings.json")


def _load_runtime_settings() -> dict:
    try:
        with open(RUNTIME_SETTINGS_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_runtime_settings(data: dict) -> None:
    try:
        tmp_path = RUNTIME_SETTINGS_PATH + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp_path, RUNTIME_SETTINGS_PATH)
    except OSError as e:
        log.warning("[cove] Could not persist runtime settings: %s", e)


def _initial_youtube_quality() -> str:
    env_q = os.getenv("YOUTUBE_QUALITY", "").strip()
    if env_q in YOUTUBE_QUALITY_FORMATS:
        return env_q
    if _env_bool("YOUTUBE_FAST_360", "0"):  # backward compat with the old toggle
        return "360"
    return YOUTUBE_DEFAULT_QUALITY


_youtube_quality = _load_runtime_settings().get("youtube_quality")
if _youtube_quality not in YOUTUBE_QUALITY_FORMATS:
    _youtube_quality = _initial_youtube_quality()


def get_youtube_quality() -> str:
    return _youtube_quality


def set_youtube_quality(quality: str) -> None:
    global _youtube_quality
    if quality not in YOUTUBE_QUALITY_FORMATS:
        raise ValueError(f"invalid YouTube quality: {quality!r}")
    _youtube_quality = quality
    settings = _load_runtime_settings()
    settings["youtube_quality"] = quality
    _save_runtime_settings(settings)


def youtube_quality_format(url: str, quality: str | None = None) -> str | None:
    """Format selector for the selected quality, if url is a YouTube link.

    Returns None for non-YouTube URLs so other sites keep their normal selection.
    """
    if not host_matches(hostname_for(url), {"youtube.com", "youtu.be"}):
        return None
    selected_quality = quality or get_youtube_quality()
    return YOUTUBE_QUALITY_FORMATS[selected_quality]


def youtube_cookie_player_args(url: str) -> list[str]:
    """Exclude yt-dlp's broken authenticated YouTube TV client."""
    if not COOKIES_EXIST or not host_matches(
        hostname_for(url), {"youtube.com", "youtu.be"}
    ):
        return []
    return [
        "--extractor-args",
        "youtube:player_client=default,web_embedded,-tv_downgraded",
    ]


async def _probe_youtube_quality(url: str, requested_quality: str, target_size: int) -> str:
    """Estimate YouTube download size and step down if it likely exceeds target.

    Returns the (possibly lower) quality to use. Populates _ytdlp_info_cache.
    """
    step_down = {"2160": "1440", "1440": "1080", "1080": "720"}
    if requested_quality not in step_down:
        return requested_quality

    fmt = YOUTUBE_QUALITY_FORMATS.get(requested_quality)
    if not fmt:
        return requested_quality

    cached = _get_cached_ytdlp_info(url)
    if cached is not None:
        info = cached
    else:
        cmd = [
            *YTDLP_CMD, "--no-config", "--user-agent", YT_DLP_UA,
            "--no-download",
            "--no-playlist",
            "--dump-json",
            "-f", fmt,
        ]
        if COOKIES_EXIST:
            cmd.extend(["--cookies", COOKIES_FILE])
        cmd.extend(youtube_cookie_player_args(url))
        cmd.append(url)
        code, out = await run_subprocess(cmd, timeout=SUBPROCESS_TIMEOUT)
        if code != 0:
            return requested_quality
        info = _load_ytdlp_json(out)
        if not info:
            return requested_quality
        _set_cached_ytdlp_info(url, info)

    filesize = info.get("filesize") or info.get("filesize_approx")
    if not filesize or not isinstance(filesize, (int, float)):
        return requested_quality

    threshold = target_size * 0.90
    if filesize <= threshold:
        return requested_quality

    new_quality = step_down[requested_quality]
    log.info(
        "[cove] YouTube %sp estimated %.1fMB > %.1fMB threshold; using %sp",
        requested_quality,
        filesize / (1024 * 1024),
        threshold / (1024 * 1024),
        new_quality,
    )
    return new_quality


def replace_hostname(url: str, new_host: str) -> str:
    parsed = urlparse(url)
    return urlunparse(parsed._replace(netloc=new_host))


def resolve_fixup_url(url: str) -> str:
    host = hostname_for(url)
    if host_matches(host, FIXUP_DOMAINS):
        rewritten = replace_hostname(url, "x.com")
        log.info("[fixup] Rewrote %s -> %s", url, rewritten)
        return rewritten
    return url


def rewrite_instagram_image_url(url: str, log_text: str) -> str | None:
    # Only rewrite posts that the probe explicitly classified as image/text.
    # If the post could not be embedded, leave it untouched.
    if (
        INSTAGRAM_IMAGE_MARKER in log_text.splitlines()
        and _is_supported_instagram_post_url(url)
    ):
        return replace_hostname(url, INSTAGRAM_MIRROR_HOST)
    return None


def rewrite_instagram_link_url(url: str, log_text: str) -> str | None:
    if (
        INSTAGRAM_LINK_MARKER in log_text.splitlines()
        and _is_supported_instagram_post_url(url)
    ):
        return replace_hostname(url, INSTAGRAM_MIRROR_HOST)
    return None


_NO_PING = discord.AllowedMentions(users=False, everyone=False, roles=False)


async def send_attributed_link(
    message: discord.Message, url: str, content: str | None = None, on_sent=None
):
    """Post a rewritten link, crediting the original poster and keeping their comment."""
    if not content:
        sent = await message.channel.send(url)
    else:
        sent = await message.channel.send(with_attribution(content, url), allowed_mentions=_NO_PING)
    if on_sent is not None and sent is not None:
        await on_sent(sent)
    return sent


async def send_instagram_link_rewrite(
    message: discord.Message, url: str, log_text: str, content: str | None = None, on_sent=None
) -> bool:
    rewritten = rewrite_instagram_link_url(url, log_text)
    if not rewritten:
        return False
    try:
        await send_attributed_link(message, rewritten, content, on_sent)
    except discord.HTTPException as e:
        log.warning("[cove] Failed to send Instagram link rewrite: %s", e)
        return False
    try:
        await message.delete()
    except discord.Forbidden as e:
        log.info("[cove] Could not delete original Instagram link message: %s", e)
    except discord.HTTPException as e:
        log.warning("[cove] Failed to delete original Instagram link message: %s", e)
    return True


async def send_instagram_image_rewrite(
    message: discord.Message, url: str, log_text: str, content: str | None = None, on_sent=None
) -> bool:
    rewritten = rewrite_instagram_image_url(url, log_text)
    if not rewritten:
        return False
    posted_gallery = False
    try:
        if content:
            posted_gallery = await send_instagram_gallery(message, url, content=content, on_sent=on_sent)
        else:
            posted_gallery = await send_instagram_gallery(message, url)
    except Exception as e:
        log.warning("[instagram-gallery] Unexpected gallery failure (%s) for %s", e, url)
    if not posted_gallery:
        try:
            await send_attributed_link(message, rewritten, content, on_sent)
        except discord.HTTPException as e:
            log.warning("[cove] Failed to send Instagram image/text rewrite: %s", e)
            return False
    try:
        await message.delete()
    except discord.Forbidden as e:
        log.info("[cove] Could not delete original Instagram image/text message: %s", e)
    except discord.HTTPException as e:
        log.warning("[cove] Failed to delete original Instagram image/text message: %s", e)
    return True


def reddit_vxreddit_url_from_log(log_text: str) -> str | None:
    lines = log_text.splitlines()
    for i, line in enumerate(lines):
        if line.strip() == REDDIT_VXREDDIT_MARKER and i + 1 < len(lines):
            return lines[i + 1].strip()
    return None


def reddit_media_url_from_text(text: str, extensions: set[str]) -> str | None:
    for match in URL_RE.finditer(unquote(text)):
        url = match.group(0).rstrip(").,>;:!?'\"]}")
        try:
            parsed = urlparse(url)
        except ValueError:
            continue
        ext = parsed.path.rsplit(".", 1)[-1].lower()
        if hostname_for(url) in REDDIT_IMAGE_HOSTS and ext in extensions:
            return url
        if not host_matches(hostname_for(url), {"reddit.com"}):
            continue
        if parsed.path != "/media":
            continue
        for part in parsed.query.split("&"):
            key, _, value = part.partition("=")
            try:
                parsed_value = urlparse(value)
            except ValueError:
                continue
            ext = parsed_value.path.rsplit(".", 1)[-1].lower()
            if key == "url" and ext in extensions:
                return value
    return None


def reddit_media_gif_url_from_text(text: str) -> str | None:
    return reddit_media_url_from_text(text, {"gif"})


def reddit_media_image_url_from_text(text: str) -> str | None:
    return reddit_media_url_from_text(text, REDDIT_IMAGE_EXTENSIONS)


def _reddit_image_url_from_value(value: str) -> str | None:
    image_url = reddit_media_image_url_from_text(html_unescape(value))
    if image_url:
        return image_url
    parsed = urlparse(html_unescape(value))
    if hostname_for(html_unescape(value)) in REDDIT_IMAGE_HOSTS:
        query = parsed.query.lower()
        if "format=pjpg" in query or "format=png" in query or "format=jpg" in query:
            return html_unescape(value)
    return None


def reddit_gif_url_from_log(log_text: str) -> str | None:
    lines = log_text.splitlines()
    for index, line in enumerate(lines):
        if line.strip() == REDDIT_GIF_MARKER and index + 1 < len(lines):
            return reddit_media_gif_url_from_text(lines[index + 1])
    return None


def reddit_image_url_from_log(log_text: str) -> str | None:
    lines = log_text.splitlines()
    for index, line in enumerate(lines):
        if line.strip() == REDDIT_IMAGE_MARKER and index + 1 < len(lines):
            return reddit_media_image_url_from_text(lines[index + 1])
    return None


async def send_reddit_gif_repost(
    message: discord.Message, url: str, content: str | None = None, on_sent=None
) -> bool:
    if message.guild and message.guild.me:
        perms = message.channel.permissions_for(message.guild.me)
        if not perms.embed_links:
            log.warning("[cove] Cannot repost Reddit GIF without Embed Links permission in #%s.", message.channel)
            return False
    try:
        await send_attributed_link(message, url, content, on_sent)
    except discord.HTTPException as e:
        log.warning("[cove] Failed to repost Reddit GIF URL: %s", e)
        return False
    log.info("[cove] Reposted Reddit GIF URL for Discord embed: %s", url)
    try:
        await message.delete()
        log.info("[cove] Deleted original Reddit GIF message after repost.")
    except discord.Forbidden as e:
        log.info("[cove] Could not delete original Reddit GIF message: %s", e)
    except discord.HTTPException as e:
        log.warning("[cove] Failed to delete original Reddit GIF message: %s", e)
    return True


def reddit_image_url_from_post(post: dict) -> str | None:
    for key in ("url_overridden_by_dest", "url"):
        value = post.get(key)
        if not isinstance(value, str):
            continue
        image_url = _reddit_image_url_from_value(value)
        if image_url:
            return image_url

    crossposts = post.get("crosspost_parent_list")
    if isinstance(crossposts, list):
        for crosspost in crossposts:
            if isinstance(crosspost, dict):
                image_url = reddit_image_url_from_post(crosspost)
                if image_url:
                    return image_url

    preview = post.get("preview")
    if isinstance(preview, dict):
        images = preview.get("images")
        if isinstance(images, list):
            for image in images:
                if not isinstance(image, dict):
                    continue
                source = image.get("source")
                if not isinstance(source, dict):
                    continue
                value = source.get("url")
                if isinstance(value, str):
                    image_url = _reddit_image_url_from_value(value)
                    if image_url:
                        return image_url

    media_metadata = post.get("media_metadata")
    if not isinstance(media_metadata, dict):
        return None
    gallery_items = post.get("gallery_data", {}).get("items") if isinstance(post.get("gallery_data"), dict) else None
    if isinstance(gallery_items, list):
        ordered_items = [
            media_metadata[item.get("media_id")]
            for item in gallery_items
            if isinstance(item, dict) and item.get("media_id") in media_metadata
        ]
    else:
        ordered_items = list(media_metadata.values())
    for item in ordered_items:
        if not isinstance(item, dict):
            continue
        source = item.get("s")
        if not isinstance(source, dict):
            continue
        image_url = source.get("u") or source.get("gif")
        if not isinstance(image_url, str):
            continue
        image_url = _reddit_image_url_from_value(image_url)
        if image_url:
            return image_url
    return None


def reddit_gallery_image_urls_from_post(post: dict) -> list[str]:
    media_metadata = post.get("media_metadata")
    gallery_data = post.get("gallery_data")
    if not isinstance(media_metadata, dict) or not isinstance(gallery_data, dict):
        return []
    items = gallery_data.get("items")
    if not isinstance(items, list):
        return []
    urls: list[str] = []
    for item in items[:REDDIT_GALLERY_MAX_IMAGES]:
        if not isinstance(item, dict):
            continue
        meta = media_metadata.get(item.get("media_id"))
        if not isinstance(meta, dict):
            continue
        source = meta.get("s")
        if not isinstance(source, dict):
            continue
        image_url = source.get("u") or source.get("gif")
        if not isinstance(image_url, str) or not image_url:
            continue
        image_url = html_unescape(image_url)
        if _is_valid_reddit_gallery_url(image_url):
            urls.append(image_url)
    return urls if len(urls) >= 2 else []


def _is_valid_reddit_gallery_url(image_url: str) -> bool:
    try:
        parsed = urlparse(image_url)
    except ValueError:
        return False
    if parsed.scheme != "https" or hostname_for(image_url) not in REDDIT_IMAGE_HOSTS:
        return False
    ext = parsed.path.rsplit(".", 1)[-1].lower()
    return ext in GALLERY_FILE_EXTENSIONS


async def reddit_gallery_image_urls(url: str) -> list[str]:
    if not REDDIT_POST_RE.search(url):
        return []
    api_url = reddit_api_url(url)
    cached = _cache_get(_reddit_gallery_cache, api_url)
    if cached is not None:
        return list(cached)
    try:
        _status, data = await _reddit_api_get_json(api_url, REDDIT_PRECHECK_TIMEOUT)
        if data is None:
            return []
        post = data[0]["data"]["children"][0]["data"]
        urls = reddit_gallery_image_urls_from_post(post)
        _cache_set(_reddit_gallery_cache, api_url, tuple(urls), HAS_VIDEO_CACHE_TTL)
        return urls
    except Exception as e:
        log.warning("[reddit-gallery] Failed to resolve gallery: %s", e)
        return []


def reddit_gallery_urls_from_log(log_text: str) -> list[str]:
    # Re-validate: the log also carries raw yt-dlp output, so marker-shaped
    # lines cannot be trusted to contain only Reddit media URLs.
    lines = log_text.splitlines()
    for index, line in enumerate(lines):
        if line.strip() == REDDIT_GALLERY_MARKER and index + 1 < len(lines):
            urls = [
                u for u in lines[index + 1].split(" ")
                if u and _is_valid_reddit_gallery_url(u)
            ]
            return urls if len(urls) >= 2 else []
    return []


async def send_reddit_gallery(
    message: discord.Message, image_urls: list[str], content: str | None = None
) -> "list[discord.Message] | None":
    sent = await _send_image_gallery_files(
        message.channel.send,
        message.guild,
        image_urls,
        headers={"User-Agent": REDDIT_UA},
        log_prefix="[reddit-gallery]",
        content=content,
    )
    if sent is None:
        return None
    try:
        await message.delete()
    except discord.HTTPException:
        pass
    return sent


async def download_reddit_image(url: str, guild: discord.Guild | None) -> str | None:
    parsed = urlparse(url)
    ext = parsed.path.rsplit(".", 1)[-1].lower()
    if hostname_for(url) not in REDDIT_IMAGE_HOSTS or ext not in REDDIT_IMAGE_EXTENSIONS:
        return None

    target_size = int(get_target_mb(guild) * 1024 * 1024)
    tmp = _make_job_tmpdir("cove_reddit_image_")
    filename = _sanitize_filename(Path(unquote(parsed.path)).name) or f"reddit-image.{ext}"
    filepath = str(Path(tmp) / filename)
    downloaded = False

    try:
        session = _get_http_session()
        async with session.get(
            url,
            headers={"User-Agent": REDDIT_UA, "Accept": "image/*,*/*;q=0.8"},
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            if resp.status != 200:
                log.warning("[reddit-image] Image GET returned HTTP %d.", resp.status)
                return None
            content_type = resp.headers.get("Content-Type", "")
            if not content_type.lower().startswith("image/"):
                log.warning("[reddit-image] Unexpected image Content-Type: %s", content_type)
                return None
            content_length = resp.headers.get("Content-Length")
            if content_length:
                try:
                    if int(content_length) > target_size:
                        log.info("[reddit-image] Image too large for Discord limit.")
                        return None
                except ValueError:
                    pass
            size = 0
            with open(filepath, "wb") as f:
                async for chunk in resp.content.iter_chunked(1024 * 64):
                    size += len(chunk)
                    if size > target_size:
                        log.info("[reddit-image] Image exceeded Discord limit while downloading.")
                        return None
                    f.write(chunk)
        downloaded = True
        return filepath
    except Exception as e:
        log.warning("[reddit-image] Failed to download image: %s", e)
        return None
    finally:
        if not downloaded:
            shutil.rmtree(tmp, ignore_errors=True)


async def send_reddit_image_repost(
    message: discord.Message, url: str, content: str | None = None
) -> "discord.Message | None":
    filepath = await download_reddit_image(url, message.guild)
    if not filepath:
        return None
    try:
        try:
            sent = await message.channel.send(
                content=content,
                file=discord.File(filepath),
                allowed_mentions=discord.AllowedMentions(users=False, everyone=False, roles=False),
            )
        except discord.HTTPException as e:
            log.warning("[cove] Failed to repost Reddit image file: %s", e)
            return None
        log.info("[cove] Reposted Reddit image file for Discord upload: %s", url)
        try:
            await message.delete()
        except discord.HTTPException:
            pass
        return sent
    finally:
        shutil.rmtree(str(Path(filepath).parent), ignore_errors=True)


def is_twitter_photo_url(url: str) -> bool:
    parsed = urlparse(url)
    return host_matches(hostname_for(url), TWITTER_DOMAINS | FIXUP_DOMAINS) and "/photo/" in parsed.path


def extract_extra_mentions(content: str) -> str:
    return URL_RE.sub("", content).strip()


def parse_timestamp(ts: str) -> float | None:
    ts = ts.strip()
    if not ts:
        return None
    parts = ts.split(":")
    try:
        if len(parts) == 1:
            return max(0.0, float(parts[0]))
        if len(parts) == 2:
            return max(0.0, int(parts[0]) * 60 + float(parts[1]))
        if len(parts) == 3:
            return max(0.0, int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2]))
    except (ValueError, IndexError):
        return None
    return None


def is_facebook_reel_url(url: str) -> bool:
    """Allow only direct Reel links on Facebook's two supported hosts."""
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https"):
            return False
        if parsed.hostname not in ("facebook.com", "www.facebook.com"):
            return False
        if parsed.username is not None or parsed.password is not None:
            return False
        port = parsed.port
        if port is not None and port != (80 if parsed.scheme == "http" else 443):
            return False
        return re.fullmatch(r"/reel/[0-9]{1,32}/?", parsed.path) is not None
    except ValueError:
        return False


def is_instagram_noncontent_url(url: str) -> bool:
    """True for Instagram links that are not a specific post/reel/story, e.g.
    profile pages (/username), profile tabs (/username/reels), or bare instagram.com."""
    if hostname_for(url) != "instagram.com":
        return False
    parts = [p.lower() for p in urlparse(url).path.split("/") if p]
    if not parts:
        return True
    for i in (0, 1):
        # Content prefix may follow a username, e.g. /username/reel/<id>,
        # and must be followed by an id segment (bare /username/reels is a tab).
        if i < len(parts) and parts[i] in INSTAGRAM_CONTENT_PATH_PREFIXES and len(parts) > i + 1:
            return False
    return True


def is_twitch_stream_url(url: str) -> bool:
    """True for twitch.tv links that are not a clip or VOD (e.g. a live channel page)."""
    host = hostname_for(url)
    if host != "twitch.tv" and not host.endswith(".twitch.tv"):
        return False
    if host == "clips.twitch.tv":
        return False
    parts = [p for p in urlparse(url).path.split("/") if p]
    if len(parts) >= 2 and parts[0].lower() == "videos":
        return False
    if len(parts) >= 3 and parts[1].lower() == "clip":
        return False
    return True


def extract_supported_url(content: str) -> str | None:
    for match in URL_RE.finditer(content):
        url = match.group(0).rstrip(").,>;:!?'\"]}")
        if len(url) > MAX_URL_LENGTH:
            continue
        try:
            urlparse(url).hostname
        except ValueError:
            continue
        host = hostname_for(url)
        if host_matches(host, BLACKLISTED_DOMAINS):
            log.info("[security] Blocked blacklisted domain: %s", host)
            continue
        if is_twitter_photo_url(url):
            continue
        if urlparse(url).path.lower().endswith(".gif"):
            continue
        if is_instagram_noncontent_url(url):
            log.info("[cove] Ignoring Instagram profile/non-post link: %s", url)
            continue
        if is_twitch_stream_url(url):
            log.info("[cove] Ignoring Twitch stream/channel link: %s", url)
            continue
        if is_facebook_reel_url(url) or host_matches(host, AUTO_DOWNLOAD_DOMAINS):
            return url
    return None


def _is_internal_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_reserved
        or addr.is_multicast
        or addr.is_unspecified
    )


def _validate_manual_url_syntax(url: str) -> tuple[bool, str]:
    if len(url) > MAX_URL_LENGTH:
        return False, "URL is too long."
    try:
        parsed = urlparse(url)
    except Exception:
        return False, "Invalid URL."
    if parsed.scheme not in ("http", "https"):
        return False, "Only http(s) URLs are allowed."
    try:
        port = parsed.port
    except ValueError:
        return False, "Invalid URL port."
    if port is not None and port != (80 if parsed.scheme == "http" else 443):
        return False, "Only default http(s) ports are allowed."
    host = (parsed.hostname or "").lower()
    if not host:
        return False, "URL has no host."
    # Fixup hosts are allowed here: the download pipelines rewrite them to
    # x.com via resolve_fixup_url. Only unresolvable mirror hosts are blocked.
    if host_matches(host, BLACKLISTED_DOMAINS) and not host_matches(host, FIXUP_DOMAINS):
        return False, "That mirror/proxy host is not supported. Use the original post URL."
    if host in {"localhost", "ip6-localhost", "ip6-loopback"}:
        return False, "URL points to a non-public address."
    if _is_internal_ip(host):
        log.warning("[security] Blocked SSRF attempt to internal IP: %s", host)
        return False, "URL points to a non-public address."
    return True, ""


async def _validate_manual_url_dns(url: str) -> tuple[bool, str]:
    host = (urlparse(url).hostname or "").lower()
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(loop.getaddrinfo(host, None), timeout=10)
    except (asyncio.TimeoutError, OSError, UnicodeError):
        return False, "Could not resolve URL host."
    for info in infos:
        if _is_internal_ip(info[4][0]):
            log.warning("[security] Blocked SSRF attempt: %s resolved to internal IP %s", host, info[4][0])
            return False, "URL points to a non-public address."
    return True, ""


async def validate_manual_url(url: str) -> tuple[bool, str]:
    ok, err = _validate_manual_url_syntax(url)
    if not ok:
        return ok, err
    return await _validate_manual_url_dns(url)


def is_friend_server(guild: discord.Guild | None) -> bool:
    return guild is not None and guild.id in EFFECTIVE_FRIEND_GUILD_IDS


def get_target_mb(guild: discord.Guild | None) -> float:
    if guild is None:
        return BOOST_TIER_LIMITS_MB[0]
    return BOOST_TIER_LIMITS_MB.get(guild.premium_tier, BOOST_TIER_LIMITS_MB[0])


def is_admin_interaction(interaction: discord.Interaction) -> bool:
    perms = getattr(interaction.user, "guild_permissions", None)
    return bool(perms and perms.administrator)


def _check_bot_permissions(channel: discord.abc.GuildChannel, bot_member: discord.Member) -> tuple[bool, str]:
    perms = channel.permissions_for(bot_member)
    missing = []
    if not perms.send_messages:
        missing.append("Send Messages")
    if not perms.attach_files:
        missing.append("Attach Files")
    if not perms.add_reactions:
        missing.append("Add Reactions")
    if missing:
        return False, ", ".join(missing)
    return True, ""


_SUBPROCESS_ENV_NAMES = {
    "PATH", "HOME", "LANG", "SSL_CERT_FILE", "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    # Windows: Python/Winsock fail to initialise without these.
    "SYSTEMROOT", "WINDIR", "TEMP", "TMP",
}


def clean_env() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if key in _SUBPROCESS_ENV_NAMES or key.startswith("LC_")
    }


ENV = clean_env()


def _version_tuple(version: str) -> tuple[int, ...]:
    # Compare only the leading numeric components so PEP 440 style suffixes
    # (e.g. "2024.01.01.post1") do not invalidate the whole version.
    parts: list[int] = []
    for part in version.split("."):
        if not part.isdigit():
            break
        parts.append(int(part))
    return tuple(parts)


def _check_ytdlp_version() -> tuple[bool, str]:
    global _ytdlp_version_status
    try:
        result = subprocess.run(
            [*YTDLP_CMD, "--version"],
            capture_output=True, text=True, timeout=5, env=ENV,
        )
        version = result.stdout.strip()
        if result.returncode != 0 or not version:
            message = "yt-dlp version check failed."
            _ytdlp_version_status = (False, message)
            log.warning("[security] %s", message)
            return _ytdlp_version_status
        min_tuple = _version_tuple(YT_DLP_MIN_VERSION)
        if not min_tuple:
            log.warning(
                "[security] YT_DLP_MIN_VERSION %r is not a parseable version; skipping minimum check.",
                YT_DLP_MIN_VERSION,
            )
        if min_tuple and _version_tuple(version) < min_tuple:
            message = f"yt-dlp {version} is older than configured minimum {YT_DLP_MIN_VERSION}."
            _ytdlp_version_status = (False, message)
            log.warning(
                "[security] %s",
                message,
            )
        else:
            message = f"yt-dlp {version} meets configured minimum {YT_DLP_MIN_VERSION}."
            _ytdlp_version_status = (True, message)
            log.info("[Cove] yt-dlp version: %s", version)
    except Exception as e:
        message = f"Could not check yt-dlp version: {e}"
        _ytdlp_version_status = (False, message)
        log.warning("[security] %s", message)
    return _ytdlp_version_status


_check_ytdlp_version()


def _check_aria2c() -> bool:
    try:
        result = subprocess.run(
            ["aria2c", "--version"], capture_output=True, timeout=5, env=ENV,
        )
        if result.returncode == 0:
            log.info("[Cove] aria2c detected — available as external downloader.")
            return True
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    return False


HAS_ARIA2C = _check_aria2c()
USE_ARIA2C = HAS_ARIA2C and USE_ARIA2C_ENV


def should_use_aria2c(url: str) -> bool:
    if not USE_ARIA2C:
        return False
    host = hostname_for(url)
    if host_matches(host, {"instagram.com", "reddit.com", "redd.it", "youtube.com", "youtu.be"}):
        return False
    return True


def _command_version(command: str, args: list[str]) -> tuple[bool, str]:
    path = shutil.which(command)
    if not path:
        return False, "missing"
    try:
        result = subprocess.run(
            [command, *args],
            capture_output=True,
            text=True,
            timeout=5,
            env=ENV,
        )
    except Exception as e:
        return False, f"error: {e}"
    if result.returncode != 0:
        return False, "error"
    first_line = (result.stdout or result.stderr).strip().splitlines()
    version = first_line[0] if first_line else "ok"
    return True, version[:120]


def _temp_storage_policy(usage) -> tuple[int, int, int, int, int, int]:
    """Return total, free, budget, free floor, job estimate, and admission weight in MB."""
    mb = 1024 * 1024
    total_mb, free_mb = usage.total // mb, usage.free // mb
    budget_mb = MAX_TEMP_USAGE_MB if MAX_TEMP_USAGE_MB > 0 else round(total_mb * 0.75)
    floor_mb = MIN_TEMP_FREE_MB if MIN_TEMP_FREE_MB > 0 else min(512, round(total_mb * 0.10))
    estimated_job_mb = math.ceil(MAX_FILESIZE_MB * TEMP_JOB_AMPLIFICATION_FACTOR)
    reserve_mb = TEMP_JOB_RESERVE_MB if TEMP_JOB_RESERVE_MB > 0 else min(estimated_job_mb, budget_mb)
    return total_mb, free_mb, budget_mb, floor_mb, estimated_job_mb, reserve_mb


def _try_reserve_temp_storage() -> int | None:
    """Atomically check both admission gates and charge one processing job."""
    global _temp_reserved_mb
    tmp_root = TMP_BASE or tempfile.gettempdir()
    try:
        usage = shutil.disk_usage(tmp_root)
    except OSError as e:
        log.warning("[temp] Could not inspect temporary storage: %s", e)
        return None
    _, free_mb, budget_mb, floor_mb, _, reserve_mb = _temp_storage_policy(usage)
    if free_mb < floor_mb or _temp_reserved_mb + reserve_mb > budget_mb:
        return None
    _temp_reserved_mb += reserve_mb
    return reserve_mb


def build_health_report() -> str:
    checks = []
    ytdlp_ok, ytdlp_message = _check_ytdlp_version()
    checks.append(("yt-dlp", ytdlp_ok, ytdlp_message))
    ffmpeg_ok, ffmpeg_message = _command_version("ffmpeg", ["-version"])
    checks.append(("ffmpeg", ffmpeg_ok, ffmpeg_message))
    ffprobe_ok, ffprobe_message = _command_version("ffprobe", ["-version"])
    checks.append(("ffprobe", ffprobe_ok, ffprobe_message))

    if COOKIES_EXIST:
        try:
            mode = oct(os.stat(COOKIES_FILE).st_mode & 0o777)
            cookies_message = f"present ({mode})"
            cookies_ok = True
        except OSError as e:
            cookies_message = f"stat failed: {e}"
            cookies_ok = False
    else:
        cookies_message = "missing"
        cookies_ok = False
    checks.append(("cookies.txt", cookies_ok, cookies_message))

    tmp_root = TMP_BASE or tempfile.gettempdir()
    try:
        usage = shutil.disk_usage(tmp_root)
        free_gb = usage.free / (1024 ** 3)
        total_gb = usage.total / (1024 ** 3)
        disk_ok = usage.free > 512 * 1024 * 1024
        total_mb, free_mb, budget_mb, floor_mb, estimated_job_mb, reserve_mb = _temp_storage_policy(usage)
        disk_message = (
            f"{free_gb:.1f} GB free / {total_gb:.1f} GB total at {tmp_root}; "
            f"total_mb={total_mb}, free_mb={free_mb}, budget_mb={budget_mb}, "
            f"reserved_mb={_temp_reserved_mb}, floor_mb={floor_mb}, "
            f"reserve_mb={reserve_mb}, estimated_job_mb={estimated_job_mb}"
        )
    except OSError as e:
        disk_ok = False
        disk_message = f"failed: {e}"
    checks.append(("temp disk", disk_ok, disk_message))

    checks.append(("aria2c", HAS_ARIA2C, "enabled site-aware" if USE_ARIA2C else "available but disabled" if HAS_ARIA2C else "missing"))
    checks.append(("NVENC", USE_NVENC, "enabled" if USE_NVENC else "disabled"))
    checks.append(("cache", PERSISTENT_CACHE, "persistent cache enabled" if PERSISTENT_CACHE else "persistent cache disabled"))
    running, waiting = _job_queue_status()

    lines = ["Cove health:"]
    for name, ok, message in checks:
        marker = "OK" if ok else "WARN"
        lines.append(f"{marker} {name}: {message}")
    lines.append(
        f"jobs: running={running}, waiting={waiting}, max={MAX_CONCURRENT_JOBS}, queued_max={MAX_QUEUED_JOBS}"
    )
    lines.append(
        f"download: fragments={YT_DLP_FRAGMENTS}, filesize={MAX_FILESIZE_MB}MB, youtube_quality={get_youtube_quality()}"
    )
    return "\n".join(lines)


def _log_shm_info() -> None:
    if TMP_BASE == "/dev/shm":
        try:
            stat = os.statvfs("/dev/shm")
            total_gb = (stat.f_blocks * stat.f_frsize) / (1024 ** 3)
            avail_gb = (stat.f_bavail * stat.f_frsize) / (1024 ** 3)
            log.info("[Cove] /dev/shm: %.1fGB total, %.1fGB available", total_gb, avail_gb)
        except OSError:
            pass


_log_shm_info()

_SENSITIVE_PATTERNS = re.compile(
    r"/(?:home|usr|tmp|etc|var|dev|root|proc|sys)/\S+"
    r"|[A-Z_]{2,}=\S+"
    r"|\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b"
    r"|\b[0-9a-fA-F]{32,}\b"
    r"|(?:cookie|token|secret|password|credential)\S*"
    , re.IGNORECASE,
)


def _sanitize_error_line(raw: str) -> str:
    line = raw.strip()
    if not line:
        return "Download failed."
    if line.upper().startswith("ERROR:"):
        line = line[6:].strip()
    if not line:
        return "Download failed."
    cleaned = _SENSITIVE_PATTERNS.sub("[redacted]", line)
    if cleaned.strip() == "[redacted]" or not cleaned.strip():
        return "Download failed."
    return cleaned


def user_facing_download_error(output: str, *, media: str = "video") -> str | None:
    lowered = output.lower()
    if "cookies" in lowered and (
        "expired" in lowered
        or "invalid" in lowered
        or "unauthorized" in lowered
        or "login" in lowered
    ):
        return "Login cookies look expired or invalid. Refresh cookies.txt and try again."
    if "sign in to confirm" in lowered or "confirm you're not a bot" in lowered:
        return "The site is asking for sign-in or bot verification. Cookies may need to be refreshed."
    if "private" in lowered or "login required" in lowered or "this post is private" in lowered:
        return f"That {media} appears to be private or login-only."
    if "[instagram]" in lowered and (
        "empty media response" in lowered
        or "http error 404" in lowered
        or "not found" in lowered
    ):
        return (
            "Instagram refused to serve this post to the bot. The post itself may "
            "still be up - the bot's Instagram account is likely rate-limited or "
            "blocked, or the post is private, restricted, or deleted."
        )
    if "empty media response" in lowered:
        return "Link is unavailable. The account may be banned, private, restricted, or the post may have been deleted or hidden."
    if "http error 403" in lowered:
        return "Access denied (403). Cookies may be missing, expired, or not allowed to view this post."
    if "http error 404" in lowered or "not found" in lowered:
        return f"{media.capitalize()} not found or no longer available."
    if "unsupported url" in lowered:
        return "Unsupported, private, or unavailable URL."
    if "bad guest token" in lowered or ("querying api" in lowered and "twitter" in lowered):
        return "Twitter/X download failed (API error). Try again in a moment."
    if "ip address is unable to access" in lowered:
        return "Reddit API blocked the request. The post may be deleted or Reddit is restricting access."
    if "please update" in lowered and "yt-dlp" in lowered:
        return "yt-dlp looks stale for this site. Update yt-dlp and try again."
    return None


def _is_transient_download_failure(output: str, *, webpage_fallback: bool = False) -> bool:
    if any(line.startswith("[ERROR] Subprocess timed out") for line in output.splitlines()):
        return True
    lowered = output.lower()
    if (
        user_facing_download_error(output) is not None
        or "http error 401" in lowered
        or any(signal in lowered for signal in TLS_FAILURE_SIGNALS)
    ):
        return False
    # Facebook intermittently serves a page yt-dlp can't parse; the same reel extracts fine on a later try.
    if "[facebook]" in lowered and "cannot parse data" in lowered:
        return True
    return webpage_fallback or any(
        phrase.lower() in lowered for phrase in DEFINITE_TRANSIENT_FAILURE_PHRASES
    )


def _append_transient_error(_log: list[str]) -> None:
    _log[:] = [
        "".join(
            line for line in entry.splitlines(keepends=True)
            if not line.startswith("[ERROR] Subprocess timed out")
        )
        for entry in _log
    ]
    _log.append(f"[ERROR] {TRANSIENT_DOWNLOAD_MESSAGE}")


def user_facing_upload_error(error: Exception) -> str:
    text = str(error)
    lowered = text.lower()
    if "413" in lowered or "request entity too large" in lowered or "file" in lowered and "large" in lowered:
        return "Discord rejected the upload as too large after processing."
    if "missing access" in lowered or "forbidden" in lowered or "permission" in lowered:
        return "Discord rejected the upload because the bot is missing channel permissions."
    if "rate limit" in lowered:
        return "Discord rate-limited the upload. Try again in a moment."
    return f"Upload failed: {_sanitize_error_line(text)}"


async def send_file_with_retry(
    send_method,
    file_path: str,
    *,
    send_kwargs: dict | None = None,
    max_attempts: int = 3,
    backoff_seconds: tuple[float, ...] = (1.0, 3.0, 5.0),
):
    """Send a file via ``send_method(file=discord.File(file_path), **send_kwargs)`` with retries.

    Retries on Discord 5xx, asyncio.TimeoutError, or aiohttp connection errors
    (e.g. connection reset). Does not retry 4xx.
    The discord.File handle is closed after each attempt to avoid fd leaks.
    """
    kwargs = send_kwargs or {}
    last_error: Exception | None = None
    for attempt in range(max_attempts):
        file = discord.File(file_path)
        try:
            return await send_method(file=file, **kwargs)
        except (discord.HTTPException, asyncio.TimeoutError, aiohttp.ClientError) as e:
            last_error = e
            status = getattr(e, "status", None)
            if status is not None and 400 <= status < 500:
                raise
            if attempt < max_attempts - 1:
                delay = backoff_seconds[min(attempt, len(backoff_seconds) - 1)]
                log.warning(
                    "[upload] Attempt %d failed (status=%s), retrying in %.1fs",
                    attempt + 1,
                    status,
                    delay,
                )
                await asyncio.sleep(delay)
            else:
                log.error("[upload] All %d attempts failed: %s", max_attempts, e)
        finally:
            file.close()
    raise last_error


def _sanitize_filename(name: str) -> str:
    if not name or not name.strip():
        return "video"
    name = name.replace("\x00", "").replace("/", "_").replace("\\", "_")
    parts = name.rsplit(".", 1)
    stem = parts[0].replace("..", "_")[:190]
    if stem.endswith("."):
        stem = f"{stem.rstrip('.')}_"[:190]
    ext = parts[1].replace("..", "_") if len(parts) > 1 else ""
    if ext:
        return f"{stem}.{ext[:10]}"
    return stem if stem else "video"


# ── Subprocess ────────────────────────────────────────────────────────────────

def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    # The child runs in its own session, so killing the group also reaps
    # descendants (yt-dlp's ffmpeg/aria2c helpers) that proc.kill() would miss.
    # Windows has no process groups (os.killpg/SIGKILL), so it uses proc.kill().
    if hasattr(os, "killpg"):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.kill()
    except ProcessLookupError:
        pass


async def run_subprocess(
    cmd: list[str], timeout: int = SUBPROCESS_TIMEOUT, nice: bool = False,
) -> tuple[int, str]:
    if nice and PROCESS_NICE > 0:
        cmd = ["nice", "-n", str(PROCESS_NICE)] + cmd
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=ENV,
        start_new_session=True,
    )

    # The buffers live outside drain_and_wait so bytes read before a timeout
    # or cancellation survive for the caller's error classification. Callers
    # classify failures by markers like "HTTP Error 403" that can appear
    # early (mid-stream fragment 403 with exit 0 -> partial-download guard)
    # or at the very end (terminal diagnostic -> retry/fallback), so keep a
    # fixed head plus a rolling tail within MAX_SUBPROCESS_OUTPUT_BYTES; only
    # the middle of a verbose child's output is dropped. Because substring
    # checks against the excerpt cannot see a marker evicted with the middle
    # (and must not match across the head/tail seam), the 403 marker is also
    # tracked while streaming and re-appended if truncation dropped it.
    marker_403 = b"HTTP Error 403"
    head_cap = MAX_SUBPROCESS_OUTPUT_BYTES // 2
    tail_cap = MAX_SUBPROCESS_OUTPUT_BYTES - head_cap
    head = bytearray()
    tail = bytearray()
    state = {"truncated": False, "marker_seen": False, "carry": b""}

    async def drain_and_wait() -> None:
        while True:
            chunk = await proc.stdout.read(64 * 1024)
            if not chunk:
                break
            if not state["marker_seen"] and marker_403 in state["carry"] + chunk:
                state["marker_seen"] = True
            state["carry"] = chunk[-(len(marker_403) - 1):]
            if len(head) < head_cap:
                take = head_cap - len(head)
                head.extend(chunk[:take])
                chunk = chunk[take:]
            if chunk:
                tail.extend(chunk)
                if len(tail) > tail_cap:
                    state["truncated"] = True
                    del tail[:len(tail) - tail_cap]
        await proc.wait()

    def render_output() -> str:
        seam = b"\n[... output truncated ...]\n" if state["truncated"] else b""
        out = (bytes(head) + seam + bytes(tail)).decode(errors="replace")
        if state["marker_seen"] and "HTTP Error 403" not in out:
            out += "\n[HTTP Error 403 detected in truncated output]"
        return out

    try:
        try:
            await asyncio.wait_for(drain_and_wait(), timeout=timeout)
        except asyncio.TimeoutError:
            _kill_process_group(proc)
            try:
                await asyncio.wait_for(drain_and_wait(), timeout=5)
            except asyncio.TimeoutError:
                return 124, render_output() + "\n[ERROR] Subprocess timed out and did not exit cleanly."
            return 124, render_output() + "\n[ERROR] Subprocess timed out."
        return proc.returncode, render_output()
    except asyncio.CancelledError:
        # Shutdown-driven task cancellation must not orphan the child group.
        _kill_process_group(proc)
        raise


async def run_subprocess_timeout(cmd: list[str], timeout: int) -> tuple[int, str]:
    try:
        return await run_subprocess(cmd, timeout)
    except TypeError as e:
        if "positional argument" not in str(e) and "unexpected keyword" not in str(e):
            raise
        return await run_subprocess(cmd)


# ── Instagram helpers ────────────────────────────────────────────────────────

def _is_instagram_image_entry(entry: dict) -> bool:
    entries = entry.get("entries")
    if isinstance(entries, list):
        has_image_child = False
        for child in entries:
            if child is None:
                continue
            if not isinstance(child, dict) or not _is_instagram_image_entry(child):
                return False
            has_image_child = True
        return has_image_child

    if entry.get("duration") is not None:
        return False

    ext = str(entry.get("ext") or "").lower()
    if ext in INSTAGRAM_IMAGE_EXTENSIONS:
        return True

    media_url = str(entry.get("url") or "").lower()
    path = urlparse(media_url).path
    if any(path.endswith(f".{ext}") for ext in INSTAGRAM_IMAGE_EXTENSIONS):
        return True

    return False


def _instagram_entry_has_video(entry: dict) -> bool:
    entries = entry.get("entries")
    if isinstance(entries, list):
        return any(
            isinstance(child, dict) and _instagram_entry_has_video(child)
            for child in entries
        )

    if entry.get("duration") is not None:
        return True

    ext = str(entry.get("ext") or "").lower()
    if ext in INSTAGRAM_VIDEO_EXTENSIONS:
        return True

    formats = entry.get("formats")
    if isinstance(formats, list):
        for fmt in formats:
            if not isinstance(fmt, dict):
                continue
            vcodec = str(fmt.get("vcodec") or "").lower()
            if vcodec and vcodec != "none":
                return True
            format_ext = str(fmt.get("ext") or fmt.get("video_ext") or "").lower()
            if format_ext in INSTAGRAM_VIDEO_EXTENSIONS:
                return True
            format_url = str(fmt.get("url") or "").lower()
            format_path = urlparse(format_url).path
            if any(format_path.endswith(f".{ext}") for ext in INSTAGRAM_VIDEO_EXTENSIONS):
                return True

    media_url = str(entry.get("url") or "").lower()
    path = urlparse(media_url).path
    return any(path.endswith(f".{ext}") for ext in INSTAGRAM_VIDEO_EXTENSIONS)


def _instagram_video_playlist_index(metadata: dict) -> int | None:
    entries = metadata.get("entries")
    if not isinstance(entries, list):
        return None
    for index, entry in enumerate(entries, start=1):
        if isinstance(entry, dict) and _instagram_entry_has_video(entry):
            return index
    return None


def _is_supported_instagram_post_url(url: str) -> bool:
    if hostname_for(url) != "instagram.com":
        return False
    parts = [part for part in urlparse(url).path.split("/") if part]
    return len(parts) == 2 and parts[0] in {"p", "reel", "reels", "tv"} and bool(parts[1])


def _load_ytdlp_json(output: str) -> dict | None:
    # Merged stdout+stderr may hold log lines with stray "{" before the JSON,
    # and playlist URLs emit multiple objects; take the first valid dict.
    decoder = json.JSONDecoder()
    idx = output.find("{")
    while idx >= 0:
        try:
            obj, _end = decoder.raw_decode(output, idx)
        except ValueError:
            idx = output.find("{", idx + 1)
            continue
        if isinstance(obj, dict):
            return obj
        idx = output.find("{", idx + 1)
    return None


async def instagram_post_probe(url: str) -> tuple[bool, int | None, str | None]:
    """Returns (is_image_only, playlist_index, unavailable_reason)."""
    if not _is_supported_instagram_post_url(url):
        return False, None, None
    cache_key = canonical_url_for_key(url)
    cached = _cache_get(_instagram_probe_cache, cache_key)
    if cached is not None:
        log.info("[instagram-probe] Cache hit for %s", cache_key)
        return cached

    cmd = [
        *YTDLP_CMD,
        "--no-config",
        "--dump-single-json",
        "--ignore-no-formats",
        "--skip-download",
        "--extractor-retries",
        "0",
        "--user-agent",
        YT_DLP_UA,
    ]
    if COOKIES_EXIST:
        cmd.extend(["--cookies", COOKIES_FILE])
    cmd.append(url)

    _code, out = await run_subprocess_timeout(cmd, 60)

    metadata = _load_ytdlp_json(out)
    if metadata is None:
        out_lower = out.lower()
        if any(phrase.lower() in out_lower for phrase in INSTAGRAM_UNAVAILABLE_PHRASES):
            if await _instagram_mirror_is_embeddable(url):
                # Direct extraction is blocked (e.g. account action-blocked) but the
                # post still has media; let the download path use its mirror fallback.
                log.info("[instagram-probe] Probe blocked but mirror has media, deferring: %s", cache_key)
                result = (False, None, None)
                _cache_set(_instagram_probe_cache, cache_key, result, INSTAGRAM_PROBE_UNAVAIL_TTL)
                return result
            reason = (
                "This post is unavailable. The account may be banned, private, "
                "restricted, or the post may have been deleted or hidden."
            )
            log.info("[instagram-probe] Post unavailable: %s", cache_key)
            result = (False, None, reason)
            _cache_set(_instagram_probe_cache, cache_key, result, INSTAGRAM_PROBE_UNAVAIL_TTL)
            return result
        return False, None, None

    playlist_index = _instagram_video_playlist_index(metadata)
    if playlist_index is not None or _instagram_entry_has_video(metadata):
        result = (False, playlist_index, None)
        _cache_set(_instagram_probe_cache, cache_key, result, INSTAGRAM_PROBE_CACHE_TTL)
        return result

    if _is_instagram_image_entry(metadata):
        result = (True, None, None)
        _cache_set(_instagram_probe_cache, cache_key, result, INSTAGRAM_PROBE_CACHE_TTL)
        return result

    embeddable = await _instagram_mirror_is_embeddable(url)
    if embeddable:
        log.info("[instagram-probe] Mirror confirms embeddable image post: %s", cache_key)
        result = (True, None, None)
        _cache_set(_instagram_probe_cache, cache_key, result, INSTAGRAM_PROBE_CACHE_TTL)
        return result

    # Last resort: yt-dlp can return a carousel with empty formats on every entry
    # while the media-info API still serves the images. Mirrors being dead must
    # not turn that into a false "unavailable".
    gallery_urls = await fetch_instagram_gallery_image_urls(url)
    if len(gallery_urls) >= 2:
        log.info(
            "[instagram-probe] Media-info API confirms %d-image gallery: %s",
            len(gallery_urls),
            cache_key,
        )
        result = (True, None, None)
        _cache_set(_instagram_probe_cache, cache_key, result, INSTAGRAM_PROBE_CACHE_TTL)
        return result

    reason = (
        "This post is unavailable. The account may be banned, private, "
        "restricted, or the post may have been deleted or hidden."
    )
    log.info("[instagram-probe] Not embeddable, treating as unavailable: %s", cache_key)
    result = (False, None, reason)
    _cache_set(_instagram_probe_cache, cache_key, result, INSTAGRAM_PROBE_UNAVAIL_TTL)
    return result


def _og_meta_content(html: str, prop: str) -> str | None:
    match = re.search(
        r'<meta property="' + re.escape(prop) + r'" content="([^"]+)"', html
    )
    if not match:
        return None
    return html_unescape(match.group(1))


async def _instagram_mirror_media_from_host(url: str, host: str) -> tuple[str | None, str | None]:
    mirror_url = replace_hostname(url, host)
    try:
        session = _get_http_session()
        async with session.get(
            mirror_url,
            timeout=aiohttp.ClientTimeout(total=INSTAGRAM_MIRROR_PROBE_TIMEOUT),
            headers={"User-Agent": INSTAGRAM_MIRROR_DISCORD_UA},
            allow_redirects=True,
        ) as resp:
            if resp.status != 200:
                log.info("[instagram-mirror] HTTP %d from %s for %s", resp.status, host, url)
                return "error", None
            body = await read_capped_body(resp)
    except Exception as e:
        log.warning("[instagram-mirror] Probe failed (%s) via %s for %s", e, host, url)
        return "error", None
    html = body.decode("utf-8", "replace")
    video_url = _og_meta_content(html, "og:video")
    if video_url and video_url.startswith("https://"):
        return "video", video_url
    image_url = _og_meta_content(html, "og:image")
    if image_url and image_url.startswith("https://"):
        parsed = urlparse(image_url)
        params = [(k, v) for k, v in parse_qsl(parsed.query) if k != "thumbnail"]
        if len(params) != len(parse_qsl(parsed.query)):
            # The mirror intermittently omits og:video while og:image still
            # points at the video's thumbnail endpoint; dropping the thumbnail
            # param yields the video itself.
            return "inferred_video", urlunparse(parsed._replace(query=urlencode(params)))
        return "image", image_url
    log.info("[instagram-mirror] No media tags from %s for %s", host, url)
    return None, None


async def _instagram_mirror_media(url: str) -> tuple[str | None, str | None]:
    """Ask the embed-proxy mirrors, in order, what media a post has.

    Returns ("video", media_url) for explicit og:video, ("inferred_video", media_url)
    for a thumbnail-derived video, ("image", media_url), ("error", None) when no
    mirror could be reached, or (None, None) when the mirrors have no media.
    """
    cache_key = canonical_url_for_key(url)
    cached = _cache_get(_instagram_mirror_cache, cache_key)
    if cached is not None:
        return cached
    image_result = None
    no_media_hosts = []
    for host in INSTAGRAM_MIRROR_HOSTS:
        kind, media_url = await _instagram_mirror_media_from_host(url, host)
        if kind in ("video", "inferred_video"):
            if host != INSTAGRAM_MIRROR_HOSTS[0]:
                log.info("[instagram-mirror] %s served media for %s", host, url)
            _cache_set(_instagram_mirror_cache, cache_key, (kind, media_url), INSTAGRAM_MIRROR_CACHE_TTL)
            return kind, media_url
        if kind == "image" and image_result is None:
            # Keep asking the other hosts: one host's missing og:video must not
            # turn a video post into an image verdict.
            image_result = (kind, media_url)
        elif kind is None:
            no_media_hosts.append(host)
    if image_result is None and no_media_hosts:
        # A cold mirror may answer 200 before its metadata is ready. Only
        # recheck those hosts, once, before caching an unavailable verdict.
        await asyncio.sleep(INSTAGRAM_MIRROR_RECHECK_DELAY)
        for host in no_media_hosts:
            kind, media_url = await _instagram_mirror_media_from_host(url, host)
            if kind in ("video", "inferred_video"):
                _cache_set(_instagram_mirror_cache, cache_key, (kind, media_url), INSTAGRAM_MIRROR_CACHE_TTL)
                return kind, media_url
            if kind == "image" and image_result is None:
                image_result = (kind, media_url)
    if image_result is not None:
        _cache_set(_instagram_mirror_cache, cache_key, image_result, INSTAGRAM_MIRROR_CACHE_TTL)
        return image_result
    if no_media_hosts:
        _cache_set(_instagram_mirror_cache, cache_key, (None, None), INSTAGRAM_PROBE_UNAVAIL_TTL)
        return None, None
    return "error", None


async def _instagram_mirror_is_embeddable(url: str) -> bool:
    kind, _ = await _instagram_mirror_media(url)
    # Treat mirror outages leniently so transient failures do not mark
    # otherwise-fine posts as unavailable.
    return kind is not None


def _instagram_shortcode_from_url(url: str) -> str | None:
    parts = [part for part in urlparse(url).path.split("/") if part]
    if len(parts) == 2 and parts[0] in ("p", "reel", "reels", "tv") and parts[1]:
        return parts[1]
    return None


def _instagram_shortcode_to_pk(shortcode: str) -> int | None:
    # Media pk is the base64url decode of the first 11 shortcode characters.
    pk = 0
    for ch in shortcode[:11]:
        index = INSTAGRAM_SHORTCODE_ALPHABET.find(ch)
        if index < 0:
            return None
        pk = pk * 64 + index
    return pk or None


async def fetch_instagram_gallery_image_urls(url: str) -> list[str]:
    """Returns direct CDN URLs for each image of a carousel post, or [] if not a gallery."""
    shortcode = _instagram_shortcode_from_url(url)
    pk = _instagram_shortcode_to_pk(shortcode) if shortcode else None
    if pk is None:
        return []
    headers = {
        "User-Agent": YT_DLP_UA,
        "X-IG-App-ID": INSTAGRAM_APP_ID,
        "Accept": "application/json",
    }
    cookie_header = instagram_cookie_header()
    if cookie_header:
        headers["Cookie"] = cookie_header
    api_url = f"https://www.instagram.com/api/v1/media/{pk}/info/"
    try:
        session = _get_http_session()
        async with session.get(
            api_url,
            timeout=aiohttp.ClientTimeout(total=INSTAGRAM_GALLERY_TIMEOUT),
            headers=headers,
            allow_redirects=False,  # logged-out sessions 302 to the login page
        ) as resp:
            if resp.status != 200:
                log.info("[instagram-gallery] API returned %d for %s", resp.status, url)
                return []
            data = await resp.json(content_type=None)
    except Exception as e:
        log.warning("[instagram-gallery] API request failed (%s) for %s", e, url)
        return []
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        return []
    carousel = items[0].get("carousel_media")
    if not isinstance(carousel, list) or len(carousel) < 2:
        return []
    urls: list[str] = []
    for item in carousel[:INSTAGRAM_GALLERY_MAX_IMAGES]:
        # media_type 1 = image; skip any video items in mixed carousels.
        if not isinstance(item, dict) or item.get("media_type") != 1:
            continue
        candidates = (item.get("image_versions2") or {}).get("candidates")
        if isinstance(candidates, list) and candidates and isinstance(candidates[0], dict):
            image_url = candidates[0].get("url")
            if image_url:
                urls.append(str(image_url))
    return urls if len(urls) >= 2 else []


async def _send_image_gallery_files(
    send,
    guild: discord.Guild | None,
    image_urls: list[str],
    *,
    headers: dict[str, str],
    log_prefix: str,
    content: str | None = None,
) -> "list[discord.Message] | None":
    """Download images and upload them as Discord attachments in chunks of 10.

    `send` is any coroutine with a channel.send-compatible signature that
    returns the sent message (channel.send or interaction.followup.send).
    Returns all sent messages, or None if any download or send failed
    (partially sent messages are deleted).
    """
    limit_bytes = int(get_target_mb(guild) * 1024 * 1024)
    files: list[tuple[str, bytes]] = []
    session = _get_http_session()
    for index, image_url in enumerate(image_urls, start=1):
        try:
            async with session.get(
                image_url,
                timeout=aiohttp.ClientTimeout(total=GALLERY_IMAGE_TIMEOUT),
                headers=headers,
            ) as resp:
                if resp.status != 200:
                    log.warning("%s Image %d returned %d", log_prefix, index, resp.status)
                    return None
                content_type = (resp.content_type or "").lower()
                if not content_type.startswith("image/"):
                    log.warning("%s Image %d unexpected Content-Type: %s", log_prefix, index, content_type)
                    return None
                data = await read_limited_response(resp, limit_bytes)
        except Exception as e:
            log.warning("%s Image %d download failed (%s)", log_prefix, index, e)
            return None
        ext = "jpg"
        path = urlparse(image_url).path.lower()
        for known in GALLERY_FILE_EXTENSIONS:
            if path.endswith(f".{known}"):
                ext = known
                break
        files.append((f"{index:02d}.{ext}", data))

    sent_messages: list[discord.Message] = []
    try:
        for start in range(0, len(files), 10):
            chunk = [
                discord.File(io.BytesIO(data), filename=name)
                for name, data in files[start:start + 10]
            ]
            sent_messages.append(
                await send(
                    content=content if start == 0 else None,
                    files=chunk,
                    allowed_mentions=discord.AllowedMentions(users=False, everyone=False, roles=False),
                )
            )
    except discord.HTTPException as e:
        log.warning("%s Failed to send gallery: %s", log_prefix, e)
        for sent in sent_messages:
            try:
                await sent.delete()
            except discord.HTTPException:
                pass
        return None
    log.info("%s Posted %d images.", log_prefix, len(files))
    return sent_messages if sent_messages else None


async def send_instagram_gallery(
    message: discord.Message, url: str, content: str | None = None, on_sent=None
) -> bool:
    image_urls = await fetch_instagram_gallery_image_urls(url)
    if not image_urls:
        return False
    sent = await _send_image_gallery_files(
        message.channel.send,
        message.guild,
        image_urls,
        headers={"User-Agent": YT_DLP_UA},
        log_prefix=f"[instagram-gallery] {url} -",
        content=content,
    )
    if sent and on_sent is not None:
        for sent_message in sent:
            await on_sent(sent_message)
    return bool(sent)


async def download_instagram_via_mirror(url: str, tmp: str) -> tuple[str | None, str | None]:
    """Fetch post media via the embed-proxy mirrors when direct extraction fails.

    Returns ("video", filepath) when a video was saved into tmp, ("image", None)
    when the post resolves to image media, or ("link", None) when the mirror
    supplied explicit og:video but its media file could not be saved. Returns
    (None, None) for other failures, including failed thumbnail-derived video.
    """
    kind, media_url = await _instagram_mirror_media(url)
    if kind == "image":
        return "image", None
    if kind not in ("video", "inferred_video") or not media_url:
        return None, None
    failure_kind = "link" if kind == "video" else None
    parts = [p for p in urlparse(url).path.split("/") if p]
    shortcode = _sanitize_filename(parts[-1]) if parts else "video"
    filepath = str(Path(tmp) / f"instagram_{shortcode}.mp4")
    try:
        session = _get_http_session()
        async with session.get(
            media_url,
            timeout=aiohttp.ClientTimeout(total=180, connect=15),
            headers={"User-Agent": INSTAGRAM_MIRROR_DISCORD_UA},
            allow_redirects=True,
        ) as resp:
            content_type = (resp.content_type or "").lower()
            if resp.status != 200:
                log.info("[instagram-mirror-fallback] HTTP %d for %s", resp.status, url)
                return failure_kind, None
            # vxinstagram serves mp4 as application/octet-stream; only reject
            # clearly non-media responses like HTML error/ad pages.
            if "video" not in content_type and content_type not in ("application/octet-stream", "binary/octet-stream"):
                log.info("[instagram-mirror-fallback] Non-video response (%s) for %s", content_type, url)
                return failure_kind, None
            max_bytes = MAX_FILESIZE_MB * 1024 * 1024
            size = 0
            with open(filepath, "wb") as f:
                async for chunk in resp.content.iter_chunked(1024 * 64):
                    size += len(chunk)
                    if size > max_bytes:
                        log.info("[instagram-mirror-fallback] Video exceeded %dMB cap for %s", MAX_FILESIZE_MB, url)
                        return failure_kind, None
                    f.write(chunk)
        if size == 0:
            return failure_kind, None
        log.info("[instagram-mirror-fallback] Downloaded %.1f MB for %s", size / (1024 * 1024), url)
        return "video", filepath
    except Exception as e:
        log.warning("[instagram-mirror-fallback] Download failed (%s) for %s", e, url)
        return failure_kind, None


async def instagram_is_image_post(url: str) -> bool:
    image_only, _, _ = await instagram_post_probe(url)
    return image_only


# ── Threads helpers ──────────────────────────────────────────────────────────

def _threads_shortcode_from_url(url: str) -> str | None:
    """Extract the post shortcode from a Threads URL (/@user/post/CODE or /t/CODE)."""
    parts = [part for part in urlparse(url).path.split("/") if part]
    for index, part in enumerate(parts):
        if part == "post" and index + 1 < len(parts):
            return parts[index + 1]
    if len(parts) == 2 and parts[0] == "t":
        return parts[1]
    return None


def _threads_video_url_from_info(data: object) -> str | None:
    """Return the first video CDN URL from a Threads media-info response, or None."""
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        return None
    media = items[0]
    candidates = [media]
    carousel = media.get("carousel_media")
    if isinstance(carousel, list):
        candidates.extend(item for item in carousel if isinstance(item, dict))
    for item in candidates:
        versions = item.get("video_versions")
        if isinstance(versions, list) and versions and isinstance(versions[0], dict):
            video_url = versions[0].get("url")
            if video_url:
                return str(video_url)
    return None


async def download_threads_video(url: str, tmp: str) -> str | None:
    """Download a Threads post's video via the Threads media-info API.

    Threads has no yt-dlp extractor, so the post's media pk is resolved from its
    shortcode and looked up through the Barcelona media-info endpoint (same media
    backend as Instagram). Returns the saved mp4 path, or None when the post has
    no downloadable video or the lookup fails.
    """
    shortcode = _threads_shortcode_from_url(url)
    pk = _instagram_shortcode_to_pk(shortcode) if shortcode else None
    if pk is None:
        log.info("[threads] Could not parse post id from %s", url)
        return None
    headers = {
        "User-Agent": YT_DLP_UA,
        "X-IG-App-ID": THREADS_APP_ID,
        "Accept": "application/json",
    }
    cookie_header = instagram_cookie_header()
    if cookie_header:
        headers["Cookie"] = cookie_header
    api_url = f"https://www.threads.net/api/v1/media/{pk}/info/"
    try:
        session = _get_http_session()
        async with session.get(
            api_url,
            timeout=aiohttp.ClientTimeout(total=INSTAGRAM_GALLERY_TIMEOUT),
            headers=headers,
        ) as resp:
            if resp.status != 200:
                log.info("[threads] media info API returned %d for %s", resp.status, url)
                return None
            data = await resp.json(content_type=None)
    except Exception as e:
        log.warning("[threads] media info request failed (%s) for %s", e, url)
        return None
    media_url = _threads_video_url_from_info(data)
    if not media_url:
        log.info("[threads] No video in post %s", url)
        return None
    filepath = str(Path(tmp) / f"threads_{_sanitize_filename(shortcode)}.mp4")
    try:
        session = _get_http_session()
        async with session.get(
            media_url,
            timeout=aiohttp.ClientTimeout(total=180, connect=15),
            headers={"User-Agent": YT_DLP_UA},
            allow_redirects=True,
        ) as resp:
            content_type = (resp.content_type or "").lower()
            if resp.status != 200:
                log.info("[threads] Video CDN returned %d for %s", resp.status, url)
                return None
            if "video" not in content_type and content_type not in ("application/octet-stream", "binary/octet-stream"):
                log.info("[threads] Non-video response (%s) for %s", content_type, url)
                return None
            max_bytes = MAX_FILESIZE_MB * 1024 * 1024
            size = 0
            with open(filepath, "wb") as f:
                async for chunk in resp.content.iter_chunked(1024 * 64):
                    size += len(chunk)
                    if size > max_bytes:
                        log.info("[threads] Video exceeded %dMB cap for %s", MAX_FILESIZE_MB, url)
                        return None
                    f.write(chunk)
        if size == 0:
            return None
        log.info("[threads] Downloaded %.1f MB for %s", size / (1024 * 1024), url)
        return filepath
    except Exception as e:
        log.warning("[threads] Download failed (%s) for %s", e, url)
        return None


# ── Twitter/X helpers ────────────────────────────────────────────────────────

_TWITTER_STATUS_RE = re.compile(r"(?:twitter\.com|x\.com)/[^/]+/status/(\d+)")


async def twitter_has_video(url: str) -> bool:
    m = _TWITTER_STATUS_RE.search(url)
    if not m:
        return True
    tweet_id = m.group(1)
    cached = _cache_get(_twitter_probe_cache, tweet_id)
    if cached is not None:
        log.info("[twitter-probe] Cache hit for %s", tweet_id)
        return cached
    try:
        session = _get_http_session()
        api_url = f"https://api.fxtwitter.com/status/{tweet_id}"
        async with session.get(
            api_url,
            timeout=aiohttp.ClientTimeout(total=FXTWITTER_API_TIMEOUT),
        ) as resp:
            if resp.status != 200:
                log.warning("[twitter-probe] fxtwitter API returned %d for %s", resp.status, tweet_id)
                _cache_set(_twitter_probe_cache, tweet_id, True, PROBE_FAILURE_CACHE_TTL)
                return True
            body = await read_limited_response(resp, MAX_HTTP_RESPONSE_BYTES)
            data = json.loads(body.decode(errors="replace"))
        tweet = data.get("tweet")
        if not tweet:
            _cache_set(_twitter_probe_cache, tweet_id, True, PROBE_FAILURE_CACHE_TTL)
            return True
        media = tweet.get("media") or {}
        quote_media = (tweet.get("quote") or {}).get("media") or {}
        has_vid = bool(media.get("videos")) or bool(quote_media.get("videos"))
        log.info("[twitter-probe] tweet %s has_video=%s", tweet_id, has_vid)
        _cache_set(_twitter_probe_cache, tweet_id, has_vid, TWITTER_PROBE_CACHE_TTL)
        return has_vid
    except Exception as e:
        log.warning("[twitter-probe] Probe failed (%s) — letting yt-dlp try anyway.", e)
        _cache_set(_twitter_probe_cache, tweet_id, True, PROBE_FAILURE_CACHE_TTL)
        return True


# ── Reddit helpers ────────────────────────────────────────────────────────────

async def _reddit_shortlink_location(url: str) -> str | None:
    """
    Resolve a Reddit /s/ shortlink by sending a GET request and reading the
    Location header from the first redirect response — without following it
    or downloading any body.

    Reddit 403s HEAD requests from server IPs, but responds to GET with a
    3xx redirect before any auth check kicks in. We disable redirect-following
    so we capture that first Location header and release the connection
    immediately.
    """
    headers = {
        "User-Agent": REDDIT_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.5",
    }
    # Force https://www.reddit.com so the single non-followed redirect lands on
    # /comments/ rather than Reddit's scheme/host canonicalization hop.
    parsed = urlparse(url)
    target = urlunparse(("https", "www.reddit.com", parsed.path, parsed.params, parsed.query, ""))
    try:
        session = _get_http_session()
        async with session.get(
            target,
            headers=headers,
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=8),
        ) as resp:
            if resp.status in (301, 302, 303, 307, 308):
                location = resp.headers.get("Location", "")
                if location and "/comments/" in location:
                    if location.startswith("/"):
                        location = f"https://www.reddit.com{location}"
                    return location
            log.warning(
                "[reddit-short] GET returned %d — no usable Location header.",
                resp.status,
            )
    except Exception as e:
        log.warning("[reddit-short] GET request failed: %s", e)
    return None


def reddit_api_url(url: str) -> str:
    parsed = urlparse(url.rstrip("/").split("?")[0])
    path = parsed.path.rstrip("/") + "/.json"
    return urlunparse(("https", "www.reddit.com", path, "", "limit=1", ""))


def is_reddit_share_url(url: str) -> bool:
    """True only for Reddit URLs whose path starts with a /r/.../s/... route."""
    if re.search(r"[\x00-\x20\x7f]", url):
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return (
        parsed.scheme in ("http", "https")
        and re.fullmatch(r"(?:[a-z0-9-]+\.)*reddit\.com", parsed.netloc, re.I | re.A) is not None
        and re.match(r"/r/[^/]+/s/[^/?#]+", parsed.path) is not None
    )


async def resolve_reddit_shortlink(url: str) -> str:
    """Resolve a Reddit /s/ share shortlink to the real /comments/ URL."""
    if not is_reddit_share_url(url):
        return url

    cached = _cache_get(_reddit_shortlink_cache, url)
    if cached is not None:
        log.info("[reddit-short] Cache hit for %s", url)
        return cached

    log.info("[reddit-short] Resolving shortlink: %s", url)
    resolved = await _reddit_shortlink_location(url)
    if resolved:
        log.info("[reddit-short] Resolved to: %s", resolved)
        _cache_set(_reddit_shortlink_cache, url, resolved, SHORTLINK_CACHE_TTL)
        await _persist_cache_entry_async(url, resolved, "shortlink", SHORTLINK_CACHE_TTL)
        return resolved

    log.warning("[reddit-short] Could not resolve %s — passing to yt-dlp as-is.", url)
    return url


async def reddit_has_video(url: str) -> bool:
    if not REDDIT_POST_RE.search(url):
        return True
    api_url = reddit_api_url(url)
    cached = _cache_get(_reddit_has_video_cache, api_url)
    if cached is not None:
        log.info("[reddit-check] Cache hit for %s", api_url)
        return cached
    try:
        status, data = await _reddit_api_get_json(api_url, REDDIT_PRECHECK_TIMEOUT)
        if data is None:
            log.warning("[reddit-check] Pre-check got HTTP %s - letting yt-dlp try anyway.", status)
            return True
        post = data[0]["data"]["children"][0]["data"]
        _cache_set(
            _reddit_gallery_cache,
            api_url,
            tuple(reddit_gallery_image_urls_from_post(post)),
            HAS_VIDEO_CACHE_TTL,
        )
        if post.get("is_video"):
            _cache_set(_reddit_has_video_cache, api_url, True, HAS_VIDEO_CACHE_TTL)
            await _persist_cache_entry_async(api_url, True, "has_video", HAS_VIDEO_CACHE_TTL)
            return True
        post_url = post.get("url", "")
        if host_matches(hostname_for(post_url), VIDEO_DOMAINS):
            _cache_set(_reddit_has_video_cache, api_url, True, HAS_VIDEO_CACHE_TTL)
            await _persist_cache_entry_async(api_url, True, "has_video", HAS_VIDEO_CACHE_TTL)
            return True
        if post.get("media") or post.get("secure_media"):
            _cache_set(_reddit_has_video_cache, api_url, True, HAS_VIDEO_CACHE_TTL)
            await _persist_cache_entry_async(api_url, True, "has_video", HAS_VIDEO_CACHE_TTL)
            return True
        log.info("[reddit-check] No video in post (url=%s)", post_url)
        _cache_set(_reddit_has_video_cache, api_url, False, HAS_VIDEO_CACHE_TTL)
        await _persist_cache_entry_async(api_url, False, "has_video", HAS_VIDEO_CACHE_TTL)
        return False
    except Exception as e:
        log.warning("[reddit-check] Pre-check failed (%s) — letting yt-dlp try anyway.", e)
        return True


async def resolve_arazu(url: str) -> str:
    if not host_matches(hostname_for(url), {"arazu.io"}):
        return url
    try:
        log.info("[arazu] Resolving: %s", url)
        session = _get_http_session()
        async with session.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; CoveBot/1.0)"},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            body = await read_capped_body(resp)
            html = body.decode(errors="replace")
        match = REDDIT_RE.search(html)
        if match:
            reddit_url = match.group(1).replace("old.reddit.com", "www.reddit.com")
            log.info("[arazu] Resolved to: %s", reddit_url)
            _remember_arazu_fallback(reddit_url, url)
            return reddit_url
        log.warning("[arazu] Could not find Reddit link in page.")
    except Exception as e:
        log.warning("[arazu] Fetch error: %s", e)
    return url


# ── ffmpeg helpers ────────────────────────────────────────────────────────────

async def get_duration(filepath: str) -> float | None:
    cmd = ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", filepath]
    code, out = await run_subprocess(cmd)
    if code != 0:
        return None
    try:
        return float(json.loads(out)["format"]["duration"])
    except Exception:
        return None


async def get_media_info(filepath: str) -> dict | None:
    cmd = ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", filepath]
    code, out = await run_subprocess(cmd)
    if code != 0:
        return None
    try:
        return json.loads(out)
    except Exception:
        return None


def duration_from_media_info(info: dict | None) -> float | None:
    if not info:
        return None
    try:
        duration = float(info.get("format", {}).get("duration"))
    except (TypeError, ValueError):
        return None
    return duration if duration > 0 else None


def discord_mp4_compatibility(info: dict | None, filepath: str) -> tuple[bool, str]:
    if not info:
        return False, "ffprobe=unreadable"

    fmt = info.get("format") if isinstance(info, dict) else {}
    format_name = str(fmt.get("format_name") or "")
    streams = info.get("streams") if isinstance(info, dict) else []
    if not isinstance(streams, list):
        streams = []

    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    video = video_streams[0] if video_streams else {}
    audio = audio_streams[0] if audio_streams else {}

    video_codec = str(video.get("codec_name") or "none")
    pix_fmt = str(video.get("pix_fmt") or "unknown")
    audio_codec = str(audio.get("codec_name") or "none")
    ext = Path(filepath).suffix.lower()
    summary = f"container={format_name} ext={ext} video={video_codec}/{pix_fmt} audio={audio_codec}"

    compatible = (
        ext == ".mp4"
        and "mp4" in format_name
        and video_codec == "h264"
        and pix_fmt == "yuv420p"
        and (not audio_streams or audio_codec == "aac")
    )
    return compatible, summary


async def remux_streamable_mp4(src: str, dest: str) -> tuple[bool, str]:
    cmd = [
        "ffmpeg", "-y",
        "-i", src,
        "-map", "0:v:0",
        "-map", "0:a?",
        "-c", "copy",
        "-sn", "-dn",
        "-movflags", "+faststart",
        "-f", "mp4",
        dest,
    ]
    code, out = await run_subprocess(cmd, timeout=FFMPEG_TIMEOUT)
    if code != 0:
        return False, out
    return True, ""


def ffmpeg_video_args(use_nvenc: bool, use_hevc: bool = False) -> list[str]:
    if use_nvenc:
        return ["-c:v", "h264_nvenc", "-preset", "p2"]
    if use_hevc:
        log.warning("[ffmpeg] HEVC requested but Discord upload output is forced to H.264.")
    return ["-c:v", "libx264", "-preset", "veryfast"]


async def compress_to_target(
    src: str, dest: str, target_mb: float, duration: float | None = None,
) -> tuple[bool, str]:
    if duration is None:
        duration = await get_duration(src)
    if not duration or duration <= 0:
        return False, "Could not read video duration."

    audio_kbps = 96 if duration < 30 else AUDIO_KBPS
    target_kbits = target_mb * 8 * 1024 * 0.90
    audio_kbits  = audio_kbps * duration
    video_kbps   = max(250, int((target_kbits - audio_kbits) / duration))
    target_size  = int(target_mb * 1024 * 1024)

    source_mb = os.path.getsize(src) / (1024 * 1024)
    overshoot = source_mb / target_mb
    if overshoot > 4:
        initial_scale = max(0.5, target_mb / source_mb * 1.1)
    elif overshoot > 2.5:
        initial_scale = 0.76
    elif overshoot > 1.5:
        initial_scale = 0.88
    else:
        initial_scale = 1.0

    log.info(
        "[ffmpeg] Target=%sMB Duration=%.1fs Video=%sk Audio=%sk Scale=%.2f",
        target_mb, duration, video_kbps, audio_kbps, initial_scale,
    )

    def build_cmd(use_nvenc: bool, bitrate_kbps: int, use_hevc: bool = False, scale_height: int | None = None) -> list[str]:
        cmd = ["ffmpeg", "-y"]
        if use_nvenc and USE_HWACCEL:
            cmd += ["-hwaccel", "cuda"]
        cmd += ["-i", src]
        cmd += ffmpeg_video_args(use_nvenc, use_hevc)
        vf_parts = []
        if scale_height is not None:
            vf_parts.append(f"scale=-2:{scale_height}")
        vf_parts.append("format=yuv420p")
        cmd += [
            "-map", "0:v:0",
            "-map", "0:a?",
            "-vf", ",".join(vf_parts),
            "-profile:v", "high",
            "-tag:v", "avc1",
            "-b:v", f"{bitrate_kbps}k",
            "-maxrate", f"{int(bitrate_kbps * 1.15)}k",
            "-bufsize", f"{int(bitrate_kbps * 2)}k",
            "-c:a", "aac",
            "-b:a", f"{audio_kbps}k",
            "-sn", "-dn",
            "-movflags", "+faststart",
            "-f", "mp4",
            dest,
        ]
        return cmd

    async with ENCODE_SEMAPHORE:
        encoder_attempts: list[tuple[bool, bool]] = []
        if USE_NVENC:
            if USE_HEVC:
                log.warning("[ffmpeg] USE_HEVC is ignored for Discord uploads; using H.264.")
            encoder_attempts.append((True, False))
        encoder_attempts.append((False, False))

        encoder_used = "libx264"
        last_error = ""
        for use_nvenc, use_hevc in encoder_attempts:
            if use_hevc:
                encoder_used = "hevc_nvenc" if use_nvenc else "libx265"
            else:
                encoder_used = "h264_nvenc" if use_nvenc else "libx264"

            base_scales = [1.0, 0.88, 0.76]
            scales = [s for s in base_scales if s <= initial_scale + 0.01]
            if not scales:
                scales = [initial_scale]
            scales[0] = min(scales[0], initial_scale)

            for scale in scales:
                attempt_kbps = max(250, int(video_kbps * scale))
                code, out = await run_subprocess(
                    build_cmd(use_nvenc, attempt_kbps, use_hevc),
                    timeout=FFMPEG_TIMEOUT,
                    nice=True,
                )
                if code != 0:
                    last_error = out
                    break

                final_size = os.path.getsize(dest)
                final_mb = final_size / (1024 * 1024)
                log.info(
                    "[ffmpeg] Encoder=%s Video=%sk Output=%.2f MB",
                    encoder_used, attempt_kbps, final_mb,
                )

                if final_size <= target_size:
                    return True, f"{final_mb:.2f} MB"

                last_error = (
                    f"Compressed file ({final_mb:.2f} MB) still exceeds "
                    f"the {target_mb} MB limit."
                )
                log.warning(
                    "[ffmpeg] Overshot target with %s at %sk: %.2f MB > %.2f MB",
                    encoder_used, attempt_kbps, final_mb, target_mb,
                )

            if use_nvenc:
                log.warning("[ffmpeg] NVENC failed or overshot; retrying with software encoder.")
                continue

            if code != 0:
                log.error("[ffmpeg ERROR]\n%s", last_error)
                break

        if last_error and "still exceeds" in last_error:
            for res_height in (720, 480):
                res_kbps = max(250, int(video_kbps * 0.76))
                log.info("[ffmpeg] Trying resolution reduction to %dp at %sk", res_height, res_kbps)
                use_nvenc_res = USE_NVENC
                code, out = await run_subprocess(
                    build_cmd(use_nvenc_res, res_kbps, scale_height=res_height),
                    timeout=FFMPEG_TIMEOUT,
                    nice=True,
                )
                if code != 0:
                    if not use_nvenc_res:
                        last_error = out
                        break
                    code, out = await run_subprocess(
                        build_cmd(False, res_kbps, scale_height=res_height),
                        timeout=FFMPEG_TIMEOUT,
                        nice=True,
                    )
                    if code != 0:
                        last_error = out
                        break

                final_size = os.path.getsize(dest)
                final_mb = final_size / (1024 * 1024)
                log.info("[ffmpeg] Resolution=%dp Video=%sk Output=%.2f MB", res_height, res_kbps, final_mb)
                if final_size <= target_size:
                    return True, f"{final_mb:.2f} MB"

                last_error = (
                    f"Compressed file ({final_mb:.2f} MB) still exceeds "
                    f"the {target_mb} MB limit."
                )

        if last_error:
            return False, last_error

        return False, "ffmpeg did not produce an output file."


async def convert_to_gif(
    src: str, dest: str, target_mb: float, max_duration: float = GIF_MAX_DURATION,
) -> tuple[bool, str]:
    duration = await get_duration(src)
    if not duration or duration <= 0:
        return False, "Could not read video duration."

    clip_duration = min(duration, max_duration)
    if target_mb < 15:
        clip_duration = min(clip_duration, 6.0)
    elif target_mb < 30:
        clip_duration = min(clip_duration, 8.0)

    target_size = int(target_mb * 1024 * 1024)
    palette_path = dest + ".palette.png"

    quality_levels = [
        (480, 15),
        (380, 12),
        (320, 10),
        (240, 8),
        (180, 6),
    ]
    if target_mb < 15:
        quality_levels = quality_levels[2:]
    elif target_mb < 30:
        quality_levels = quality_levels[1:]

    final_mb = 0.0
    try:
        async with GIF_SEMAPHORE:
            for width, fps in quality_levels:
                vf = f"fps={fps},scale={width}:-1:flags=lanczos"

                code, out = await run_subprocess([
                    "ffmpeg", "-y", "-t", str(clip_duration), "-i", src,
                    "-vf", f"{vf},palettegen=stats_mode=diff",
                    palette_path,
                ], timeout=FFMPEG_TIMEOUT, nice=True)
                if code != 0:
                    return False, out

                code, out = await run_subprocess([
                    "ffmpeg", "-y", "-t", str(clip_duration), "-i", src,
                    "-i", palette_path,
                    "-filter_complex",
                    f"[0:v] {vf} [x]; [x][1:v] paletteuse=dither=bayer:bayer_scale=5",
                    dest,
                ], timeout=FFMPEG_TIMEOUT, nice=True)
                if code != 0:
                    return False, out

                final_size = os.path.getsize(dest)
                final_mb = final_size / (1024 * 1024)
                log.info("[gif] %dp %dfps %.1fs → %.2f MB", width, fps, clip_duration, final_mb)

                if final_size <= target_size:
                    return True, f"{final_mb:.2f} MB ({clip_duration:.0f}s)"

                log.warning("[gif] Too large at %dp %dfps (%.2fMB), trying lower quality", width, fps, final_mb)
    finally:
        try:
            os.remove(palette_path)
        except OSError:
            pass
    return False, f"GIF too large even at lowest quality ({final_mb:.2f}MB > {target_mb}MB)."


# ── Download pipeline ─────────────────────────────────────────────────────────

async def download_and_compress(
    url: str,
    guild: discord.Guild | None,
    youtube_quality: str | None = None,
    target_mb: float | None = None,
) -> tuple:
    _log = []
    timer = PipelineTimer("video")
    target_mb = get_target_mb(guild) if target_mb is None else target_mb
    target_size = int(target_mb * 1024 * 1024)

    _log.append(f"[INFO] Boost tier: {guild.premium_tier if guild else 0} — limit: {target_mb}MB")

    url = resolve_fixup_url(url)
    url = await resolve_arazu(url)
    url = await resolve_reddit_shortlink(url)
    _log.append(f"[INFO] URL: {url}")
    timer.mark("resolve")

    is_reddit  = host_matches(hostname_for(url), {"reddit.com", "redd.it"})
    is_twitter = host_matches(hostname_for(url), TWITTER_DOMAINS)
    is_youtube = host_matches(hostname_for(url), {"youtube.com", "youtu.be"})
    is_instagram = host_matches(hostname_for(url), {"instagram.com"})
    is_threads = host_matches(hostname_for(url), THREADS_DOMAINS)
    is_reddit_short = REDDIT_SHORT_RE.search(url) is not None
    instagram_playlist_item = None

    if is_instagram:
        instagram_image_only, instagram_playlist_item, instagram_unavailable = await instagram_post_probe(url)
        timer.mark("instagram_probe")
        if instagram_unavailable:
            log.info("[cove] Instagram post unavailable: %s", url)
            _log.append(f"[ERROR] {instagram_unavailable}")
            return None, "\n".join(_log)
        if instagram_image_only:
            log.info("[cove] Instagram image/text post detected, sending mirror rewrite.")
            _log.append(INSTAGRAM_IMAGE_MARKER)
            _log.append("[NOVIDEO]")
            return None, "\n".join(_log)

    if is_reddit:
        if is_reddit_short:
            vx_url = replace_hostname(url, "vxreddit.com")
            log.info("[cove] Reddit shortlink unresolved, sending vxreddit rewrite: %s", vx_url)
            _log.append(REDDIT_VXREDDIT_MARKER)
            _log.append(vx_url)
            _log.append("[NOVIDEO]")
            return None, "\n".join(_log)
        has_video = await reddit_has_video(url)
        timer.mark("reddit_probe")
        if not has_video:
            gallery_urls = await reddit_gallery_image_urls(url)
            if gallery_urls:
                log.info("[cove] Reddit gallery post detected (%d images): %s", len(gallery_urls), url)
                _log.append(REDDIT_GALLERY_MARKER)
                _log.append(" ".join(gallery_urls))
                _log.append("[NOVIDEO]")
                return None, "\n".join(_log)
            vx_url = replace_hostname(url, "vxreddit.com")
            log.info("[cove] Reddit non-video post detected, sending vxreddit rewrite: %s", vx_url)
            _log.append(REDDIT_VXREDDIT_MARKER)
            _log.append(vx_url)
            _log.append("[NOVIDEO]")
            return None, "\n".join(_log)

    if is_twitter:
        has_vid = await twitter_has_video(url)
        timer.mark("twitter_probe")
        if not has_vid:
            log.info("[cove] Twitter image-only post detected, skipping (native embed).")
            _log.append("[NOVIDEO]")
            return None, "\n".join(_log)

    tmp = _make_job_tmpdir()
    output_template = str(Path(tmp) / YTDLP_OUTPUT_NAME)

    if FAST_SOURCE_MODE:
        log.info("[cove] Fast source mode enabled; applying site-specific fast selectors.")

    if is_threads:
        # Threads has no yt-dlp extractor; fetch the video via its media-info API.
        _log.append("[INFO] Downloading via Threads API...")
        threads_path = await download_threads_video(url, tmp)
        timer.mark("threads_download")
        if threads_path is None:
            log.info("[cove] Threads post has no downloadable video — ignoring silently.")
            shutil.rmtree(tmp, ignore_errors=True)
            _log.append("[NOVIDEO]")
            return None, "\n".join(_log)
        code, out = 0, ""
    else:
        if is_reddit:
            fmt = FORMAT_REDDIT_FAST if FAST_SOURCE_MODE else FORMAT_REDDIT
        else:
            fmt = FORMAT_DEFAULT
            yt_fmt = youtube_quality_format(url, youtube_quality)
            if yt_fmt is not None:
                chosen_quality = youtube_quality or get_youtube_quality()
                fitted_quality = await _probe_youtube_quality(url, chosen_quality, target_size)
                fmt = YOUTUBE_QUALITY_FORMATS[fitted_quality]
                if fitted_quality != chosen_quality:
                    _log.append(
                        f"[INFO] Pre-emptive quality: {chosen_quality}p estimated too large, using {fitted_quality}p"
                    )
                if youtube_quality is not None:
                    _log.append(f"[INFO] YouTube resolution override: {fitted_quality}p")

        cmd = [*YTDLP_CMD, "--no-config", "--user-agent", YT_DLP_UA]

        cmd += [
            "-f", fmt,
            "--merge-output-format", "mp4",
            "-N", str(YT_DLP_FRAGMENTS),
            "--no-part",
            "--trim-filenames", "150",
            "--extractor-retries", "3" if is_youtube else "0",
            "--max-filesize", f"{MAX_FILESIZE_MB}M",
            "--match-filter", "!duration",
            "--match-filter", f"duration <= {MAX_DURATION_SECONDS}",
            "-o", output_template,
        ]

        if is_instagram and instagram_playlist_item is not None:
            cmd += ["--playlist-items", str(instagram_playlist_item)]
        else:
            cmd.append("--no-playlist")

        if should_use_aria2c(url):
            cmd += ["--downloader", "aria2c", "--downloader-args", "aria2c:-x16 -s16 -k1M"]
        elif is_reddit:
            cmd += ["--http-chunk-size", "10M"]

        if COOKIES_EXIST:
            cmd.extend(["--cookies", COOKIES_FILE])
            _log.append("[INFO] Using cookies.")
        else:
            _log.append("[WARN] No cookies.txt — some sites may fail.")

        cmd.extend(youtube_cookie_player_args(url))

        if is_reddit:
            cmd.extend(reddit_impersonation_args())

        cmd.append(url)

        log.info("[yt-dlp] Running: %s", ' '.join(cmd))
        _log.append("[INFO] Downloading...")

        code, out = await _run_ytdlp_with_info_cache(
            url,
            cmd,
            tmp,
            REDDIT_YTDLP_TIMEOUT if is_reddit else SUBPROCESS_TIMEOUT,
            kind="video",
        )
        timer.mark("download")

        if code != 0 and is_youtube and (
            "Sign in to confirm" in out or "confirm you're not a bot" in out.lower()
        ):
            log.info("[yt-dlp] YouTube bot detection - retrying in 8s...")
            _log.append("[INFO] YouTube bot check - retrying...")
            await asyncio.sleep(8)
            code, out = await _run_ytdlp_with_info_cache(
                url,
                cmd,
                tmp,
                SUBPROCESS_TIMEOUT,
                kind="video",
                use_cache=False,
            )
            timer.mark("download_retry")

        log.info("[yt-dlp] Exit code: %d", code)
        log.debug("[yt-dlp] Output:\n%s", out)
    _log.append(out.strip())

    if "does not pass filter" in out:
        log.info("[cove] Rejected by match-filter (>%dmin)", MAX_DURATION_SECONDS // 60)
        shutil.rmtree(tmp, ignore_errors=True)
        _log.append(f"[TOOBIG] >{MAX_DURATION_SECONDS // 60}min")
        return None, "\n".join(_log)
    if "larger than max-filesize" in out.lower() or "file is larger than max" in out.lower():
        log.info("[cove] Rejected by max-filesize (>%dMB)", MAX_FILESIZE_MB)
        shutil.rmtree(tmp, ignore_errors=True)
        _log.append(f"[TOOBIG] >{MAX_FILESIZE_MB}MB")
        return None, "\n".join(_log)
    if code == 0 and _has_fatal_403(out):
        log.warning("[cove] yt-dlp exited 0 but reported 403 — partial download, treating as failure.")
        shutil.rmtree(tmp, ignore_errors=True)
        _log.append("[ERROR] Access denied (403). Cookies may be needed or expired.")
        return None, "\n".join(_log)

    if code != 0 and is_instagram and not is_instagram_noncontent_url(url):
        # yt-dlp runs with --no-part and may leave a partial file behind; remove
        # leftovers so the mp4 glob below can only pick up the fallback download.
        for leftover in Path(tmp).glob("*"):
            try:
                leftover.unlink()
            except OSError:
                pass
        kk_kind, kk_path = await download_instagram_via_mirror(url, tmp)
        if kk_kind == "video" and kk_path:
            log.info("[cove] Instagram extraction failed, mirror video fallback succeeded: %s", url)
            _log.append("[INFO] Downloaded via instagram7 mirror fallback.")
            code = 0
        elif kk_kind == "link" and _is_supported_instagram_post_url(url):
            log.info("[cove] Instagram mirror verified video but download failed, sending link: %s", url)
            _log.append(INSTAGRAM_LINK_MARKER)
            _log.append("[NOVIDEO]")
            shutil.rmtree(tmp, ignore_errors=True)
            return None, "\n".join(_log)
        elif kk_kind == "image":
            log.info("[cove] Instagram extraction failed, mirror has image media, sending rewrite: %s", url)
            _log.append(INSTAGRAM_IMAGE_MARKER)
            _log.append("[NOVIDEO]")
            shutil.rmtree(tmp, ignore_errors=True)
            return None, "\n".join(_log)

    if code != 0:
        if is_youtube and (
            "Sign in to confirm" in out
            or "confirm you're not a bot" in out.lower()
        ):
            _log.append("[ERROR] YouTube bot detection triggered.")
        elif _is_transient_download_failure(out):
            _append_transient_error(_log)
        elif any(phrase.lower() in out.lower() for phrase in NO_VIDEO_PHRASES):
            if is_instagram:
                log.info("[cove] Instagram no-video response was unavailable, replying without rewrite.")
                _log.append(
                    "[ERROR] Link is unavailable. The account may be banned, private, restricted, "
                    "or the post may have been deleted or hidden."
                )
            elif is_reddit and REDDIT_POST_RE.search(url) and any(
                phrase in out.lower() for phrase in REDDIT_NO_MEDIA_PHRASES
            ):
                vx_url = replace_hostname(url, "vxreddit.com")
                log.info("[cove] Reddit non-video post (yt-dlp fallback), sending vxreddit rewrite: %s", vx_url)
                _log.append(REDDIT_VXREDDIT_MARKER)
                _log.append(vx_url)
                _log.append("[NOVIDEO]")
            else:
                log.info("[cove] No video / network issue — ignoring silently.")
                _log.append("[NOVIDEO]")
        elif is_reddit and "[generic]" in out and not is_reddit_short:
            reddit_gif_url = reddit_media_gif_url_from_text(out)
            if reddit_gif_url:
                log.info("[cove] Reddit post resolved to direct GIF, sending embed repost.")
                _log.append(REDDIT_GIF_MARKER)
                _log.append(reddit_gif_url)
            else:
                reddit_image_url_from_output = reddit_media_image_url_from_text(out)
                if reddit_image_url_from_output:
                    log.info("[cove] Reddit post resolved to direct image, sending file repost.")
                    _log.append(REDDIT_IMAGE_MARKER)
                    _log.append(reddit_image_url_from_output)
                else:
                    log.info("[cove] Reddit link-post (external, no video) — ignoring silently.")
            _log.append("[NOVIDEO]")
        elif "Unsupported URL" in out and is_reddit and any(
            p in unquote(out) for p in REDDIT_SILENT_URL_PATTERNS
        ):
            reddit_gif_url = reddit_media_gif_url_from_text(out)
            if reddit_gif_url:
                log.info("[cove] Reddit post resolved to direct GIF, sending embed repost.")
                _log.append(REDDIT_GIF_MARKER)
                _log.append(reddit_gif_url)
            else:
                reddit_image_url_from_output = reddit_media_image_url_from_text(out)
                if reddit_image_url_from_output:
                    log.info("[cove] Reddit post resolved to direct image, sending file repost.")
                    _log.append(REDDIT_IMAGE_MARKER)
                    _log.append(reddit_image_url_from_output)
                else:
                    log.info("[cove] Reddit GIF/image URL — ignoring silently.")
            _log.append("[NOVIDEO]")
        elif "Unsupported URL" in out and is_twitter:
            log.info("[cove] X/Twitter post has no downloadable video — ignoring silently.")
            _log.append("[NOVIDEO]")
        elif "empty media response" in out.lower():
            log.info("[cove] Instagram empty media response - bot account blocked or post deleted.")
            _log.append(
                "[ERROR] Instagram refused to serve this post to the bot. The post itself may "
                "still be up - the bot's Instagram account is likely rate-limited or blocked, "
                "or the post is private, restricted, or deleted."
            )
        elif friendly := user_facing_download_error(out, media="video"):
            _log.append(f"[ERROR] {friendly}")
        elif "Unsupported URL" in out:
            _log.append("[ERROR] Unsupported or private URL.")
        elif "HTTP Error 403" in out:
            _log.append("[ERROR] Access denied (403). Cookies may be needed or expired.")
        elif "HTTP Error 404" in out:
            _log.append("[ERROR] Video not found (404).")
        elif "Unable to download webpage" in out and _is_transient_download_failure(out, webpage_fallback=True):
            _append_transient_error(_log)
        else:
            raw_last = out.strip().splitlines()[-1] if out.strip() else ""
            _log.append(f"[ERROR] {_sanitize_error_line(raw_last)}")
        shutil.rmtree(tmp, ignore_errors=True)
        return None, "\n".join(_log)

    mp4_files = list(Path(tmp).glob("*.mp4"))
    if not mp4_files:
        log.warning("[cove] Temp dir contents: %s", [f.name for f in Path(tmp).glob("*")])
        _log.append("[ERROR] No MP4 file found after download.")
        shutil.rmtree(tmp, ignore_errors=True)
        return None, "\n".join(_log)

    src_path = str(mp4_files[0])
    safe_name = _sanitize_filename(mp4_files[0].name)
    if mp4_files[0].name != safe_name:
        safe_path = str(mp4_files[0].parent / safe_name)
        os.rename(src_path, safe_path)
        src_path = safe_path
    orig_mb  = os.path.getsize(src_path) / (1024 * 1024)
    _log.append(f"[INFO] Downloaded: {orig_mb:.1f} MB")
    log.info("[cove] Downloaded: %s (%.1f MB)", safe_name, orig_mb)

    fmt_is_above_720 = is_youtube and not any(
        h in fmt for h in ["[height<=720]", "[height<=480]", "[height<=360]", "18/"]
    )
    if fmt_is_above_720 and orig_mb > target_mb:
        log.info("[cove] %.1f MB > %.1f MB target — re-downloading at 720p", orig_mb, target_mb)
        _log.append(f"[INFO] {orig_mb:.0f}MB over limit — re-downloading at 720p...")
        tmp2 = _make_job_tmpdir()
        cmd_720 = [
            *YTDLP_CMD, "--no-config", "--user-agent", YT_DLP_UA,
            "-f", YOUTUBE_QUALITY_FORMATS["720"],
            "--merge-output-format", "mp4",
            "-N", str(YT_DLP_FRAGMENTS),
            "--no-part", "--trim-filenames", "150",
            "--extractor-retries", "3",
            "--max-filesize", f"{MAX_FILESIZE_MB}M",
            "--no-playlist",
            "-o", str(Path(tmp2) / YTDLP_OUTPUT_NAME),
        ]
        if COOKIES_EXIST:
            cmd_720.extend(["--cookies", COOKIES_FILE])
        cmd_720.extend(youtube_cookie_player_args(url))
        cmd_720.append(url)
        code2, out2 = await _run_ytdlp_with_info_cache(
            url, cmd_720, tmp2, SUBPROCESS_TIMEOUT, kind="video_720p",
        )
        timer.mark("download_720")
        _log.append(out2.strip())
        mp4_files2 = list(Path(tmp2).glob("*.mp4"))
        if code2 == 0 and mp4_files2 and "HTTP Error 403" not in out2:
            shutil.rmtree(tmp, ignore_errors=True)
            tmp = tmp2
            src_path = str(mp4_files2[0])
            safe_name2 = _sanitize_filename(mp4_files2[0].name)
            if mp4_files2[0].name != safe_name2:
                safe_path2 = str(mp4_files2[0].parent / safe_name2)
                os.rename(src_path, safe_path2)
                src_path = safe_path2
            orig_mb = os.path.getsize(src_path) / (1024 * 1024)
            _log.append(f"[INFO] 720p: {orig_mb:.1f} MB")
            log.info("[cove] 720p download: %.1f MB", orig_mb)
        else:
            shutil.rmtree(tmp2, ignore_errors=True)
            log.warning("[cove] 720p re-download failed — compressing original")
            _log.append("[INFO] 720p re-download failed — compressing original...")

    media_info = await get_media_info(src_path)
    timer.mark("ffprobe")
    duration = duration_from_media_info(media_info)
    if duration and duration > MAX_DURATION_SECONDS:
        mins = int(duration // 60)
        secs = int(duration % 60)
        log.info("[cove] Rejected after download: %dm%ds", mins, secs)
        shutil.rmtree(tmp, ignore_errors=True)
        _log.append(f"[TOOBIG] {mins}m{secs}s")
        return None, "\n".join(_log)

    is_compatible, media_summary = discord_mp4_compatibility(media_info, src_path)
    log.info("[cove] Download media info: %s", media_summary)

    if os.path.getsize(src_path) <= target_size:
        streamable = str(Path(tmp) / "streamable.mp4")
        if is_compatible:
            ok, remux_log = await remux_streamable_mp4(src_path, streamable)
            timer.mark("remux")
            if ok and os.path.getsize(streamable) <= target_size:
                _log.append(f"[INFO] Under {target_mb}MB — remuxed for Discord inline playback. ({timer.elapsed_str()})")
                return streamable, "\n".join(_log)
            log.warning("[ffmpeg] Faststart remux failed or exceeded target: %s", remux_log[-1000:])
        _log.append(f"[INFO] Under {target_mb}MB — uploading as-is. ({timer.elapsed_str()})")
        return src_path, "\n".join(_log)

    compressed = str(Path(tmp) / "compressed.mp4")
    _log.append(f"[INFO] Compressing to \u2264{target_mb}MB...")
    ok, result = await compress_to_target(src_path, compressed, target_mb, duration=duration)
    timer.mark("compress")

    if ok:
        _log.append(f"[OK] Final size: {result} ({timer.elapsed_str()})")
        return compressed, "\n".join(_log)
    else:
        if orig_mb > target_mb:
            _log.append(f"[ERROR] Compression failed, and original ({orig_mb:.1f}MB) is too big for Discord.")
            shutil.rmtree(tmp, ignore_errors=True)
            return None, "\n".join(_log)

        _log.append(f"[WARN] Compression failed, but original fits. Using original. ({timer.elapsed_str()})")
        return src_path, "\n".join(_log)


async def download_and_clip(
    url: str, guild: discord.Guild | None, start: float, end: float,
    *, youtube_quality: str | None = None,
) -> tuple:
    _log = []
    timer = PipelineTimer("clip")
    target_mb   = get_target_mb(guild)
    target_size = int(target_mb * 1024 * 1024)
    clip_duration = end - start

    _log.append(f"[INFO] Clip: {start:.1f}s → {end:.1f}s ({clip_duration:.1f}s)")

    url = resolve_fixup_url(url)
    url = await resolve_arazu(url)
    url = await resolve_reddit_shortlink(url)
    _log.append(f"[INFO] URL: {url}")
    timer.mark("resolve")

    is_reddit  = host_matches(hostname_for(url), {"reddit.com", "redd.it"})
    is_twitter = host_matches(hostname_for(url), TWITTER_DOMAINS)

    if is_reddit:
        has_video = await reddit_has_video(url)
        timer.mark("reddit_probe")
        if not has_video:
            _log.append("[NOVIDEO]")
            return None, "\n".join(_log)

    tmp = _make_job_tmpdir()
    output_template = str(Path(tmp) / YTDLP_OUTPUT_NAME)

    if is_reddit:
        fmt = FORMAT_REDDIT_FAST if FAST_SOURCE_MODE else FORMAT_REDDIT
    else:
        fmt = FORMAT_DEFAULT
        yt_fmt = youtube_quality_format(url, youtube_quality)
        if yt_fmt is not None:
            fmt = yt_fmt

    cmd = [*YTDLP_CMD, "--no-config", "--user-agent", YT_DLP_UA]

    cmd += [
        "-f", fmt,
        "--merge-output-format", "mp4",
        "-N", str(YT_DLP_FRAGMENTS),
        "--no-part",
        "--trim-filenames", "150",
        "--no-playlist",
        "--extractor-retries", "0",
        "--max-filesize", f"{MAX_FILESIZE_MB}M",
        "--download-sections", f"*{start}-{end}",
        "-o", output_template,
    ]

    if should_use_aria2c(url):
        cmd += ["--downloader", "aria2c", "--downloader-args", "aria2c:-x16 -s16 -k1M"]

    if COOKIES_EXIST:
        cmd.extend(["--cookies", COOKIES_FILE])

    cmd.extend(youtube_cookie_player_args(url))

    if is_reddit:
        cmd.extend(reddit_impersonation_args())

    cmd.append(url)

    log.info("[yt-dlp clip] Running: %s", ' '.join(cmd))
    _log.append("[INFO] Downloading clip...")

    code, out = await _run_ytdlp_with_info_cache(url, cmd, tmp, SUBPROCESS_TIMEOUT, kind="clip")
    timer.mark("download")
    log.info("[yt-dlp clip] Exit code: %d", code)
    _log.append(out.strip())

    is_instagram = host_matches(hostname_for(url), {"instagram.com"})
    if code != 0 and is_instagram and not is_instagram_noncontent_url(url):
        for leftover in Path(tmp).glob("*"):
            try:
                leftover.unlink()
            except OSError:
                pass
        kk_kind, kk_path = await download_instagram_via_mirror(url, tmp)
        if kk_kind == "video" and kk_path:
            # Mirror serves the whole video; cut the requested section locally.
            # Stream copy snaps to keyframes, which is close enough for a fallback.
            trimmed = str(Path(tmp) / "clip_trimmed.mp4")
            trim_cmd = [
                "ffmpeg", "-y", "-ss", f"{start:.3f}", "-i", kk_path,
                "-t", f"{max(0.0, clip_duration):.3f}",
                "-c", "copy", "-avoid_negative_ts", "make_zero", trimmed,
            ]
            t_code, t_out = await run_subprocess(trim_cmd)
            if t_code == 0 and os.path.exists(trimmed) and os.path.getsize(trimmed) > 0:
                os.unlink(kk_path)
                log.info("[yt-dlp clip] Instagram extraction failed, mirror + local trim succeeded: %s", url)
                _log.append("[INFO] Downloaded via instagram7 mirror fallback.")
                code = 0
            else:
                log.info("[yt-dlp clip] Mirror fallback trim failed (%d) for %s", t_code, url)

    if code != 0:
        if _is_transient_download_failure(out):
            _append_transient_error(_log)
        elif any(phrase.lower() in out.lower() for phrase in NO_VIDEO_PHRASES):
            _log.append("[NOVIDEO]")
        elif "Unsupported URL" in out and is_reddit and any(p in unquote(out) for p in REDDIT_SILENT_URL_PATTERNS):
            _log.append("[NOVIDEO]")
        elif "Unsupported URL" in out and is_twitter:
            _log.append("[NOVIDEO]")
        elif friendly := user_facing_download_error(out, media="video"):
            _log.append(f"[ERROR] {friendly}")
        elif "Unsupported URL" in out:
            _log.append("[ERROR] Unsupported or private URL.")
        elif "HTTP Error 403" in out:
            _log.append("[ERROR] Access denied (403). Cookies may be needed or expired.")
        elif "HTTP Error 404" in out:
            _log.append("[ERROR] Video not found (404).")
        elif "Unable to download webpage" in out and _is_transient_download_failure(out, webpage_fallback=True):
            _append_transient_error(_log)
        else:
            raw_last = out.strip().splitlines()[-1] if out.strip() else ""
            _log.append(f"[ERROR] {_sanitize_error_line(raw_last)}")
        shutil.rmtree(tmp, ignore_errors=True)
        return None, "\n".join(_log)

    mp4_files = list(Path(tmp).glob("*.mp4"))
    if not mp4_files:
        _log.append("[ERROR] No MP4 file found after download.")
        shutil.rmtree(tmp, ignore_errors=True)
        return None, "\n".join(_log)

    src_path = str(mp4_files[0])
    safe_name = _sanitize_filename(mp4_files[0].name)
    if mp4_files[0].name != safe_name:
        safe_path = str(mp4_files[0].parent / safe_name)
        os.rename(src_path, safe_path)
        src_path = safe_path
    orig_mb = os.path.getsize(src_path) / (1024 * 1024)
    _log.append(f"[INFO] Clip downloaded: {orig_mb:.1f} MB")

    if os.path.getsize(src_path) <= target_size:
        _log.append(f"[INFO] Under {target_mb:.0f}MB — skipping compression. ({timer.elapsed_str()})")
        return src_path, "\n".join(_log)

    compressed = str(Path(tmp) / "compressed.mp4")
    _log.append(f"[INFO] Compressing to ≤{target_mb:.0f}MB...")
    ok, result = await compress_to_target(src_path, compressed, target_mb, duration=clip_duration)
    timer.mark("compress")

    if ok:
        _log.append(f"[OK] Final size: {result} ({timer.elapsed_str()})")
        return compressed, "\n".join(_log)

    if orig_mb > target_mb:
        _log.append(f"[ERROR] Clip ({orig_mb:.1f}MB) exceeds the {target_mb:.0f}MB limit even after compression.")
        shutil.rmtree(tmp, ignore_errors=True)
        return None, "\n".join(_log)

    _log.append(f"[WARN] Compression failed, but original fits. Using original. ({timer.elapsed_str()})")
    return src_path, "\n".join(_log)


async def download_and_gif(
    url: str, guild: discord.Guild | None, *, youtube_quality: str | None = None,
) -> tuple:
    _log = []
    timer = PipelineTimer("gif")
    target_mb = get_target_mb(guild)

    url = resolve_fixup_url(url)
    url = await resolve_arazu(url)
    url = await resolve_reddit_shortlink(url)
    _log.append(f"[INFO] URL: {url}")
    timer.mark("resolve")

    is_reddit  = host_matches(hostname_for(url), {"reddit.com", "redd.it"})
    is_twitter = host_matches(hostname_for(url), TWITTER_DOMAINS)

    if is_reddit:
        has_video = await reddit_has_video(url)
        timer.mark("reddit_probe")
        if not has_video:
            _log.append("[NOVIDEO]")
            return None, "\n".join(_log)

    tmp = _make_job_tmpdir()
    output_template = str(Path(tmp) / YTDLP_OUTPUT_NAME)

    if is_reddit:
        fmt = FORMAT_REDDIT_FAST if FAST_SOURCE_MODE else FORMAT_REDDIT
    else:
        fmt = FORMAT_DEFAULT
        yt_fmt = youtube_quality_format(url, youtube_quality)
        if yt_fmt is not None:
            fmt = yt_fmt

    cmd = [*YTDLP_CMD, "--no-config", "--user-agent", YT_DLP_UA]

    cmd += [
        "-f", fmt,
        "--merge-output-format", "mp4",
        "-N", str(YT_DLP_FRAGMENTS),
        "--no-part",
        "--trim-filenames", "150",
        "--no-playlist",
        "--extractor-retries", "0",
        "--max-filesize", f"{MAX_FILESIZE_MB}M",
        "--match-filter", "!duration",
        "--match-filter", f"duration <= {MAX_DURATION_SECONDS}",
        "-o", output_template,
    ]

    if should_use_aria2c(url):
        cmd += ["--downloader", "aria2c", "--downloader-args", "aria2c:-x16 -s16 -k1M"]

    if COOKIES_EXIST:
        cmd.extend(["--cookies", COOKIES_FILE])

    cmd.extend(youtube_cookie_player_args(url))

    if is_reddit:
        cmd.extend(reddit_impersonation_args())

    cmd.append(url)

    log.info("[yt-dlp gif] Running: %s", ' '.join(cmd))
    _log.append("[INFO] Downloading for GIF...")

    code, out = await _run_ytdlp_with_info_cache(url, cmd, tmp, SUBPROCESS_TIMEOUT, kind="gif")
    timer.mark("download")
    log.info("[yt-dlp gif] Exit code: %d", code)
    _log.append(out.strip())

    if "does not pass filter" in out:
        _log.append(f"[TOOBIG] >{MAX_DURATION_SECONDS // 60}min")
        shutil.rmtree(tmp, ignore_errors=True)
        return None, "\n".join(_log)

    is_instagram = host_matches(hostname_for(url), {"instagram.com"})
    if code != 0 and is_instagram and not is_instagram_noncontent_url(url):
        for leftover in Path(tmp).glob("*"):
            try:
                leftover.unlink()
            except OSError:
                pass
        kk_kind, kk_path = await download_instagram_via_mirror(url, tmp)
        if kk_kind == "video" and kk_path:
            log.info("[yt-dlp gif] Instagram extraction failed, mirror fallback succeeded: %s", url)
            _log.append("[INFO] Downloaded via instagram7 mirror fallback.")
            code = 0

    if code != 0:
        if _is_transient_download_failure(out):
            _append_transient_error(_log)
        elif any(phrase.lower() in out.lower() for phrase in NO_VIDEO_PHRASES):
            _log.append("[NOVIDEO]")
        elif "Unsupported URL" in out and is_reddit and any(p in unquote(out) for p in REDDIT_SILENT_URL_PATTERNS):
            _log.append("[NOVIDEO]")
        elif "Unsupported URL" in out and is_twitter:
            _log.append("[NOVIDEO]")
        elif friendly := user_facing_download_error(out, media="video"):
            _log.append(f"[ERROR] {friendly}")
        elif "Unsupported URL" in out:
            _log.append("[ERROR] Unsupported or private URL.")
        elif "HTTP Error 403" in out:
            _log.append("[ERROR] Access denied (403). Cookies may be needed or expired.")
        elif "HTTP Error 404" in out:
            _log.append("[ERROR] Video not found (404).")
        elif "Unable to download webpage" in out and _is_transient_download_failure(out, webpage_fallback=True):
            _append_transient_error(_log)
        else:
            raw_last = out.strip().splitlines()[-1] if out.strip() else ""
            _log.append(f"[ERROR] {_sanitize_error_line(raw_last)}")
        shutil.rmtree(tmp, ignore_errors=True)
        return None, "\n".join(_log)

    mp4_files = list(Path(tmp).glob("*.mp4"))
    if not mp4_files:
        _log.append("[ERROR] No MP4 file found after download.")
        shutil.rmtree(tmp, ignore_errors=True)
        return None, "\n".join(_log)

    src_path = str(mp4_files[0])
    safe_name = _sanitize_filename(mp4_files[0].name)
    if mp4_files[0].name != safe_name:
        safe_path = str(mp4_files[0].parent / safe_name)
        os.rename(src_path, safe_path)
        src_path = safe_path

    gif_name = Path(safe_name).stem + ".gif"
    gif_path = str(Path(tmp) / gif_name)

    _log.append("[INFO] Converting to GIF...")
    ok, result = await convert_to_gif(src_path, gif_path, target_mb)
    timer.mark("convert")

    if ok:
        _log.append(f"[OK] GIF: {result} ({timer.elapsed_str()})")
        return gif_path, "\n".join(_log)

    _log.append(f"[ERROR] {result}")
    shutil.rmtree(tmp, ignore_errors=True)
    return None, "\n".join(_log)


async def download_audio(
    url: str, guild: discord.Guild | None, target_mb: float | None = None,
) -> tuple:
    _log = []
    timer = PipelineTimer("audio")
    target_mb = get_target_mb(guild) if target_mb is None else target_mb
    target_size = int(target_mb * 1024 * 1024)

    _log.append(f"[INFO] Boost tier: {guild.premium_tier if guild else 0} — limit: {target_mb}MB")

    url = resolve_fixup_url(url)
    url = await resolve_arazu(url)
    url = await resolve_reddit_shortlink(url)
    _log.append(f"[INFO] URL: {url}")
    timer.mark("resolve")

    is_reddit  = host_matches(hostname_for(url), {"reddit.com", "redd.it"})
    is_twitter = host_matches(hostname_for(url), TWITTER_DOMAINS)
    is_youtube = host_matches(hostname_for(url), {"youtube.com", "youtu.be"})
    is_reddit_short = REDDIT_SHORT_RE.search(url) is not None

    if is_reddit:
        has_video = await reddit_has_video(url)
        timer.mark("reddit_probe")
        if not has_video:
            _log.append("[NOVIDEO]")
            return None, "\n".join(_log)

    tmp = _make_job_tmpdir()
    keep_tmp = False
    try:
        output_template = str(Path(tmp) / YTDLP_OUTPUT_NAME)

        cmd = [*YTDLP_CMD, "--no-config", "--user-agent", YT_DLP_UA]

        cmd += [
            "-f", "bestaudio/best",
            "-x",
            "--audio-format", "mp3",
            "-N", str(YT_DLP_FRAGMENTS),
            "--no-part",
            "--trim-filenames", "150",
            "--no-playlist",
            "--extractor-retries", "0",
            "--max-filesize", f"{MAX_FILESIZE_MB}M",
            "--match-filter", "!duration",
            "--match-filter", f"duration <= {MAX_DURATION_SECONDS}",
            "-o", output_template,
        ]

        if should_use_aria2c(url):
            cmd += ["--downloader", "aria2c", "--downloader-args", "aria2c:-x16 -s16 -k1M"]

        if COOKIES_EXIST:
            cmd.extend(["--cookies", COOKIES_FILE])
            _log.append("[INFO] Using cookies.")
        else:
            _log.append("[WARN] No cookies.txt — some sites may fail.")

        cmd.extend(youtube_cookie_player_args(url))

        if is_reddit:
            cmd.extend(reddit_impersonation_args())

        cmd.append(url)

        log.info("[yt-dlp audio] Running: %s", ' '.join(cmd))
        _log.append("[INFO] Downloading audio...")

        code, out = await _run_ytdlp_with_info_cache(url, cmd, tmp, SUBPROCESS_TIMEOUT, kind="audio")
        timer.mark("download")

        log.info("[yt-dlp audio] Exit code: %d", code)
        log.debug("[yt-dlp audio] Output:\n%s", out)
        _log.append(out.strip())

        if "does not pass filter" in out:
            log.info("[cove] Audio rejected by match-filter (>%dmin)", MAX_DURATION_SECONDS // 60)
            _log.append(f"[TOOBIG] >{MAX_DURATION_SECONDS // 60}min")
            return None, "\n".join(_log)
        if "larger than max-filesize" in out.lower() or "file is larger than max" in out.lower():
            log.info("[cove] Audio rejected by max-filesize (>%dMB)", MAX_FILESIZE_MB)
            _log.append(f"[TOOBIG] >{MAX_FILESIZE_MB}MB")
            return None, "\n".join(_log)

        if code != 0:
            if _is_transient_download_failure(out):
                _append_transient_error(_log)
            elif any(phrase.lower() in out.lower() for phrase in NO_VIDEO_PHRASES):
                log.info("[cove] No audio / network issue — ignoring silently.")
                _log.append("[NOVIDEO]")
            elif is_reddit and "[generic]" in out and not is_reddit_short:
                log.info("[cove] Reddit link-post (external, no audio) — ignoring silently.")
                _log.append("[NOVIDEO]")
            elif "Unsupported URL" in out and is_reddit and any(p in unquote(out) for p in REDDIT_SILENT_URL_PATTERNS):
                log.info("[cove] Reddit GIF/image URL — ignoring silently.")
                _log.append("[NOVIDEO]")
            elif "Unsupported URL" in out and is_twitter:
                log.info("[cove] X/Twitter post has no downloadable audio — ignoring silently.")
                _log.append("[NOVIDEO]")
            elif friendly := user_facing_download_error(out, media="audio"):
                _log.append(f"[ERROR] {friendly}")
            elif is_youtube and (
                "Sign in to confirm" in out
                or "confirm you're not a bot" in out.lower()
            ):
                _log.append("[ERROR] YouTube bot detection triggered.")
            elif "empty media response" in out.lower():
                log.info("[cove] Instagram empty media response - bot account blocked or post deleted.")
                _log.append(
                    "[ERROR] Instagram refused to serve this post to the bot. The post itself may "
                    "still be up - the bot's Instagram account is likely rate-limited or blocked, "
                    "or the post is private, restricted, or deleted."
                )
            elif "Unsupported URL" in out:
                _log.append("[ERROR] Unsupported or private URL.")
            elif "HTTP Error 403" in out:
                _log.append("[ERROR] Access denied (403). Cookies may be needed or expired.")
            elif "HTTP Error 404" in out:
                _log.append("[ERROR] Video not found (404).")
            elif "Unable to download webpage" in out and _is_transient_download_failure(out, webpage_fallback=True):
                _append_transient_error(_log)
            else:
                raw_last = out.strip().splitlines()[-1] if out.strip() else ""
                _log.append(f"[ERROR] {_sanitize_error_line(raw_last)}")
            return None, "\n".join(_log)

        mp3_files = list(Path(tmp).glob("*.mp3"))
        if not mp3_files:
            log.warning("[cove] Temp dir contents: %s", [f.name for f in Path(tmp).glob("*")])
            _log.append("[ERROR] No MP3 file found after download.")
            return None, "\n".join(_log)

        audio_path = str(mp3_files[0])
        safe_name = _sanitize_filename(mp3_files[0].name)
        if mp3_files[0].name != safe_name:
            safe_path = str(mp3_files[0].parent / safe_name)
            os.rename(audio_path, safe_path)
            audio_path = safe_path
        audio_mb = os.path.getsize(audio_path) / (1024 * 1024)
        _log.append(f"[INFO] Downloaded audio: {audio_mb:.1f} MB ({timer.elapsed_str()})")
        log.info("[cove] Downloaded audio: %s (%.1f MB)", safe_name, audio_mb)

        if os.path.getsize(audio_path) > target_size:
            _log.append(f"[TOOBIG] {audio_mb:.1f}MB")
            return None, "\n".join(_log)

        keep_tmp = True
        return audio_path, "\n".join(_log)
    finally:
        if not keep_tmp:
            shutil.rmtree(tmp, ignore_errors=True)


def _cleanup_tmp_sync(filepath: str):
    try:
        parent = str(Path(filepath).parent)
        if "cove_" in parent:
            shutil.rmtree(parent, ignore_errors=True)
            _active_tmpdirs.pop(parent, None)
        else:
            os.remove(filepath)
    except Exception:
        pass


async def cleanup_tmp(filepath: str):
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, _cleanup_tmp_sync, filepath)


BUSY_MESSAGE = "Cove is busy processing other downloads. Try again in a moment."


def busy_message() -> str:
    running, waiting = _job_queue_status()
    return (
        f"{BUSY_MESSAGE} "
        f"Queue: {running}/{MAX_CONCURRENT_JOBS} running, {waiting}/{MAX_QUEUED_JOBS} waiting."
    )


async def _safe_notify(callback, kind: str, *args) -> None:
    # Result callbacks send Discord replies and can fail (expired interaction
    # token, missing permissions); never let that crash the job.
    try:
        await callback(*args)
    except Exception:
        log.exception("Unhandled exception in %s result callback", kind)


async def _run_download_phase(
    download_coro,
    on_error,
    on_no_video,
    *,
    on_too_big=None,
    too_big_msg: str | None = None,
    no_file_msg: str = "Download failed.",
    kind: str = "video",
    job_id: int | None = None,
) -> tuple[str, str] | None:
    """Run a download coroutine under JOB_SEMAPHORE and release it before returning.

    Returns (filepath, log_text) on success, or None if an error/no-video callback
    handled the result.
    """
    global _temp_reserved_mb
    async with JOB_SEMAPHORE:
        work_job = _work_jobs.get(job_id) if job_id is not None else None
        if work_job is not None and work_job.started_at is None:
            work_job.state = "running"
            work_job.started_at = monotonic()
        charged_mb = _try_reserve_temp_storage()
        if charged_mb is None:
            download_coro.close()
            await _safe_notify(on_error, kind, BUSY_MESSAGE)
            return None
        try:
            try:
                filepath, log_text = await download_coro
            except Exception as e:
                log.exception("Unhandled exception during %s", kind)
                await _safe_notify(on_error, kind, f"Unexpected error: {e}")
                return None

            novideo, toobig_str, error_str = _parse_log_markers(log_text)

            if novideo:
                if on_no_video:
                    await _safe_notify(on_no_video, kind, log_text)
                return None

            if toobig_str:
                if on_too_big:
                    await _safe_notify(on_too_big, kind, toobig_str)
                    return None
                if too_big_msg:
                    await _safe_notify(
                        on_error,
                        kind,
                        too_big_msg.format(toobig_str=toobig_str, max_min=MAX_DURATION_SECONDS // 60),
                    )
                    return None
                # otherwise fall through, matching legacy clip behavior

            if not filepath or not os.path.exists(filepath):
                msg = error_str or no_file_msg
                log.error("%s failed. Full log:\n%s", kind.capitalize(), log_text)
                if error_str and "cookies" in error_str.lower():
                    spawn_tracked(_maybe_send_cookie_warning(client))
                await _safe_notify(on_error, kind, msg)
                return None

            return filepath, log_text
        finally:
            _temp_reserved_mb = max(0, _temp_reserved_mb - charged_mb)


async def _run_shared_download(download_coro_factory, *, kind, too_big_msg, no_file_msg, job_id):
    notices = []

    async def record_error(message):
        notices.append(("error", message))

    async def record_no_video(message):
        notices.append(("no_video", message))

    async def record_too_big(message):
        notices.append(("too_big", message))

    result = await _run_download_phase(
        download_coro_factory(),
        record_error,
        record_no_video,
        on_too_big=record_too_big if too_big_msg else None,
        too_big_msg=too_big_msg,
        no_file_msg=no_file_msg,
        kind=kind,
        job_id=job_id,
    )
    return result, notices


def _finalize_shared_job(work_key: WorkKey, job: SharedJob) -> str | None:
    if _shared_jobs.get(work_key) is not job or job.subscribers or not job.task.done():
        return None
    _shared_jobs.pop(work_key)
    try:
        try:
            outcome, _notices = job.task.result()
        except (Exception, asyncio.CancelledError):
            return None
        else:
            if outcome is not None:
                return outcome[0]
            return None
    finally:
        _release_job_slot()


def _on_shared_job_done(work_key: WorkKey, job: SharedJob) -> None:
    _work_jobs.pop(job.job_id, None)
    if _shared_jobs.get(work_key) is job and job.subscribers == 0:
        filepath = _finalize_shared_job(work_key, job)
        if filepath is not None:
            spawn_tracked(cleanup_tmp(filepath))


async def _process_shared_url(
    request_key: _InflightKey,
    url: str,
    download_coro_factory,
    on_success,
    on_error,
    on_too_big,
    on_no_video,
    *,
    too_big_msg: str | None,
    no_file_msg: str,
    busy_msg,
):
    kind = request_key[0]
    if request_key in _inflight_urls:
        log.info("[dedup] Skipping already-in-flight %s URL: %s", kind, url)
        if on_no_video:
            await _safe_notify(on_no_video, kind, INFLIGHT_MARKER)
        return

    _inflight_urls.add(request_key)
    work_key = _work_key(request_key)
    job = None
    try:
        if _shutting_down:
            await _safe_notify(on_error, kind, busy_msg() if callable(busy_msg) else busy_msg)
            return
        job = _shared_jobs.get(work_key)
        if job is None:
            if not _try_reserve_job_slot():
                await _safe_notify(on_error, kind, busy_msg() if callable(busy_msg) else busy_msg)
                return
            job_id = _register_work_job(kind)
            try:
                task = spawn_tracked(
                    _run_shared_download(
                        download_coro_factory,
                        kind=kind,
                        too_big_msg=too_big_msg,
                        no_file_msg=no_file_msg,
                        job_id=job_id,
                    )
                )
            except BaseException:
                _work_jobs.pop(job_id, None)
                _release_job_slot()
                raise
            job = SharedJob(task, job_id)
            _shared_jobs[work_key] = job
            task.add_done_callback(lambda _task: _on_shared_job_done(work_key, job))
            running, waiting = _job_queue_status()
            log.info("[queue] Accepted %s job running=%d waiting=%d", kind, running, waiting)
        job.subscribers += 1
        try:
            result, notices = await asyncio.shield(job.task)
        except Exception as e:
            log.exception("Unhandled exception in shared %s job", kind)
            await _safe_notify(on_error, kind, f"Unexpected error: {e}")
            return
        for notice, message in notices:
            if notice == "no_video":
                if on_no_video:
                    await _safe_notify(on_no_video, kind, message)
            elif notice == "too_big":
                if on_too_big:
                    await _safe_notify(on_too_big, kind, message)
                elif too_big_msg:
                    await _safe_notify(
                        on_error, kind,
                        too_big_msg.format(toobig_str=message, max_min=MAX_DURATION_SECONDS // 60),
                    )
            else:
                await _safe_notify(on_error, kind, message)
        if result is not None:
            filepath, _log_text = result
            try:
                await on_success(filepath)
            except Exception as e:
                log.exception("Unhandled exception in %s on_success", kind)
                await _safe_notify(on_error, "upload", user_facing_upload_error(e))
    finally:
        try:
            if job is not None and job.subscribers:
                job.subscribers -= 1
                if job.subscribers == 0 and job.task.done():
                    filepath = _finalize_shared_job(work_key, job)
                    if filepath is not None:
                        await cleanup_tmp(filepath)
        finally:
            _inflight_urls.discard(request_key)


async def process_url(
    url: str,
    guild: discord.Guild | None,
    on_success,
    on_error,
    on_too_big=None,
    on_no_video=None,
    youtube_quality: str | None = None,
):
    effective_quality = youtube_quality
    if host_matches(hostname_for(url), {"youtube.com", "youtu.be"}):
        effective_quality = youtube_quality if youtube_quality is not None else get_youtube_quality()
    canonical = _inflight_key("video", url, guild, youtube_quality=effective_quality)
    target_mb = canonical[3]
    await _process_shared_url(
        canonical, url,
        lambda: download_and_compress(url, guild, youtube_quality=effective_quality, target_mb=target_mb),
        on_success, on_error, on_too_big, on_no_video,
        too_big_msg=f"Video too big {NYO_EMOJI} ({{toobig_str}}, max {{max_min}}min)",
        no_file_msg="Download failed.",
        busy_msg=busy_message,
    )


async def process_audio_url(
    url: str,
    guild: discord.Guild | None,
    on_success,
    on_error,
    on_too_big=None,
    on_no_video=None,
):
    canonical = _inflight_key("audio", url, guild)
    target_mb = canonical[3]
    await _process_shared_url(
        canonical, url, lambda: download_audio(url, guild, target_mb=target_mb),
        on_success, on_error, on_too_big, on_no_video,
        too_big_msg=f"Audio too big {NYO_EMOJI} ({{toobig_str}})",
        no_file_msg="Audio download failed.",
        busy_msg=BUSY_MESSAGE,
    )


async def process_clip_url(
    url: str,
    guild: discord.Guild | None,
    start: float,
    end: float,
    on_success,
    on_error,
    on_no_video=None,
):
    effective_quality = None
    if host_matches(hostname_for(url), {"youtube.com", "youtu.be"}):
        effective_quality = get_youtube_quality()
    canonical = _inflight_key(
        "clip", url, guild, youtube_quality=effective_quality, clip_start=start, clip_end=end
    )
    if canonical in _inflight_urls:
        log.info("[dedup] Skipping already-in-flight clip URL: %s", url)
        if on_no_video:
            await _safe_notify(on_no_video, "clip", INFLIGHT_MARKER)
        return
    _inflight_urls.add(canonical)
    reserved_slot = False
    try:
        if not _try_reserve_job_slot():
            await _safe_notify(on_error, "clip", BUSY_MESSAGE)
            return
        reserved_slot = True
        job_id = _register_work_job("clip")
        running, waiting = _job_queue_status()
        log.info("[queue] Accepted clip job running=%d waiting=%d", running, waiting)

        try:
            result = await _run_download_phase(
                download_and_clip(url, guild, start, end, youtube_quality=effective_quality),
                on_error,
                on_no_video,
                no_file_msg="Clip failed.",
                kind="clip",
                job_id=job_id,
            )
        finally:
            _work_jobs.pop(job_id, None)
        if result is None:
            return
        filepath, log_text = result

        try:
            await on_success(filepath)
        except Exception as e:
            log.exception("Unhandled exception in clip on_success")
            await _safe_notify(on_error, "upload", user_facing_upload_error(e))
        finally:
            await cleanup_tmp(filepath)
    finally:
        if reserved_slot:
            _release_job_slot()
        _inflight_urls.discard(canonical)


async def process_gif_url(
    url: str,
    guild: discord.Guild | None,
    on_success,
    on_error,
    on_no_video=None,
):
    effective_quality = None
    if host_matches(hostname_for(url), {"youtube.com", "youtu.be"}):
        effective_quality = get_youtube_quality()
    canonical = _inflight_key("gif", url, guild, youtube_quality=effective_quality)
    if canonical in _inflight_urls:
        log.info("[dedup] Skipping already-in-flight GIF URL: %s", url)
        if on_no_video:
            await _safe_notify(on_no_video, "gif", INFLIGHT_MARKER)
        return
    _inflight_urls.add(canonical)
    reserved_slot = False
    try:
        if not _try_reserve_job_slot():
            await _safe_notify(on_error, "gif", BUSY_MESSAGE)
            return
        reserved_slot = True
        job_id = _register_work_job("gif")
        running, waiting = _job_queue_status()
        log.info("[queue] Accepted gif job running=%d waiting=%d", running, waiting)

        try:
            result = await _run_download_phase(
                download_and_gif(url, guild, youtube_quality=effective_quality),
                on_error,
                on_no_video,
                too_big_msg="Source video too long ({toobig_str}, max {max_min}min)",
                no_file_msg="GIF conversion failed.",
                kind="gif",
                job_id=job_id,
            )
        finally:
            _work_jobs.pop(job_id, None)
        if result is None:
            return
        filepath, log_text = result

        try:
            await on_success(filepath)
        except Exception as e:
            log.exception("Unhandled exception in gif on_success")
            await _safe_notify(on_error, "upload", user_facing_upload_error(e))
        finally:
            await cleanup_tmp(filepath)
    finally:
        if reserved_slot:
            _release_job_slot()
        _inflight_urls.discard(canonical)


async def _maybe_send_cookie_warning(bot_client: discord.Client) -> None:
    global _cookie_warning_sent_at
    now = monotonic()
    if now - _cookie_warning_sent_at < COOKIE_WARNING_COOLDOWN:
        return
    _cookie_warning_sent_at = now
    guild = bot_client.get_guild(GUILD_ID)
    if not guild:
        return
    owner = guild.owner if guild.owner else None
    if owner is None and guild.owner_id:
        try:
            owner = await guild.fetch_member(guild.owner_id)
        except discord.HTTPException:
            owner = None
    if owner is None:
        return
    try:
        await owner.send(
            "Cove warning: cookies.txt appears expired or invalid. "
            "Downloads requiring authentication (Instagram, Reddit, etc.) "
            "will fail until cookies are refreshed."
        )
        log.info("[Cove] Sent cookie expiry warning DM to guild owner.")
    except discord.HTTPException as e:
        log.warning("[Cove] Could not DM cookie warning to guild owner: %s", e)


# ── Bot ───────────────────────────────────────────────────────────────────────

class CoveBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.reactions = True
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self._close_future: asyncio.Future[None] | None = None

    async def _sync_tree_with_timeout(self, guild: discord.Object, label: str) -> None:
        try:
            await asyncio.wait_for(self.tree.sync(guild=guild), timeout=15)
            log.info("[Cove] %s slash commands synced to guild %d", label, guild.id)
        except TimeoutError:
            log.warning("[Cove] %s slash command sync timed out; continuing startup.", label)
        except Exception as e:
            log.warning("[Cove] %s slash command sync failed; continuing startup: %s", label, e)

    async def _periodic_temp_sweep(self):
        while not self.is_closed():
            await asyncio.sleep(300)
            try:
                await asyncio.get_running_loop().run_in_executor(None, _sweep_orphaned_tmpdirs)
            except Exception as e:
                log.warning("[Cove] Periodic temp sweep failed: %s", e)

    async def _periodic_cache_flush(self):
        while not self.is_closed():
            await asyncio.sleep(5)
            if _cache_write_queue:
                try:
                    await asyncio.get_running_loop().run_in_executor(None, _flush_cache_writes)
                except Exception as e:
                    log.warning("[Cove] Periodic cache flush failed: %s", e)

    async def setup_hook(self):
        global _client_run_task
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("Cove setup_hook has no current asyncio task")
        _client_run_task = task
        loop = asyncio.get_running_loop()
        try:
            loop.add_signal_handler(signal.SIGTERM, _request_shutdown)
        except NotImplementedError:
            # Windows event loops have no signal handlers; Ctrl+C still stops client.run().
            pass
        await asyncio.get_running_loop().run_in_executor(None, _sweep_orphaned_tmpdirs)
        spawn_tracked(self._periodic_temp_sweep())
        spawn_tracked(self._periodic_cache_flush())
        guild = discord.Object(id=GUILD_ID)
        self.tree.copy_global_to(guild=guild)
        await self._sync_tree_with_timeout(guild, "Primary")
        for friend_guild_id in sorted(EFFECTIVE_FRIEND_GUILD_IDS - {GUILD_ID}):
            friend_guild = discord.Object(id=friend_guild_id)
            self.tree.copy_global_to(guild=friend_guild)
            await self._sync_tree_with_timeout(friend_guild, "Friend")

    async def on_ready(self):
        global _ytdlp_admin_warning_sent
        log.info("[Cove] Logged in as %s (ID: %d)", self.user, self.user.id)
        _get_http_session()
        await self.change_presence(
            activity=discord.Activity(
                type=discord.ActivityType.watching,
                name="for links & /download",
            )
        )
        ytdlp_ok, ytdlp_message = _ytdlp_version_status
        if not ytdlp_ok and not _ytdlp_admin_warning_sent:
            guild = self.get_guild(GUILD_ID)
            owner = guild.owner if guild and guild.owner else None
            if owner is None and guild and guild.owner_id:
                try:
                    owner = await guild.fetch_member(guild.owner_id)
                except discord.HTTPException:
                    owner = None
            if owner is not None:
                try:
                    await owner.send(f"Cove warning: {ytdlp_message}")
                    _ytdlp_admin_warning_sent = True
                except discord.HTTPException as e:
                    log.warning("[Cove] Could not DM yt-dlp warning to guild owner: %s", e)

    async def close(self):
        global _shutting_down
        _shutting_down = True
        if self._close_future is None:
            close_future = asyncio.get_running_loop().create_future()
            self._close_future = close_future

            async def finish_close():
                try:
                    # Stop background/processing tasks before tearing down the shared
                    # sessions they may still be using.
                    pending = [t for t in _active_tasks if not t.done()]
                    for task in pending:
                        task.cancel()
                    if pending:
                        try:
                            await asyncio.wait_for(
                                asyncio.gather(*pending, return_exceptions=True), timeout=10
                            )
                        except asyncio.TimeoutError:
                            log.warning("[Cove] Some background tasks did not stop within 10s.")
                    if _cache_write_queue:
                        try:
                            await asyncio.get_running_loop().run_in_executor(None, _flush_cache_writes)
                        except Exception as e:
                            log.warning("[Cove] Final cache flush failed: %s", e)
                    try:
                        await _close_http_session()
                    except Exception as e:
                        log.warning("[Cove] HTTP session close failed: %s", e)
                    await super(CoveBot, self).close()
                except BaseException as e:
                    close_future.set_exception(e)
                    close_future.exception()  # Avoid an unobserved error if no other caller awaited it.
                else:
                    close_future.set_result(None)

            asyncio.create_task(finish_close())

        close_future = self._close_future

        async def wait_for_close():
            cancelled = False
            while not close_future.done():
                try:
                    await asyncio.shield(close_future)
                except asyncio.CancelledError:
                    cancelled = True
            await asyncio.shield(close_future)
            if cancelled:
                raise asyncio.CancelledError

        await wait_for_close()

    async def on_message(self, message: discord.Message):
        if message.author.bot:
            return

        if is_friend_server(message.guild):
            prune_neet_skips()
        if is_friend_server(message.guild) and (message.guild.id, message.author.id) in _friend_neet_skip_users:
            _friend_neet_skip_users.pop((message.guild.id, message.author.id), None)
            log.info("[Cove] /neet skipped next friend message from %s", message.author)
            return

        if is_friend_server(message.guild) and message.reference and self.user:
            try:
                referenced = message.reference.resolved
                if referenced is None and message.reference.message_id:
                    referenced = await message.channel.fetch_message(message.reference.message_id)
                if isinstance(referenced, discord.Message) and referenced.author.id == self.user.id:
                    content = message.content.strip()
                    if content:
                        prune_friend_posts()
                        entry = _friend_posts.get(referenced.id)
                        if entry is None:
                            pass
                        else:
                            target_user_id, _ = entry
                            replier_name = message.author.display_name
                            await message.channel.send(
                                content=f"<@{target_user_id}> **{replier_name}**: {content}",
                                reference=referenced,
                                allowed_mentions=discord.AllowedMentions(
                                    users=[discord.Object(id=target_user_id)], everyone=False, roles=False
                                ),
                            )
                            try:
                                await message.delete()
                            except discord.HTTPException:
                                pass
                            return
            except discord.HTTPException:
                pass

        url = extract_supported_url(message.content)
        if not url:
            return

        if not _check_user_rate_limit(message.author.id):
            log.warning("[security] Rate limit hit for user %d in #%s", message.author.id, message.channel)
            return

        if message.guild and message.guild.me:
            perms_ok, missing = _check_bot_permissions(message.channel, message.guild.me)
            if not perms_ok:
                log.warning("[security] Missing permissions in #%s: %s", message.channel, missing)
                return

        if not mark_source_message_processing(message.id):
            log.info("[dedup] Skipping already-processed Discord message: %s", message.id)
            return

        log.info("[Cove] Auto-triggered by %s in #%s: %s", message.author, message.channel, url)

        try:
            await message.add_reaction("\u23f3")
        except discord.HTTPException:
            pass

        display_name   = message.author.display_name
        author_id      = message.author.id
        friend_mode    = is_friend_server(message.guild)
        extra_mentions = extract_extra_mentions(message.content)
        mention_names  = {user.id: user.display_name for user in message.mentions}

        if friend_mode:
            attribution = friend_target_post_content(extra_mentions, mention_names)
            if not attribution:
                attribution = friend_post_content(display_name, extra_mentions)
        else:
            attribution = f"<@{author_id}> posted:"
            if extra_mentions:
                attribution += f" {extra_mentions}"

        async def register_rewrite_post(sent):
            """Same follow-ups as a video post: friend replies relay, main-server poster gets the delete reaction."""
            if friend_mode:
                prune_friend_posts()
                _friend_posts[sent.id] = (author_id, monotonic() + FRIEND_POST_TTL_SECONDS)
                return
            prune_deletable()
            _deletable[sent.id] = (author_id, monotonic() + DELETE_TTL_SECONDS)
            try:
                await sent.add_reaction("❌")
            except discord.HTTPException:
                pass

        async def on_success(filepath: str):
            try:
                await message.remove_reaction("\u23f3", self.user)
            except discord.HTTPException:
                pass

            if friend_mode:
                content = friend_target_post_content(extra_mentions, mention_names)
                if not content:
                    content = friend_post_content(display_name, extra_mentions)
                sent = await send_file_with_retry(
                    message.channel.send,
                    filepath,
                    send_kwargs={
                        "content": content,
                        "allowed_mentions": discord.AllowedMentions(users=False, everyone=False, roles=False),
                    },
                )
                prune_friend_posts()
                _friend_posts[sent.id] = (author_id, monotonic() + FRIEND_POST_TTL_SECONDS)
                try:
                    await message.delete()
                except discord.HTTPException:
                    pass

            else:
                content = f"<@{author_id}> posted:"
                if extra_mentions:
                    content += f" {extra_mentions}"

                sent = await send_file_with_retry(
                    message.channel.send,
                    filepath,
                    send_kwargs={
                        "content": content,
                        "allowed_mentions": discord.AllowedMentions(users=False, everyone=False, roles=False),
                    },
                )

                prune_deletable()
                _deletable[sent.id] = (author_id, monotonic() + DELETE_TTL_SECONDS)

                try:
                    await sent.add_reaction("\u274c")
                except discord.HTTPException:
                    pass

                if author_id in WHITELIST_IDS:
                    try:
                        await message.delete()
                    except discord.HTTPException:
                        pass

        async def on_no_video(log_text: str = ""):
            try:
                await message.remove_reaction("\u23f3", self.user)
            except discord.HTTPException:
                pass
            if await send_instagram_link_rewrite(
                message, url, log_text, attribution, register_rewrite_post
            ):
                return
            if await send_instagram_image_rewrite(
                message, url, log_text, attribution, register_rewrite_post
            ):
                return
            vx_url = reddit_vxreddit_url_from_log(log_text)
            if vx_url:
                try:
                    await send_attributed_link(message, vx_url, attribution, register_rewrite_post)
                except discord.HTTPException as e:
                    log.warning("[cove] Failed to send vxreddit rewrite: %s", e)
                else:
                    try:
                        await message.delete()
                    except discord.HTTPException:
                        pass
                return
            reddit_gif_url = reddit_gif_url_from_log(log_text)
            if reddit_gif_url:
                await send_reddit_gif_repost(message, reddit_gif_url, attribution, register_rewrite_post)
                return
            gallery_urls = reddit_gallery_urls_from_log(log_text)
            if gallery_urls:
                if friend_mode:
                    gallery_content = friend_target_post_content(extra_mentions, mention_names)
                    if not gallery_content:
                        gallery_content = friend_post_content(display_name, extra_mentions)
                else:
                    gallery_content = f"<@{author_id}> posted:"
                    if extra_mentions:
                        gallery_content += f" {extra_mentions}"
                sent_gallery = await send_reddit_gallery(message, gallery_urls, gallery_content)
                if sent_gallery is not None:
                    if friend_mode:
                        prune_friend_posts()
                        for sent in sent_gallery:
                            _friend_posts[sent.id] = (author_id, monotonic() + FRIEND_POST_TTL_SECONDS)
                    else:
                        prune_deletable()
                        for sent in sent_gallery:
                            _deletable[sent.id] = (author_id, monotonic() + DELETE_TTL_SECONDS)
                            try:
                                await sent.add_reaction("❌")
                            except discord.HTTPException:
                                pass
                        if author_id in WHITELIST_IDS:
                            try:
                                await message.delete()
                            except discord.HTTPException:
                                pass
                else:
                    vx_url = replace_hostname(url, "vxreddit.com")
                    log.info("[cove] Gallery send failed, falling back to vxreddit rewrite: %s", vx_url)
                    try:
                        await send_attributed_link(message, vx_url, attribution, register_rewrite_post)
                    except discord.HTTPException as e:
                        log.warning("[cove] Failed to send vxreddit fallback: %s", e)
                    else:
                        try:
                            await message.delete()
                        except discord.HTTPException:
                            pass
                return
            reddit_image_url_from_output = reddit_image_url_from_log(log_text)
            if reddit_image_url_from_output:
                if friend_mode:
                    img_content = friend_target_post_content(extra_mentions, mention_names)
                    if not img_content:
                        img_content = friend_post_content(display_name, extra_mentions)
                else:
                    img_content = f"<@{author_id}> posted:"
                    if extra_mentions:
                        img_content += f" {extra_mentions}"
                sent = await send_reddit_image_repost(message, reddit_image_url_from_output, img_content)
                if sent is not None:
                    if friend_mode:
                        prune_friend_posts()
                        _friend_posts[sent.id] = (author_id, monotonic() + FRIEND_POST_TTL_SECONDS)
                    else:
                        prune_deletable()
                        _deletable[sent.id] = (author_id, monotonic() + DELETE_TTL_SECONDS)
                        try:
                            await sent.add_reaction("❌")
                        except discord.HTTPException:
                            pass
                        if author_id in WHITELIST_IDS:
                            try:
                                await message.delete()
                            except discord.HTTPException:
                                pass

        async def on_too_big(duration_str: str):
            try:
                await message.remove_reaction("\u23f3", self.user)
            except discord.HTTPException:
                pass
            msg = f"Video too big {NYO_EMOJI} ({duration_str}, max {MAX_DURATION_SECONDS // 60}min)"
            try:
                await message.reply(msg, mention_author=False)
            except discord.HTTPException:
                await message.channel.send(msg)

        async def on_error(msg: str):
            try:
                await message.remove_reaction("\u23f3", self.user)
            except discord.HTTPException:
                pass
            try:
                await message.reply(f"\u274c {msg}", mention_author=False)
            except discord.HTTPException:
                try:
                    await message.channel.send(f"\u274c {msg}")
                except discord.HTTPException as e:
                    log.warning("[cove] Could not deliver error reply: %s", e)

        spawn_tracked(
            process_url(url, message.guild, on_success, on_error, on_too_big, on_no_video)
        )

    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        """Main server only: let the original poster delete the bot's video message via ❌."""
        if payload.user_id == self.user.id:
            return
        if str(payload.emoji) != "\u274c":
            return

        prune_deletable()
        entry = _deletable.get(payload.message_id)
        if entry is None:
            return

        original_poster_id, _ = entry

        if payload.user_id != original_poster_id:
            channel = self.get_channel(payload.channel_id)
            if channel:
                try:
                    msg = await channel.fetch_message(payload.message_id)
                    user = await self.fetch_user(payload.user_id)
                    await msg.remove_reaction("\u274c", user)
                except discord.HTTPException:
                    pass
            return

        channel = self.get_channel(payload.channel_id)
        if channel:
            try:
                msg = await channel.fetch_message(payload.message_id)
                await msg.delete()
                _deletable.pop(payload.message_id, None)
            except discord.HTTPException:
                pass


client = CoveBot()


@client.tree.command(
    name="download",
    description="Download and compress a video from any supported site",
)
@app_commands.describe(
    url="The video URL to download",
    resolution="YouTube resolution for this download only",
)
@app_commands.choices(resolution=[
    app_commands.Choice(name="360p", value="360"),
    app_commands.Choice(name="480p", value="480"),
    app_commands.Choice(name="720p", value="720"),
    app_commands.Choice(name="1080p", value="1080"),
    app_commands.Choice(name="1440p", value="1440"),
    app_commands.Choice(name="2160p", value="2160"),
])
async def download_cmd(
    interaction: discord.Interaction,
    url: str,
    resolution: app_commands.Choice[str] | None = None,
):
    ok, err = _validate_manual_url_syntax(url)
    if not ok:
        try:
            await interaction.response.send_message(f"\u274c {err}", ephemeral=True)
        except (discord.errors.NotFound, discord.errors.HTTPException):
            pass
        return

    if not _check_user_rate_limit(interaction.user.id):
        try:
            await interaction.response.send_message(
                "\u274c You're sending too many requests. Please wait a moment.",
                ephemeral=True,
            )
        except (discord.errors.NotFound, discord.errors.HTTPException):
            pass
        return

    try:
        await interaction.response.defer(thinking=True)
    except (discord.errors.NotFound, discord.errors.HTTPException):
        return

    # DNS resolution can exceed Discord's 3s ack window, so it runs after defer.
    ok, err = await _validate_manual_url_dns(url)
    if not ok:
        try:
            await interaction.followup.send(f"❌ {err}")
        except (discord.errors.NotFound, discord.errors.HTTPException):
            pass
        return

    friend_mode = is_friend_server(interaction.guild)
    poster_id   = interaction.user.id

    async def on_success(filepath: str):
        if friend_mode:
            sent = await send_file_with_retry(
                interaction.followup.send,
                filepath,
                send_kwargs={
                    "content": friend_post_content(interaction.user.display_name, ""),
                },
            )
            prune_friend_posts()
            _friend_posts[sent.id] = (poster_id, monotonic() + FRIEND_POST_TTL_SECONDS)
        else:
            await send_file_with_retry(interaction.followup.send, filepath)

    async def on_error(msg: str):
        await interaction.followup.send(f"\u274c {msg}")

    async def on_no_video(log_text: str = ""):
        if log_text.strip() == INFLIGHT_MARKER:
            await interaction.followup.send(
                "\u23f3 That link is already being processed - the result will be posted shortly."
            )
            return
        instagram_link = rewrite_instagram_link_url(url, log_text)
        if instagram_link:
            await interaction.followup.send(instagram_link)
            return
        instagram_rewrite = rewrite_instagram_image_url(url, log_text)
        if instagram_rewrite:
            await interaction.followup.send(instagram_rewrite)
            return
        vx_url = reddit_vxreddit_url_from_log(log_text)
        if vx_url:
            await interaction.followup.send(vx_url)
            return
        reddit_gif = reddit_gif_url_from_log(log_text)
        if reddit_gif:
            await interaction.followup.send(reddit_gif)
            return
        gallery_urls = reddit_gallery_urls_from_log(log_text)
        if gallery_urls:
            sent_gallery = await _send_image_gallery_files(
                interaction.followup.send,
                interaction.guild,
                gallery_urls,
                headers={"User-Agent": REDDIT_UA},
                log_prefix="[reddit-gallery]",
            )
            if sent_gallery is None:
                await interaction.followup.send(replace_hostname(url, "vxreddit.com"))
            return
        reddit_image = reddit_image_url_from_log(log_text)
        if reddit_image:
            await interaction.followup.send(reddit_image)
            return
        await interaction.followup.send("\u274c No video found at that link.")

    async def on_too_big(duration_str: str):
        await interaction.followup.send(
            f"Video too big {NYO_EMOJI} ({duration_str}, max {MAX_DURATION_SECONDS // 60}min)"
        )

    task = spawn_tracked(process_url(
        url,
        interaction.guild,
        on_success,
        on_error,
        on_too_big=on_too_big,
        on_no_video=on_no_video,
        youtube_quality=resolution.value if resolution else None,
    ))
    await task


@client.tree.command(
    name="audio",
    description="Download an MP3 audio file from any supported site",
)
@app_commands.describe(url="The video URL to extract audio from")
async def audio_cmd(interaction: discord.Interaction, url: str):
    ok, err = _validate_manual_url_syntax(url)
    if not ok:
        try:
            await interaction.response.send_message(f"\u274c {err}", ephemeral=True)
        except (discord.errors.NotFound, discord.errors.HTTPException):
            pass
        return

    if not _check_user_rate_limit(interaction.user.id):
        try:
            await interaction.response.send_message(
                "\u274c You're sending too many requests. Please wait a moment.",
                ephemeral=True,
            )
        except (discord.errors.NotFound, discord.errors.HTTPException):
            pass
        return

    try:
        await interaction.response.defer(thinking=True)
    except (discord.errors.NotFound, discord.errors.HTTPException):
        return

    # DNS resolution can exceed Discord's 3s ack window, so it runs after defer.
    ok, err = await _validate_manual_url_dns(url)
    if not ok:
        try:
            await interaction.followup.send(f"❌ {err}")
        except (discord.errors.NotFound, discord.errors.HTTPException):
            pass
        return

    friend_mode = is_friend_server(interaction.guild)
    poster_id   = interaction.user.id

    async def on_success(filepath: str):
        if friend_mode:
            sent = await send_file_with_retry(
                interaction.followup.send,
                filepath,
                send_kwargs={
                    "content": friend_post_content(interaction.user.display_name, ""),
                },
            )
            prune_friend_posts()
            _friend_posts[sent.id] = (poster_id, monotonic() + FRIEND_POST_TTL_SECONDS)
        else:
            await send_file_with_retry(interaction.followup.send, filepath)

    async def on_error(msg: str):
        await interaction.followup.send(f"\u274c {msg}")

    async def on_no_video(log_text: str = ""):
        if log_text.strip() == INFLIGHT_MARKER:
            await interaction.followup.send(
                "\u23f3 That link is already being processed - the result will be posted shortly."
            )
            return
        await interaction.followup.send("\u274c No audio found at that link.")

    async def on_too_big(size_str: str):
        await interaction.followup.send(
            f"Audio too big {NYO_EMOJI} ({size_str}, max {get_target_mb(interaction.guild)}MB)"
        )

    task = spawn_tracked(process_audio_url(
        url,
        interaction.guild,
        on_success,
        on_error,
        on_too_big=on_too_big,
        on_no_video=on_no_video,
    ))
    await task


@client.tree.command(
    name="clip",
    description="Download a specific time range from a video",
)
@app_commands.describe(
    url="The video URL to clip",
    start="Start time (e.g. 1:30, 90, 0:05)",
    end="End time (e.g. 2:00, 120, 0:30)",
)
async def clip_cmd(interaction: discord.Interaction, url: str, start: str, end: str):
    ok, err = _validate_manual_url_syntax(url)
    if not ok:
        try:
            await interaction.response.send_message(f"❌ {err}", ephemeral=True)
        except (discord.errors.NotFound, discord.errors.HTTPException):
            pass
        return

    start_sec = parse_timestamp(start)
    end_sec = parse_timestamp(end)
    if start_sec is None or end_sec is None:
        try:
            await interaction.response.send_message(
                "❌ Invalid timestamp format. Use e.g. `1:30` or `90`.",
                ephemeral=True,
            )
        except (discord.errors.NotFound, discord.errors.HTTPException):
            pass
        return

    if start_sec >= end_sec:
        try:
            await interaction.response.send_message(
                "❌ Start time must be before end time.", ephemeral=True,
            )
        except (discord.errors.NotFound, discord.errors.HTTPException):
            pass
        return

    clip_duration = end_sec - start_sec
    if clip_duration > MAX_DURATION_SECONDS:
        try:
            await interaction.response.send_message(
                f"❌ Clip is too long ({clip_duration:.0f}s, max {MAX_DURATION_SECONDS // 60}min).",
                ephemeral=True,
            )
        except (discord.errors.NotFound, discord.errors.HTTPException):
            pass
        return

    if not _check_user_rate_limit(interaction.user.id):
        try:
            await interaction.response.send_message(
                "❌ You're sending too many requests. Please wait a moment.",
                ephemeral=True,
            )
        except (discord.errors.NotFound, discord.errors.HTTPException):
            pass
        return

    try:
        await interaction.response.defer(thinking=True)
    except (discord.errors.NotFound, discord.errors.HTTPException):
        return

    # DNS resolution can exceed Discord's 3s ack window, so it runs after defer.
    ok, err = await _validate_manual_url_dns(url)
    if not ok:
        try:
            await interaction.followup.send(f"❌ {err}")
        except (discord.errors.NotFound, discord.errors.HTTPException):
            pass
        return

    friend_mode = is_friend_server(interaction.guild)
    poster_id   = interaction.user.id

    async def on_success(filepath: str):
        if friend_mode:
            sent = await send_file_with_retry(
                interaction.followup.send,
                filepath,
                send_kwargs={
                    "content": friend_post_content(interaction.user.display_name, ""),
                },
            )
            prune_friend_posts()
            _friend_posts[sent.id] = (poster_id, monotonic() + FRIEND_POST_TTL_SECONDS)
        else:
            await send_file_with_retry(interaction.followup.send, filepath)

    async def on_error(msg: str):
        await interaction.followup.send(f"❌ {msg}")

    async def on_no_video(log_text: str = ""):
        if log_text.strip() == INFLIGHT_MARKER:
            await interaction.followup.send(
                "⏳ That link is already being processed - the result will be posted shortly."
            )
            return
        await interaction.followup.send("❌ No video found at that link.")

    task = spawn_tracked(process_clip_url(
        url,
        interaction.guild,
        start_sec,
        end_sec,
        on_success,
        on_error,
        on_no_video=on_no_video,
    ))
    await task


@client.tree.command(
    name="gif",
    description="Convert a video to a high-quality GIF (max 10s)",
)
@app_commands.describe(url="The video URL to convert to GIF")
async def gif_cmd(interaction: discord.Interaction, url: str):
    ok, err = _validate_manual_url_syntax(url)
    if not ok:
        try:
            await interaction.response.send_message(f"❌ {err}", ephemeral=True)
        except (discord.errors.NotFound, discord.errors.HTTPException):
            pass
        return

    if not _check_user_rate_limit(interaction.user.id):
        try:
            await interaction.response.send_message(
                "❌ You're sending too many requests. Please wait a moment.",
                ephemeral=True,
            )
        except (discord.errors.NotFound, discord.errors.HTTPException):
            pass
        return

    try:
        await interaction.response.defer(thinking=True)
    except (discord.errors.NotFound, discord.errors.HTTPException):
        return

    # DNS resolution can exceed Discord's 3s ack window, so it runs after defer.
    ok, err = await _validate_manual_url_dns(url)
    if not ok:
        try:
            await interaction.followup.send(f"❌ {err}")
        except (discord.errors.NotFound, discord.errors.HTTPException):
            pass
        return

    friend_mode = is_friend_server(interaction.guild)
    poster_id   = interaction.user.id

    async def on_success(filepath: str):
        if friend_mode:
            sent = await send_file_with_retry(
                interaction.followup.send,
                filepath,
                send_kwargs={
                    "content": friend_post_content(interaction.user.display_name, ""),
                },
            )
            prune_friend_posts()
            _friend_posts[sent.id] = (poster_id, monotonic() + FRIEND_POST_TTL_SECONDS)
        else:
            await send_file_with_retry(interaction.followup.send, filepath)

    async def on_error(msg: str):
        await interaction.followup.send(f"❌ {msg}")

    async def on_no_video(log_text: str = ""):
        if log_text.strip() == INFLIGHT_MARKER:
            await interaction.followup.send(
                "⏳ That link is already being processed - the result will be posted shortly."
            )
            return
        await interaction.followup.send("❌ No video found at that link.")

    task = spawn_tracked(process_gif_url(
        url,
        interaction.guild,
        on_success,
        on_error,
        on_no_video=on_no_video,
    ))
    await task


@client.tree.command(
    name="status",
    description="Show Cove queue status",
)
async def status_cmd(interaction: discord.Interaction):
    running, waiting = _job_queue_status()
    work_snapshot = tuple((job.kind, job.state) for job in _work_jobs.values())
    counts = {
        kind: (sum(item == (kind, "queued") for item in work_snapshot),
               sum(item == (kind, "running") for item in work_snapshot))
        for kind in ("video", "audio", "clip", "gif")
    }
    shared_work = len(_shared_jobs)
    await interaction.response.send_message(
        (
            f"Running: **{running}/{MAX_CONCURRENT_JOBS}**\n"
            f"Waiting: **{waiting}/{MAX_QUEUED_JOBS}**\n"
            f"Processing - Video: queued={counts['video'][0]} running={counts['video'][1]}\n"
            f"Processing - Audio: queued={counts['audio'][0]} running={counts['audio'][1]}\n"
            f"Processing - Clip: queued={counts['clip'][0]} running={counts['clip'][1]}\n"
            f"Processing - Gif: queued={counts['gif'][0]} running={counts['gif'][1]}\n"
            f"Shared work: {shared_work}"
        ),
        ephemeral=True,
    )


@client.tree.command(
    name="help",
    description="Show Cove commands",
)
async def help_cmd(interaction: discord.Interaction):
    commands = [
        "`/download url [resolution]` - download and compress a video",
        "`/audio url` - extract MP3 audio",
        "`/clip url start end` - download a clip",
        "`/gif url` - convert a short video to GIF",
        "`/status` - show queue status",
        "`/quality [resolution]` - admin YouTube default quality",
        "`/health` - admin runtime self-check",
    ]
    if is_friend_server(interaction.guild):
        commands.append("`/neet` - friend-server cooldown")
    await interaction.response.send_message("\n".join(commands), ephemeral=True)


@client.tree.command(
    name="health",
    description="Run an admin-only self-check for Cove dependencies and runtime state",
)
@app_commands.default_permissions(administrator=True)
@app_commands.check(is_admin_interaction)
async def health_cmd(interaction: discord.Interaction):
    if not ADMIN_HEALTH_COMMAND:
        await interaction.response.send_message("\u274c Health checks are disabled.", ephemeral=True)
        return
    try:
        await interaction.response.defer(ephemeral=True, thinking=True)
    except (discord.errors.NotFound, discord.errors.HTTPException):
        return
    report = await asyncio.to_thread(build_health_report)
    await interaction.followup.send(f"```text\n{report[:1800]}\n```", ephemeral=True)


@health_cmd.error
async def health_cmd_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CheckFailure):
        try:
            await interaction.response.send_message("\u274c Admins only.", ephemeral=True)
        except (discord.errors.NotFound, discord.errors.HTTPException):
            pass
        return
    raise error


@client.tree.command(
    name="quality",
    description="Set the YouTube download quality (360p-1080p)",
)
@app_commands.default_permissions(administrator=True)
@app_commands.check(is_admin_interaction)
@app_commands.describe(resolution="Resolution to use, or leave empty to see the current setting")
@app_commands.choices(resolution=[
    app_commands.Choice(name="360p", value="360"),
    app_commands.Choice(name="480p", value="480"),
    app_commands.Choice(name="720p", value="720"),
    app_commands.Choice(name="1080p", value="1080"),
])
async def quality_cmd(
    interaction: discord.Interaction,
    resolution: app_commands.Choice[str] | None = None,
):
    if resolution is None:
        await interaction.response.send_message(
            f"\U0001f3ac Current YouTube quality: **{get_youtube_quality()}p**.", ephemeral=True
        )
        return
    await asyncio.to_thread(set_youtube_quality, resolution.value)
    await interaction.response.send_message(
        f"\u2705 YouTube quality set to **{resolution.name}**.", ephemeral=True
    )


@quality_cmd.error
async def quality_cmd_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CheckFailure):
        try:
            await interaction.response.send_message("\u274c Admins only.", ephemeral=True)
        except (discord.errors.NotFound, discord.errors.HTTPException):
            pass
        return
    raise error


if EFFECTIVE_FRIEND_GUILD_IDS:
    @client.tree.command(
        name="neet",
        description="Ignore your next message in the friend server",
        guilds=[discord.Object(id=g) for g in sorted(EFFECTIVE_FRIEND_GUILD_IDS)],
    )
    async def neet_cmd(interaction: discord.Interaction):
        if not is_friend_server(interaction.guild):
            await interaction.response.send_message(
                "\u274c This command is only available in the friend server.",
                ephemeral=True,
            )
            return

        prune_neet_skips()
        _friend_neet_skip_users[(interaction.guild.id, interaction.user.id)] = monotonic() + NEET_TTL_SECONDS
        await interaction.response.send_message(
            "Got it. I will ignore your next message.",
            ephemeral=True,
        )


if __name__ == "__main__":
    try:
        client.run(TOKEN)
    except asyncio.CancelledError:
        if not _shutdown_requested:
            raise
        log.info("[Cove] Shutdown complete.")
