import json
import logging
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from ai_editorial_team.infrastructure.aws.workflow_config import (
    WORKFLOW_SECRET_NAME,
    WorkflowConfigurationError,
    load_workflow_configuration,
)
from ai_editorial_team.infrastructure.image_storage.s3_image_storage import (
    S3ImageStorageConfig,
)
from ai_editorial_team.infrastructure.openai.config import (
    OpenAIConfig,
    OpenAIInfrastructureError,
)
from ai_editorial_team.infrastructure.persistence.postgres_run_repository import (
    PostgresRunRepository,
)
from ai_editorial_team.infrastructure.publishing.instagram_publisher import (
    InstagramPublishingConfig,
)
from ai_editorial_team.infrastructure.publishing.x_publisher import XPublishingConfig
import main


def settings() -> dict[str, str]:
    return {
        "OPENAI_API_KEY": "fixture-openai-key",
        "DATABASE_URL": "fixture-database-url",
        "AWS_REGION": "us-east-1",
        "S3_BUCKET_NAME": "fixture-bucket",
        "INSTAGRAM_PROFESSIONAL_ACCOUNT_ID": "fixture-instagram-account",
        "X_CLIENT_ID": "fixture-x-client",
        "X_CLIENT_SECRET": "fixture-x-secret",
        "LANGSMITH_TRACING": "false",
        "LANGSMITH_PROJECT": "fixture-project",
    }


def secret_client(payload: object) -> Mock:
    client = Mock()
    client.get_secret_value.return_value = {"SecretString": json.dumps(payload)}
    return client


class WorkflowConfigurationTests(unittest.TestCase):
    def test_secret_overrides_stale_environment_and_supplies_all_workflow_adapters(
        self,
    ):
        client = secret_client(settings())
        with patch.dict(
            os.environ,
            {
                "OPENAI_API_KEY": "stale",
                "X_CLIENT_SECRET": "stale",
                "META_TOKEN_SOURCE": "environment",
            },
            clear=True,
        ), patch("dotenv.load_dotenv", side_effect=AssertionError("Do not read .env")):
            load_workflow_configuration(client=client)
            self.assertEqual(OpenAIConfig.from_env().api_key, "fixture-openai-key")
            self.assertEqual(
                S3ImageStorageConfig.from_env().bucket_name, "fixture-bucket"
            )
            self.assertEqual(
                PostgresRunRepository.from_env().database_url, "fixture-database-url"
            )
            self.assertEqual(
                XPublishingConfig.from_env().client_secret, "fixture-x-secret"
            )
            self.assertEqual(
                InstagramPublishingConfig.from_env().token_source, "secrets_manager"
            )
        client.get_secret_value.assert_called_once_with(SecretId=WORKFLOW_SECRET_NAME)
        client.put_secret_value.assert_not_called()

    def test_bootstrap_credentials_are_preserved_and_rotating_token_snapshots_are_not_exported(
        self,
    ):
        bootstrap = {
            "AWS_PROFILE": "fixture-profile",
            "AWS_DEFAULT_REGION": "us-east-1",
            "AWS_ACCESS_KEY_ID": "bootstrap-id",
            "AWS_SECRET_ACCESS_KEY": "bootstrap-secret",
        }
        payload = {
            **settings(),
            "AWS_ACCESS_KEY_ID": "do-not-use",
            "AWS_SECRET_ACCESS_KEY": "do-not-use",
            "X_ACCESS_TOKEN": "snapshot-access",
            "X_REFRESH_TOKEN": "snapshot-refresh",
            "META_ACCESS_TOKEN": "snapshot-meta",
            "META_TOKEN_REFRESHED_AT": "snapshot-time",
            "PATH": "do-not-use",
        }
        with patch.dict(os.environ, bootstrap, clear=True):
            load_workflow_configuration(client=secret_client(payload))
            for name, value in bootstrap.items():
                self.assertEqual(os.environ[name], value)
            for name in (
                "X_ACCESS_TOKEN",
                "X_REFRESH_TOKEN",
                "META_ACCESS_TOKEN",
                "META_TOKEN_REFRESHED_AT",
                "PATH",
            ):
                self.assertNotIn(name, os.environ)

    def test_optional_omitted_settings_use_defaults_instead_of_old_environment_values(
        self,
    ):
        with patch.dict(
            os.environ,
            {
                "OPENAI_MODEL": "stale-model",
                "LANGSMITH_API_KEY": "stale-tracing",
                "X_CLIENT_SECRET": "stale-client",
            },
            clear=True,
        ):
            payload = settings()
            del payload["X_CLIENT_SECRET"]
            load_workflow_configuration(client=secret_client(payload))
            self.assertEqual(OpenAIConfig.from_env().model, "gpt-5.5")
            self.assertNotIn("LANGSMITH_API_KEY", os.environ)
            self.assertNotIn("X_CLIENT_SECRET", os.environ)

    def test_missing_required_settings_do_not_fall_back_to_shell_values_or_mutate_environment(
        self,
    ):
        for missing in (
            "OPENAI_API_KEY",
            "DATABASE_URL",
            "AWS_REGION",
            "S3_BUCKET_NAME",
        ):
            with self.subTest(missing=missing), patch.dict(
                os.environ, settings(), clear=True
            ):
                payload = settings()
                del payload[missing]
                before = dict(os.environ)
                with self.assertRaisesRegex(WorkflowConfigurationError, missing):
                    load_workflow_configuration(client=secret_client(payload))
                self.assertEqual(dict(os.environ), before)

    def test_invalid_json_objects_and_non_string_settings_fail_without_logging_values(
        self,
    ):
        cases: tuple[object, ...] = (
            [],
            None,
            {**settings(), "OPENAI_API_KEY": {"secret": "sensitive-value"}},
        )
        for payload in cases:
            with self.subTest(payload_type=type(payload).__name__), self.assertRaises(
                WorkflowConfigurationError
            ) as caught:
                load_workflow_configuration(client=secret_client(payload))
            self.assertNotIn("sensitive-value", str(caught.exception))
        client = Mock()
        client.get_secret_value.return_value = {
            "SecretString": "sensitive-value-invalid-json"
        }
        with self.assertRaises(WorkflowConfigurationError) as caught:
            load_workflow_configuration(client=client)
        self.assertNotIn("sensitive-value", str(caught.exception))

    def test_aws_error_and_exception_chain_do_not_expose_secret_contents(self):
        client = Mock()
        client.get_secret_value.side_effect = RuntimeError("sensitive-value")
        with self.assertLogs(__name__, level="WARNING") as logs:
            try:
                load_workflow_configuration(client=client)
            except WorkflowConfigurationError:
                logging.getLogger(__name__).warning(
                    "Configuration failed", exc_info=True
                )
        self.assertNotIn("sensitive-value", " ".join(logs.output))

    def test_client_uses_standard_boto3_bootstrap_configuration(self):
        client = secret_client(settings())
        with patch.dict(os.environ, {}, clear=True), patch(
            "boto3.client", return_value=client
        ) as factory:
            load_workflow_configuration()
        factory.assert_called_once_with("secretsmanager")

    def test_main_stops_before_workflow_clients_when_configuration_cannot_load(self):
        with patch(
            "ai_editorial_team.infrastructure.aws.workflow_config.load_workflow_configuration",
            side_effect=WorkflowConfigurationError("Configuration unavailable"),
        ), patch(
            "ai_editorial_team.infrastructure.openai.client.create_openai_client_bundle_from_env"
        ) as factory, self.assertRaisesRegex(
            SystemExit, "Configuration unavailable"
        ):
            main.main()
        factory.assert_not_called()

    def test_main_loads_secret_before_openai_and_tracing_initialization(self):
        client = secret_client(settings())
        observed = {}

        def before_openai():
            observed.update(
                {
                    key: os.environ.get(key)
                    for key in (
                        "OPENAI_API_KEY",
                        "LANGSMITH_TRACING",
                        "LANGSMITH_PROJECT",
                    )
                }
            )
            raise OpenAIInfrastructureError("Stop before external services")

        with patch.dict(os.environ, {}, clear=True), patch(
            "boto3.client", return_value=client
        ), patch(
            "ai_editorial_team.infrastructure.openai.client.create_openai_client_bundle_from_env",
            side_effect=before_openai,
        ), patch(
            "langchain_core.tracers.langchain.wait_for_all_tracers"
        ), self.assertRaisesRegex(
            SystemExit, "Stop before external services"
        ):
            main.main()
        self.assertEqual(
            observed,
            {
                key: settings()[key]
                for key in ("OPENAI_API_KEY", "LANGSMITH_TRACING", "LANGSMITH_PROJECT")
            },
        )

    def test_present_dotenv_file_is_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text("OPENAI_API_KEY=dotenv-value\nOPENAI_MODEL=dotenv-model\n")
            previous_directory = Path.cwd()
            try:
                os.chdir(directory)
                with patch.dict(os.environ, {}, clear=True):
                    load_workflow_configuration(client=secret_client(settings()))
                    self.assertEqual(
                        OpenAIConfig.from_env().api_key, "fixture-openai-key"
                    )
                    self.assertEqual(OpenAIConfig.from_env().model, "gpt-5.5")
            finally:
                os.chdir(previous_directory)
