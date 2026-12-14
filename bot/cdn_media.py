"""Stream public CDN media to bounded, validated local files."""

from __future__ import annotations

import shutil
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from bot.config import YTDLP_PROXY
from bot.fast_download import DESKTOP_UA

_DOWNLOAD_SLOTS = threading.BoundedSemaphore(2)


def is_media_cdn(url: str, domains: tuple[str, ...]) -> bool:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        return (
            parsed.scheme == "https"
            and parsed.username is None
            and parsed.port in {None, 443}
            and any(host == domain or host.endswith("." + domain)
                    for domain in domains)
        )
    except ValueError:
        return False


def download_slides(slides, directory, progress_callback, cancel_check, *, provider, domains, referer):
    while not _DOWNLOAD_SLOTS.acquire(timeout=0.25):
        if cancel_check:
            cancel_check()
    try:
        return _download_all(slides, directory, progress_callback, cancel_check, provider, domains, referer)
    finally:
        _DOWNLOAD_SLOTS.release()


def _download_all(slides, directory, progress_callback, cancel_check, provider, domains, referer):
    from bot.downloader import AlbumItem, FileTooLargeError, _maybe_compress
    from bot.config import STANDARD_UPLOAD_LIMIT, get_download_size_cap, get_max_file_size

    if len(slides) > 20:
        raise RuntimeError(f"{provider} returned too many items in one link.")
    if progress_callback:
        progress_callback(f"⬇️ <b>Downloading {len(slides)} {provider} media item(s)…</b>")
    album = []
    total_size = 0
    is_album = len(slides) > 1
    job_limit = min(get_download_size_cap(), 200 * 1024 * 1024) if is_album else get_download_size_cap()
    video_limit = STANDARD_UPLOAD_LIMIT if is_album else job_limit
    # Do not forward saved cookies to media CDNs. Check each redirect target.
    with httpx.Client(
        proxy=YTDLP_PROXY, timeout=18.0, follow_redirects=False,
        headers={"User-Agent": DESKTOP_UA},
    ) as client:
        for index, slide in enumerate(slides, start=1):
            if cancel_check:
                cancel_check()
            candidates = _slide_candidate_urls(slide)
            destination = _download_slide_with_fallbacks(
                client=client,
                slide=slide,
                candidates=candidates,
                index=index,
                directory=directory,
                total_size=total_size,
                job_limit=job_limit,
                video_limit=video_limit,
                is_album=is_album,
                provider=provider,
                domains=domains,
                referer=referer,
                progress_callback=progress_callback,
                cancel_check=cancel_check,
            )
            size = destination.stat().st_size
            total_size += size
            if size > get_max_file_size() or (slide.kind == "image" and size > 10 * 1024 * 1024):
                raise FileTooLargeError(size)
            album.append(AlbumItem(kind=slide.kind, path=destination, file_size=size))
    return album


_TRANSIENT_HTTP_STATUSES = {408, 429, 500, 502, 503, 504}
_MAX_SLIDE_CANDIDATES = 5


def _slide_candidate_urls(slide) -> list[str]:
    urls = [slide.url]
    for extra in getattr(slide, "fallback_urls", ()) or ():
        if extra and extra not in urls:
            urls.append(extra)
            if len(urls) >= _MAX_SLIDE_CANDIDATES:
                break
    return urls


def _download_slide_with_fallbacks(
    *,
    client: httpx.Client,
    slide,
    candidates: list[str],
    index: int,
    directory: Path,
    total_size: int,
    job_limit: int,
    video_limit: int,
    is_album: bool,
    provider: str,
    domains: tuple[str, ...],
    referer: str,
    progress_callback,
    cancel_check,
) -> Path:
    from bot.downloader import FileTooLargeError, _maybe_compress
    from bot.config import get_max_file_size

    try:
        from bot.jobs import DownloadCancelledError
    except ImportError:  # pragma: no cover
        DownloadCancelledError = RuntimeError

    # When only one URL is known, retry transient 5xx/429/transport errors once.
    # When multiple candidate URLs exist, advance immediately to the next URL.
    attempts = candidates if len(candidates) > 1 else [candidates[0], candidates[0]]
    last_exc: Exception | None = None
    for attempt_idx, candidate_url in enumerate(attempts):
        if cancel_check:
            cancel_check()
        extension = "mp4" if slide.kind == "video" else "image"
        destination = directory / f"slide_{index:02d}.{extension}"
        destination.unlink(missing_ok=True)
        try:
            current_url = candidate_url
            for _ in range(4):
                if not current_url or not is_media_cdn(current_url, domains):
                    raise RuntimeError(f"{provider} returned an unexpected media host.")
                with client.stream("GET", current_url, headers={"Referer": referer}) as response:
                    if response.is_redirect and "location" in response.headers:
                        current_url = urljoin(current_url, response.headers["location"])
                        continue
                    response.raise_for_status()
                    item_size = 0
                    item_limit = min(job_limit, 10 * 1024 * 1024 if slide.kind == "image" else video_limit)
                    with destination.open("wb") as output:
                        for chunk in response.iter_bytes(128 * 1024):
                            if cancel_check:
                                cancel_check()
                            item_size += len(chunk)
                            if total_size + item_size > job_limit or item_size > item_limit:
                                raise FileTooLargeError(max(item_size, total_size + item_size))
                            output.write(chunk)
                    break
            else:
                raise RuntimeError(f"{provider} returned too many media redirects.")

            destination = validate_media_file(destination, slide.kind)
            if not is_album and slide.kind == "video" and destination.stat().st_size > get_max_file_size():
                destination = _maybe_compress(
                    destination, is_audio=False, progress_callback=progress_callback, cancel_check=cancel_check,
                )
            return destination
        except (DownloadCancelledError, FileTooLargeError):
            destination.unlink(missing_ok=True)
            raise
        except httpx.HTTPStatusError as exc:
            destination.unlink(missing_ok=True)
            last_exc = exc
            is_single_retry = len(candidates) == 1
            if is_single_retry:
                if attempt_idx == 0 and exc.response.status_code in _TRANSIENT_HTTP_STATUSES:
                    time.sleep(0.5)
                    continue
                raise
            # Multi-candidate: try next candidate URL
            continue
        except (httpx.TransportError, RuntimeError, OSError) as exc:
            destination.unlink(missing_ok=True)
            last_exc = exc
            if len(candidates) == 1:
                if attempt_idx == 0 and isinstance(exc, httpx.TransportError):
                    time.sleep(0.5)
                    continue
                raise
            continue
    assert last_exc is not None
    raise last_exc


def validate_media_file(path: Path, kind: str) -> Path:
    if kind == "image":
        from PIL import Image

        with Image.open(path) as image:
            if image.width * image.height > 25_000_000:
                raise RuntimeError("The provider returned an oversized image.")
            image.verify()
            image_format = image.format
        if image_format in {"JPEG", "PNG"}:
            return path.rename(path.with_suffix(".jpg" if image_format == "JPEG" else ".png"))
        converted = path.with_suffix(".jpg")
        with Image.open(path) as image:
            image.convert("RGB").save(converted, format="JPEG", quality=92)
        path.unlink()
        return converted

    if not _file_looks_like_video(path):
        raise RuntimeError("The provider returned an invalid video file.")
    if ffprobe := shutil.which("ffprobe"):
        probe = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=codec_type", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=12,
        )
        if probe.returncode or "video" not in probe.stdout.splitlines():
            raise RuntimeError("The provider returned a file without a valid video stream.")
    return path


def _file_looks_like_video(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            head = fh.read(12)
    except OSError:
        return False
    if len(head) >= 8 and head[4:8] == b"ftyp":
        return True
    if head[:4] == b"\x1aE\xdf\xa3":  # webm/mkv
        return True
    return False
