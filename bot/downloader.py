"""Media download logic powered by yt-dlp."""

from __future__ import annotations

import copy
import logging
import re
import shutil
import subprocess
import threading
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import httpx
import yt_dlp
from yt_dlp.utils import DownloadError

from bot.config import (
    DOWNLOAD_DIR,
    FFMPEG_THREADS,
    INSTAGRAM_MIN_INTERVAL,
    MAX_VIDEO_HEIGHT,
    STANDARD_UPLOAD_LIMIT,
    YTDLP_PROXY,
    get_cookies_file,
    get_download_size_cap,
    get_max_file_size,
    get_max_filesize_label,
    large_upload_enabled,
)
from bot.messages import detect_platform
from bot.fast_download import (
    download_http,
    make_client,
    ytdlp_http_candidate,
    ytdlp_http_headers,
)

try:
    from bot.jobs import CancelCheck, DownloadCancelledError
except ImportError:  # pragma: no cover
    CancelCheck = Callable[[], None]
    DownloadCancelledError = RuntimeError

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[str], None]

_DIRECT_URL_SKIP = (
    "youtube.com",
    "youtu.be",
    "spotify.com",
    "open.spotify.com",
    "music.apple.com",
    "deezer.com",
    # TikTok CDN needs session cookies Telegram cannot send
    "tiktok.com",
    # Adult CDNs usually block Telegram's fetchers
    "pornhub.com",
    "xvideos.com",
    "xhamster.com",
    "redtube.com",
    "xnxx.com",
    "spankbang.com",
    "eporner.com",
    "youporn.com",
    "tube8.com",
    "beeg.com",
    "beeg.site",
    "beeg.team",
)

_TIKTOK_HOSTS = ("tiktok.com",)

# A single shared+cached YoutubeDL instance behind a mutex used to fully
# serialize every Instagram extraction bot-wide — confirmed live in
# production that this makes an innocent concurrent request queue up
# behind an unrelated, unlucky one that hit a 429 and is sitting through
# yt-dlp's own ~37s retry-with-backoff, even though the queued request's
# own extraction takes under a second once unblocked. A small bounded
# semaphore instead caps concurrency (avoids hammering Instagram with
# unlimited parallel requests, which would itself invite more 429s) without
# letting one slow request block everyone. Each concurrent call gets its
# own fresh YoutubeDL instance (cheap, local, no network I/O) rather than
# sharing one — sidesteps any question of whether concurrent
# extract_info() calls on the same instance are actually safe.
_INSTAGRAM_CONCURRENCY = 2
_instagram_semaphore = threading.Semaphore(_INSTAGRAM_CONCURRENCY)
_instagram_throttle_lock = threading.Lock()
_last_instagram_request = 0.0

_RETRY_DELAYS = (2, 5, 10, 20)


class FileTooLargeError(RuntimeError):
    """Raised when media exceeds Telegram's upload limit."""

    def __init__(self, size: int | None, *, tried_lower_quality: bool = False) -> None:
        self.size = size
        self.tried_lower_quality = tried_lower_quality
        if size:
            super().__init__(
                f"This file is {_format_size(size)} — Telegram bots can only send up to "
                f"{_format_size(get_max_file_size())}. Try a shorter clip."
            )
        else:
            super().__init__(
                f"This file exceeds Telegram's {_format_size(get_max_file_size())} limit. "
                "Try a shorter clip or lower-quality source."
            )


@dataclass
class AlbumItem:
    kind: str  # "image" | "video"
    path: Path | None = None
    url: str | None = None
    file_size: int | None = None


@dataclass
class MediaResult:
    title: str
    is_audio: bool
    file_size: int | None
    direct_url: str | None = None
    file_path: Path | None = None
    used_direct: bool = False
    cached_info: dict | None = None
    telegram_file_id: str | None = None
    is_image: bool = False
    album: list[AlbumItem] | None = None
    uploader: str | None = None
    telegram_url_fallback: Callable[[ProgressCallback | None, CancelCheck | None], MediaResult] | None = None
    performer: str | None = None
    duration: int | None = None
    thumbnail_path: Path | None = None

    @property
    def needs_cleanup(self) -> bool:
        if self.file_path is not None or self.thumbnail_path is not None:
            return True
        if self.album:
            return any(item.path is not None for item in self.album)
        return False


def extract_urls(text: str) -> list[str]:
    """Extract supported URLs from plain text."""
    from bot.urls import extract_urls as _extract

    return _extract(text)


def resolve_media(
    url: str,
    progress_callback: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
    *,
    force_audio: bool = False,
    display_title: str | None = None,
    max_height: int | None = None,
    prefer_telegram_url: bool = False,
) -> MediaResult:
    """Single-pass: extract once, then direct-send or download (no double fetch).

    When max_height is set (quality picker), skip CDN platform shortcuts and
    download via yt-dlp at that height.

    Extraction priority: yt-dlp is primary only for YouTube — it's the
    best-maintained extractor there. Everywhere else, this bot's own
    extractors go first (Spotify/Instagram-photos/X/Pinterest/TikTok above,
    then bot/fallback.py's own-extractor-first pre-pass below for
    everything else), with yt-dlp as the fallback if ours doesn't find
    anything. bot/fallback.py's generic OG/JSON-LD scrape also covers sites
    with no dedicated extractor at all.
    """
    original_url = url
    is_yt_music = "music.youtube.com" in url.lower()
    url = _normalize_media_url(url)
    quality_download = max_height is not None
    instagram_url = _is_instagram_url(url)
    if instagram_url:
        from bot.instagram import resolve_instagram_share

        url = resolve_instagram_share(url, cancel_check=cancel_check)

    # Spotify is DRM in yt-dlp — resolve via SoundCloud / mirrors instead
    if (
        not force_audio
        and not quality_download
        and not url.startswith(("ytsearch", "scsearch"))
    ):
        from bot.spotify import (
            is_spotify_url,
            is_youtube_playlist_url,
            resolve_spotify_via_youtube,
            resolve_youtube_playlist_audio,
        )
        from bot.twitter import is_x_url, resolve_x_post
        from bot.pinterest import is_pinterest_url, resolve_pinterest

        if is_spotify_url(url):
            return resolve_spotify_via_youtube(
                url,
                progress_callback=progress_callback,
                cancel_check=cancel_check,
            )
        if is_youtube_playlist_url(url):
            return resolve_youtube_playlist_audio(
                url,
                progress_callback=progress_callback,
                cancel_check=cancel_check,
            )
        if instagram_url:
            from bot.instagram import resolve_instagram_post

            result = resolve_instagram_post(
                url, progress_callback=progress_callback, cancel_check=cancel_check,
                prefer_telegram_url=prefer_telegram_url,
            )
            if result:
                return result
        # X photos / videos via syndication CDN
        if is_x_url(url):
            post = _resolve_cdn_provider(
                resolve_x_post, url, "X", ("twimg.com",),
                progress_callback, cancel_check,
            )
            if post:
                return post
        # Pinterest pins (yt-dlp often misses still images)
        if is_pinterest_url(url):
            pin = _resolve_cdn_provider(
                resolve_pinterest, url, "Pinterest", ("pinimg.com",),
                progress_callback, cancel_check,
            )
            if pin:
                return pin

    # TikTok CDN cookies are bound to the extract session — download in one pass
    if _is_tiktok_url(url) and not force_audio:
        return _resolve_tiktok(
            url,
            progress_callback=progress_callback,
            cancel_check=cancel_check,
            display_title=display_title,
        )

    # yt-dlp's hundreds of site extractors are best-maintained for YouTube;
    # everywhere else (especially sites that change their player markup
    # often, like adult sites), our own extractor in bot/fallback.py — kept
    # up to date against this bot's actual traffic rather than yt-dlp's
    # release cadence — gets tried FIRST, with yt-dlp as the fallback if it
    # doesn't find anything. Skipped for YouTube itself, explicit quality
    # picks (needs yt-dlp's format selection), audio-only requests, and
    # internal ytsearch/scsearch queries — same guard already used above
    # for the other own-resolver-first platforms (Spotify/Instagram/X/Pinterest).
    own_extractor_already_tried = instagram_url
    if (
        not instagram_url
        and not _is_youtube_url(url)
        and not _is_audio_url(url)
        and not force_audio
        and not quality_download
        and not url.startswith(("ytsearch", "scsearch"))
    ):
        own_extractor_already_tried = True
        own_job_id = uuid.uuid4().hex[:12]
        own_dir = DOWNLOAD_DIR / own_job_id
        own_dir.mkdir(parents=True, exist_ok=True)
        try:
            from bot.fallback import fallback_resolve

            result = fallback_resolve(
                url,
                own_dir,
                progress_callback=progress_callback,
                cancel_check=cancel_check,
            )
            if result.file_path and not result.is_audio and not result.album:
                result.file_path = _maybe_compress(
                    result.file_path,
                    is_audio=False,
                    progress_callback=progress_callback,
                    cancel_check=cancel_check,
                    source_url=url,
                )
                result.file_size = result.file_path.stat().st_size
            return result
        except DownloadCancelledError:
            _cleanup_job_dir(own_dir)
            raise
        except FileTooLargeError:
            _cleanup_job_dir(own_dir)
            raise
        except Exception as own_exc:
            _cleanup_job_dir(own_dir)
            logger.info("Own extractor found nothing for %s, trying yt-dlp: %s", url, own_exc)

    audio_preferred = force_audio or is_yt_music or _is_audio_url(url)
    job_id = uuid.uuid4().hex[:12]
    output_dir = DOWNLOAD_DIR / job_id
    output_dir.mkdir(parents=True, exist_ok=True)

    try:
        if cancel_check:
            cancel_check()
        if progress_callback:
            name, emoji = detect_platform(url)
            progress_callback(f"{emoji} <b>Extracting…</b>")

        if cancel_check:
            cancel_check()

        info, opts = _extract_with_size_limit(
            url,
            audio_preferred=audio_preferred,
            output_dir=output_dir,
            progress_callback=progress_callback,
            cancel_check=cancel_check,
            preferred_max_height=max_height,
        )

        title = display_title or info.get("title") or info.get("id") or "media"
        is_audio = _result_is_audio(info, url=url, audio_preferred=audio_preferred)

        # Prefer progressive CDN URLs for providers that support Telegram hotlinking.
        # Skip CDN short-circuit when user picked an explicit height.
        if not force_audio and not quality_download:
            direct_url = _direct_url_from_info(info, prefer_small=_is_instagram_url(url))
            if direct_url and not instagram_url and not _should_skip_direct_url(url):
                est = _estimate_size(info)
                logger.info(
                    "Trying CDN direct send for %s (size≈%s, is_audio=%s, cdn=%s)",
                    url,
                    _format_size(est) if est else "?",
                    is_audio,
                    (direct_url[:120] + "…") if len(direct_url) > 120 else direct_url,
                )
                return MediaResult(
                    title=title,
                    is_audio=is_audio,
                    file_size=_estimate_size(info),
                    direct_url=direct_url,
                    used_direct=True,
                    cached_info=copy.deepcopy(info),
                    uploader=_uploader_from_info(info),
                )

        if progress_callback:
            est = _estimate_size(info)
            _set_progress_expected_total(opts, est)
            if est:
                progress_callback(
                    f"⬇️ <b>Downloading…</b> (~{_format_size(est)} / {_format_size(get_max_file_size())} max)"
                )
            else:
                progress_callback("⬇️ <b>Starting download…</b>")

        if cancel_check:
            cancel_check()

        # TikTok CDN requires extract-session cookies — use yt-dlp's downloader.
        fast = None if _is_tiktok_url(url) else ytdlp_http_candidate(info, audio_preferred=audio_preferred)
        if fast:
            media_url, ext = fast
            dest = output_dir / f"download.{ext}"
            logger.info("Fast parallel HTTP download for %s", url)
            with make_client() as client:
                download_http(
                    client,
                    media_url,
                    dest,
                    referer=url,
                    extra_headers=ytdlp_http_headers(info),
                    progress_callback=progress_callback,
                    cancel_check=cancel_check,
                    skip_probe=_is_instagram_url(url),
                )
            downloaded = dest
        else:
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.process_info(copy.deepcopy(info))
            downloaded = _find_downloaded_file(output_dir)

        if not downloaded:
            raise RuntimeError("Download finished but no file was found.")

        is_audio = _result_is_audio(
            info, url=url, audio_preferred=audio_preferred, path=downloaded
        )

        if instagram_url and not is_audio:
            from bot.cdn_media import validate_media_file

            downloaded = validate_media_file(downloaded, "video")
        downloaded = _maybe_compress(
            downloaded,
            is_audio=is_audio,
            progress_callback=progress_callback,
            cancel_check=cancel_check,
            source_url=url,
        )
        file_size = downloaded.stat().st_size
        if file_size > get_max_file_size():
            raise FileTooLargeError(file_size, tried_lower_quality=True)

        if is_audio:
            downloaded = _ensure_telegram_audio(downloaded, output_dir)
        performer, duration, thumbnail_path = (
            _finalize_audio_metadata(
                downloaded,
                info,
                output_dir,
                title=title,
                display_title=display_title,
            )
            if is_audio
            else (None, None, None)
        )
        return MediaResult(
            title=title,
            is_audio=is_audio,
            file_size=file_size,
            file_path=downloaded,
            used_direct=False,
            uploader=_uploader_from_info(info),
            performer=performer,
            duration=duration,
            thumbnail_path=thumbnail_path,
        )
    except DownloadCancelledError:
        _cleanup_job_dir(output_dir)
        raise
    except FileTooLargeError:
        _cleanup_job_dir(output_dir)
        raise
    except Exception as exc:
        _cleanup_job_dir(output_dir)
        if instagram_url:
            _log_instagram_failure(url, "yt-dlp", "resolve", exc)
        else:
            logger.warning("yt-dlp failed for %s: %s — trying fallback", url, exc)

        # YouTube Music / Topic ids are often UNPLAYABLE — search for a match
        if (
            _is_youtube_url(url)
            and not url.startswith(("ytsearch", "scsearch"))
            and not force_audio
        ):
            from bot.spotify import (
                is_youtube_unavailable_error,
                resolve_unavailable_youtube,
            )

            if is_youtube_unavailable_error(exc):
                try:
                    return resolve_unavailable_youtube(
                        original_url,
                        progress_callback=progress_callback,
                        cancel_check=cancel_check,
                        prefer_audio=is_yt_music or audio_preferred,
                    )
                except Exception as yt_exc:
                    logger.warning(
                        "YouTube unavailable fallback failed for %s: %s",
                        original_url,
                        yt_exc,
                    )
                    raise yt_exc from exc

        # Already tried bot/fallback.py's own extractor before yt-dlp ran
        # (the own-extractor-first pre-pass above) and it found nothing —
        # retrying the exact same URL against the exact same extractor here
        # would just fail again the same way, so skip straight to the
        # remaining last-resort handling below instead of a wasted round-trip.
        if own_extractor_already_tried:
            logger.info("Skipping repeat own-extractor attempt for %s (already tried before yt-dlp)", url)
        else:
            job_id = uuid.uuid4().hex[:12]
            fallback_dir = DOWNLOAD_DIR / job_id
            fallback_dir.mkdir(parents=True, exist_ok=True)
            try:
                if progress_callback:
                    progress_callback("🔄 <b>Trying backup downloader…</b>")
                from bot.fallback import fallback_resolve

                result = fallback_resolve(
                    url,
                    fallback_dir,
                    progress_callback=progress_callback,
                    cancel_check=cancel_check,
                )
                if result.file_path and not result.is_audio and not result.album:
                    result.file_path = _maybe_compress(
                        result.file_path,
                        is_audio=False,
                        progress_callback=progress_callback,
                        cancel_check=cancel_check,
                        source_url=url,
                    )
                    result.file_size = result.file_path.stat().st_size
                return result
            except Exception as fb_exc:
                _cleanup_job_dir(fallback_dir)
                logger.warning("Fallback failed for %s: %s", url, fb_exc)

        if is_youtube_bot_check(exc):
            logger.warning(
                "YouTube bot-check (cookies=%s) for %s",
                get_cookies_file() or "none",
                url,
            )
            raise RuntimeError(youtube_bot_check_hint()) from exc
        if instagram_url:
            if is_instagram_login_required(exc):
                raise RuntimeError(instagram_login_hint()) from None
            raise RuntimeError("Instagram could not return playable media for this link.") from None
        raise exc


def _resolve_cdn_provider(resolve, url, provider, domains, progress_callback, cancel_check):
    from bot.cdn_media import download_slides

    output_dir = DOWNLOAD_DIR / uuid.uuid4().hex[:12]
    for attempt in (1, 2):
        result = resolve(url, progress_callback=progress_callback, cancel_check=cancel_check)
        if not result:
            return None
        slides = result.album or [
            AlbumItem(kind="image" if result.is_image else "video", url=result.direct_url),
        ]
        output_dir.mkdir(parents=True, exist_ok=True)
        finished = False
        try:
            local = download_slides(
                slides, output_dir, progress_callback, cancel_check,
                provider=provider, domains=domains, referer=url,
            )
            if result.album:
                result.album = local
            else:
                result.file_path = local[0].path
                result.direct_url = None
            result.file_size = sum(item.file_size for item in local)
            result.used_direct = False
            finished = True
            return result
        except (httpx.HTTPError, OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            if isinstance(exc, FileTooLargeError):
                raise
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            logger.warning(
                "platform=%s stage=cdn_download error=%s http_status=%s attempt=%d",
                provider, type(exc).__name__, status, attempt,
            )
            if status == 429:
                raise RuntimeError(f"{provider} is rate-limiting requests. Try again later.") from None
            if not (status in {401, 403, 404, 410, 500, 502, 503, 504}
                    or isinstance(exc, httpx.TransportError)):
                return None
        finally:
            if not finished:
                _cleanup_job_dir(output_dir)
    return None


def download_from_info(
    cached_info: dict,
    url: str,
    progress_callback: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
    *,
    max_height: int | None = None,
) -> MediaResult:
    """Download using a prior extract_info result — avoids slow re-lookup."""
    # Re-extract time-limited CDN URLs when a direct send fails.
    if _is_tiktok_url(url) or _is_instagram_url(url):
        return resolve_media(
            url,
            progress_callback=progress_callback,
            cancel_check=cancel_check,
        )

    # Quality pick: re-resolve at the chosen height (format string must match)
    if max_height is not None:
        return resolve_media(
            url,
            progress_callback=progress_callback,
            cancel_check=cancel_check,
            max_height=max_height,
            display_title=cached_info.get("title"),
        )

    audio_preferred = _is_audio_url(url)
    job_id = uuid.uuid4().hex[:12]
    output_dir = DOWNLOAD_DIR / job_id
    output_dir.mkdir(parents=True, exist_ok=True)

    opts = _build_ydl_opts(
        audio_preferred=audio_preferred,
        output_dir=output_dir,
        progress_callback=progress_callback,
        max_height=_height_from_info(cached_info),
        url=url,
        cancel_check=cancel_check,
    )

    title = cached_info.get("title") or cached_info.get("id") or "media"
    is_audio = _result_is_audio(cached_info, url=url, audio_preferred=audio_preferred)

    if progress_callback:
        est = _estimate_size(cached_info)
        _set_progress_expected_total(opts, est)
        if est:
            progress_callback(f"⬇️ <b>Downloading…</b> (~{_format_size(est)})")
        else:
            progress_callback("⬇️ <b>Downloading…</b>")

    if cancel_check:
        cancel_check()

    fast = None if _is_tiktok_url(url) else ytdlp_http_candidate(cached_info, audio_preferred=audio_preferred)
    if fast:
        media_url, ext = fast
        dest = output_dir / f"download.{ext}"
        with make_client() as client:
            download_http(
                client,
                media_url,
                dest,
                referer=url,
                extra_headers=ytdlp_http_headers(cached_info),
                progress_callback=progress_callback,
                cancel_check=cancel_check,
                skip_probe=_is_instagram_url(url),
            )
        downloaded = dest
    else:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.process_info(copy.deepcopy(cached_info))
        downloaded = _find_downloaded_file(output_dir)

    if not downloaded:
        raise RuntimeError("Download finished but no file was found.")

    is_audio = _result_is_audio(
        cached_info, url=url, audio_preferred=audio_preferred, path=downloaded
    )

    downloaded = _maybe_compress(
        downloaded,
        is_audio=is_audio,
        progress_callback=progress_callback,
        cancel_check=cancel_check,
        source_url=url,
    )
    file_size = downloaded.stat().st_size
    if file_size > get_max_file_size():
        cleanup_file(downloaded)
        raise FileTooLargeError(file_size, tried_lower_quality=True)

    if is_audio:
        downloaded = _ensure_telegram_audio(downloaded, output_dir)
    performer, duration, thumbnail_path = (
        _finalize_audio_metadata(
            downloaded,
            cached_info,
            output_dir,
            title=title,
        )
        if is_audio
        else (None, None, None)
    )
    return MediaResult(
        title=title,
        is_audio=is_audio,
        file_size=file_size,
        file_path=downloaded,
        used_direct=False,
        uploader=_uploader_from_info(cached_info),
        performer=performer,
        duration=duration,
        thumbnail_path=thumbnail_path,
    )


def download_media(
    url: str,
    progress_callback: ProgressCallback | None = None,
) -> MediaResult:
    """Full resolve fallback when no cached info is available."""
    return resolve_media(url, progress_callback)


def _resolve_tiktok(
    url: str,
    *,
    progress_callback: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
    display_title: str | None = None,
) -> MediaResult:
    """
    Extract and download TikTok in one yt-dlp session.

    CDN URLs require cookies set during extraction; a separate process_info
    on a new YoutubeDL instance gets HTTP 403.
    """
    job_id = uuid.uuid4().hex[:12]
    output_dir = DOWNLOAD_DIR / job_id
    output_dir.mkdir(parents=True, exist_ok=True)

    try:
        if cancel_check:
            cancel_check()
        if progress_callback:
            name, emoji = detect_platform(url)
            progress_callback(f"{emoji} <b>Downloading…</b>")

        last_exc: BaseException | None = None
        for height in _height_fallbacks():
            if cancel_check:
                cancel_check()
            opts = _build_ydl_opts(
                audio_preferred=False,
                output_dir=output_dir,
                progress_callback=progress_callback,
                max_height=height,
                url=url,
                cancel_check=cancel_check,
            )
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
            except DownloadError as exc:
                last_exc = exc
                if _is_format_unavailable(exc):
                    logger.warning("TikTok format retry at %dp: %s", height, exc)
                    continue
                raise

            if info is None:
                raise RuntimeError("Could not extract media information from this link.")
            info = _unwrap_search_or_single_entry(info, url)

            downloaded = _find_downloaded_file(output_dir)
            if not downloaded:
                raise RuntimeError("Download finished but no file was found.")

            title = display_title or info.get("title") or info.get("id") or "media"
            is_audio = False
            downloaded = _maybe_compress(
                downloaded,
                is_audio=is_audio,
                progress_callback=progress_callback,
                cancel_check=cancel_check,
                source_url=url,
            )
            file_size = downloaded.stat().st_size
            if file_size > get_max_file_size():
                downloaded.unlink(missing_ok=True)
                logger.info(
                    "TikTok file %s at %dp — trying lower quality",
                    _format_size(file_size),
                    height,
                )
                if progress_callback:
                    progress_callback(
                        f"⚠️ File is {_format_size(file_size)} "
                        f"(max {_format_size(get_max_file_size())}). "
                        f"<b>Trying lower quality…</b>"
                    )
                continue

            return MediaResult(
                title=title,
                is_audio=is_audio,
                file_size=file_size,
                file_path=downloaded,
                used_direct=False,
                uploader=_uploader_from_info(info),
            )

        if last_exc:
            raise last_exc
        raise FileTooLargeError(None, tried_lower_quality=True)
    except DownloadCancelledError:
        _cleanup_job_dir(output_dir)
        raise
    except FileTooLargeError:
        _cleanup_job_dir(output_dir)
        raise
    except Exception as exc:
        _cleanup_job_dir(output_dir)
        logger.warning("yt-dlp failed for %s: %s — trying fallback", url, exc)
        job_id = uuid.uuid4().hex[:12]
        fallback_dir = DOWNLOAD_DIR / job_id
        fallback_dir.mkdir(parents=True, exist_ok=True)
        try:
            if progress_callback:
                progress_callback("🔄 <b>Trying backup downloader…</b>")
            from bot.fallback import fallback_resolve

            result = fallback_resolve(
                url,
                fallback_dir,
                progress_callback=progress_callback,
                cancel_check=cancel_check,
            )
            if display_title:
                result.title = display_title
            return result
        except Exception as fb_exc:
            _cleanup_job_dir(fallback_dir)
            logger.warning("Fallback failed for %s: %s", url, fb_exc)
            raise exc


def _extract_with_size_limit(
    url: str,
    *,
    audio_preferred: bool,
    output_dir: Path,
    progress_callback: ProgressCallback | None,
    cancel_check: CancelCheck | None = None,
    preferred_max_height: int | None = None,
) -> tuple[dict, dict]:
    """Extract metadata, auto-lowering quality if the file exceeds 50 MB."""
    tried_lower = False
    if audio_preferred:
        heights = [MAX_VIDEO_HEIGHT]
    elif preferred_max_height is not None:
        # Quality picker: start at chosen height, then step down if too large
        heights = [preferred_max_height] + [
            h for h in (720, 480, 360, 240, 144) if h < preferred_max_height
        ]
    else:
        heights = _height_fallbacks()

    last_info: dict | None = None
    last_opts: dict | None = None

    for height in heights:
        opts = _build_ydl_opts(
            audio_preferred=audio_preferred,
            output_dir=output_dir,
            progress_callback=progress_callback,
            max_height=height,
            url=url,
            cancel_check=cancel_check,
        )
        try:
            info = _extract_info(
                url,
                opts,
                progress_callback=progress_callback,
                cancel_check=cancel_check,
            )
        except DownloadError as exc:
            if not _is_format_unavailable(exc):
                raise
            info = None
            for fallback_fmt in _format_fallback_chain(height, url, audio_preferred=audio_preferred):
                if fallback_fmt == opts.get("format"):
                    continue
                logger.warning("Format retry for %s: %s", url, fallback_fmt)
                opts = {**opts, "format": fallback_fmt}
                try:
                    info = _extract_info(
                        url,
                        opts,
                        progress_callback=progress_callback,
                        cancel_check=cancel_check,
                    )
                    break
                except DownloadError as retry_exc:
                    if not _is_format_unavailable(retry_exc):
                        raise
                    logger.warning("Format still unavailable (%s): %s", fallback_fmt, retry_exc)
            if info is None:
                # Last resort: any format yt-dlp can see
                opts = {**opts, "format": "best/bestvideo+bestaudio/bestaudio"}
                logger.warning("Final format fallback for %s: %s", url, opts["format"])
                try:
                    info = _extract_info(
                        url,
                        opts,
                        progress_callback=progress_callback,
                        cancel_check=cancel_check,
                    )
                except DownloadError:
                    raise exc

        if info is None:
            raise RuntimeError("Could not extract media information from this link.")
        info = _unwrap_search_or_single_entry(info, url)

        last_info = info
        last_opts = opts
        est = _estimate_size(info)

        if est is None or est <= get_download_size_cap():
            return info, opts

        tried_lower = True
        logger.info("Estimated %s for %s at %dp — trying lower quality", _format_size(est), url, height)
        if progress_callback:
            progress_callback(
                f"⚠️ File is ~{_format_size(est)} (max {_format_size(get_max_file_size())}). "
                f"<b>Trying lower quality…</b>"
            )

    assert last_info is not None and last_opts is not None
    est = _estimate_size(last_info)
    raise FileTooLargeError(est, tried_lower_quality=tried_lower)


def _estimate_size(info: dict) -> int | None:
    """Best-effort size estimate from yt-dlp metadata (filesize or bitrate×duration)."""
    duration = info.get("duration")
    try:
        duration_f = float(duration) if duration is not None else None
    except (TypeError, ValueError):
        duration_f = None

    def _from_format(fmt: dict) -> int | None:
        size = fmt.get("filesize") or fmt.get("filesize_approx")
        if size:
            try:
                return int(size)
            except (TypeError, ValueError):
                pass
        tbr = fmt.get("tbr")
        if tbr and duration_f and duration_f > 0:
            try:
                # yt-dlp tbr is kbps → bytes
                return int(float(tbr) * duration_f * 1000 / 8)
            except (TypeError, ValueError):
                return None
        return None

    if info.get("requested_formats"):
        total = 0
        for fmt in info["requested_formats"]:
            size = _from_format(fmt)
            if not size:
                total = 0
                break
            total += size
        if total:
            return total

    top = info.get("filesize") or info.get("filesize_approx")
    if top:
        try:
            return int(top)
        except (TypeError, ValueError):
            pass

    from_top = _from_format(info)
    if from_top:
        return from_top

    # Sum video+audio from selected format ids when present on formats list
    formats = info.get("formats") or []
    by_id = {f.get("format_id"): f for f in formats if f.get("format_id")}
    fmt_id = info.get("format_id") or ""
    if "+" in str(fmt_id):
        total = 0
        for part in str(fmt_id).split("+"):
            fmt = by_id.get(part)
            if not fmt:
                return None
            size = _from_format(fmt)
            if not size:
                return None
            total += size
        return total or None

    return None


def _set_progress_expected_total(opts: dict, expected: int | None) -> None:
    for hook in opts.get("progress_hooks") or []:
        state = getattr(hook, "state", None)
        if isinstance(state, dict):
            state["expected"] = int(expected) if expected else None


def _unwrap_search_or_single_entry(info: dict, url: str) -> dict:
    """ytsearch/scsearch return a playlist-shaped result — take the first usable hit."""
    entries = [e for e in (info.get("entries") or []) if e]
    if not entries:
        if info.get("entries") is not None:
            raise RuntimeError("No results found for this search.")
        return info

    extractor = (info.get("extractor_key") or info.get("extractor") or "").lower()
    is_search = (
        url.startswith(("ytsearch", "scsearch", "gdsearch", "yscsearch"))
        or "search" in extractor
        or (
            info.get("_type") == "playlist"
            and len(entries) >= 1
            and url.startswith(("ytsearch", "scsearch"))
        )
    )
    if is_search or len(entries) == 1:
        # Skip obvious ads when taking a generic first hit
        chosen = entries[0]
        for entry in entries:
            title = (entry.get("title") or "").lower()
            if re.search(r"\b(advert|advertisement|sponsored|promo)\b", title):
                continue
            duration = entry.get("duration")
            try:
                if duration is not None and float(duration) < 35 and "ad" in title:
                    continue
            except (TypeError, ValueError):
                pass
            chosen = entry
            break
        logger.info(
            "Using search entry for %s → %s",
            url[:80],
            chosen.get("title") or chosen.get("id") or chosen.get("url"),
        )
        return chosen

    raise RuntimeError(
        "Playlists are not supported via this link type — send a single track/video link."
    )


def extract_media_info(
    url: str,
    *,
    progress_callback: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
) -> dict:
    """Extract metadata only (no download) for quality listing."""
    url = _normalize_media_url(url)
    if _is_instagram_url(url):
        from bot.instagram import resolve_instagram_share

        url = resolve_instagram_share(url, cancel_check=cancel_check)
    job_id = uuid.uuid4().hex[:12]
    output_dir = DOWNLOAD_DIR / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        opts = _build_ydl_opts(
            audio_preferred=False,
            output_dir=output_dir,
            progress_callback=progress_callback,
            max_height=1080,
            url=url,
            cancel_check=cancel_check,
        )
        # List formats — don't constrain so available_video_heights sees everything
        opts = {**opts, "format": "best/bestvideo+bestaudio/best"}
        info = _extract_info(
            url,
            opts,
            progress_callback=progress_callback,
            cancel_check=cancel_check,
        )
        if info is None:
            raise RuntimeError("Could not extract media information from this link.")
        return _unwrap_search_or_single_entry(info, url)
    finally:
        _cleanup_job_dir(output_dir)


def available_video_heights(info: dict) -> list[int]:
    """Ladder heights (360/480/720/1080) present in yt-dlp formats."""
    from bot.quality import QUALITY_LADDER

    found: set[int] = set()
    for fmt in info.get("formats") or []:
        if not isinstance(fmt, dict):
            continue
        if _codec_is_none(fmt.get("vcodec")):
            continue
        try:
            height = int(fmt.get("height") or 0)
        except (TypeError, ValueError):
            continue
        if height <= 0:
            continue
        for ladder in reversed(QUALITY_LADDER):
            if height >= ladder:
                found.add(ladder)
                break
    return sorted(found)


def _performer_from_info(info: dict, *, display_title: str | None = None) -> str | None:
    artist = info.get("artist")
    if isinstance(artist, str) and artist.strip():
        return artist.strip()
    artists = info.get("artists")
    if isinstance(artists, (list, tuple)):
        joined = ", ".join(str(a).strip() for a in artists if str(a).strip())
        if joined:
            return joined
    for key in ("creator", "uploader", "channel"):
        val = info.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    if display_title and " - " in display_title:
        left = display_title.split(" - ", 1)[0].strip()
        if left:
            return left
    return None


def _duration_from_info(info: dict) -> int | None:
    raw = info.get("duration")
    if raw is None:
        return None
    try:
        sec = int(round(float(raw)))
        return sec if sec > 0 else None
    except (TypeError, ValueError):
        return None


def _prepare_audio_thumbnail(thumb_url: str, output_dir: Path) -> Path | None:
    try:
        from PIL import Image
        import io

        with make_client() as client:
            resp = client.get(thumb_url, timeout=10.0)
            resp.raise_for_status()
            if len(resp.content) > 10 * 1024 * 1024:
                return None
            img = Image.open(io.BytesIO(resp.content)).convert("RGB")
            img.thumbnail((320, 320))
            dest = output_dir / "thumb.jpg"
            img.save(dest, format="JPEG", quality=88, optimize=True)
            return dest
    except Exception as exc:
        logger.debug("Audio thumbnail fetch failed (%s): %s", thumb_url[:80], exc)
        return None


_NATIVE_TELEGRAM_AUDIO_EXTS = {".mp3", ".m4a"}


def _ensure_telegram_audio(downloaded: Path, output_dir: Path) -> Path:
    """Keep native .mp3/.m4a untouched; convert .webm/.opus/etc. to 320k .mp3."""
    if downloaded.suffix.lower() in _NATIVE_TELEGRAM_AUDIO_EXTS:
        return downloaded
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return downloaded
    dest = output_dir / f"{downloaded.stem}.mp3"
    if dest == downloaded:
        return downloaded
    proc = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-i",
            str(downloaded),
            "-vn",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "320k",
            "-threads",
            str(FFMPEG_THREADS),
            str(dest),
        ],
        capture_output=True,
        text=True,
        timeout=180,
    )
    if proc.returncode == 0 and dest.is_file() and dest.stat().st_size > 0:
        downloaded.unlink(missing_ok=True)
        return dest
    dest.unlink(missing_ok=True)
    return downloaded


def _embed_mp3_tags(
    audio_path: Path,
    *,
    title: str,
    performer: str | None,
    info: dict,
    thumb_path: Path | None,
) -> None:
    suffix = audio_path.suffix.lower()
    album = info.get("album")
    album_str = album.strip() if isinstance(album, str) and album.strip() else None
    genre = info.get("genre")
    genre_str = genre.strip() if isinstance(genre, str) and genre.strip() else None
    year_raw = info.get("release_year") or (str(info.get("upload_date") or "")[:4] or None)
    year_str = str(year_raw) if year_raw and str(year_raw).isdigit() else None

    if suffix == ".m4a":
        try:
            from mutagen.mp4 import MP4, MP4Cover
        except ImportError:
            return
        try:
            mp4 = MP4(str(audio_path))
            if mp4.tags is None:
                mp4.add_tags()
            if title:
                mp4.tags["\xa9nam"] = [title]
            if performer:
                mp4.tags["\xa9ART"] = [performer]
            if album_str:
                mp4.tags["\xa9alb"] = [album_str]
            if genre_str:
                mp4.tags["\xa9gen"] = [genre_str]
            if year_str:
                mp4.tags["\xa9day"] = [year_str]
            if thumb_path and thumb_path.is_file():
                mp4.tags["covr"] = [MP4Cover(thumb_path.read_bytes(), imageformat=MP4Cover.FORMAT_JPEG)]
            mp4.save()
        except Exception as exc:
            logger.debug("Could not embed M4A tags on %s: %s", audio_path.name, exc)
        return

    if suffix != ".mp3":
        return
    try:
        from mutagen.id3 import ID3, APIC, TALB, TCON, TDRC, TIT2, TPE1, error as ID3Error
    except ImportError:
        return
    try:
        try:
            tags = ID3(str(audio_path))
        except ID3Error:
            tags = ID3()
        if title:
            tags.delall("TIT2")
            tags.add(TIT2(encoding=3, text=title))
        if performer:
            tags.delall("TPE1")
            tags.add(TPE1(encoding=3, text=performer))
        if album_str:
            tags.delall("TALB")
            tags.add(TALB(encoding=3, text=album_str))
        if genre_str:
            tags.delall("TCON")
            tags.add(TCON(encoding=3, text=genre_str))
        if year_str:
            tags.delall("TDRC")
            tags.add(TDRC(encoding=3, text=year_str))
        if thumb_path and thumb_path.is_file():
            tags.delall("APIC")
            tags.add(
                APIC(
                    encoding=3,
                    mime="image/jpeg",
                    type=3,
                    desc="Cover",
                    data=thumb_path.read_bytes(),
                )
            )
        tags.save(str(audio_path), v2_version=3)
    except Exception as exc:
        logger.debug("Could not embed MP3 tags on %s: %s", audio_path.name, exc)


def _finalize_audio_metadata(
    downloaded: Path,
    info: dict,
    output_dir: Path,
    *,
    title: str,
    display_title: str | None = None,
) -> tuple[str | None, int | None, Path | None]:
    performer = _performer_from_info(info, display_title=display_title)
    duration = _duration_from_info(info)
    thumb_url = thumbnail_url_from_info(info)
    thumb_path = _prepare_audio_thumbnail(thumb_url, output_dir) if thumb_url else None
    _embed_mp3_tags(
        downloaded,
        title=title,
        performer=performer,
        info=info,
        thumb_path=thumb_path,
    )
    return performer, duration, thumb_path


def thumbnail_url_from_info(info: dict) -> str | None:
    thumb = info.get("thumbnail")
    if isinstance(thumb, str) and thumb.startswith("http"):
        return thumb
    thumbs = info.get("thumbnails") or []
    best_url = None
    best_pref = -10_000
    for item in thumbs:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if not isinstance(url, str) or not url.startswith("http"):
            continue
        pref = item.get("preference")
        try:
            score = int(pref) if pref is not None else int(item.get("height") or 0)
        except (TypeError, ValueError):
            score = 0
        if score >= best_pref:
            best_pref = score
            best_url = url
    return best_url


def _height_from_info(info: dict) -> int:
    height = info.get("height")
    if height:
        return int(height)
    for fmt in info.get("requested_formats") or []:
        if fmt.get("height"):
            return int(fmt["height"])
    return MAX_VIDEO_HEIGHT


def _height_fallbacks() -> list[int]:
    seen: set[int] = set()
    ordered: list[int] = []
    if large_upload_enabled():
        candidates = (1080, MAX_VIDEO_HEIGHT, 720, 480, 360)
    else:
        candidates = (MAX_VIDEO_HEIGHT, 360, 240, 144)
    for h in candidates:
        if h not in seen:
            seen.add(h)
            ordered.append(h)
    return ordered


def _should_skip_direct_url(url: str) -> bool:
    lower = url.lower()
    return any(host in lower for host in _DIRECT_URL_SKIP)


def _format_size(size_bytes: int) -> str:
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def _is_instagram_url(url: str) -> bool:
    from bot.instagram import is_instagram_url

    return is_instagram_url(url)


def _is_youtube_url(url: str) -> bool:
    lower = url.lower()
    return any(
        host in lower
        for host in (
            "youtube.com",
            "youtu.be",
            "music.youtube.com",
            "m.youtube.com",
        )
    )


def _normalize_media_url(url: str) -> str:
    """Canonicalize known URL shapes (music.youtube → youtube, etc.)."""
    if _is_instagram_url(url):
        from bot.instagram import normalize_instagram_url

        return normalize_instagram_url(url)
    lower = url.lower()
    if "music.youtube.com" in lower:
        # Same video id; www extractors are more reliable than music subdomain
        return url.replace("music.youtube.com", "www.youtube.com").replace(
            "Music.youtube.com", "www.youtube.com"
        )
    return url


def _is_tiktok_url(url: str) -> bool:
    lower = url.lower()
    return any(host in lower for host in _TIKTOK_HOSTS)


def _uploader_from_info(info: dict | None) -> str | None:
    if not info:
        return None
    for key in ("uploader", "creator", "channel", "artist", "uploader_id"):
        val = info.get(key)
        if val is None:
            continue
        text = str(val).strip()
        if text:
            return text
    return None


def _maybe_impersonate(opts: dict, url: str | None) -> None:
    """TLS fingerprint impersonation (curl_cffi) — required for TikTok and Instagram GraphQL."""
    if not url or not (_is_tiktok_url(url) or _is_instagram_url(url)):
        return
    try:
        from yt_dlp.networking.impersonate import ImpersonateTarget

        opts["impersonate"] = ImpersonateTarget.from_str("chrome")
    except Exception as exc:
        logger.warning("Browser impersonate unavailable (install curl_cffi): %s", exc)


def _instagram_throttle() -> None:
    """Paces request *start* times at least INSTAGRAM_MIN_INTERVAL apart,
    globally — independent of _instagram_semaphore, which caps how many
    extractions may be in flight at once. Its own small lock (not the
    semaphore) serializes just this timestamp check-and-sleep, so two
    concurrent callers can't both read a stale _last_instagram_request and
    both decide no wait is needed."""
    global _last_instagram_request
    with _instagram_throttle_lock:
        now = time.monotonic()
        wait = INSTAGRAM_MIN_INTERVAL - (now - _last_instagram_request)
        if wait > 0:
            time.sleep(wait)
        _last_instagram_request = time.monotonic()


def _extract_info_with_retry(
    ydl: yt_dlp.YoutubeDL,
    url: str,
    *,
    progress_callback: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
) -> dict:
    last_exc: DownloadError | None = None
    for attempt, delay in enumerate(_RETRY_DELAYS):
        if cancel_check:
            cancel_check()
        try:
            return ydl.extract_info(url, download=False)
        except DownloadError as exc:
            last_exc = exc
            msg = str(exc).lower()
            if "429" not in msg and "too many requests" not in msg:
                raise
            if attempt >= len(_RETRY_DELAYS) - 1:
                break
            if _is_instagram_url(url):
                _log_instagram_failure(url, "yt-dlp", "retry", exc, attempt=attempt + 1)
            else:
                logger.warning("Rate limited on %s — retry in %ss", url, delay)
            if progress_callback:
                progress_callback(f"⏳ <b>Rate limited — retrying in {delay}s…</b>")
            _sleep_with_cancel(delay, cancel_check)
    assert last_exc is not None
    raise last_exc


def _extract_info(
    url: str,
    opts: dict,
    *,
    progress_callback: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
) -> dict:
    if _is_instagram_url(url):
        return _instagram_extract(
            url,
            opts,
            progress_callback=progress_callback,
            cancel_check=cancel_check,
        )
    with yt_dlp.YoutubeDL(opts) as ydl:
        return _extract_info_with_retry(
            ydl,
            url,
            progress_callback=progress_callback,
            cancel_check=cancel_check,
        )


class _InstagramYtdlpLogger:
    """Prevent upstream exceptions and URLs from reaching application logs."""

    def debug(self, message):
        pass

    info = warning = error = debug


def _instagram_failure(exc: BaseException | str) -> tuple[str, int | None]:
    message = str(exc).lower()
    response = getattr(exc, "response", None)
    code = getattr(response, "status_code", None)
    match = re.search(r"http(?: error)?[ :]+([45][0-9]{2})", message)
    if code is None and match:
        code = int(match[1])
    if code == 429 or "too many requests" in message:
        return "rate_limit", code
    if code == 401:
        return "authentication", code
    if "empty media response" in message:
        return "empty_response", code
    if is_instagram_login_required(exc):
        return "authentication", code
    if code in (404, 410):
        return "unavailable", code
    if "timeout" in message or "timed out" in message:
        return "timeout", code
    return ("http_error" if code else "extractor_error"), code


def _log_instagram_failure(url, provider, stage, exc, *, attempt=1):
    from bot.instagram import instagram_identifier

    category, code = _instagram_failure(exc)
    logger.info(
        "platform=instagram media=%s provider=%s stage=%s category=%s http_status=%s attempt=%d",
        instagram_identifier(url), provider, stage, category, code, attempt,
    )


def _instagram_extract(
    url: str,
    opts: dict,
    *,
    progress_callback: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
    extract_attempt=None,
) -> dict:
    from bot.instagram_auth import existing_instagram_cookie_files, refresh_instagram_cookies

    anonymous_opts = {**opts, "logger": _InstagramYtdlpLogger()}
    configured = anonymous_opts.pop("cookiefile", None)
    anonymous_opts.pop("cookiesfrombrowser", None)

    def run(cookie_file=None):
        if cancel_check:
            cancel_check()
        _instagram_throttle()
        attempt_opts = anonymous_opts.copy()
        if not cookie_file:
            return extract(attempt_opts)
        # yt-dlp rewrites its cookie file on close. Use a per-request copy
        # so a rejected session cannot overwrite saved credentials.
        with tempfile.TemporaryDirectory(prefix="instagram-") as temp:
            copy_path = Path(temp) / "cookies.txt"
            shutil.copyfile(cookie_file, copy_path)
            attempt_opts["cookiefile"] = str(copy_path)
            return extract(attempt_opts)

    def extract(attempt_opts):
        with yt_dlp.YoutubeDL(attempt_opts) as ydl:
            if extract_attempt:
                return extract_attempt(ydl, url)
            return _extract_info_with_retry(
                ydl, url, progress_callback=progress_callback, cancel_check=cancel_check
            )

    with _instagram_semaphore:
        try:
            return run()
        except DownloadError as exc:
            category, status = _instagram_failure(exc)
            _log_instagram_failure(url, "anonymous", "extract", exc)
            if category not in {"authentication", "empty_response"} and status not in {400, 403}:
                raise
            first_error = exc

        saved = existing_instagram_cookie_files()
        if configured and configured not in saved:
            saved.append(configured)
        for attempt, cookie in enumerate(saved[:3], start=1):
            try:
                return run(cookie)
            except OSError as exc:
                _log_instagram_failure(url, "saved-session", "read", exc, attempt=attempt)
            except DownloadError as exc:
                saved_category, _ = _instagram_failure(exc)
                _log_instagram_failure(url, "saved-session", "extract", exc, attempt=attempt)
                if saved_category == "rate_limit":
                    raise

        # Refresh only on an explicit login challenge. An empty public
        # response also occurs on deleted or stale links.
        if category == "authentication":
            if cancel_check:
                cancel_check()
            original_mtimes = {}
            for cookie in saved:
                try:
                    original_mtimes[cookie] = Path(cookie).stat().st_mtime_ns
                except OSError:
                    continue
            refreshed = refresh_instagram_cookies()
            if refreshed:
                try:
                    changed = original_mtimes.get(refreshed) != Path(refreshed).stat().st_mtime_ns
                    if changed:
                        return run(refreshed)
                except OSError as exc:
                    _log_instagram_failure(url, "refreshed-session", "read", exc)
        raise first_error


def _apply_network_opts(opts: dict) -> None:
    cookies = get_cookies_file()
    if cookies:
        opts["cookiefile"] = cookies
        logger.debug("yt-dlp using cookies file %s", cookies)
    if YTDLP_PROXY:
        opts["proxy"] = YTDLP_PROXY
    # YouTube n-sig / EJS challenges need a JS runtime. Deno is yt-dlp's
    # recommended runtime; Node only works if >=22 (common VPS images ship 18).
    for runtime in ("deno", "node", "bun"):
        if shutil.which(runtime):
            opts["js_runtimes"] = {runtime: {}}
            break
    if shutil.which("aria2c"):
        opts["external_downloader"] = "aria2c"
        opts["external_downloader_args"] = {
            "aria2c": ["-x", "8", "-s", "8", "-k", "1M", "--file-allocation=none"],
        }


def is_youtube_bot_check(exc: BaseException | str) -> bool:
    text = str(exc).lower()
    if "confirm your age" in text:
        return False
    return (
        "sign in to confirm" in text
        or "confirm you're not a bot" in text
        or "confirm you are not a bot" in text
        or ("not a bot" in text and "youtube" in text)
    )


def is_instagram_login_required(exc: BaseException | str) -> bool:
    text = str(exc).lower()
    return (
        "empty media response" in text
        or "login required" in text
        or "this content is unreachable" in text
        or "only available for registered users" in text
        or "restricted video" in text
        # Instagram may reject an expired or invalid session with a generic
        # HTTP 401 instead of an explicit login-required message.
        or ("instagram" in text and "http error 401" in text)
        or "rate-limit for accessing posts anonymously" in text
        # Audience/age-restricted posts ("This content isn't available to
        # everyone: It can't be seen by certain audiences") aren't visible
        # anonymously but a logged-in account often can see them — route it
        # through the account-login fallback rather than failing outright.
        or "available to everyone" in text
        or "certain audiences" in text
        or ("instagram" in text and "cookies" in text)
        or ("instagram" in text and "logged-in" in text)
        or ("instagram" in text and "log in" in text)
    )


def instagram_login_hint() -> str:
    """Shown to whoever sent the link — usually not the admin, so no
    server-side instructions here (those go to the logs)."""
    from bot.messages import INSTAGRAM_LOGIN_WALL_TEXT

    return INSTAGRAM_LOGIN_WALL_TEXT


def youtube_bot_check_hint() -> str:
    cookies = get_cookies_file()
    if cookies:
        return (
            "YouTube blocked this server (bot check), even with cookies. "
            f"Refresh YouTube cookies in {cookies} (same VPS IP helps), or try again later."
        )
    return (
        "YouTube blocked this server (bot check). "
        "Optional: add YouTube cookies to data/cookies.txt. "
        "Spotify will also try SoundCloud and YouTube mirrors automatically."
    )


def _build_ydl_opts(
    *,
    audio_preferred: bool,
    output_dir: Path,
    progress_callback: ProgressCallback | None,
    max_height: int | None = None,
    url: str | None = None,
    cancel_check: CancelCheck | None = None,
) -> dict:
    height = max_height if max_height is not None else MAX_VIDEO_HEIGHT
    output_template = str(output_dir / "%(title).200B.%(ext)s")
    opts: dict = {
        "outtmpl": output_template,
        "format": _audio_format() if audio_preferred else _video_format(height, url),
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 20,
        "retries": 3,
        "fragment_retries": 3,
        "concurrent_fragment_downloads": 16,
        "http_chunk_size": 16 * 1024 * 1024,
        "skip_unavailable_fragments": True,
        "writethumbnail": False,
        "writeinfojson": False,
        "writesubtitles": False,
        "writeautomaticsub": False,
        "extractor_args": {
            # Prefer clients that work without PO tokens / honor cookies.
            # Avoid ios-first (ignores cookies) and skip webpage (hurts bot checks).
            #
            # android_vr used to be first here, but confirmed live in
            # production (journalctl + a direct extract-then-fetch probe on
            # the real server) that it reliably extracts a *successfully
            # parsed* format whose googlevideo.com URL then 403s on the
            # actual fetch — every single time, headers correctly forwarded
            # or not. tv/web_embedded/mweb all fell through to the "android"
            # client instead and fetched fine (200 OK, full content) for the
            # exact same video. Kept as an absolute last resort only, not
            # preferred, in case every other client ever fails to extract at
            # all (not just fetch) for some future video.
            # Use yt-dlp's curated default clients (e.g. visionos/web) first;
            # forcing tv/mweb/android without PO tokens triggers bot-checks and 403s.
            "youtube": {
                "player_client": [
                    "default",
                ],
            },
        },
        "progress_hooks": [_progress_hook(progress_callback, cancel_check)],
        "postprocessors": [],
    }

    _apply_network_opts(opts)
    _maybe_impersonate(opts, url)

    # Keep Instagram polite but don't add a full second between every request
    if url and url.startswith(("ytsearch", "scsearch", "gdsearch", "yscsearch")):
        opts["ignoreerrors"] = True

    if url and _is_instagram_url(url):
        opts["sleep_interval_requests"] = 0
        opts["socket_timeout"] = 12
        opts["extractor_retries"] = 0

    # Audio container conversion (.webm/.opus -> 320k .mp3) happens after download
    # in _ensure_telegram_audio() so native .mp3 and .m4a streams avoid re-encoding.

    return opts


def _video_format(height: int, url: str | None = None) -> str:
    # Instagram: prefer a single progressive MP4 under ~25 MB so Telegram can
    # fetch the CDN URL (instant) — avoid video+audio merge (forces VPS download).
    if url and _is_instagram_url(url):
        return (
            "best[ext=mp4][vcodec!=none][acodec!=none][filesize<=25M]/"
            "best[ext=mp4][vcodec!=none][acodec!=none][height<=720][filesize<=40M]/"
            f"best[ext=mp4][vcodec!=none][acodec!=none][height<={height}]/"
            "best[ext=mp4][vcodec!=none][acodec!=none]/"
            f"best[height<={height}]/"
            "best"
        )

    # YouTube: progressive MP4 first (no ffmpeg merge) — much faster for Shorts
    # and keeps Telegram under the upload limit. Fall back to separate A/V streams.
    # Do NOT filter on filesize — unknown size excludes every format.
    if url and _is_youtube_url(url):
        return (
            f"best[ext=mp4][vcodec!=none][acodec!=none][height<={height}]/"
            "best[ext=mp4][vcodec!=none][acodec!=none]/"
            f"bv*[height<={height}]+ba/b[height<={height}]/"
            f"bestvideo[height<={height}]+bestaudio/"
            f"best[height<={height}]/"
            "bv*+ba/b/"
            "bestvideo+bestaudio/"
            "best"
        )

    return (
        f"bv*[height<={height}]+ba/b[height<={height}]/"
        f"bestvideo[height<={height}]+bestaudio/"
        f"best[height<={height}]/"
        "bv*+ba/b/"
        "bestvideo+bestaudio/"
        "best"
    )


def _relaxed_video_format(height: int, url: str | None = None) -> str:
    if url and _is_instagram_url(url):
        return "best[ext=mp4][vcodec!=none][acodec!=none]/best"
    if url and _is_youtube_url(url):
        return (
            f"best[ext=mp4][vcodec!=none][acodec!=none][height<={height}]/"
            "best[ext=mp4][vcodec!=none][acodec!=none]/"
            f"bv*[height<={height}]+ba/b[height<={height}]/bv*+ba/b/best"
        )
    return f"bv*[height<={height}]+ba/b[height<={height}]/bv*+ba/b/best"


def _format_fallback_chain(
    height: int,
    url: str | None,
    *,
    audio_preferred: bool = False,
) -> tuple[str, ...]:
    if audio_preferred:
        return (
            "bestaudio/best",
            "bestaudio[ext=m4a]/bestaudio",
            "best",
        )
    if url and _is_instagram_url(url):
        return (
            "best[ext=mp4][vcodec!=none][acodec!=none]/best",
            "best",
        )
    if url and _is_youtube_url(url):
        return (
            "best[ext=mp4][vcodec!=none][acodec!=none]/best",
            _relaxed_video_format(height, url),
            "bv*+ba/b",
            "bestvideo+bestaudio/best",
            "best",
        )
    return (
        _relaxed_video_format(height, url),
        "bv*+ba/b",
        "bestvideo+bestaudio/best",
        "best",
        "worst",
    )


def _maybe_compress(
    path: Path,
    *,
    is_audio: bool,
    progress_callback: ProgressCallback | None,
    cancel_check: CancelCheck | None,
    source_url: str | None = None,  # noqa: ARG001 — kept for call-site compatibility
) -> Path:
    if is_audio:
        return path

    from bot.compressor import (
        compress_video,
        ffmpeg_available,
        light_compress_video,
        needs_compress,
        needs_light_compress,
    )

    if not ffmpeg_available():
        if needs_compress(path):
            logger.warning("File is large (%s) but ffmpeg is missing — cannot compress", path)
        return path

    try:
        # Light pass first: shrink typical reels toward ~half size (fast)
        if needs_light_compress(path):
            path = light_compress_video(
                path,
                progress_callback=progress_callback,
                cancel_check=cancel_check,
            )
        # Hard pass if still over soft Telegram-friendly target
        if needs_compress(path):
            path = compress_video(
                path,
                progress_callback=progress_callback,
                cancel_check=cancel_check,
            )
    except DownloadCancelledError:
        raise
    except Exception as exc:
        logger.warning("Compression failed for %s: %s", path, exc)
        return path

    return path


def _is_format_unavailable(exc: DownloadError) -> bool:
    return "requested format is not available" in str(exc).lower()


def _audio_format() -> str:
    # Prefer native .mp3 or .m4a (AAC) to avoid lossy re-encoding while staying
    # compatible with Telegram's audio player and embedded cover art/tags.
    return "bestaudio[ext=mp3]/bestaudio[ext=m4a]/bestaudio/best"


def _is_audio_url(url: str) -> bool:
    # Spotify is handled separately (DRM) — not listed here for yt-dlp audio path
    audio_hosts = (
        "soundcloud.com",
        "music.apple.com",
        "music.youtube.com",
        "deezer.com",
        "bandcamp.com",
    )
    lower = url.lower()
    if url.startswith("ytsearch"):
        return False
    return any(host in lower for host in audio_hosts)


_VIDEO_EXTS = {".mp4", ".webm", ".mkv", ".mov", ".avi", ".m4v"}
_AUDIO_EXTS = {".mp3", ".m4a", ".opus", ".ogg", ".wav", ".flac", ".aac"}


def _codec_is_none(value: object) -> bool:
    if value is None:
        return True
    return str(value).lower() in {"none", "null", ""}


def _info_has_video_stream(info: dict) -> bool:
    """True if info or its formats include a real video codec."""
    vcodec = info.get("vcodec")
    if vcodec is not None and not _codec_is_none(vcodec):
        return True
    for group in (info.get("requested_formats"), info.get("formats")):
        if not group:
            continue
        for fmt in group:
            vc = fmt.get("vcodec")
            if vc is not None and not _codec_is_none(vc):
                return True
    height = info.get("height")
    width = info.get("width")
    if height or width:
        return True
    ext = (info.get("ext") or "").lower()
    if ext in {"mp4", "webm", "mkv", "mov", "m4v"}:
        return True
    return False


def _result_is_audio(
    info: dict | None,
    *,
    url: str,
    audio_preferred: bool,
    path: Path | None = None,
) -> bool:
    """Decide audio vs video. Missing vcodec must NOT mean audio (Instagram bug)."""
    if audio_preferred:
        return True

    # Reels / shorts platforms are always video unless force_audio
    if _is_instagram_url(url):
        return False
    lower = url.lower()
    if any(
        host in lower
        for host in (
            "tiktok.com",
            "youtube.com/watch",
            "youtu.be/",
            "youtube.com/shorts",
            "facebook.com",
            "fb.watch",
            "twitter.com",
            "x.com/",
        )
    ):
        if path and path.suffix.lower() in _AUDIO_EXTS and not _info_has_video_stream(info or {}):
            return True
        return False

    if path is not None:
        suffix = path.suffix.lower()
        if suffix in _VIDEO_EXTS:
            return False
        if suffix in _AUDIO_EXTS:
            return True

    if not info:
        return False

    if _info_has_video_stream(info):
        return False

    vcodec = info.get("vcodec")
    # Explicit audio-only stream
    if vcodec is not None and _codec_is_none(vcodec):
        acodec = info.get("acodec")
        if acodec is not None and not _codec_is_none(acodec):
            return True
        ext = (info.get("ext") or "").lower()
        if ext in {"mp3", "m4a", "opus", "ogg", "wav", "flac", "aac"}:
            return True

    # Missing vcodec → default video (yt-dlp often omits it on the top-level dict)
    return False


def _progress_hook(callback: ProgressCallback | None, cancel_check: CancelCheck | None = None):
    last_status = {"text": "", "at": 0.0}
    state: dict = {"expected": None, "locked": None}

    def hook(d: dict) -> None:
        if cancel_check:
            cancel_check()
        status = d.get("status")
        if status == "downloading":
            exact = d.get("total_bytes") or 0
            rough = d.get("total_bytes_estimate") or 0
            expected = state.get("expected") or 0
            downloaded = d.get("downloaded_bytes") or 0

            # Prefer exact size; else stable metadata estimate; else lock first HLS guess
            # so the displayed total doesn't bounce (63→193→180…) mid-download.
            if exact:
                total = int(exact)
                state["locked"] = total
            elif expected:
                total = int(expected)
                state["locked"] = total
            elif state.get("locked"):
                total = int(state["locked"])
            elif rough:
                total = int(rough)
                state["locked"] = total
            else:
                total = 0

            if total and total > get_download_size_cap():
                raise DownloadError(
                    f"File is {_format_size(total)} — exceeds {_format_size(get_download_size_cap())} download cap"
                )
            if downloaded > get_download_size_cap():
                raise DownloadError(
                    f"Download exceeded {_format_size(get_download_size_cap())} — stopped early"
                )

            if not callback:
                return

            from bot.messages import download_progress

            text = download_progress(
                downloaded,
                total or None,
                max_bytes=get_max_file_size(),
                approximate=bool(total and not exact),
            )
        elif status == "finished":
            if not callback:
                return
            text = "📤 <b>Uploading…</b>"
        else:
            return

        now = time.monotonic()
        if text == last_status["text"]:
            return
        if status == "downloading" and now - last_status["at"] < 1.5:
            return

        last_status["text"] = text
        last_status["at"] = now
        callback(text)

    hook.state = state  # type: ignore[attr-defined]
    return hook


def _sleep_with_cancel(seconds: float, cancel_check: CancelCheck | None) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if cancel_check:
            cancel_check()
        time.sleep(min(0.25, deadline - time.monotonic()))


def _direct_url_from_info(info: dict, *, prefer_small: bool = False) -> str | None:
    """Pick a progressive (A+V) HTTP URL Telegram can hotlink.

    When prefer_small (Instagram), favor ~25 MB progressive MP4 so Telegram
    can fetch it without the VPS downloading/uploading.
    """
    multi = bool(info.get("requested_formats") and len(info["requested_formats"]) > 1)
    if not multi:
        direct_url = info.get("url")
        if _is_usable_direct_url(info, direct_url):
            file_size = _estimate_size(info)
            if file_size and file_size > get_max_file_size():
                return None
            # Prefer scanning formats for a smaller progressive when speed matters
            if not (prefer_small and file_size and file_size > 25 * 1024 * 1024):
                return direct_url

    candidates: list[tuple[int, int, str]] = []  # (size_or_inf, height, url)
    for fmt in info.get("formats") or []:
        url = fmt.get("url")
        if not _is_usable_direct_url(fmt, url):
            continue
        if fmt.get("acodec") in (None, "none") or fmt.get("vcodec") in (None, "none"):
            continue
        size = fmt.get("filesize") or fmt.get("filesize_approx")
        if size and size > get_max_file_size():
            continue
        height = int(fmt.get("height") or 0)
        size_key = int(size) if size else 10**15
        candidates.append((size_key, height, url))

    if not candidates:
        return None

    if prefer_small:
        under_25 = [c for c in candidates if c[0] <= 25 * 1024 * 1024]
        pool = under_25 or [c for c in candidates if c[0] <= STANDARD_UPLOAD_LIMIT] or candidates
        # Best quality among the small pool
        best = max(pool, key=lambda c: (c[1], -c[0]))
        return best[2]

    best = max(candidates, key=lambda c: (c[1], -c[0]))
    return best[2]


def _is_usable_direct_url(meta: dict, url: str | None) -> bool:
    if not url or not url.startswith(("http://", "https://")):
        return False
    protocol = (meta.get("protocol") or "").lower()
    if any(p in protocol for p in ("m3u8", "dash", "ism")):
        return False
    ext = (meta.get("ext") or "").lower()
    if ext in {"m3u8", "mpd", "f4m"}:
        return False
    return True


def _find_downloaded_file(directory: Path) -> Path | None:
    files = [
        f
        for f in directory.iterdir()
        if f.is_file() and not f.name.endswith((".part", ".ytdl", ".temp"))
    ]
    if not files:
        return None
    return max(files, key=lambda f: f.stat().st_size)


def cleanup_file(path: Path) -> None:
    """Remove downloaded file and its parent job directory."""
    _cleanup_job_dir(path.parent if path.is_file() else path)


def _cleanup_job_dir(directory: Path) -> None:
    try:
        if not directory.exists() or directory == DOWNLOAD_DIR:
            return
        for item in directory.iterdir():
            if item.is_file():
                item.unlink(missing_ok=True)
            elif item.is_dir():
                _cleanup_job_dir(item)
                item.rmdir()
        directory.rmdir()
    except OSError as exc:
        logger.warning("Cleanup failed for %s: %s", directory, exc)
