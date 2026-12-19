import base64
import hashlib
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib import parse as urllib_parse
from urllib import request as urllib_request
import webbrowser


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ai_editorial_team.infrastructure.aws.workflow_config import (
    WorkflowConfigurationError,
    load_x_oauth_client_credentials,
)


AUTHORIZATION_URL = "https://x.com/i/oauth2/authorize"
TOKEN_URL = "https://api.x.com/2/oauth2/token"
CALLBACK_URL = "http://127.0.0.1:8000/callback"
SCOPES = [
    "tweet.read",
    "tweet.write",
    "users.read",
    "media.write",
    "offline.access",
]


def main() -> None:
    try:
        client_id, client_secret = load_x_oauth_client_credentials()
    except WorkflowConfigurationError as exc:
        raise SystemExit(str(exc)) from None
    state = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(64)
    code_challenge = _code_challenge(code_verifier)

    authorization_url = _authorization_url(
        client_id=client_id,
        state=state,
        code_challenge=code_challenge,
    )

    print("Complete X authorization in your browser.")
    print("Waiting for callback on http://127.0.0.1:8000/callback ...")

    callback = _wait_for_callback(authorization_url)
    if callback.get("state") != state:
        raise SystemExit("OAuth state mismatch. Please restart the helper.")

    code = callback.get("code")
    if not code:
        raise SystemExit("OAuth authorization failed or no code was returned.")

    token_response = _exchange_code_for_tokens(
        code=code,
        code_verifier=code_verifier,
        client_id=client_id,
        client_secret=client_secret,
    )

    path = _save_token_pair(token_response)
    print(f"Saved the new token pair to {path} (permissions 0600).")
    print("AWS Secrets Manager values were not changed.")


def _save_token_pair(response: object) -> Path:
    if not isinstance(response, dict):
        raise SystemExit("Token exchange returned an invalid response.")
    pair: dict[str, str] = {}
    for field in ("access_token", "refresh_token"):
        value = response.get(field)
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            raise SystemExit(
                "Token exchange must return both an access token and a refresh token."
            )
        pair[f"X_{field.upper()}"] = value

    path = None
    try:
        directory = ROOT / "output"
        directory.mkdir(exist_ok=True)
        fd, name = tempfile.mkstemp(
            prefix="x-oauth-tokens-", suffix=".json", dir=directory
        )
        path = Path(name)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            json.dump(pair, handle, indent=2)
            handle.write("\n")
    except Exception:
        if path is not None:
            path.unlink(missing_ok=True)
        raise SystemExit("Could not save the token pair securely.") from None
    return path


def _code_challenge(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _authorization_url(*, client_id: str, state: str, code_challenge: str) -> str:
    query = urllib_parse.urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": CALLBACK_URL,
            "scope": " ".join(SCOPES),
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
    )
    return f"{AUTHORIZATION_URL}?{query}"


def _wait_for_callback(authorization_url: str) -> dict[str, str]:
    callback_data = {}

    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed_url = urllib_parse.urlparse(self.path)
            query = urllib_parse.parse_qs(parsed_url.query)
            callback_data.update(
                {key: values[0] for key, values in query.items() if values}
            )

            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"Authorization received. You can return to the terminal.")

        def log_message(self, format: str, *args) -> None:
            return

    class CallbackServer(HTTPServer):
        def handle_error(self, request: object, client_address: object) -> None:
            return

    server = CallbackServer(("127.0.0.1", 8000), CallbackHandler)
    try:
        if not webbrowser.open(authorization_url, new=1):
            raise SystemExit("Could not open your browser. Configure it and rerun.")
        server.handle_request()
    finally:
        server.server_close()

    return callback_data


def _exchange_code_for_tokens(
    *,
    code: str,
    code_verifier: str,
    client_id: str,
    client_secret: str,
) -> dict:
    basic_auth = base64.b64encode(
        f"{client_id}:{client_secret}".encode("utf-8")
    ).decode("ascii")
    body = urllib_parse.urlencode(
        {
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": CALLBACK_URL,
            "code_verifier": code_verifier,
        }
    ).encode("utf-8")
    request = urllib_request.Request(
        TOKEN_URL,
        data=body,
        headers={
            "Authorization": f"Basic {basic_auth}",
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "AI Editorial Team OAuth Helper",
        },
        method="POST",
    )

    try:
        with urllib_request.urlopen(request, timeout=30) as response:
            raw_body = response.read().decode("utf-8")
    except Exception:
        raise SystemExit(
            "Token exchange failed. Check X authorization settings."
        ) from None

    try:
        return json.loads(raw_body)
    except json.JSONDecodeError:
        raise SystemExit("Token exchange returned invalid JSON.") from None


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit("Authorization cancelled.") from None
    except Exception:
        raise SystemExit(
            "Local authorization failed. Check AWS access, port 8000, browser settings, and file permissions."
        ) from None
