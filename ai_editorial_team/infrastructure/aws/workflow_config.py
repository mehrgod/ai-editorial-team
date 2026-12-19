"""Load workflow settings from Secrets Manager before initializing adapters."""

import json
import os
from typing import Any


WORKFLOW_SECRET_NAME = "ai-editorial-team/prod"
X_OAUTH_SECRET_REGION = "us-east-1"
WORKFLOW_SETTINGS = (
    "OPENAI_API_KEY",
    "OPENAI_MODEL",
    "OPENAI_IMAGE_MODEL",
    "DATABASE_URL",
    "AWS_REGION",
    "S3_BUCKET_NAME",
    "INSTAGRAM_PROFESSIONAL_ACCOUNT_ID",
    "GRAPH_API_VERSION",
    "X_CLIENT_ID",
    "X_CLIENT_SECRET",
    "LANGSMITH_TRACING",
    "LANGSMITH_PROJECT",
    "LANGSMITH_API_KEY",
    "LANGSMITH_WORKSPACE_ID",
    "LANGSMITH_ENDPOINT",
)
REQUIRED_SETTINGS = ("OPENAI_API_KEY", "DATABASE_URL", "AWS_REGION", "S3_BUCKET_NAME")


class WorkflowConfigurationError(RuntimeError):
    """A safe startup error that contains no secret values or AWS responses."""


def _read_workflow_secret(
    *, client: Any = None, region_name: str | None = None
) -> dict[str, Any]:
    try:
        if client is None:
            import boto3

            options = {"region_name": region_name} if region_name else {}
            client = boto3.client("secretsmanager", **options)
        response = client.get_secret_value(SecretId=WORKFLOW_SECRET_NAME)
        payload = json.loads(response["SecretString"])
        if not isinstance(payload, dict):
            raise ValueError
    except Exception:
        raise WorkflowConfigurationError(
            "Could not load workflow configuration from AWS Secrets Manager. "
            "Check your AWS profile or task role, region, secret access, and JSON configuration."
        ) from None
    return payload


def load_x_oauth_client_credentials(*, client: Any = None) -> tuple[str, str]:
    """Read only the OAuth client pair, without loading workflow settings."""
    payload = _read_workflow_secret(client=client, region_name=X_OAUTH_SECRET_REGION)
    values: list[str] = []
    for name in ("X_CLIENT_ID", "X_CLIENT_SECRET"):
        value = payload.get(name)
        if not isinstance(value, str) or not value.strip():
            raise WorkflowConfigurationError(
                f"Workflow secret setting {name} must be a nonempty string."
            )
        values.append(value)
    return values[0], values[1]


def load_workflow_configuration(*, client: Any = None) -> None:
    """Make the shared secret authoritative for application settings.

    AWS credentials/profile/region for this initial read must already be
    available through boto3's normal credential and configuration chain.
    Never replace bootstrap credentials or export snapshots of rotating tokens.
    """
    payload = _read_workflow_secret(client=client)

    settings: dict[str, str] = {}
    for name in WORKFLOW_SETTINGS:
        value = payload.get(name)
        if value is None:
            continue
        if not isinstance(value, str):
            raise WorkflowConfigurationError(
                f"Workflow secret setting {name} must be a string."
            )
        if value.strip():
            settings[name] = value
    missing = [name for name in REQUIRED_SETTINGS if name not in settings]
    if missing:
        raise WorkflowConfigurationError(
            "Missing required settings in the workflow secret: " + ", ".join(missing)
        )

    # Apply only after validation; do not retain stale shell or ECS snapshots of
    # settings omitted from the secret. Optional adapter defaults still apply.
    for name in WORKFLOW_SETTINGS:
        if name in settings:
            os.environ[name] = settings[name]
        else:
            os.environ.pop(name, None)
    os.environ["META_TOKEN_SOURCE"] = "secrets_manager"
