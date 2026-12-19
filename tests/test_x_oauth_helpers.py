import base64
from contextlib import redirect_stdout
from email.message import Message
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import traceback
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from ai_editorial_team.infrastructure.aws.workflow_config import (
    WORKFLOW_SECRET_NAME,
    WorkflowConfigurationError,
    load_workflow_configuration,
    load_x_oauth_client_credentials,
)
from ai_editorial_team.infrastructure.publishing.x_publisher import (
    X_SECRETS_MANAGER_SECRET_NAME,
    XPublishingConfig,
)
from scripts import x_oauth_helper as oauth


CREDENTIALS = {
    "X_CLIENT_ID": "fixture-client-id",
    "X_CLIENT_SECRET": "fixture-client-secret",
}
TOKENS = {
    "access_token": "fixture-access-token",
    "refresh_token": "fixture-refresh-token",
}


def secret_client(payload):
    client = Mock()
    client.get_secret_value.return_value = {"SecretString": json.dumps(payload)}
    return client


class OAuthCredentialTests(unittest.TestCase):
    def test_region_secret_and_default_authentication_without_env_fallback(self):
        client = secret_client(CREDENTIALS)
        with patch.dict(
            os.environ, {"X_CLIENT_ID": "stale", "X_CLIENT_SECRET": "stale"}
        ), patch("boto3.client", return_value=client) as factory, patch(
            "dotenv.load_dotenv", side_effect=AssertionError("No dotenv")
        ):
            before = dict(os.environ)
            result = load_x_oauth_client_credentials()
            self.assertEqual(dict(os.environ), before)
        self.assertEqual(result, tuple(CREDENTIALS.values()))
        factory.assert_called_once_with("secretsmanager", region_name="us-east-1")
        client.get_secret_value.assert_called_once_with(SecretId=WORKFLOW_SECRET_NAME)
        client.put_secret_value.assert_not_called()
        client.update_secret_version_stage.assert_not_called()

    def test_missing_invalid_or_blank_credentials_fail_without_env_fallback(self):
        for key in CREDENTIALS:
            for value in (None, "", "  ", 123, {"private": "sensitive-value"}):
                with self.subTest(key=key, value_type=type(value).__name__), patch.dict(
                    os.environ, CREDENTIALS
                ):
                    client = secret_client({**CREDENTIALS, key: value})
                    with self.assertRaises(WorkflowConfigurationError) as caught:
                        load_x_oauth_client_credentials(client=client)
                    self.assertIn(key, str(caught.exception))
                    self.assertNotIn("sensitive-value", str(caught.exception))
                    client.put_secret_value.assert_not_called()

    def test_aws_failures_do_not_expose_response_or_exception_chain(self):
        client = Mock()
        client.get_secret_value.side_effect = RuntimeError("sensitive-value")
        for target, failure in (
            ("boto3.client", RuntimeError("sensitive-value")),
            ("boto3.client", None),
        ):
            with patch(target, return_value=client, side_effect=failure):
                try:
                    load_x_oauth_client_credentials()
                except WorkflowConfigurationError:
                    rendered = traceback.format_exc()
                else:
                    self.fail("Expected a safe configuration error")
            self.assertNotIn("sensitive-value", rendered)

    def test_invalid_secret_json_and_objects_are_rejected_safely(self):
        for raw in ("sensitive-value-invalid-json", "[]", "null"):
            client = Mock()
            client.get_secret_value.return_value = {"SecretString": raw}
            with self.assertRaises(WorkflowConfigurationError) as caught:
                load_x_oauth_client_credentials(client=client)
            self.assertNotIn("sensitive-value", str(caught.exception))

    def test_credentials_are_reread_on_each_invocation(self):
        client = secret_client(CREDENTIALS)
        load_x_oauth_client_credentials(client=client)
        replacement = {
            key: value + "-replacement" for key, value in CREDENTIALS.items()
        }
        client.get_secret_value.return_value = {"SecretString": json.dumps(replacement)}
        self.assertEqual(
            load_x_oauth_client_credentials(client=client), tuple(replacement.values())
        )
        self.assertEqual(client.get_secret_value.call_count, 2)

    def test_publisher_and_helpers_use_same_secret_and_client_fields(self):
        client = secret_client(
            {
                **CREDENTIALS,
                "OPENAI_API_KEY": "fixture-openai",
                "DATABASE_URL": "fixture-database",
                "AWS_REGION": "us-east-1",
                "S3_BUCKET_NAME": "fixture-bucket",
            }
        )
        with patch.dict(os.environ, {}, clear=True):
            load_workflow_configuration(client=client)
            config = XPublishingConfig.from_env()
            self.assertEqual(
                load_x_oauth_client_credentials(client=client),
                (config.client_id, config.client_secret),
            )
        self.assertEqual(WORKFLOW_SECRET_NAME, X_SECRETS_MANAGER_SECRET_NAME)
        self.assertEqual(config.secrets_manager_secret_name, WORKFLOW_SECRET_NAME)


class OAuthFlowTests(unittest.TestCase):
    def test_legacy_flow_uses_secret_credentials_and_does_not_print_them_or_tokens(
        self,
    ):
        client = secret_client(CREDENTIALS)
        output = io.StringIO()

        def callback(url):
            query = parse_qs(urlsplit(url).query)
            self.assertEqual(query["redirect_uri"], [oauth.CALLBACK_URL])
            self.assertEqual(query["scope"], [" ".join(oauth.SCOPES)])
            self.assertEqual(query["code_challenge_method"], ["S256"])
            self.assertTrue(query["code_challenge"][0])
            return {"state": query["state"][0], "code": "fixture-code"}

        with patch("boto3.client", return_value=client) as factory, patch.object(
            oauth, "_wait_for_callback", side_effect=callback
        ), patch.object(
            oauth, "_exchange_code_for_tokens", return_value=TOKENS
        ) as exchange, patch.object(
            oauth, "_save_token_pair", return_value=Path("output/fixture-tokens.json")
        ) as save, redirect_stdout(
            output
        ):
            oauth.main()
        factory.assert_called_once_with("secretsmanager", region_name="us-east-1")
        self.assertEqual(
            exchange.call_args.kwargs["client_id"], CREDENTIALS["X_CLIENT_ID"]
        )
        self.assertEqual(
            exchange.call_args.kwargs["client_secret"], CREDENTIALS["X_CLIENT_SECRET"]
        )
        self.assertTrue(exchange.call_args.kwargs["code_verifier"])
        save.assert_called_once_with(TOKENS)
        for value in (*CREDENTIALS.values(), *TOKENS.values()):
            self.assertNotIn(value, output.getvalue())
        client.put_secret_value.assert_not_called()

    def test_wrong_state_stops_before_exchange(self):
        with patch.object(
            oauth,
            "load_x_oauth_client_credentials",
            return_value=tuple(CREDENTIALS.values()),
        ), patch.object(
            oauth, "_wait_for_callback", return_value={"state": "wrong", "code": "code"}
        ), patch.object(
            oauth, "_exchange_code_for_tokens"
        ) as exchange, redirect_stdout(
            io.StringIO()
        ), self.assertRaisesRegex(
            SystemExit, "state mismatch"
        ):
            oauth.main()
        exchange.assert_not_called()

    def test_oauth_error_does_not_echo_provider_details(self):
        def callback(url):
            state = parse_qs(urlsplit(url).query)["state"][0]
            return {"state": state, "error": "sensitive-value"}

        with patch.object(
            oauth,
            "load_x_oauth_client_credentials",
            return_value=tuple(CREDENTIALS.values()),
        ), patch.object(
            oauth, "_wait_for_callback", side_effect=callback
        ), redirect_stdout(
            io.StringIO()
        ), self.assertRaises(
            SystemExit
        ) as caught:
            oauth.main()
        self.assertNotIn("sensitive-value", str(caught.exception))

    def test_saved_pair_has_restricted_permissions_and_unique_names(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
            oauth, "ROOT", Path(directory)
        ):
            first = oauth._save_token_pair(TOKENS)
            second = oauth._save_token_pair(TOKENS)
            self.assertNotEqual(first, second)
            self.assertEqual(stat.S_IMODE(first.stat().st_mode), 0o600)
            self.assertEqual(
                json.loads(first.read_text()),
                {
                    "X_ACCESS_TOKEN": TOKENS["access_token"],
                    "X_REFRESH_TOKEN": TOKENS["refresh_token"],
                },
            )

    def test_invalid_pairs_do_not_create_files(self):
        for response in (
            None,
            {},
            {"access_token": "sensitive-value"},
            {**TOKENS, "refresh_token": " "},
        ):
            with tempfile.TemporaryDirectory() as directory, patch.object(
                oauth, "ROOT", Path(directory)
            ):
                with self.assertRaises(SystemExit) as caught:
                    oauth._save_token_pair(response)
                self.assertNotIn("sensitive-value", str(caught.exception))
                self.assertEqual(list(Path(directory).iterdir()), [])

    def test_token_exchange_preserves_confidential_client_request(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = json.dumps(TOKENS).encode()
        with patch.object(
            oauth.urllib_request, "urlopen", return_value=response
        ) as http:
            self.assertEqual(
                oauth._exchange_code_for_tokens(
                    code="fixture-code",
                    code_verifier="fixture-verifier",
                    client_id=CREDENTIALS["X_CLIENT_ID"],
                    client_secret=CREDENTIALS["X_CLIENT_SECRET"],
                ),
                TOKENS,
            )
        request = http.call_args.args[0]
        self.assertEqual(request.full_url, oauth.TOKEN_URL)
        self.assertEqual(request.method, "POST")
        self.assertEqual(
            parse_qs(request.data.decode()),
            {
                "code": ["fixture-code"],
                "grant_type": ["authorization_code"],
                "redirect_uri": ["http://127.0.0.1:8000/callback"],
                "code_verifier": ["fixture-verifier"],
            },
        )
        expected = base64.b64encode(":".join(CREDENTIALS.values()).encode()).decode()
        self.assertEqual(request.get_header("Authorization"), f"Basic {expected}")

    def test_token_exchange_failures_do_not_expose_credentials(self):
        failure = HTTPError(
            "https://example.com/?token=sensitive-value",
            400,
            "sensitive-value",
            Message(),
            io.BytesIO(b"sensitive-value"),
        )
        with patch.object(oauth.urllib_request, "urlopen", side_effect=failure):
            try:
                oauth._exchange_code_for_tokens(
                    code="code",
                    code_verifier="verifier",
                    client_id="id",
                    client_secret="secret",
                )
            except SystemExit:
                rendered = traceback.format_exc()
            else:
                self.fail("Expected token exchange failure")
        self.assertNotIn("sensitive-value", rendered)


class TemporaryRegenerationTests(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / "output" / "x_oauth_regenerate.py"
        if not path.exists():
            self.skipTest("Temporary regeneration utility is local and gitignored")
        spec = importlib.util.spec_from_file_location("regeneration_test_module", path)
        assert spec is not None and spec.loader is not None
        self.module = importlib.util.module_from_spec(spec)
        previous_callback = oauth.CALLBACK_URL
        self.addCleanup(setattr, oauth, "CALLBACK_URL", previous_callback)
        spec.loader.exec_module(self.module)

    def test_regeneration_flow_uses_same_secret_without_logging_or_aws_writes(self):
        module = self.module
        client = secret_client(CREDENTIALS)
        output = io.StringIO()
        with patch("boto3.client", return_value=client) as factory, patch.object(
            module, "_wait_for_code", return_value="fixture-code"
        ) as callback, patch.object(
            module.oauth, "_exchange_code_for_tokens", return_value=TOKENS
        ) as exchange, patch.object(
            module.oauth,
            "_save_token_pair",
            return_value=Path("output/fixture-tokens.json"),
        ) as save, redirect_stdout(
            output
        ):
            module.main()
        factory.assert_called_once_with("secretsmanager", region_name="us-east-1")
        client.get_secret_value.assert_called_once_with(SecretId=WORKFLOW_SECRET_NAME)
        query = parse_qs(urlsplit(callback.call_args.args[0]).query)
        self.assertEqual(query["redirect_uri"], ["http://127.0.0.1:8080/callback"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(
            query["scope"],
            ["tweet.read tweet.write users.read media.write offline.access"],
        )
        self.assertEqual(query["state"], [callback.call_args.args[1]])
        self.assertEqual(
            query["code_challenge"],
            [module.oauth._code_challenge(exchange.call_args.kwargs["code_verifier"])],
        )
        self.assertEqual(
            exchange.call_args.kwargs["client_id"], CREDENTIALS["X_CLIENT_ID"]
        )
        self.assertEqual(
            exchange.call_args.kwargs["client_secret"], CREDENTIALS["X_CLIENT_SECRET"]
        )
        save.assert_called_once_with(TOKENS)
        for value in (*CREDENTIALS.values(), *TOKENS.values()):
            self.assertNotIn(value, output.getvalue())
        client.put_secret_value.assert_not_called()

    def test_missing_credentials_stop_before_browser_or_token_exchange(self):
        module = self.module
        with patch("boto3.client", return_value=secret_client({})), patch.object(
            module, "_wait_for_code"
        ) as callback, self.assertRaises(module.AuthorizationError):
            module.main()
        callback.assert_not_called()


if __name__ == "__main__":
    unittest.main()
