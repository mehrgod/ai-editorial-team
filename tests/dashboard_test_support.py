"""Synthetic native-auth fixtures; tests never use local OAuth credentials."""

from copy import deepcopy
from html.parser import HTMLParser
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


class EditionHeaderParser(HTMLParser):
    def __init__(self, body):
        super().__init__()
        self.links = []
        self.images = []
        self.timestamps = []
        self._timestamp = False
        self.feed(body)

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "a":
            self.links.append(attributes)
        elif tag == "img":
            self.images.append(attributes)
        elif tag == "p" and attributes.get("class") == "news-edition-timestamp":
            self._timestamp = True

    def handle_data(self, data):
        if self._timestamp:
            self.timestamps.append(data)

    def handle_endtag(self, tag):
        if tag == "p":
            self._timestamp = False


def edition_headers(app):
    return [
        EditionHeaderParser(item.proto.body)
        for item in app.get("html")
        if '<div class="news-edition-header">' in item.proto.body
    ]
