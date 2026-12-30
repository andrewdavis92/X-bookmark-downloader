"""Media download coordinator for X bookmark downloader."""

import time
from concurrent.futures import ThreadPoolExecutor
from typing import List

from bookmark_downloader.download.image_downloader import download_image
from bookmark_downloader.download.video_downloader import download_video
from bookmark_downloader.download.types import DownloadResult, DownloadStats, MediaItem
from bookmark_downloader.utils.logger import get_logger

# Re-export so callers can still import from this module
__all__ = ["MediaItem", "DownloadResult", "DownloadStats", "coordinate_downloads"]

logger = get_logger(__name__)


def _download_one(item: MediaItem, timeout: int, max_attempts: int) -> DownloadResult:
    """Download one file with retries. ``attempts`` is 0 if nothing was fetched."""
    # Files are only moved into place once complete, so an existing one is whole
    if item.dest_path.is_file() and item.dest_path.stat().st_size > 0:
        return DownloadResult(
            url=item.url,
            dest_path=item.dest_path,
            success=True,
            file_size=item.dest_path.stat().st_size,
            error=None,
            attempts=0,
        )

    logger.debug("Downloading %s for tweet %s", item.url, item.tweet_id)

    if item.media_type == "photo":
        download_fn = download_image
    elif item.media_type in ("video", "animated_gif"):
        download_fn = download_video
    else:
        logger.warning(
            "Unknown media_type '%s' for tweet %s, skipping",
            item.media_type,
            item.tweet_id,
        )
        return DownloadResult(
            url=item.url,
            dest_path=item.dest_path,
            success=False,
            file_size=0,
            error=f"unknown media_type: {item.media_type}",
            attempts=0,
        )

    attempt = 0
    while True:
        attempt += 1
        result = download_fn(item.url, item.dest_path, item.tweet_id, timeout)
        result.attempts = attempt
        if result.success or attempt >= max_attempts:
            break
        logger.warning(
            "Attempt %d failed for %s: %s, retrying in %ds",
            attempt,
            item.url,
            result.error,
            2 ** attempt,
        )
        time.sleep(2 ** attempt)

    if not result.success:
        logger.error(
            "All %d attempts failed for %s: %s",
            max_attempts,
            item.url,
            result.error,
        )

    return result


def coordinate_downloads(
    items: List[MediaItem],
    timeout: int = 600,
    max_workers: int = 1,
    max_attempts: int = 3,
) -> DownloadStats:
    """Download the media of one post. Results keep the order of ``items``."""
    with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
        results = list(pool.map(
            lambda item: _download_one(item, timeout, max(1, max_attempts)), items
        ))

    succeeded = sum(1 for r in results if r.success)
    tweet_id = items[0].tweet_id if items else ""

    logger.info(
        "Downloads complete for tweet %s: %d/%d succeeded",
        tweet_id,
        succeeded,
        len(items),
    )
    return DownloadStats(
        tweet_id=tweet_id,
        total=len(items),
        succeeded=succeeded,
        failed=len(results) - succeeded,
        results=results,
    )
