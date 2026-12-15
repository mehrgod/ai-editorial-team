from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import json
import logging
import os
import time
from typing import Any, Protocol
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

from dotenv import load_dotenv

from ai_editorial_team.domain.models import (
    PublicationRequest,
    PublicationResult,
)
from ai_editorial_team.domain.ports import SocialPublisher
from ai_editorial_team.infrastructure.publishing.token_secrets import (
    TOKEN_SECRET_NAME,
    TokenSecretError,
    read_secret_values,
    update_secret_values,
)


DEFAULT_GRAPH_API_VERSION = "v24.0"
GRAPH_API_BASE_URL = "https://graph.instagram.com"
TOKEN_REFRESH_URL = f"{GRAPH_API_BASE_URL}/refresh_access_token"
TOKEN_REFRESH_AGE = timedelta(days=30)
TOKEN_LIFETIME = timedelta(days=60)
# Do not fall back near nominal expiry: Meta's TTL is slightly below 60 days.
TOKEN_SAFE_LIFETIME = timedelta(days=59)
CONTAINER_READY_STATUS = "FINISHED"
CONTAINER_TERMINAL_FAILURE_STATUSES = {"ERROR", "EXPIRED"}
CONTAINER_STATUS_ATTEMPTS = 26
CONTAINER_STATUS_DELAY_SECONDS = 12
MEDIA_PUBLISH_ATTEMPTS = 3
MEDIA_PUBLISH_RETRY_DELAY_SECONDS = 10
MEDIA_ID_NOT_AVAILABLE_MESSAGE = "Media ID is not available"


logger = logging.getLogger(__name__)


class InstagramPublishingError(RuntimeError):
    """Raised when Instagram publishing fails."""


class InstagramPublishingConfigurationError(InstagramPublishingError):
    """Raised when required Instagram publishing configuration is missing."""


class InstagramAuthenticationError(InstagramPublishingError):
    """Raised when Meta rejects the access token or account access."""


class InstagramTokenRefreshError(InstagramPublishingError):
    """Raised when a token refresh cannot be validated."""


class InstagramTokenPersistenceError(InstagramPublishingError):
    """Raised when the production token cannot be read or safely persisted."""


class InstagramMediaContainerError(InstagramPublishingError):
    """Raised when media container creation fails."""


class InstagramMediaPublishError(InstagramPublishingError):
    """Raised when media publishing fails."""


class InstagramPublicationLookupError(InstagramPublishingError):
    """Raised when the published media permalink cannot be resolved."""


@dataclass(frozen=True)
class InstagramPublishingConfig:
    instagram_professional_account_id: str
    meta_access_token: str
    graph_api_version: str = DEFAULT_GRAPH_API_VERSION
    meta_token_refreshed_at: str = ""
    token_source: str = "secrets_manager"

    @classmethod
    def from_env(cls) -> "InstagramPublishingConfig":
        load_dotenv()

        instagram_professional_account_id = os.environ.get(
            "INSTAGRAM_PROFESSIONAL_ACCOUNT_ID"
        )
        meta_access_token = os.environ.get("META_ACCESS_TOKEN", "")
        token_source = os.environ.get("META_TOKEN_SOURCE", "secrets_manager")
        if token_source not in {"secrets_manager", "environment"}:
            raise InstagramPublishingConfigurationError(
                "META_TOKEN_SOURCE must be secrets_manager or environment."
            )
        if token_source == "environment" and any(
            os.environ.get(name)
            for name in (
                "AWS_EXECUTION_ENV",
                "ECS_CONTAINER_METADATA_URI",
                "ECS_CONTAINER_METADATA_URI_V4",
            )
        ):
            raise InstagramPublishingConfigurationError(
                "ECS Instagram publishing must use Secrets Manager."
            )
        graph_api_version = (
            os.environ.get("GRAPH_API_VERSION") or DEFAULT_GRAPH_API_VERSION
        )

        missing = [
            name
            for name, value in [
                (
                    "INSTAGRAM_PROFESSIONAL_ACCOUNT_ID",
                    instagram_professional_account_id,
                ),
                (
                    "META_ACCESS_TOKEN",
                    meta_access_token if token_source == "environment" else True,
                ),
            ]
            if not value
        ]
        if missing:
            raise InstagramPublishingConfigurationError(
                "Missing required Instagram publishing configuration: "
                + ", ".join(missing)
            )

        return cls(
            instagram_professional_account_id=instagram_professional_account_id or "",
            meta_access_token=meta_access_token,
            graph_api_version=graph_api_version,
            meta_token_refreshed_at=os.environ.get("META_TOKEN_REFRESHED_AT", ""),
            token_source=token_source,
        )


class InstagramGraphApi(Protocol):
    def create_carousel_item_container(self, image_url: str) -> str:
        ...

    def create_carousel_container(
        self, caption: str, child_container_ids: list[str]
    ) -> str:
        ...

    def fetch_container_status(self, container_id: str) -> str:
        ...

    def publish_media_container(self, container_id: str) -> str:
        ...

    def fetch_publication_url(self, publication_id: str) -> str:
        ...


@dataclass(frozen=True)
class MetaInstagramGraphApi:
    config: InstagramPublishingConfig

    def create_carousel_item_container(self, image_url: str) -> str:
        data = self._post_json(
            self._graph_url(f"/{self.config.instagram_professional_account_id}/media"),
            {
                "image_url": image_url,
                "is_carousel_item": "true",
                "access_token": self.config.meta_access_token,
            },
        )
        container_id = data.get("id")
        if not container_id:
            raise InstagramMediaContainerError(
                "Instagram carousel item container response did not include an id."
            )
        return str(container_id)

    def create_carousel_container(
        self, caption: str, child_container_ids: list[str]
    ) -> str:
        data = self._post_json(
            self._graph_url(f"/{self.config.instagram_professional_account_id}/media"),
            {
                "media_type": "CAROUSEL",
                "children": ",".join(child_container_ids),
                "caption": caption,
                "access_token": self.config.meta_access_token,
            },
        )
        container_id = data.get("id")
        if not container_id:
            raise InstagramMediaContainerError(
                "Instagram carousel parent container response did not include an id."
            )
        return str(container_id)

    def publish_media_container(self, container_id: str) -> str:
        data = self._post_json(
            self._graph_url(
                f"/{self.config.instagram_professional_account_id}/media_publish"
            ),
            {
                "creation_id": container_id,
                "access_token": self.config.meta_access_token,
            },
        )
        publication_id = data.get("id")
        if not publication_id:
            raise InstagramMediaPublishError(
                "Instagram publish response did not include an id."
            )
        return str(publication_id)

    def fetch_container_status(self, container_id: str) -> str:
        data = self._get_json(
            self._graph_url(f"/{container_id}"),
            {
                "fields": "status_code,status",
                "access_token": self.config.meta_access_token,
            },
        )
        status_code = data.get("status_code")
        if not status_code:
            raise InstagramMediaContainerError(
                "Instagram media container status response did not include "
                "status_code."
            )
        return str(status_code)

    def fetch_publication_url(self, publication_id: str) -> str:
        data = self._get_json(
            self._graph_url(f"/{publication_id}"),
            {
                "fields": "permalink",
                "access_token": self.config.meta_access_token,
            },
        )
        publication_url = data.get("permalink")
        if not publication_url:
            raise InstagramPublicationLookupError(
                "Instagram publication lookup did not include a permalink."
            )
        return str(publication_url)

    def _graph_url(self, path: str) -> str:
        return f"{GRAPH_API_BASE_URL}/{self.config.graph_api_version}{path}"

    def _post_json(self, url: str, payload: dict[str, str]) -> dict[str, Any]:
        encoded_body = urllib_parse.urlencode(payload).encode("utf-8")
        request = urllib_request.Request(
            url,
            data=encoded_body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "AI Editorial Team",
            },
            method="POST",
        )
        return self._request_json(request)

    def _get_json(self, url: str, params: dict[str, str]) -> dict[str, Any]:
        query_string = urllib_parse.urlencode(params)
        request = urllib_request.Request(
            f"{url}?{query_string}",
            headers={"User-Agent": "AI Editorial Team"},
            method="GET",
        )
        return self._request_json(request)

    def _request_json(self, request: urllib_request.Request) -> dict[str, Any]:
        try:
            with urllib_request.urlopen(request, timeout=30) as response:
                raw_body = response.read().decode("utf-8")
        except urllib_error.HTTPError as exc:
            raise self._error_from_http_error(exc) from None
        except urllib_error.URLError:
            raise InstagramPublishingError(
                "Instagram Graph API request failed."
            ) from None

        try:
            return json.loads(raw_body)
        except json.JSONDecodeError as exc:
            raise InstagramPublishingError(
                "Instagram Graph API returned invalid JSON."
            ) from exc

    def _error_from_http_error(
        self, exc: urllib_error.HTTPError
    ) -> InstagramPublishingError:
        body = exc.read().decode("utf-8") if exc.fp else ""
        message = _extract_meta_error_message(body) or ""

        if (
            exc.code in (401, 403)
            or _is_meta_authentication_error(message)
            or _meta_error_code(body) == 190
        ):
            return InstagramAuthenticationError(
                "Error validating access token or Instagram account access; "
                "manual reauthorization is required."
            )

        if MEDIA_ID_NOT_AVAILABLE_MESSAGE in message:
            return InstagramPublishingError(MEDIA_ID_NOT_AVAILABLE_MESSAGE)
        return InstagramPublishingError(
            f"Instagram Graph API request failed (HTTP {exc.code})."
        )


@dataclass(frozen=True)
class InstagramPublisher(SocialPublisher):
    """Publishes one Instagram carousel using the Graph API."""

    api: InstagramGraphApi
    status_attempts: int = CONTAINER_STATUS_ATTEMPTS
    status_delay_seconds: int = CONTAINER_STATUS_DELAY_SECONDS

    def publish(self, publication: PublicationRequest) -> PublicationResult:
        caption = publication.get("caption")
        if not caption:
            raise InstagramMediaContainerError(
                "Instagram carousel publishing requires a caption."
            )

        image_urls = publication.get("image_urls") or []
        if len(image_urls) != 3:
            raise InstagramMediaContainerError(
                "Instagram carousel publishing requires exactly 3 image URLs."
            )
        if any(not image_url for image_url in image_urls):
            raise InstagramMediaContainerError(
                "Instagram carousel publishing requires every image URL to be set."
            )

        try:
            child_container_ids = [
                self.api.create_carousel_item_container(image_url)
                for image_url in image_urls
            ]
        except InstagramAuthenticationError:
            raise
        except InstagramPublishingError as exc:
            raise InstagramMediaContainerError(
                f"Instagram carousel item container creation failed: {exc}"
            ) from exc

        for child_container_id in child_container_ids:
            self._wait_until_container_ready(child_container_id)

        try:
            parent_container_id = self.api.create_carousel_container(
                caption=caption,
                child_container_ids=child_container_ids,
            )
        except InstagramAuthenticationError:
            raise
        except InstagramPublishingError as exc:
            raise InstagramMediaContainerError(
                f"Instagram carousel parent container creation failed: {exc}"
            ) from exc

        self._wait_until_container_ready(parent_container_id)

        publication_id = self._publish_ready_container(parent_container_id)

        try:
            publication_url = self.api.fetch_publication_url(publication_id)
        except InstagramAuthenticationError:
            raise
        except InstagramPublishingError as exc:
            raise InstagramPublicationLookupError(
                f"Instagram publication URL lookup failed: {exc}"
            ) from exc

        return {
            "platform": "Instagram",
            "publication_id": publication_id,
            "publication_url": publication_url,
        }

    def _wait_until_container_ready(self, container_id: str) -> None:
        last_status = ""
        for attempt in range(self.status_attempts):
            try:
                last_status = self.api.fetch_container_status(container_id)
            except InstagramAuthenticationError:
                raise
            except InstagramPublishingError as exc:
                raise InstagramMediaContainerError(
                    f"Instagram media container status check failed: {exc}"
                ) from exc

            logger.info(
                "Instagram media container %s status: %s (%s/%s)",
                container_id,
                last_status,
                attempt + 1,
                self.status_attempts,
            )

            if last_status == CONTAINER_READY_STATUS:
                return
            if last_status in CONTAINER_TERMINAL_FAILURE_STATUSES:
                raise InstagramMediaContainerError(
                    "Instagram media container failed while processing: "
                    f"{last_status}"
                )

            if attempt < self.status_attempts - 1:
                time.sleep(self.status_delay_seconds)

        raise InstagramMediaContainerError(
            "Instagram media container was not ready to publish after "
            f"{self.status_attempts} checks. Last status: {last_status}."
        )

    def _publish_ready_container(self, container_id: str) -> str:
        for attempt in range(MEDIA_PUBLISH_ATTEMPTS):
            try:
                return self.api.publish_media_container(container_id)
            except InstagramAuthenticationError:
                raise
            except InstagramPublishingError as exc:
                if (
                    _is_media_id_not_available_error(exc)
                    and attempt < MEDIA_PUBLISH_ATTEMPTS - 1
                ):
                    logger.info(
                        "Instagram media container %s was FINISHED but not "
                        "available to publish yet (%s/%s). Retrying in %s seconds.",
                        container_id,
                        attempt + 1,
                        MEDIA_PUBLISH_ATTEMPTS,
                        MEDIA_PUBLISH_RETRY_DELAY_SECONDS,
                    )
                    time.sleep(MEDIA_PUBLISH_RETRY_DELAY_SECONDS)
                    continue

                raise InstagramMediaPublishError(
                    f"Instagram media publishing failed: {exc}"
                ) from exc

        raise InstagramMediaPublishError(
            f"Instagram media publishing failed for container {container_id}."
        )


def _is_media_id_not_available_error(exc: InstagramPublishingError) -> bool:
    return MEDIA_ID_NOT_AVAILABLE_MESSAGE in str(exc)


def _is_meta_authentication_error(message: str) -> bool:
    normalized_message = message.lower()
    return any(
        phrase in normalized_message
        for phrase in (
            "error validating access token",
            "access token has expired",
            "session has expired",
            "invalid oauth access token",
            "oauth",
        )
    )


def _extract_meta_error_message(body: str) -> str | None:
    if not body:
        return None

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return body

    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if isinstance(error, dict):
        message = error.get("message")
        if message:
            return str(message)
        error_type = error.get("type")
        if error_type:
            return str(error_type)

    return body


def create_instagram_publisher_from_env() -> InstagramPublisher:
    config = InstagramPublishingConfig.from_env()
    if config.token_source == "environment":
        # Explicit local-only mode; never write credentials back to .env.
        values = {
            "META_ACCESS_TOKEN": config.meta_access_token,
            "META_TOKEN_REFRESHED_AT": config.meta_token_refreshed_at,
        }
        _validate_stored_token(values, datetime.now(timezone.utc))
        logger.warning(
            "Instagram uses a local environment token; automatic refresh requires Secrets Manager."
        )
    else:
        try:
            import boto3

            client = boto3.client("secretsmanager")
            token = _prepare_instagram_token(client=client)
        except TokenSecretError:
            raise InstagramTokenPersistenceError(
                "Could not read or persist the Instagram token in Secrets Manager."
            ) from None
        except InstagramPublishingError:
            raise
        except Exception:
            raise InstagramTokenPersistenceError(
                "Could not initialize Instagram token storage."
            ) from None
        config = replace(config, meta_access_token=token)
    return InstagramPublisher(
        api=MetaInstagramGraphApi(config),
    )


def _validate_stored_token(
    values: dict[str, Any], now: datetime
) -> tuple[str, datetime]:
    token = values.get("META_ACCESS_TOKEN")
    if not isinstance(token, str) or not token.strip() or token != token.strip():
        raise InstagramPublishingConfigurationError(
            "META_ACCESS_TOKEN must contain a nonempty long-lived Instagram Login token."
        )
    timestamp = values.get("META_TOKEN_REFRESHED_AT")
    try:
        if not isinstance(timestamp, str):
            raise ValueError
        issued_at = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if issued_at.tzinfo is None or issued_at.utcoffset() != timedelta(0):
            raise ValueError
        if issued_at > now:
            raise ValueError
    except ValueError:
        raise InstagramPublishingConfigurationError(
            "META_TOKEN_REFRESHED_AT is missing or invalid. Set it to the token's "
            "actual generation time in UTC ISO 8601 format; if unknown, manual "
            "reauthorization is required."
        ) from None
    if now - issued_at >= TOKEN_LIFETIME:
        raise InstagramAuthenticationError(
            "Instagram token has expired; manual reauthorization is required."
        )
    return token, issued_at


def _prepare_instagram_token(*, client: Any, now: datetime | None = None) -> str:
    """Preflight the daily publisher using AWSCURRENT, never the ECS token snapshot."""
    checked_at = now or datetime.now(timezone.utc)
    values = read_secret_values(client, TOKEN_SECRET_NAME)
    token, issued_at = _validate_stored_token(values, checked_at)
    if checked_at - issued_at < TOKEN_REFRESH_AGE:
        return token
    try:
        refreshed_token = _refresh_instagram_token(token)
    except InstagramTokenRefreshError:
        # A failed attempt does not advance the timestamp, so the next run retries.
        # Revoked/expired authentication errors are deliberately not caught here.
        fallback_time = now or datetime.now(timezone.utc)
        _validate_stored_token(values, fallback_time)
        if fallback_time - issued_at >= TOKEN_SAFE_LIFETIME:
            raise InstagramTokenRefreshError(
                "Instagram refresh failed near token expiry; publishing skipped. "
                "Retry refresh or manually reauthorize."
            ) from None
        logger.warning(
            "Instagram token refresh failed; using the existing token within its "
            "safe lifetime. Refresh will be retried next execution."
        )
        return token

    refreshed_at = now or datetime.now(timezone.utc)
    updated = update_secret_values(
        client,
        TOKEN_SECRET_NAME,
        {
            "META_ACCESS_TOKEN": refreshed_token,
            "META_TOKEN_REFRESHED_AT": refreshed_at.isoformat(),
        },
        expected_values={
            "META_ACCESS_TOKEN": token,
            "META_TOKEN_REFRESHED_AT": values.get("META_TOKEN_REFRESHED_AT"),
        },
    )
    # Another Instagram worker may have refreshed first; use its current token.
    current_time = now or datetime.now(timezone.utc)
    current_token, current_issued_at = _validate_stored_token(updated, current_time)
    if current_time - current_issued_at >= TOKEN_REFRESH_AGE:
        raise InstagramTokenPersistenceError(
            "Instagram token changed concurrently; retry next execution."
        )
    return current_token


def _refresh_instagram_token(token: str) -> str:
    query = urllib_parse.urlencode(
        {"grant_type": "ig_refresh_token", "access_token": token}
    )
    request = urllib_request.Request(
        f"{TOKEN_REFRESH_URL}?{query}",
        headers={"User-Agent": "AI Editorial Team"},
        method="GET",
    )
    try:
        with urllib_request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib_error.HTTPError as exc:
        # Never propagate URLs, provider messages, response bodies or exception
        # chains: all can contain the token sent in this endpoint's query string.
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        if (
            exc.code in {401, 403}
            or _is_meta_authentication_error(_extract_meta_error_message(body) or "")
            or _meta_error_code(body) == 190
        ):
            raise InstagramAuthenticationError(
                "Instagram rejected the access token; manual reauthorization is required."
            ) from None
        raise InstagramTokenRefreshError(
            "Instagram token refresh request failed."
        ) from None
    except (urllib_error.URLError, TimeoutError, OSError, ValueError):
        raise InstagramTokenRefreshError(
            "Instagram token refresh request failed."
        ) from None

    if not isinstance(payload, dict):
        raise InstagramTokenRefreshError(
            "Instagram token refresh returned an invalid response."
        )
    access_token = payload.get("access_token")
    expires_in = payload.get("expires_in")
    if (
        not isinstance(access_token, str)
        or not access_token.strip()
        or access_token != access_token.strip()
        or type(expires_in) is not int
        # A shorter TTL cannot be managed safely by the 30-day refresh policy.
        or expires_in < TOKEN_SAFE_LIFETIME.total_seconds()
    ):
        raise InstagramTokenRefreshError(
            "Instagram token refresh returned an invalid token or expires_in."
        )
    return access_token


def _meta_error_code(body: str) -> int | None:
    try:
        payload = json.loads(body)
        error = payload.get("error") if isinstance(payload, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
        return code if isinstance(code, int) else None
    except ValueError:
        return None
