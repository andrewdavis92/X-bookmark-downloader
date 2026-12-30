"""X Bookmark Downloader - Main Entry Point.

Downloads media from X (Twitter) bookmarks with intelligent organization.
"""

import argparse
import fcntl
import signal
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional
from urllib.parse import urlparse

from bookmark_downloader.api.auth import AuthError
from bookmark_downloader.api.twitter_client import (
    AccessError,
    BookmarksResponse,
    RateLimitError,
    TwitterClient,
    extract_media_urls,
    missing_media,
)
from bookmark_downloader.config import Config, reload_config
from bookmark_downloader.download.media_handler import (
    DownloadResult,
    MediaItem,
    coordinate_downloads,
)
from bookmark_downloader.storage.database import StateManager
from bookmark_downloader.storage.local_storage import LocalStorage
from bookmark_downloader.storage.quarantine import (
    MediaDownloadError,
    QuarantineManager,
    classify_error,
)
from bookmark_downloader.utils.logger import Logger, get_logger

# X's maximum page size
FULL_PAGE = 100
# Page size when looking for new bookmarks. X bills per bookmark returned.
CHECK_PAGE = 20
# app_state key: "0" once every page has been read without interruption
SCAN_PENDING = "scan_pending"

_shutdown_requested: bool = False


class StorageUnavailable(Exception):
    """The downloads folder is missing, not mounted or not writable."""


class AlreadyRunning(Exception):
    """Another process is using the same state directory."""


def _handle_shutdown_signal(signum: int, frame: Any) -> None:
    global _shutdown_requested
    _shutdown_requested = True


@contextmanager
def _shutdown_signals() -> Iterator[None]:
    """Turn SIGTERM and SIGINT into a request to stop after the current post."""
    global _shutdown_requested
    _shutdown_requested = False
    old = {s: signal.signal(s, _handle_shutdown_signal) for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield
    finally:
        for signum, handler in old.items():
            signal.signal(signum, handler)


def _sleep(seconds: float) -> None:
    """Sleep in short steps so that a shutdown request is noticed quickly."""
    deadline = time.monotonic() + seconds
    while not _shutdown_requested:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(1.0, remaining))


def _wait_for_rate_limit(error: RateLimitError) -> None:
    wait = max(1, error.reset_at - int(time.time()) + 1) if error.reset_at else 900
    get_logger(__name__).info("Rate limited by X, waiting %ds", wait)
    _sleep(wait)


@contextmanager
def _run_lock(config: Config) -> Iterator[None]:
    """Stop two runs from sharing the database and the one-use refresh token."""
    path = config.get_logs_dir() / "run.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise AlreadyRunning("Another download is already running") from e
        yield


def _check_storage(config: Config) -> None:
    """Raise StorageUnavailable unless the downloads folder can take files."""
    folder = config.get_downloads_dir()
    marker = config["paths"].get("marker_file")
    if marker:
        if not (folder / marker).exists():
            raise StorageUnavailable(
                f"{folder / marker} not found. Either the NAS is not mounted, or this is "
                "the first run and the marker file still has to be created there."
            )
    else:
        folder.mkdir(parents=True, exist_ok=True)
    probe = folder / ".write-test"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as e:
        raise StorageUnavailable(f"Cannot write to {folder}: {e}") from e


def _media_ext(media_url: Mapping[str, Any]) -> str:
    """Return the file extension (without dot) for a media URL dict."""
    parsed = urlparse(media_url["url"])
    suffix = Path(parsed.path).suffix
    return suffix.lstrip(".") if suffix else "bin"


def _find_user(user_id: str, includes: Dict) -> Optional[Dict]:
    """Return the user dict matching user_id from includes, or None."""
    for user in (includes.get("users") or []):
        if user.get("id") == user_id:
            return user
    return None


def _username(tweet: Dict, includes: Dict) -> str:
    """The author's username, or their numeric ID if X did not name them."""
    user = _find_user(tweet.get("author_id", ""), includes)
    return user["username"] if user else (tweet.get("author_id") or "unknown")


def _save_post(
    tweet: Dict,
    includes: Dict,
    storage: LocalStorage,
    state: StateManager,
    config: Config,
    quoted: Optional[Dict] = None,
    is_quote: bool = False,
) -> List[DownloadResult]:
    """Write one post's text and media to its author's folder."""
    tweet_id = tweet["id"]
    author_id = tweet.get("author_id", "")
    username = _username(tweet, includes)
    settings = config["download"]

    items: List[MediaItem] = []
    media_urls = extract_media_urls(
        tweet, includes, settings["image_quality"], settings["video_quality"]
    )
    for idx, media in enumerate(media_urls, start=1):
        items.append(MediaItem(
            url=media["url"],
            media_type=media["type"],
            dest_path=storage.get_media_path(username, tweet_id, idx, _media_ext(media)),
            tweet_id=tweet_id,
        ))

    is_new = not storage.get_post_text_path(username, tweet_id).exists()
    # Saving a post as someone's quote must not replace the fuller text file it
    # already has from being bookmarked itself
    if is_new or not is_quote:
        storage.save_post_content(username, tweet_id, {
            "author_username": username,
            "author_id": author_id,
            "created_at": tweet.get("created_at", ""),
            "text": tweet.get("text", ""),
            "media_files": [i.dest_path.name for i in items],
            "quoted_tweet_id": quoted["tweet"]["id"] if quoted else None,
            "quoted_author": _username(quoted["tweet"], quoted["includes"]) if quoted else None,
            "quoted_text": quoted["tweet"].get("text") if quoted else None,
            "quoted_created_at": quoted["tweet"].get("created_at") if quoted else None,
        })

    results: List[DownloadResult] = []
    if items:
        results = coordinate_downloads(
            items,
            timeout=settings["timeout_seconds"],
            max_workers=settings["max_workers"],
            max_attempts=settings["retry_attempts"],
        ).results

    fetched = 0
    for item, result in zip(items, results):
        if result.success and result.attempts > 0:
            fetched += 1
            state.record_media_file(
                tweet_id, str(result.dest_path), item.media_type, result.file_size
            )
    storage.update_author_metadata(
        username,
        author_id,
        posts_delta=1 if is_new else 0,
        media_delta=fetched,
        symlinks_delta=1 if (quoted and is_new) else 0,
    )
    return results


def _find_quoted(tweet: Dict, includes: Dict, api_client: TwitterClient) -> Optional[Dict]:
    """Return the quoted post with its includes, or None if there is none to save."""
    quoted_id = next(
        (r.get("id") for r in tweet.get("referenced_tweets") or [] if r.get("type") == "quoted"),
        None,
    )
    if not quoted_id:
        return None
    for candidate in includes.get("tweets") or []:
        complete = (
            _find_user(candidate.get("author_id", ""), includes) is not None
            and not missing_media(candidate, includes)
        )
        if candidate["id"] == quoted_id and complete:
            return {"tweet": candidate, "includes": includes}
    found = api_client.get_tweet(quoted_id)
    if found is None:
        get_logger(__name__).info(
            "Post %s quotes %s, which is deleted or private", tweet["id"], quoted_id
        )
    return found


def _process_tweet(
    tweet: Dict,
    includes: Dict,
    api_client: TwitterClient,
    storage: LocalStorage,
    state: StateManager,
    config: Config,
) -> int:
    """Save one bookmarked post and the post it quotes. Returns its media count.

    Raises MediaDownloadError if any file is missing at the end, so that the post
    is retried rather than recorded as done.
    """
    tweet_id = tweet["id"]
    quoted = None
    if config["processing"]["follow_quotes"]:
        quoted = _find_quoted(tweet, includes, api_client)

    results = _save_post(tweet, includes, storage, state, config, quoted)
    media_count = len(results)
    username = _username(tweet, includes)

    if quoted:
        results = results + _save_post(
            quoted["tweet"], quoted["includes"], storage, state, config, is_quote=True
        )
        storage.create_quoted_symlink(
            parent_username=username,
            parent_post_id=tweet_id,
            quoted_username=_username(quoted["tweet"], quoted["includes"]),
            quoted_post_id=quoted["tweet"]["id"],
        )

    problems = [f"{r.url}: {r.error}" for r in results if not r.success]
    # The post says it has media, but X did not describe it
    if missing_media(tweet, includes):
        problems.append("X left out the details of some media")
    if problems:
        raise MediaDownloadError("; ".join(problems))

    state.mark_processed(
        tweet_id,
        "success",
        [str(storage.get_author_folder(username))],
        media_count,
        author_username=username,
        author_id=tweet.get("author_id", ""),
    )
    return media_count


def setup_logging(config):
    """Set up logging based on configuration."""
    logger = Logger.setup(config)
    return logger


def login(config: Config, allow_removal: bool = False) -> bool:
    """Sign in to X once, from any browser, by pasting back the final address."""
    client = TwitterClient(config)
    request = client.auth.start_login(allow_removal)
    print("\n1. Open this address in a browser where you are signed in to X:\n")
    print(request["url"])
    print(
        "\n2. Approve the app. The browser then goes to an address starting with\n"
        f"   {config['twitter']['redirect_uri']}\n"
        "   The page will fail to load. That is expected.\n"
        "\n3. Copy that whole address and paste it here straight away. The code in it\n"
        "   stops working after about 30 seconds.\n"
    )
    client.auth.finish_login(input("Address: "), request["state"], request["verifier"])
    user = client.get_me()
    print(f"\nSigned in as @{user['username']}. The sign-in renews itself from now on.")
    return True


def verify_setup(config: Config) -> bool:
    """Check the sign-in and the folders. Makes at most one request to X."""
    logger = get_logger(__name__)
    ok = True
    try:
        client = TwitterClient(config)
        client.auth.client_credentials()
        user = client.get_me()
        logger.info("X sign-in OK: @%s", user["username"])
    except Exception as e:
        logger.error("X sign-in: %s", e)
        ok = False
    try:
        _check_storage(config)
        logger.info("Downloads folder OK: %s", config.get_downloads_dir())
    except (StorageUnavailable, OSError) as e:
        logger.error("Downloads folder: %s", e)
        ok = False
    try:
        StateManager(config).close()
        logger.info("State folder OK: %s", config.get_logs_dir())
    except Exception as e:
        logger.error("State folder: %s", e)
        ok = False
    return ok


def _quarantine_tweet(
    tweet_id: str,
    tweet_data: Dict,
    includes: Dict,
    exc: Exception,
    quarantine_manager: QuarantineManager,
    state: StateManager,
) -> None:
    """Quarantine a failed tweet, storing tweet+includes context for retry."""
    logger = get_logger(__name__)
    category = classify_error(exc)
    context = {"tweet": tweet_data, "includes": includes}
    quarantine_manager.quarantine_item(tweet_id, context, exc, category)
    state.mark_quarantined(tweet_id, str(exc))
    logger.warning("Quarantined tweet %s (%s): %s", tweet_id, category.value, exc)


def _handle_tweet(
    tweet: Dict,
    includes: Dict,
    api_client: TwitterClient,
    storage: LocalStorage,
    state: StateManager,
    quarantine_manager: QuarantineManager,
    config: Config,
) -> bool:
    """Process one post, quarantining it if it fails. Returns True on success.

    Problems that would hit every post are raised instead, to end the run.
    """
    try:
        try:
            count = _process_tweet(tweet, includes, api_client, storage, state, config)
        except RateLimitError as e:
            _wait_for_rate_limit(e)
            count = _process_tweet(tweet, includes, api_client, storage, state, config)
    except (AuthError, AccessError):
        raise
    except Exception as exc:
        _check_storage(config)
        _quarantine_tweet(tweet["id"], tweet, includes, exc, quarantine_manager, state)
        return False
    get_logger(__name__).info("Saved post %s (%d media)", tweet["id"], count)
    return True


def _fetch_page(
    api_client: TwitterClient, user_id: str, **kwargs: Any
) -> Optional[BookmarksResponse]:
    """Fetch a page, waiting out rate limits. Returns None on shutdown."""
    while not _shutdown_requested:
        try:
            return api_client.get_bookmarks(user_id, **kwargs)
        except RateLimitError as e:
            _wait_for_rate_limit(e)
    return None


def download_bookmarks(
    config: Config, limit: Optional[int] = None, dry_run: bool = False, full: bool = False
) -> bool:
    """Save every bookmark that has not been handled yet.

    Bookmarks come newest first, so after one complete pass a run can stop at the
    first page holding nothing new. Each page is first read as bare IDs, because X
    bills media and authors separately.

    Args:
        limit: Stop after this many new posts.
        dry_run: List new posts without saving anything.
        full: Read every page even if the newest hold nothing new.
    """
    logger = get_logger(__name__)
    counts = {"saved": 0, "skipped": 0, "failed": 0}

    try:
        with _run_lock(config):
            _check_storage(config)
            api_client = TwitterClient(config)
            state = StateManager(config)
            try:
                storage = LocalStorage(config)
                quarantine_manager = QuarantineManager(config)
                user = api_client.get_me()
                logger.info("Checking bookmarks of @%s", user["username"])

                stop_early = not full and state.get_app_state(SCAN_PENDING) == "0"
                if not dry_run:
                    state.set_app_state(SCAN_PENDING, "1")
                page_size = CHECK_PAGE if stop_early else FULL_PAGE
                if limit is not None:
                    page_size = max(1, min(page_size, limit))

                complete = False
                handled = 0
                token: Optional[str] = None
                while not _shutdown_requested:
                    request = {"max_results": page_size, "pagination_token": token}
                    page = _fetch_page(api_client, user["id"], ids_only=True, **request)
                    if page is None:
                        break
                    new_ids = {t["id"] for t in page["tweets"] if not state.is_known(t["id"])}
                    counts["skipped"] += len(page["tweets"]) - len(new_ids)
                    next_token = page["next_token"]

                    if new_ids and dry_run:
                        for tweet_id in sorted(new_ids, reverse=True):
                            print(f"Would save https://x.com/i/status/{tweet_id}")
                        handled += len(new_ids)
                    elif new_ids:
                        page = _fetch_page(api_client, user["id"], **request)
                        if page is None:
                            break
                        for tweet in page["tweets"]:
                            if _shutdown_requested or (limit is not None and handled >= limit):
                                break
                            if state.is_known(tweet["id"]):
                                continue
                            saved = _handle_tweet(
                                tweet, page["includes"], api_client, storage, state,
                                quarantine_manager, config,
                            )
                            counts["saved" if saved else "failed"] += 1
                            handled += 1
                    if _shutdown_requested or (limit is not None and handled >= limit):
                        break
                    if not next_token or not page["tweets"] or (stop_early and not new_ids):
                        complete = True
                        break
                    token = next_token

                if complete and not dry_run:
                    state.set_app_state(SCAN_PENDING, "0")
            finally:
                state.close()
    except (AuthError, AccessError, StorageUnavailable, AlreadyRunning) as e:
        logger.error("%s", e)
        return False
    except Exception as e:
        logger.error("Download failed: %s", e, exc_info=True)
        return False

    if not dry_run:
        logger.info(
            "Finished: %(saved)d saved, %(skipped)d already done, %(failed)d failed", counts
        )
    return True


def _files_present(record: Dict) -> bool:
    """Check on disk that a post's text and all of its media are really there."""
    if not record["folder_path"]:
        return False
    folder, tweet_id = Path(record["folder_path"]), record["tweet_id"]
    text = folder / f"{tweet_id}.txt"
    media = [p for p in folder.glob(f"{tweet_id}_[0-9]*.*") if p.stat().st_size > 0]
    return text.is_file() and text.stat().st_size > 0 and len(media) >= record["media_count"]


def remove_saved(config: Config, limit: Optional[int], dry_run: bool = False) -> bool:
    """Remove the oldest visible bookmarks from X, if their files are on disk.

    X only lists the newest 800 or so, so this may bring older ones into view.
    The next download reads every page to look for them.
    """
    logger = get_logger(__name__)
    if limit is None or limit < 1:
        logger.error("Say how many bookmarks to remove, for example --limit 20")
        return False
    removed = 0
    try:
        with _run_lock(config):
            _check_storage(config)
            api_client = TwitterClient(config)
            state = StateManager(config)
            try:
                user_id = api_client.get_me()["id"]
                visible: List[str] = []
                token: Optional[str] = None
                while True:
                    page = _fetch_page(
                        api_client, user_id, max_results=FULL_PAGE,
                        pagination_token=token, ids_only=True,
                    )
                    if page is None:
                        return False
                    visible += [t["id"] for t in page["tweets"]]
                    token = page["next_token"]
                    if not token or not page["tweets"]:
                        break
                logger.info("X lists %d bookmarks", len(visible))

                chosen: List[str] = []
                for tweet_id in reversed(visible):
                    record = state.get_saved(tweet_id)
                    if record and _files_present(record):
                        chosen.append(tweet_id)
                    if len(chosen) == limit:
                        break

                if chosen and not dry_run:
                    state.set_app_state(SCAN_PENDING, "1")
                for tweet_id in chosen:
                    if dry_run:
                        print(f"Would remove https://x.com/i/status/{tweet_id}")
                        continue
                    while not _shutdown_requested:
                        try:
                            api_client.remove_bookmark(user_id, tweet_id)
                        except RateLimitError as e:
                            _wait_for_rate_limit(e)
                            continue
                        state.mark_removed(tweet_id)
                        removed += 1
                        logger.info("Removed bookmark https://x.com/i/status/%s", tweet_id)
                        break
            finally:
                state.close()
    except AccessError as e:
        logger.error("%s", e)
        if e.status_code == 403:
            logger.error("Removing needs a sign-in made with 'login --allow-removal'")
        return False
    except (AuthError, StorageUnavailable, AlreadyRunning) as e:
        logger.error("%s", e)
        return False
    except Exception as e:
        logger.error("Removing bookmarks failed: %s", e, exc_info=True)
        return False
    if not dry_run:
        logger.info("Removed %d bookmarks. Run 'download' to look for older ones", removed)
    return True


def show_stats(config) -> bool:
    """Display processing statistics.

    Returns:
        True if successful, False otherwise
    """
    logger = get_logger(__name__)

    try:
        state = StateManager(config)
        stats = state.get_processing_stats()
        state.close()

        print("Processing Statistics")
        print("=====================")
        print(f"Processed:    {stats.total_processed}")
        print(f"Failed:       {stats.total_failed}")
        print(f"Quarantined:  {stats.total_quarantined}")
        print(f"Media Files:  {stats.total_media_downloaded}")
        if stats.last_run_at:
            print(f"Last Run:     {stats.last_run_at}")
        else:
            print("Last Run:     (never)")
        return True

    except Exception as e:
        logger.error(f"Failed to get statistics: {e}", exc_info=True)
        return False


def _retry_one(
    item: Dict,
    api_client: TwitterClient,
    storage: LocalStorage,
    state: StateManager,
    quarantine_manager: QuarantineManager,
    config: Config,
) -> Dict:
    """Retry one quarantined post from its saved copy, then from a fresh one."""
    tweet_id = item["tweet_id"]
    data = quarantine_manager.get_tweet_data(tweet_id)
    error: Optional[Exception] = None
    for fresh in (False, True):
        try:
            if fresh:
                data = api_client.get_tweet(tweet_id) or data
            if data is None:
                raise ValueError(f"Post {tweet_id} is deleted or private")
            _process_tweet(data["tweet"], data["includes"], api_client, storage, state, config)
            quarantine_manager.remove_item(tweet_id)
            return {"tweet_id": tweet_id, "outcome": "success"}
        except (AuthError, AccessError, RateLimitError):
            raise
        except Exception as e:
            _check_storage(config)
            error = e

    assert error is not None
    retry_count = (item.get("retry_count") or 0) + 1
    category = classify_error(error)
    quarantine_manager.quarantine_item(tweet_id, data, error, category, retry_count)
    state.mark_quarantined(tweet_id, str(error), retry_count)
    return {
        "tweet_id": tweet_id,
        "outcome": "failed",
        "error": str(error),
        "error_category": category.value,
        "retry_count": retry_count,
    }


def retry_quarantine(
    config: Config, limit: Optional[int] = None, max_retries: Optional[int] = None
) -> bool:
    """Retry posts that failed earlier.

    Args:
        limit: Maximum number of posts to retry.
        max_retries: Leave out posts already retried this many times.
    """
    logger = get_logger(__name__)
    results: List[Dict] = []
    try:
        with _run_lock(config):
            _check_storage(config)
            state = StateManager(config)
            try:
                items = state.get_quarantined_bookmarks(
                    limit if limit is not None else 100, max_retries
                )
                if not items:
                    logger.info("No failed posts to retry")
                    return True
                api_client = TwitterClient(config)
                storage = LocalStorage(config)
                quarantine_manager = QuarantineManager(config)
                for item in items:
                    if _shutdown_requested:
                        break
                    results.append(_retry_one(
                        item, api_client, storage, state, quarantine_manager, config
                    ))
                report = quarantine_manager.generate_report(results)
            finally:
                state.close()
    except (AuthError, AccessError, RateLimitError, StorageUnavailable, AlreadyRunning) as e:
        logger.error("%s", e)
        return False
    except Exception as e:
        logger.error("Quarantine retry failed: %s", e, exc_info=True)
        return False

    succeeded = sum(1 for r in results if r["outcome"] == "success")
    logger.info(
        "Retried %d posts: %d saved, %d still failing. Report: %s",
        len(results), succeeded, len(results) - succeeded, report,
    )
    return True


def serve(config: Config) -> bool:
    """Download on a schedule until told to stop. Failed runs wait for the next one."""
    logger = get_logger(__name__)
    hours = float(config["schedule"]["interval_hours"])
    if hours <= 0:
        raise ValueError("schedule.interval_hours must be more than 0")
    while not _shutdown_requested:
        if download_bookmarks(config) and not _shutdown_requested:
            retry_quarantine(config, max_retries=config["quarantine"]["max_retries"])
        if not _shutdown_requested:
            logger.info("Next run in %g hours", hours)
            _sleep(hours * 3600)
    logger.info("Stopped")
    return True


def clear_cache(config, older_than_days: int = 90) -> bool:
    """Clear old cache and history.

    Args:
        config: Configuration instance
        older_than_days: Clear items older than this many days

    Returns:
        True if successful, False otherwise
    """
    logger = get_logger(__name__)

    try:
        logger.info(f"Clearing entries older than {older_than_days} days...")
        state = StateManager(config)
        cleared = state.clear_old_entries(days=older_than_days)
        state.close()
        logger.info(f"Cleared {cleared} old entries.")
        print(f"Cleared {cleared} old entries.")
        return True

    except Exception as e:
        logger.error(f"Cache clearing failed: {e}", exc_info=True)
        return False


def main():
    """Main entry point for CLI."""
    parser = argparse.ArgumentParser(
        description="Download media from X (Twitter) bookmarks",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Sign in to X (needed once)
  python -m bookmark_downloader login

  # Verify setup and configuration
  python -m bookmark_downloader verify_setup

  # Download all bookmarks
  python -m bookmark_downloader download

  # Download only first 10 bookmarks
  python -m bookmark_downloader download --limit 10

  # Keep running and download on a schedule
  python -m bookmark_downloader serve

  # Show statistics
  python -m bookmark_downloader show_stats

  # Retry failed downloads
  python -m bookmark_downloader retry_quarantine

  # Clear old cache
  python -m bookmark_downloader clear_cache
        """,
    )

    parser.add_argument(
        "command",
        choices=[
            "login",
            "download",
            "serve",
            "verify_setup",
            "show_stats",
            "remove_saved",
            "retry_quarantine",
            "clear_cache",
        ],
        help="Command to execute",
    )

    parser.add_argument(
        "--config",
        help="Path to config file (config.yaml)",
        default=None,
    )

    parser.add_argument(
        "--limit",
        type=int,
        help="Limit number of items to process",
        default=None,
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List new bookmarks without downloading (X still bills the lookup)",
    )

    parser.add_argument(
        "--allow-removal",
        action="store_true",
        help="With login: also ask X for permission to remove bookmarks",
    )

    parser.add_argument(
        "--full",
        action="store_true",
        help="Read every page of bookmarks, not only up to the first already saved",
    )

    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="Override log level from config",
        default=None,
    )

    args = parser.parse_args()

    try:
        # Load configuration
        config = reload_config(args.config)

        # Override log level if specified
        if args.log_level:
            config["logging"]["level"] = args.log_level

        # Set up logging
        setup_logging(config)
        logger = get_logger(__name__)

        # Execute command
        if args.command == "login":
            success = login(config, allow_removal=args.allow_removal)
        elif args.command == "verify_setup":
            success = verify_setup(config)
        elif args.command == "serve":
            with _shutdown_signals():
                success = serve(config)
        elif args.command == "download":
            with _shutdown_signals():
                success = download_bookmarks(
                    config, limit=args.limit, dry_run=args.dry_run, full=args.full
                )
        elif args.command == "remove_saved":
            with _shutdown_signals():
                success = remove_saved(config, limit=args.limit, dry_run=args.dry_run)
        elif args.command == "show_stats":
            success = show_stats(config)
        elif args.command == "retry_quarantine":
            with _shutdown_signals():
                success = retry_quarantine(config, limit=args.limit)
        elif args.command == "clear_cache":
            success = clear_cache(config)
        else:
            logger.error(f"Unknown command: {args.command}")
            success = False

        # Return appropriate exit code
        return 0 if success else 1

    except KeyboardInterrupt:
        logger = get_logger(__name__)
        logger.info("Interrupted by user")
        return 130
    except Exception as e:
        logger = get_logger(__name__)
        logger.error(f"Fatal error: {e}")
        return 1


def cli():
    """CLI entry point (for console_scripts in setup.py)."""
    sys.exit(main())


if __name__ == "__main__":
    sys.exit(main())
