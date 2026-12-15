import io
import json
import os
import traceback
import unittest
from datetime import datetime, timedelta, timezone
from email.message import Message
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

from token_test_support import VersionedSecretsManagerClient

from ai_editorial_team.application.workflow import UnavailablePublisher
from ai_editorial_team.infrastructure.publishing.instagram_publisher import (
    InstagramAuthenticationError,
    InstagramPublishingConfigurationError,
    InstagramPublishingError,
    InstagramTokenPersistenceError,
    InstagramTokenRefreshError,
    MetaInstagramGraphApi,
    InstagramPublishingConfig,
    _prepare_instagram_token,
    _refresh_instagram_token,
    create_instagram_publisher_from_env,
)
from ai_editorial_team.infrastructure.publishing.token_secrets import (
    TokenSecretError,
    update_secret_values,
)
from ai_editorial_team.infrastructure.publishing.x_publisher import (
    _update_x_tokens_in_secret,
)
from main import _create_optional_publisher


MODULE = "ai_editorial_team.infrastructure.publishing.instagram_publisher"
NOW = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)


def stored_values(age: timedelta = timedelta(days=30)) -> dict:
    return {
        "META_ACCESS_TOKEN": "stored-token",
        "META_TOKEN_REFRESHED_AT": (NOW - age).isoformat(),
        "X_ACCESS_TOKEN": "x-access",
        "X_REFRESH_TOKEN": "x-refresh",
        "OTHER_SETTING": {"nested": "preserved"},
    }


def token_response(payload: object) -> Mock:
    response = Mock()
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    response.read.return_value = json.dumps(payload).encode()
    return response


class InstagramTokenRefreshTests(unittest.TestCase):
    def test_token_younger_than_30_days_does_not_refresh(self):
        client = VersionedSecretsManagerClient(
            stored_values(timedelta(days=30, seconds=-1))
        )
        with patch(f"{MODULE}.urllib_request.urlopen") as http:
            self.assertEqual(
                _prepare_instagram_token(client=client, now=NOW), "stored-token"
            )
        http.assert_not_called()
        self.assertEqual(client.put_calls, [])

    def test_refresh_at_30_days_persists_token_timestamp_and_unrelated_values(self):
        client = VersionedSecretsManagerClient(stored_values())
        with patch(
            f"{MODULE}.urllib_request.urlopen",
            return_value=token_response(
                {"access_token": "refreshed-token", "expires_in": 5183944}
            ),
        ) as http:
            token = _prepare_instagram_token(client=client, now=NOW)

        self.assertEqual(token, "refreshed-token")
        self.assertEqual(
            client.secret_payload,
            {
                **stored_values(),
                "META_ACCESS_TOKEN": "refreshed-token",
                "META_TOKEN_REFRESHED_AT": NOW.isoformat(),
            },
        )
        self.assertEqual(client.labels, {})
        request = http.call_args.args[0]
        self.assertEqual(request.method, "GET")
        self.assertEqual(
            urlsplit(request.full_url)._replace(query="").geturl(),
            "https://graph.instagram.com/refresh_access_token",
        )
        self.assertEqual(
            parse_qs(urlsplit(request.full_url).query),
            {"grant_type": ["ig_refresh_token"], "access_token": ["stored-token"]},
        )
        self.assertEqual(http.call_args.kwargs["timeout"], 30)

    def test_factory_uses_secret_token_immediately_instead_of_stale_ecs_environment(
        self,
    ):
        client = VersionedSecretsManagerClient(stored_values())
        captured: list[str] = []

        def http_response(request, timeout):
            if urlsplit(request.full_url).path == "/refresh_access_token":
                return token_response(
                    {"access_token": "fresh-token", "expires_in": 5183944}
                )
            params = parse_qs(request.data.decode())
            captured.append(params["access_token"][0])
            return token_response({"id": "container"})

        with patch.dict(
            os.environ,
            {
                "INSTAGRAM_PROFESSIONAL_ACCOUNT_ID": "account",
                "META_ACCESS_TOKEN": "stale-ecs-token",
                "AWS_EXECUTION_ENV": "AWS_ECS_FARGATE",
            },
            clear=True,
        ), patch(f"{MODULE}.load_dotenv"), patch(
            "boto3.client", return_value=client
        ), patch(
            f"{MODULE}.datetime"
        ) as clock, patch(
            f"{MODULE}.urllib_request.urlopen", side_effect=http_response
        ):
            clock.now.return_value = NOW
            clock.fromisoformat = datetime.fromisoformat
            publisher = create_instagram_publisher_from_env()
            # The same API is used for the publishing operation, without env reload.
            publisher.api.create_carousel_item_container(
                "https://example.com/image.png"
            )
            self.assertEqual(os.environ["META_ACCESS_TOKEN"], "stale-ecs-token")

        self.assertEqual(captured, ["fresh-token"])
        self.assertEqual(client.secret_payload["META_ACCESS_TOKEN"], "fresh-token")

    def test_temporary_failure_keeps_old_token_and_retries_on_next_execution(self):
        client = VersionedSecretsManagerClient(stored_values())
        with patch(
            f"{MODULE}.urllib_request.urlopen", side_effect=URLError("network down")
        ) as http, self.assertLogs(MODULE, level="WARNING"):
            for _ in range(2):
                self.assertEqual(
                    _prepare_instagram_token(client=client, now=NOW), "stored-token"
                )
        self.assertEqual(http.call_count, 2)
        self.assertEqual(client.secret_payload, stored_values())
        self.assertEqual(client.put_calls, [])

    def test_rate_limit_and_server_failure_allow_existing_valid_token(self):
        for status in (429, 500, 503):
            with self.subTest(status=status):
                client = VersionedSecretsManagerClient(stored_values())
                error = HTTPError(
                    "https://example.com/?access_token=secret",
                    status,
                    "error",
                    Message(),
                    io.BytesIO(
                        b'{"error":{"type":"OAuthException","code":4,"message":"Rate limited; retry later"}}'
                    ),
                )
                with patch(
                    f"{MODULE}.urllib_request.urlopen", side_effect=error
                ), self.assertLogs(MODULE, level="WARNING"):
                    self.assertEqual(
                        _prepare_instagram_token(client=client, now=NOW), "stored-token"
                    )
                self.assertEqual(client.put_calls, [])

    def test_expired_token_requires_manual_reauthorization_without_refresh(self):
        client = VersionedSecretsManagerClient(stored_values(timedelta(days=60)))
        with patch(f"{MODULE}.urllib_request.urlopen") as http, self.assertRaisesRegex(
            InstagramAuthenticationError, "manual reauthorization"
        ):
            _prepare_instagram_token(client=client, now=NOW)
        http.assert_not_called()
        self.assertEqual(client.put_calls, [])

    def test_near_expiry_token_is_refreshed_but_never_used_after_temporary_failure(
        self,
    ):
        client = VersionedSecretsManagerClient(stored_values(timedelta(days=59)))
        with patch(
            f"{MODULE}.urllib_request.urlopen", side_effect=URLError("timeout")
        ), self.assertRaisesRegex(InstagramTokenRefreshError, "near token expiry"):
            _prepare_instagram_token(client=client, now=NOW)

    def test_revoked_token_requires_manual_reauthorization(self):
        for status in (400, 401, 403):
            with self.subTest(status=status):
                client = VersionedSecretsManagerClient(stored_values())
                error = HTTPError(
                    "https://example.com/?access_token=secret",
                    status,
                    "error",
                    Message(),
                    io.BytesIO(b'{"error":{"code":190,"message":"revoked"}}'),
                )
                with patch(
                    f"{MODULE}.urllib_request.urlopen", side_effect=error
                ), self.assertRaisesRegex(
                    InstagramAuthenticationError, "manual reauthorization"
                ):
                    _prepare_instagram_token(client=client, now=NOW)
                self.assertEqual(client.put_calls, [])

    def test_missing_invalid_naive_non_utc_or_future_timestamp_is_explicit_error(self):
        for timestamp in (
            None,
            "",
            "not-a-date",
            42,
            "2026-12-01T00:00:00",
            "2026-12-01T00:00:00+01:00",
            (NOW + timedelta(days=1)).isoformat(),
        ):
            with self.subTest(timestamp=timestamp):
                values = stored_values()
                values["META_TOKEN_REFRESHED_AT"] = timestamp
                client = VersionedSecretsManagerClient(values)
                with patch(
                    f"{MODULE}.urllib_request.urlopen"
                ) as http, self.assertRaisesRegex(
                    InstagramPublishingConfigurationError, "actual generation time"
                ):
                    _prepare_instagram_token(client=client, now=NOW)
                http.assert_not_called()
                self.assertEqual(client.put_calls, [])

    def test_utc_z_timestamp_is_supported(self):
        values = stored_values(timedelta(days=1))
        values["META_TOKEN_REFRESHED_AT"] = values["META_TOKEN_REFRESHED_AT"].replace(
            "+00:00", "Z"
        )
        self.assertEqual(
            _prepare_instagram_token(
                client=VersionedSecretsManagerClient(values), now=NOW
            ),
            "stored-token",
        )

    def test_invalid_refresh_responses_never_replace_token_or_timestamp(self):
        invalid: list[object] = [
            None,
            [],
            {},
            {"access_token": "", "expires_in": 5183944},
            {"access_token": 123, "expires_in": 5183944},
        ]
        invalid += [
            {"access_token": "new-token", "expires_in": ttl}
            for ttl in (None, 0, -1, True, "5183944", 3600)
        ]
        for payload in invalid:
            with self.subTest(payload=payload):
                client = VersionedSecretsManagerClient(stored_values())
                with patch(
                    f"{MODULE}.urllib_request.urlopen",
                    return_value=token_response(payload),
                ), self.assertLogs(MODULE, level="WARNING"):
                    self.assertEqual(
                        _prepare_instagram_token(client=client, now=NOW), "stored-token"
                    )
                self.assertEqual(client.secret_payload, stored_values())
                self.assertEqual(client.put_calls, [])

    def test_invalid_json_does_not_expose_response(self):
        response = token_response({})
        response.read.return_value = b"not-json-sensitive-token"
        with patch(
            f"{MODULE}.urllib_request.urlopen", return_value=response
        ), self.assertRaises(InstagramTokenRefreshError) as error:
            _refresh_instagram_token("sensitive-token")
        self.assertNotIn(
            "sensitive-token", "".join(traceback.format_exception(error.exception))
        )

    def test_secret_update_failure_does_not_replace_current_token(self):
        client = VersionedSecretsManagerClient(stored_values())
        with patch(
            f"{MODULE}.urllib_request.urlopen",
            return_value=token_response(
                {"access_token": "new-token", "expires_in": 5183944}
            ),
        ), patch.object(
            client, "put_secret_value", side_effect=RuntimeError("sensitive-token")
        ), self.assertRaises(
            TokenSecretError
        ) as error:
            _prepare_instagram_token(client=client, now=NOW)
        self.assertEqual(client.secret_payload, stored_values())
        self.assertNotIn(
            "sensitive-token", "".join(traceback.format_exception(error.exception))
        )

    def test_secret_promotion_failure_keeps_current_version_and_cleans_stage(self):
        client = VersionedSecretsManagerClient(stored_values())
        original = client.update_secret_version_stage

        def fail_promotion(**kwargs):
            if kwargs["VersionStage"] == "AWSCURRENT":
                raise RuntimeError("sensitive-token")
            return original(**kwargs)

        with patch.object(
            client, "update_secret_version_stage", side_effect=fail_promotion
        ), self.assertRaises(TokenSecretError):
            update_secret_values(
                client, "ai-editorial-team/prod", {"META_ACCESS_TOKEN": "new"}
            )
        self.assertEqual(client.secret_payload, stored_values())
        self.assertEqual(client.labels, {})

    def test_concurrent_x_changes_are_preserved(self):
        client = VersionedSecretsManagerClient(stored_values())
        client.before_promote = lambda: _update_x_tokens_in_secret(
            client=client,
            secret_id="ai-editorial-team/prod",
            access_token="rotated-x",
            refresh_token="rotated-refresh",
        )
        with patch(f"{MODULE}._refresh_instagram_token", return_value="new-instagram"):
            self.assertEqual(
                _prepare_instagram_token(client=client, now=NOW), "new-instagram"
            )
        self.assertEqual(client.secret_payload["X_ACCESS_TOKEN"], "rotated-x")
        self.assertEqual(client.secret_payload["X_REFRESH_TOKEN"], "rotated-refresh")
        self.assertEqual(client.labels, {})

    def test_x_direct_write_preserves_a_completed_instagram_refresh(self):
        client = VersionedSecretsManagerClient(stored_values())
        with patch(
            f"{MODULE}._refresh_instagram_token", return_value="fresh-instagram"
        ):
            _prepare_instagram_token(client=client, now=NOW)
        _update_x_tokens_in_secret(
            client=client,
            secret_id="ai-editorial-team/prod",
            access_token="fresh-x",
            refresh_token="fresh-x-refresh",
        )
        self.assertEqual(client.secret_payload["META_ACCESS_TOKEN"], "fresh-instagram")
        self.assertEqual(
            client.secret_payload["META_TOKEN_REFRESHED_AT"], NOW.isoformat()
        )
        self.assertEqual(client.secret_payload["X_ACCESS_TOKEN"], "fresh-x")
        self.assertEqual(client.secret_payload["X_REFRESH_TOKEN"], "fresh-x-refresh")

    def test_successful_promotion_with_lost_response_is_recognized(self):
        client = VersionedSecretsManagerClient(stored_values())
        original = client.update_secret_version_stage

        def lost_response(**kwargs):
            original(**kwargs)
            if kwargs["VersionStage"] == "AWSCURRENT":
                raise TimeoutError("sensitive AWS response")

        with patch.object(
            client, "update_secret_version_stage", side_effect=lost_response
        ):
            result = update_secret_values(
                client, "ai-editorial-team/prod", {"META_ACCESS_TOKEN": "new"}
            )
        self.assertEqual(result["META_ACCESS_TOKEN"], "new")
        self.assertEqual(client.secret_payload["META_ACCESS_TOKEN"], "new")
        self.assertEqual(client.labels, {})

    def test_continuous_concurrent_changes_exhaust_bounded_retries_safely(self):
        client = VersionedSecretsManagerClient(stored_values())
        original = client.update_secret_version_stage

        def always_conflict(**kwargs):
            if kwargs["VersionStage"] == "AWSCURRENT":
                version = f"competitor-{len(client.put_calls)}"
                client.versions[version] = {
                    **client.secret_payload,
                    "X_ACCESS_TOKEN": version,
                }
                client.current = version
            return original(**kwargs)

        with patch.object(
            client, "update_secret_version_stage", side_effect=always_conflict
        ), self.assertRaisesRegex(TokenSecretError, "changed concurrently"):
            update_secret_values(
                client, "ai-editorial-team/prod", {"META_ACCESS_TOKEN": "new"}
            )
        self.assertEqual(len(client.put_calls), 3)
        self.assertEqual(client.secret_payload["META_ACCESS_TOKEN"], "stored-token")
        self.assertEqual(client.secret_payload["X_ACCESS_TOKEN"], "competitor-3")
        self.assertEqual(client.labels, {})

    def test_timed_out_secret_write_cleans_unpromoted_staging_label(self):
        client = VersionedSecretsManagerClient(stored_values())
        original = client.put_secret_value

        def lost_response(**kwargs):
            original(**kwargs)
            raise TimeoutError("sensitive AWS response")

        with patch.object(
            client, "put_secret_value", side_effect=lost_response
        ), self.assertRaises(TokenSecretError):
            update_secret_values(
                client, "ai-editorial-team/prod", {"META_ACCESS_TOKEN": "new"}
            )
        self.assertEqual(client.secret_payload, stored_values())
        self.assertEqual(client.labels, {})

    def test_concurrent_instagram_refresh_uses_winner(self):
        client = VersionedSecretsManagerClient(stored_values())
        client.before_promote = lambda: client.concurrent_update(
            {
                "META_ACCESS_TOKEN": "winner-token",
                "META_TOKEN_REFRESHED_AT": NOW.isoformat(),
            }
        )
        with patch(f"{MODULE}._refresh_instagram_token", return_value="loser-token"):
            self.assertEqual(
                _prepare_instagram_token(client=client, now=NOW), "winner-token"
            )
        self.assertEqual(client.secret_payload["META_ACCESS_TOKEN"], "winner-token")
        self.assertEqual(client.labels, {})

    def test_refresh_errors_and_logs_do_not_expose_sensitive_values_or_urls(self):
        credential_url = (
            "https://graph.instagram.com/refresh_access_token?access_token=stored-token"
        )
        for error in (
            URLError(credential_url),
            HTTPError(
                credential_url,
                503,
                "stored-token",
                Message(),
                io.BytesIO(b"stored-token x-refresh"),
            ),
            HTTPError(
                credential_url,
                400,
                "stored-token",
                Message(),
                io.BytesIO(b'{"error":{"code":190,"message":"stored-token"}}'),
            ),
        ):
            with self.subTest(error=type(error).__name__):
                client = VersionedSecretsManagerClient(stored_values())
                with patch(
                    f"{MODULE}.urllib_request.urlopen", side_effect=error
                ), self.assertLogs(level="WARNING") as logs:
                    try:
                        _prepare_instagram_token(client=client, now=NOW)
                    except InstagramAuthenticationError as exc:
                        import logging

                        logging.getLogger(MODULE).warning(
                            "Instagram failed: %s", exc, exc_info=True
                        )
                output = " ".join(logs.output)
                for sensitive in ("stored-token", "x-refresh", credential_url):
                    self.assertNotIn(sensitive, output)

    def test_factory_handles_aws_failure_as_optional_publisher(self):
        with patch.dict(
            os.environ, {"INSTAGRAM_PROFESSIONAL_ACCOUNT_ID": "account"}, clear=True
        ), patch(f"{MODULE}.load_dotenv"), patch(
            "boto3.client", side_effect=RuntimeError("sensitive-token")
        ):
            publisher = _create_optional_publisher(
                "Instagram",
                create_instagram_publisher_from_env,
                InstagramPublishingError,
                UnavailablePublisher,
            )
        self.assertIsInstance(publisher, UnavailablePublisher)
        self.assertNotIn("sensitive-token", publisher.error)

    def test_factory_wraps_secret_read_error_without_using_environment_fallback(self):
        client = Mock()
        client.get_secret_value.side_effect = RuntimeError("secret contents")
        with patch.dict(
            os.environ,
            {
                "INSTAGRAM_PROFESSIONAL_ACCOUNT_ID": "account",
                "META_ACCESS_TOKEN": "environment-token",
            },
            clear=True,
        ), patch(f"{MODULE}.load_dotenv"), patch(
            "boto3.client", return_value=client
        ), self.assertRaises(
            InstagramTokenPersistenceError
        ):
            create_instagram_publisher_from_env()

    def test_local_environment_mode_does_not_initialize_aws(self):
        with patch.dict(
            os.environ,
            {
                "INSTAGRAM_PROFESSIONAL_ACCOUNT_ID": "account",
                "META_TOKEN_SOURCE": "environment",
                "META_ACCESS_TOKEN": "local-token",
                "META_TOKEN_REFRESHED_AT": datetime.now(timezone.utc).isoformat(),
            },
            clear=True,
        ), patch(f"{MODULE}.load_dotenv"), patch(
            "boto3.client"
        ) as aws, self.assertLogs(
            MODULE, level="WARNING"
        ):
            publisher = create_instagram_publisher_from_env()
        aws.assert_not_called()
        self.assertIsInstance(publisher.api, MetaInstagramGraphApi)

    def test_ecs_cannot_use_environment_token_source(self):
        with patch.dict(
            os.environ,
            {
                "META_TOKEN_SOURCE": "environment",
                "AWS_EXECUTION_ENV": "AWS_ECS_FARGATE",
            },
            clear=True,
        ), patch(f"{MODULE}.load_dotenv"), self.assertRaisesRegex(
            InstagramPublishingConfigurationError, "must use Secrets Manager"
        ):
            create_instagram_publisher_from_env()

    def test_publishing_auth_failure_is_safe_and_requests_reauthorization(self):
        api = MetaInstagramGraphApi(
            InstagramPublishingConfig("account", "stored-token")
        )
        error = HTTPError(
            "https://example.com/?access_token=stored-token",
            400,
            "stored-token",
            Message(),
            io.BytesIO(b'{"error":{"code":190,"message":"stored-token"}}'),
        )
        with patch(
            f"{MODULE}.urllib_request.urlopen", side_effect=error
        ), self.assertRaisesRegex(
            InstagramAuthenticationError, "manual reauthorization"
        ) as caught:
            api.create_carousel_item_container("https://example.com/image.png")
        self.assertNotIn(
            "stored-token", "".join(traceback.format_exception(caught.exception))
        )
