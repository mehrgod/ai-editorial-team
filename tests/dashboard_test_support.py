"""Synthetic native-auth fixtures; tests never use local OAuth credentials."""

from copy import deepcopy
from time import time

from streamlit.testing.v1 import AppTest


ADMIN_EMAIL = "admin@example.com"
AUTH_SECRETS = {
    "auth": {
        "redirect_uri": "http://localhost:8501/oauth2callback",
        "cookie_secret": "test-cookie-secret-that-is-never-used-for-real-authentication",
        "client_id": "test-client.apps.googleusercontent.com",
        "client_secret": "test-client-secret",
        "server_metadata_url": "https://accounts.google.com/.well-known/openid-configuration",
    },
    "admin": {"email": ADMIN_EMAIL},
}


def configure_admin_app(app: AppTest) -> AppTest:
    app.secrets = deepcopy(AUTH_SECRETS)
    app.user = {
        "is_logged_in": True,
        "iss": "https://accounts.google.com",
        "email": ADMIN_EMAIL,
        "email_verified": True,
        "exp": time() + 3600,
    }
    return app
