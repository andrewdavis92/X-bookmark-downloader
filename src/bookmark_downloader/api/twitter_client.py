"""X API v2 client for reading bookmarks."""

import re
import time
from typing import Any, Callable, Dict, List, Optional

import httpx
from typing_extensions import NotRequired, TypedDict

from bookmark_downloader.api.auth import XAuth
from bookmark_downloader.config import Config
from bookmark_downloader.utils.logger import get_logger

logger = get_logger(__name__)

MAX_ATTEMPTS = 3

# X's guides use the "tweet" parameter names while its newer reference pages use
# "post" names. We send the first and fall back to the second if X rejects it.
_MEDIA = {
    "media.fields": "media_key,type,url,variants,preview_image_url",
    "user.fields": "id,username,name",
}
_PARAM_STYLES: List[Dict[str, str]] = [
    {
        "tweet.fields": "id,text,author_id,created_at,attachments,referenced_tweets,note_tweet",
        "expansions": "author_id,attachments.media_keys,referenced_tweets.id,"
                      "referenced_tweets.id.author_id,"
                      "referenced_tweets.id.attachments.media_keys",
        **_MEDIA,
    },
    {
        "post.fields": "id,text,created_at,attachments,note_post",
        "expansions": "author_id,attachments.media_keys,referenced_posts",
        **_MEDIA,
    },
]


class BookmarksResponse(TypedDict):
    tweets: List[Dict[str, Any]]
    includes: Dict[str, Any]
    next_token: Optional[str]


class MediaUrl(TypedDict):
    url: str
    type: str  # "photo", "video", "animated_gif"
    media_key: NotRequired[str]


class TwitterAPIError(Exception):
    """X answered with an error."""

    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


class RateLimitError(TwitterAPIError):
    """HTTP 429."""

    def __init__(self, reset_at: Optional[int] = None) -> None:
        super().__init__("Rate limit exceeded", status_code=429)
        self.reset_at = reset_at


class AccessError(TwitterAPIError):
    """No request will succeed until the account or its credit is fixed."""


def _normalise_tweet(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Use one set of names, and the full text of long posts."""
    tweet = dict(raw)
    if "referenced_posts" in tweet:
        tweet["referenced_tweets"] = tweet.pop("referenced_posts")
    note = tweet.pop("note_post", None) or tweet.pop("note_tweet", None)
    if note and note.get("text"):
        tweet["text"] = note["text"]
    return tweet


def _normalise_includes(raw: Dict[str, Any]) -> Dict[str, Any]:
    includes = dict(raw)
    tweets = includes.pop("posts", None) or includes.get("tweets") or []
    includes["tweets"] = [_normalise_tweet(t) for t in tweets]
    return includes


class TwitterClient:
    def __init__(
        self,
        config: Config,
        http: Optional[httpx.Client] = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        twitter = config["twitter"]
        self._base_url = twitter["api_base_url"].rstrip("/")
        self._http = http or httpx.Client(timeout=twitter["request_timeout"])
        self._sleep = sleep
        self.auth = XAuth(config, self._http)
        self._style = 0

    # -- requests --------------------------------------------------------

    def _get(self, path: str, params: Dict[str, Any]) -> Dict[str, Any]:
        return self._request("GET", path, params)

    def _request(self, method: str, path: str, params: Dict[str, Any]) -> Dict[str, Any]:
        refreshed = False
        attempt = 0
        while True:
            attempt += 1
            try:
                token = self.auth.get_access_token()
                response = self._http.request(
                    method,
                    self._base_url + path,
                    params=params,
                    headers={"Authorization": f"Bearer {token}"},
                )
            except httpx.HTTPError as e:
                if attempt >= MAX_ATTEMPTS:
                    raise TwitterAPIError(f"Could not reach X: {e}", status_code=0) from e
                self._sleep(2 ** attempt)
                continue

            status = response.status_code
            if status == 401 and not refreshed:
                refreshed = True
                self.auth.get_access_token(force_refresh=True)
                continue
            if status >= 500 and attempt < MAX_ATTEMPTS:
                self._sleep(2 ** attempt)
                continue
            if status == 429:
                reset = response.headers.get("x-rate-limit-reset", "")
                raise RateLimitError(reset_at=int(reset) if reset.isdigit() else None)
            if status >= 400:
                self._raise(response)
            return response.json()

    @staticmethod
    def _raise(response: httpx.Response) -> None:
        status = response.status_code
        try:
            body = response.json()
            detail = body.get("detail") or body.get("title") or str(body.get("errors") or "")
        except (ValueError, AttributeError):
            detail = response.text[:200]
        hints = {
            401: "X rejected the sign-in. Run the 'login' command again.",
            402: "The X developer account is out of credit. Top it up in the X developer console.",
            403: "X refused access. Check the app's permissions in the developer console.",
        }
        if status in hints:
            raise AccessError(f"{hints[status]} (HTTP {status}: {detail})", status)
        raise TwitterAPIError(f"X API error {status}: {detail}", status)

    def _get_with_fields(self, path: str, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return self._get(path, {**_PARAM_STYLES[self._style], **params})
        except TwitterAPIError as e:
            if e.status_code != 400 or self._style != 0:
                raise
            logger.info("X rejected the request fields, trying the newer names (%s)", e)
            body = self._get(path, {**_PARAM_STYLES[1], **params})
            self._style = 1
            return body

    # -- endpoints -------------------------------------------------------

    def get_me(self) -> Dict[str, str]:
        """The signed-in user, remembered after the first (billed) lookup."""
        user = self.auth.get_saved_user()
        if user is None:
            user = self._get("/2/users/me", {})["data"]
            self.auth.save_user(user)
        return user

    def get_bookmarks(
        self,
        user_id: str,
        max_results: int = 100,
        pagination_token: Optional[str] = None,
        ids_only: bool = False,
    ) -> BookmarksResponse:
        """Fetch one page, newest bookmark first.

        ``ids_only`` leaves out media and authors, which X bills separately.
        """
        params: Dict[str, Any] = {"max_results": max_results}
        if pagination_token:
            params["pagination_token"] = pagination_token
        path = f"/2/users/{user_id}/bookmarks"
        raw = self._get(path, params) if ids_only else self._get_with_fields(path, params)
        return BookmarksResponse(
            tweets=[_normalise_tweet(t) for t in raw.get("data") or []],
            includes=_normalise_includes(raw.get("includes") or {}),
            next_token=(raw.get("meta") or {}).get("next_token"),
        )

    def remove_bookmark(self, user_id: str, tweet_id: str) -> None:
        """Remove a bookmark. Needs a sign-in made with ``--allow-removal``."""
        body = self._request("DELETE", f"/2/users/{user_id}/bookmarks/{tweet_id}", {})
        if (body.get("data") or {}).get("bookmarked") is not False:
            raise TwitterAPIError(f"X did not confirm removing {tweet_id}", 200)

    def get_tweet(self, tweet_id: str) -> Optional[Dict[str, Any]]:
        """Return ``{"tweet", "includes"}``, or None if it is deleted or hidden."""
        try:
            raw = self._get_with_fields(f"/2/tweets/{tweet_id}", {})
        except TwitterAPIError as e:
            if e.status_code == 404:
                return None
            raise
        if not raw.get("data"):
            return None
        return {
            "tweet": _normalise_tweet(raw["data"]),
            "includes": _normalise_includes(raw.get("includes") or {}),
        }


# -- media -----------------------------------------------------------------

_IMAGE_SIZES = {"high": "orig", "medium": "medium", "low": "small"}


def _pick_variant(variants: List[Dict[str, Any]], quality: str) -> Optional[Dict[str, Any]]:
    mp4s = [v for v in variants if v.get("content_type") == "video/mp4"]
    if not mp4s:
        return variants[0] if variants else None
    mp4s.sort(key=lambda v: v.get("bit_rate", 0))
    wanted = re.match(r"(\d+)p$", str(quality))
    if wanted:
        def short_side(v: Dict[str, Any]) -> int:
            size = re.search(r"/(\d+)x(\d+)/", v["url"])
            return min(int(size.group(1)), int(size.group(2))) if size else 0

        fitting = [v for v in mp4s if short_side(v) <= int(wanted.group(1))]
        return fitting[-1] if fitting else mp4s[0]
    return mp4s[-1]


def extract_media_urls(
    tweet: Dict[str, Any],
    includes: Dict[str, Any],
    image_quality: str = "high",
    video_quality: str = "best",
) -> List[MediaUrl]:
    """List the downloadable media of a post, in the order it was attached."""
    keys = (tweet.get("attachments") or {}).get("media_keys") or []
    by_key = {m["media_key"]: m for m in includes.get("media") or []}
    results: List[MediaUrl] = []
    for key in keys:
        media = by_key.get(key)
        if media is None:
            continue
        if media["type"] == "photo" and media.get("url"):
            size = _IMAGE_SIZES.get(image_quality, "orig")
            url = str(httpx.URL(media["url"]).copy_merge_params({"name": size}))
            results.append(MediaUrl(url=url, type="photo", media_key=key))
        elif media["type"] in ("video", "animated_gif"):
            variant = _pick_variant(media.get("variants") or [], video_quality)
            if variant:
                results.append(MediaUrl(url=variant["url"], type=media["type"], media_key=key))
    return results


def missing_media(tweet: Dict[str, Any], includes: Dict[str, Any]) -> bool:
    """True if the post has attachments that the response did not describe."""
    keys = (tweet.get("attachments") or {}).get("media_keys") or []
    known = {m["media_key"] for m in includes.get("media") or []}
    return any(k not in known for k in keys)
