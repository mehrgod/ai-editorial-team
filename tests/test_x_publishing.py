import io
import logging
import os
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib import parse as urllib_parse
from urllib.error import HTTPError, URLError

from token_test_support import VersionedSecretsManagerClient

from ai_editorial_team.domain.ports import SocialPublisher
from ai_editorial_team.infrastructure.publishing.x_publisher import (
    XMediaUploadError,
    XHttpApi,
    XPostCreationError,
    XPublisher,
    XPublishingConfig,
    XTokenRefreshResult,
    XTokenPersistenceError,
    XStoredTokens,
    XPublishingError,
    create_x_publisher_from_env,
    _refresh_x_oauth_token,
    _read_x_tokens_from_secret,
    _update_x_tokens_in_secret,
)


class FakeXApi:
    def __init__(self) -> None:
        self.upload_calls: list[str] = []
        self.create_calls: list[dict] = []

    def upload_media(self, local_file_path: str) -> str:
        self.upload_calls.append(local_file_path)
        return f"media-{len(self.upload_calls)}"

    def create_post(self, text: str, media_ids: list[str]) -> str:
        self.create_calls.append({"text": text, "media_ids": media_ids})
        return "1234567890"


class ExplodingXApi:
    def upload_media(self, local_file_path: str) -> str:
        raise XMediaUploadError("upload failed")

    def create_post(self, text: str, media_ids: list[str]) -> str:
        raise XPostCreationError("post failed")


class ExplodingPostXApi(FakeXApi):
    def create_post(self, text: str, media_ids: list[str]) -> str:
        raise XPostCreationError("post failed")


class FakeTokenResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        return None

    def read(self) -> bytes:
        return json_dumps(self._payload).encode("utf-8")


RecordingSecretsManagerClient = VersionedSecretsManagerClient


class XPublishingTests(unittest.TestCase):
    def test_x_publisher_conforms_to_social_publisher_port(self):
        publisher = XPublisher(api=FakeXApi())

        self.assertIsInstance(publisher, SocialPublisher)

    def test_images_are_uploaded_and_media_ids_are_attached_in_order(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            image_paths = _create_image_files(temp_dir)
            api = FakeXApi()
            publisher = XPublisher(api=api)

            result = publisher.publish(
                {
                    "text": "1/ Sports 2/ AI 3/ Finance",
                    "image_paths": image_paths,
                }
            )

            self.assertEqual(api.upload_calls, image_paths)
            self.assertEqual(
                api.create_calls,
                [
                    {
                        "text": "1/ Sports 2/ AI 3/ Finance",
                        "media_ids": ["media-1", "media-2", "media-3"],
                    }
                ],
            )
            self.assertEqual(
                result,
                {
                    "platform": "X",
                    "publication_id": "1234567890",
                    "publication_url": "https://x.com/i/web/status/1234567890",
                },
            )

    def test_x_api_failures_produce_clear_infrastructure_error(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            image_paths = _create_image_files(temp_dir)
            publisher = XPublisher(api=ExplodingXApi())

            with self.assertRaises(XMediaUploadError) as context:
                publisher.publish(
                    {
                        "text": "1/ Sports 2/ AI 3/ Finance",
                        "image_paths": image_paths,
                    }
                )

            self.assertIn("X media upload failed", str(context.exception))

    def test_post_creation_failures_produce_clear_infrastructure_error(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            image_paths = _create_image_files(temp_dir)
            publisher = XPublisher(api=ExplodingPostXApi())

            with self.assertRaises(XPostCreationError) as context:
                publisher.publish(
                    {
                        "text": "1/ Sports 2/ AI 3/ Finance",
                        "image_paths": image_paths,
                    }
                )

            self.assertIn("X post creation failed", str(context.exception))

    def test_missing_image_file_produces_clear_error(self):
        publisher = XPublisher(api=FakeXApi())

        with self.assertRaises(XMediaUploadError) as context:
            publisher.publish(
                {
                    "text": "1/ Sports 2/ AI 3/ Finance",
                    "image_paths": [
                        "/tmp/missing-rank-1.png",
                        "/tmp/missing-rank-2.png",
                        "/tmp/missing-rank-3.png",
                    ],
                }
            )

        self.assertIn("image file was not found", str(context.exception))

    def test_refresh_token_request_uses_refresh_token_grant(self):
        captured = {}

        def fake_urlopen(request, timeout):
            captured["request"] = request
            captured["timeout"] = timeout
            return FakeTokenResponse(
                {
                    "access_token": "fresh-access-token",
                    "refresh_token": "rotated-refresh-token",
                }
            )

        with patch(
            "ai_editorial_team.infrastructure.publishing.x_publisher."
            "urllib_request.urlopen",
            fake_urlopen,
        ):
            result = _refresh_x_oauth_token(_x_config())

        self.assertEqual(result.access_token, "fresh-access-token")
        self.assertEqual(result.refresh_token, "rotated-refresh-token")
        request_body = urllib_parse.parse_qs(captured["request"].data.decode("utf-8"))
        self.assertEqual(request_body["grant_type"], ["refresh_token"])
        self.assertEqual(request_body["refresh_token"], ["old-refresh-token"])
        self.assertEqual(request_body["client_id"], ["client-id"])
        self.assertTrue(
            captured["request"].get_header("Authorization").startswith("Basic ")
        )

    def test_secret_update_preserves_unrelated_keys(self):
        client = RecordingSecretsManagerClient(
            {
                "OPENAI_API_KEY": "keep-me",
                "X_ACCESS_TOKEN": "old-access-token",
                "X_REFRESH_TOKEN": "old-refresh-token",
                "META_ACCESS_TOKEN": "current-instagram-token",
                "META_TOKEN_REFRESHED_AT": "2026-12-14T12:00:00+00:00",
            }
        )

        _update_x_tokens_in_secret(
            client=client,
            secret_id="ai-editorial-team/prod",
            access_token="fresh-access-token",
            refresh_token="rotated-refresh-token",
        )

        self.assertEqual(client.get_calls, ["ai-editorial-team/prod"])
        self.assertEqual(len(client.put_calls), 1)
        updated_secret = json_loads(client.put_calls[0]["SecretString"])
        self.assertEqual(updated_secret["OPENAI_API_KEY"], "keep-me")
        self.assertEqual(updated_secret["X_ACCESS_TOKEN"], "fresh-access-token")
        self.assertEqual(updated_secret["X_REFRESH_TOKEN"], "rotated-refresh-token")
        self.assertEqual(updated_secret["META_ACCESS_TOKEN"], "current-instagram-token")
        self.assertEqual(
            updated_secret["META_TOKEN_REFRESHED_AT"], "2026-12-14T12:00:00+00:00"
        )
        self.assertEqual(client.stage_calls, [])

    def test_secret_read_returns_current_x_tokens(self):
        client = RecordingSecretsManagerClient(
            {
                "OPENAI_API_KEY": "keep-me",
                "X_ACCESS_TOKEN": "current-access-token",
                "X_REFRESH_TOKEN": "current-refresh-token",
            }
        )

        tokens = _read_x_tokens_from_secret(
            client=client,
            secret_id="ai-editorial-team/prod",
        )

        self.assertEqual(client.get_calls, ["ai-editorial-team/prod"])
        self.assertEqual(tokens.access_token, "current-access-token")
        self.assertEqual(tokens.refresh_token, "current-refresh-token")

    def test_x_update_preserves_the_latest_committed_instagram_refresh(self):
        client = RecordingSecretsManagerClient({"META_ACCESS_TOKEN": "old-instagram"})
        client.concurrent_update(
            {
                "META_ACCESS_TOKEN": "new-instagram",
                "META_TOKEN_REFRESHED_AT": "new-time",
            }
        )

        _update_x_tokens_in_secret(
            client=client,
            secret_id="ai-editorial-team/prod",
            access_token="fresh-access-token",
            refresh_token="rotated-refresh-token",
        )

        self.assertEqual(client.secret_payload["META_ACCESS_TOKEN"], "new-instagram")
        self.assertEqual(client.secret_payload["META_TOKEN_REFRESHED_AT"], "new-time")
        self.assertEqual(client.secret_payload["X_ACCESS_TOKEN"], "fresh-access-token")
        self.assertEqual(client.labels, {})
        self.assertEqual(client.stage_calls, [])

    def test_x_write_uses_only_the_previously_working_put_secret_value_arguments(self):
        client = RecordingSecretsManagerClient({"META_ACCESS_TOKEN": "keep-instagram"})
        with patch.object(
            client, "put_secret_value", wraps=client.put_secret_value
        ) as put, patch.object(
            client, "update_secret_version_stage", side_effect=PermissionError("denied")
        ) as promote:
            _update_x_tokens_in_secret(
                client=client,
                secret_id="ai-editorial-team/prod",
                access_token="new-access",
                refresh_token="new-refresh",
            )
        self.assertEqual(set(put.call_args.kwargs), {"SecretId", "SecretString"})
        promote.assert_not_called()
        self.assertEqual(client.secret_payload["X_REFRESH_TOKEN"], "new-refresh")

    def test_lost_write_response_does_not_retry_and_overwrite_a_later_x_rotation(self):
        client = RecordingSecretsManagerClient({"META_ACCESS_TOKEN": "keep-instagram"})
        original = client.put_secret_value

        def lost_response(**kwargs):
            original(**kwargs)
            if len(client.put_calls) == 1:
                _update_x_tokens_in_secret(
                    client=client,
                    secret_id="ai-editorial-team/prod",
                    access_token="second-access",
                    refresh_token="second-refresh",
                )
                raise TimeoutError("sensitive AWS response")

        with patch.object(
            client, "put_secret_value", side_effect=lost_response
        ), self.assertRaises(XTokenPersistenceError):
            _update_x_tokens_in_secret(
                client=client,
                secret_id="ai-editorial-team/prod",
                access_token="first-access",
                refresh_token="first-refresh",
            )
        self.assertEqual(len(client.put_calls), 2)
        self.assertEqual(client.secret_payload["X_ACCESS_TOKEN"], "second-access")
        self.assertEqual(client.secret_payload["X_REFRESH_TOKEN"], "second-refresh")
        self.assertEqual(client.secret_payload["META_ACCESS_TOKEN"], "keep-instagram")

    def test_factory_persists_rotated_refresh_token_and_uses_new_access_token(self):
        module = "ai_editorial_team.infrastructure.publishing.x_publisher"
        with patch.dict(
            os.environ,
            {
                "X_CLIENT_ID": "client-id",
                "X_CLIENT_SECRET": "client-secret",
                "X_REFRESH_TOKEN": "stale-environment",
            },
            clear=True,
        ), patch(f"{module}.load_dotenv"), patch(
            f"{module}._read_x_tokens_from_secrets_manager",
            return_value=XStoredTokens("current-access", "current-refresh"),
        ), patch(
            f"{module}._refresh_x_oauth_token",
            return_value=XTokenRefreshResult("new-access", "new-refresh"),
        ) as refresh, patch(
            f"{module}._update_x_tokens_in_secrets_manager"
        ) as persist:
            publisher = create_x_publisher_from_env()
        self.assertEqual(refresh.call_args.args[0].refresh_token, "current-refresh")
        persist.assert_called_once_with(
            secret_id="ai-editorial-team/prod",
            access_token="new-access",
            refresh_token="new-refresh",
        )
        assert isinstance(publisher.api, XHttpApi)
        self.assertEqual(publisher.api.config.user_access_token, "new-access")
        self.assertEqual(publisher.api.config.refresh_token, "new-refresh")

    def test_http_and_network_errors_do_not_expose_credentials_in_logs(self):
        module = "ai_editorial_team.infrastructure.publishing.x_publisher"
        credential_url = "https://example.com/?access_token=sensitive-credential"
        for operation in (
            lambda: _refresh_x_oauth_token(_x_config()),
            lambda: XHttpApi(_x_config()).create_post("text", []),
        ):
            for error in (
                HTTPError(
                    credential_url,
                    400,
                    "sensitive-credential",
                    Message(),
                    io.BytesIO(
                        b'{"error_description":"sensitive-credential client-secret"}'
                    ),
                ),
                URLError(credential_url),
            ):
                with self.subTest(
                    operation=operation, error=type(error).__name__
                ), patch(
                    f"{module}.urllib_request.urlopen", side_effect=error
                ), self.assertLogs(
                    module, level="WARNING"
                ) as captured:
                    try:
                        operation()
                    except XPublishingError:
                        logging.getLogger(module).warning(
                            "X publishing failed", exc_info=True
                        )
                    else:
                        self.fail("Expected a safe X error")
                output = " ".join(captured.output)
                self.assertNotIn("sensitive-credential", output)
                self.assertNotIn("client-secret", output)

    def test_secret_read_and_write_errors_do_not_expose_values(self):
        for operation in ("get_secret_value", "put_secret_value"):
            with self.subTest(operation=operation):
                client = RecordingSecretsManagerClient(
                    {"META_ACCESS_TOKEN": "keep-instagram"}
                )
                with patch.object(
                    client,
                    operation,
                    side_effect=RuntimeError("sensitive-secret-contents"),
                ), self.assertLogs(__name__, level="WARNING") as captured:
                    try:
                        _update_x_tokens_in_secret(
                            client=client,
                            secret_id="ai-editorial-team/prod",
                            access_token="new-access",
                            refresh_token="new-refresh",
                        )
                    except XTokenPersistenceError:
                        logging.getLogger(__name__).warning(
                            "X secret operation failed", exc_info=True
                        )
                    else:
                        self.fail("Expected a safe persistence error")
                self.assertNotIn("sensitive-secret-contents", " ".join(captured.output))
                self.assertEqual(
                    client.secret_payload, {"META_ACCESS_TOKEN": "keep-instagram"}
                )

    def test_factory_keeps_existing_refresh_token_when_x_does_not_rotate_it(self):
        persisted = {}
        captured = {}

        def fake_refresh(config):
            captured["refresh_config"] = config
            return XTokenRefreshResult(access_token="fresh-access-token")

        def fake_read(secret_id):
            captured["read_secret_id"] = secret_id
            return _read_x_tokens_from_secret(
                client=RecordingSecretsManagerClient(
                    {
                        "X_ACCESS_TOKEN": "current-access-token",
                        "X_REFRESH_TOKEN": "current-refresh-token",
                    }
                ),
                secret_id=secret_id,
            )

        def fake_update(secret_id: str, access_token: str, refresh_token: str) -> None:
            persisted["secret_id"] = secret_id
            persisted["access_token"] = access_token
            persisted["refresh_token"] = refresh_token

        with patch.dict(
            os.environ,
            {
                "X_CLIENT_ID": "client-id",
                "X_CLIENT_SECRET": "client-secret",
            },
        ), patch(
            "ai_editorial_team.infrastructure.publishing.x_publisher."
            "_read_x_tokens_from_secrets_manager",
            fake_read,
        ), patch(
            "ai_editorial_team.infrastructure.publishing.x_publisher."
            "_refresh_x_oauth_token",
            fake_refresh,
        ), patch(
            "ai_editorial_team.infrastructure.publishing.x_publisher."
            "_update_x_tokens_in_secrets_manager",
            fake_update,
        ):
            publisher = create_x_publisher_from_env()

        self.assertEqual(captured["read_secret_id"], "ai-editorial-team/prod")
        self.assertEqual(
            captured["refresh_config"].refresh_token,
            "current-refresh-token",
        )
        self.assertEqual(persisted["secret_id"], "ai-editorial-team/prod")
        self.assertEqual(persisted["access_token"], "fresh-access-token")
        self.assertEqual(persisted["refresh_token"], "current-refresh-token")
        assert isinstance(publisher.api, XHttpApi)
        self.assertEqual(
            publisher.api.config.user_access_token,
            "fresh-access-token",
        )


def _create_image_files(temp_dir: str) -> list[str]:
    image_paths = []
    for index in range(1, 4):
        image_path = Path(temp_dir) / f"rank-{index}.png"
        image_path.write_bytes(b"fake-image")
        image_paths.append(str(image_path))
    return image_paths


def _x_config() -> XPublishingConfig:
    return XPublishingConfig(
        client_id="client-id",
        client_secret="client-secret",
        user_access_token="old-access-token",
        refresh_token="old-refresh-token",
    )


def json_dumps(payload: dict) -> str:
    import json

    return json.dumps(payload)


def json_loads(payload: str) -> dict:
    import json

    return json.loads(payload)
