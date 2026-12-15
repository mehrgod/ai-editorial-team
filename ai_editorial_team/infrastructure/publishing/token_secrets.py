"""Version-checked token storage used by Instagram publishing."""

import json
import logging
from typing import Any
from uuid import uuid4


TOKEN_SECRET_NAME = "ai-editorial-team/prod"
logger = logging.getLogger(__name__)


class TokenSecretError(RuntimeError):
    """A safe error that never includes AWS responses or secret values."""


def _read_snapshot(client: Any, secret_id: str) -> tuple[dict[str, Any], str]:
    try:
        response = client.get_secret_value(SecretId=secret_id)
        payload = json.loads(response["SecretString"])
        if not isinstance(payload, dict):
            raise ValueError
        return payload, response.get("VersionId", "")
    except Exception:
        raise TokenSecretError(
            "Could not read the token secret as a JSON object."
        ) from None


def read_secret_values(client: Any, secret_id: str) -> dict[str, Any]:
    return _read_snapshot(client, secret_id)[0]


def update_secret_values(
    client: Any,
    secret_id: str,
    updates: dict[str, Any],
    *,
    expected_values: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge against AWSCURRENT, then conditionally promote the new version.

    Retry a concurrent change to unrelated fields. If the expected token fields
    changed, return the winner instead of overwriting a newer token.
    This protects this writer's promotion. X uses a direct read/merge/write and
    can still overwrite a concurrent Instagram change after taking its snapshot.
    Neither this helper nor a version check serializes external OAuth refreshes.
    """
    for _ in range(3):
        payload, previous_version = _read_snapshot(client, secret_id)
        if not previous_version:
            raise TokenSecretError(
                "The token secret has no current version identifier."
            )
        if expected_values is not None and any(
            payload.get(key) != value for key, value in expected_values.items()
        ):
            return payload
        merged = {**payload, **updates}
        version = str(uuid4())
        stage = f"token-update-{version}"
        try:
            try:
                client.put_secret_value(
                    SecretId=secret_id,
                    ClientRequestToken=version,
                    SecretString=json.dumps(merged),
                    VersionStages=[stage],
                )
            except Exception:
                raise TokenSecretError(
                    "Could not write the updated token secret."
                ) from None
            try:
                client.update_secret_version_stage(
                    SecretId=secret_id,
                    VersionStage="AWSCURRENT",
                    MoveToVersionId=version,
                    RemoveFromVersionId=previous_version,
                )
                return merged
            except Exception:
                # Also handles a timed-out promotion that actually succeeded.
                current, current_version = _read_snapshot(client, secret_id)
                if current_version == version:
                    return current
                if current_version == previous_version:
                    raise TokenSecretError(
                        "Could not promote the updated token secret."
                    ) from None
                # Another writer won. Re-read and merge its changes on retry.
        finally:
            try:
                client.update_secret_version_stage(
                    SecretId=secret_id,
                    VersionStage=stage,
                    RemoveFromVersionId=version,
                )
            except Exception:
                logger.warning(
                    "Could not remove a temporary token secret staging label."
                )

    raise TokenSecretError(
        "The token secret changed concurrently; retry next execution."
    )
