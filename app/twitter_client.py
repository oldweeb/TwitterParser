from __future__ import annotations

import asyncio
import logging
from datetime import datetime

import httpx

from app.models import TweetPost, TwitterSection, TwitterUserProfile
from app.utils import normalize_username


class TwitterClientError(RuntimeError):
    """Base exception for Twitter/X API failures."""


class TwitterAuthError(TwitterClientError):
    """Raised when the X API rejects authentication."""


class TwitterTransientError(TwitterClientError):
    """Raised for temporary network or API failures that should be retried."""


class TwitterUserNotFoundError(TwitterClientError):
    """Raised when a configured X account cannot be resolved."""


class TwitterClient:
    def __init__(self, settings: TwitterSection, logger: logging.Logger | None = None):
        self.settings = settings
        self.logger = logger or logging.getLogger(__name__)
        self._client: httpx.AsyncClient | None = None
        self._user_cache: dict[str, TwitterUserProfile] = {}

    async def start(self) -> None:
        if self._client is not None:
            return
        self._client = httpx.AsyncClient(
            base_url=self.settings.base_url,
            timeout=self.settings.request_timeout_seconds,
            headers={
                "Authorization": f"Bearer {self.settings.bearer_token}",
                "User-Agent": "twitter-telegram-forwarder/1.0",
            },
        )
        self.logger.info("Initialized Twitter/X client base_url=%s", self.settings.base_url)

    async def close(self) -> None:
        if self._client is None:
            return
        await self._client.aclose()
        self._client = None
        self.logger.info("Closed Twitter/X client")

    def update_settings(self, settings: TwitterSection) -> None:
        self.settings = settings
        if self._client is not None:
            self._client.headers["Authorization"] = f"Bearer {self.settings.bearer_token}"
        self.logger.info("Updated Twitter/X client settings")

    async def resolve_user(self, username: str) -> TwitterUserProfile:
        normalized_username = normalize_username(username)
        cached = self._user_cache.get(normalized_username)
        if cached is not None:
            return cached.model_copy(deep=True)

        payload = await self._request_json(
            "GET",
            f"/2/users/by/username/{normalized_username}",
            params={"user.fields": "name,username"},
        )
        data = payload.get("data")
        if not data:
            errors = payload.get("errors") or []
            if errors:
                raise TwitterUserNotFoundError(
                    errors[0].get("detail", f"X account @{normalized_username} was not found.")
                )
            raise TwitterUserNotFoundError(f"X account @{normalized_username} was not found.")

        profile = TwitterUserProfile(
            user_id=str(data["id"]),
            username=str(data["username"]).lower(),
            display_name=str(data.get("name") or data["username"]),
        )
        self._user_cache[normalized_username] = profile
        self.logger.debug(
            "Resolved X username username=%s user_id=%s",
            normalized_username,
            profile.user_id,
        )
        return profile.model_copy(deep=True)

    async def get_latest_post_id(self, username: str) -> str | None:
        posts = await self.fetch_recent_posts(username=username, since_id=None, max_results=5)
        if not posts:
            return None
        return posts[-1].id

    async def fetch_recent_posts(
        self,
        username: str,
        since_id: str | None,
        max_results: int | None = None,
    ) -> list[TweetPost]:
        profile = await self.resolve_user(username)
        overall_limit = max_results or self.settings.max_results_per_poll
        overall_limit = max(1, min(overall_limit, self.settings.max_results_per_poll, 500))

        posts: list[TweetPost] = []
        pagination_token: str | None = None

        while len(posts) < overall_limit:
            page_size = min(100, overall_limit - len(posts))
            params: dict[str, str | int] = {
                "max_results": page_size,
                "tweet.fields": "created_at",
            }
            if since_id:
                params["since_id"] = since_id
            if pagination_token:
                params["pagination_token"] = pagination_token

            payload = await self._request_json(
                "GET",
                f"/2/users/{profile.user_id}/tweets",
                params=params,
            )

            items = payload.get("data", [])
            for item in items:
                created_at_raw = item.get("created_at")
                created_at = None
                if created_at_raw:
                    created_at = datetime.fromisoformat(
                        str(created_at_raw).replace("Z", "+00:00")
                    )
                posts.append(
                    TweetPost(
                        id=str(item["id"]),
                        text=str(item.get("text", "")),
                        username=profile.username,
                        display_name=profile.display_name,
                        created_at=created_at,
                    )
                )

            meta = payload.get("meta", {})
            pagination_token = meta.get("next_token")
            if not pagination_token or not items:
                break

        posts.sort(key=lambda post: int(post.id))
        self.logger.debug(
            "Fetched X posts username=%s since_id=%s count=%s",
            profile.username,
            since_id,
            len(posts),
        )
        return posts

    async def _request_json(
        self,
        method: str,
        url: str,
        params: dict[str, str | int] | None = None,
    ) -> dict:
        if self._client is None:
            raise TwitterClientError("Twitter client has not been started.")

        max_attempts = 3
        last_error: Exception | None = None

        for attempt in range(1, max_attempts + 1):
            try:
                response = await self._client.request(method=method, url=url, params=params)
            except httpx.RequestError as exc:
                last_error = exc
                if attempt == max_attempts:
                    raise TwitterTransientError(
                        f"Network error while calling X API: {exc}"
                    ) from exc
                delay_seconds = min(2**attempt, 10)
                self.logger.warning(
                    "Transient X API network error attempt=%s delay=%ss error=%s",
                    attempt,
                    delay_seconds,
                    exc,
                )
                await asyncio.sleep(delay_seconds)
                continue

            if response.status_code == 401:
                raise TwitterAuthError("X API authentication failed.")
            if response.status_code == 404:
                raise TwitterUserNotFoundError("X API resource was not found.")
            if response.status_code in {429, 500, 502, 503, 504}:
                delay_seconds = self._retry_delay_seconds(response, attempt)
                if attempt == max_attempts:
                    raise TwitterTransientError(
                        f"X API temporary failure after {max_attempts} attempts "
                        f"(status={response.status_code})."
                    )
                self.logger.warning(
                    "Transient X API response attempt=%s status=%s delay=%ss",
                    attempt,
                    response.status_code,
                    delay_seconds,
                )
                await asyncio.sleep(delay_seconds)
                continue
            if response.is_error:
                message = self._extract_error_message(response)
                raise TwitterClientError(
                    f"X API request failed with status {response.status_code}: {message}"
                )

            payload = response.json()
            if not isinstance(payload, dict):
                raise TwitterClientError("X API returned an unexpected JSON payload.")
            return payload

        raise TwitterTransientError(f"X API request failed: {last_error}")

    def _retry_delay_seconds(self, response: httpx.Response, attempt: int) -> int:
        retry_after = response.headers.get("Retry-After")
        if retry_after and retry_after.isdigit():
            return max(1, int(retry_after))
        return min(2**attempt, 15)

    @staticmethod
    def _extract_error_message(response: httpx.Response) -> str:
        try:
            payload = response.json()
        except ValueError:
            return response.text[:300]
        if isinstance(payload, dict):
            errors = payload.get("errors")
            if isinstance(errors, list) and errors:
                detail = errors[0].get("detail")
                if detail:
                    return str(detail)
            title = payload.get("title")
            detail = payload.get("detail")
            if title and detail:
                return f"{title}: {detail}"
            if title:
                return str(title)
            if detail:
                return str(detail)
        return response.text[:300]
