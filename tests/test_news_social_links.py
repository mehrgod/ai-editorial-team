import base64
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from dashboard_test_support import EditionHeaderParser
from ai_editorial_team.presentation.news_social_links import render_news_edition_header


MODULE = "ai_editorial_team.presentation.news_social_links"
ASSETS = Path(__file__).resolve().parents[1] / "assets" / "social"


class NewsSocialLinksTests(unittest.TestCase):
    def render(self, publications, timestamp="Published: edition time", theme="light"):
        with patch(f"{MODULE}.st.html") as html, patch(
            f"{MODULE}.st.context", SimpleNamespace(theme=SimpleNamespace(type=theme))
        ):
            render_news_edition_header(timestamp, publications)
        html.assert_called_once()
        return html.call_args.args[0]

    def test_embeds_original_local_assets_and_selects_x_variant_for_theme(self):
        publications = {
            platform: {"status": "published", "url": f"https://example.com/{platform}/post/123"}
            for platform in ("instagram", "x")
        }
        for theme, x_filename in (("light", "x-black.svg"), ("dark", "x-white.svg")):
            with self.subTest(theme=theme):
                body = self.render(publications, theme=theme)
                for filename in ("instagram-gradient.svg", x_filename):
                    self.assertIn(base64.b64encode((ASSETS / filename).read_bytes()).decode(), body)
                self.assertIn("light-dark(#000, #fff)", body)
                self.assertNotIn("<script", body)
                self.assertNotIn("<iframe", body)
                self.assertEqual([link["href"] for link in EditionHeaderParser(body).links], [
                    publications[platform]["url"] for platform in ("instagram", "x")
                ])

    def test_omits_failed_missing_blank_and_invalid_post_links(self):
        for url in (None, "", "  ", "/relative", "//example.com/post", "https://",
                    "javascript:alert(1)", "ftp://example.com/post", "https://[broken",
                    "https://example.com:bad/post", "https://exa mple.com/post"):
            with self.subTest(url=url):
                body = self.render({
                    "instagram": {"status": "published", "url": url},
                    "x": {"status": "failed", "url": "https://example.com/x/post/123"},
                })
                self.assertEqual(EditionHeaderParser(body).links, [])
        self.assertEqual(EditionHeaderParser(self.render({})).links, [])

    def test_escapes_urls_and_timestamp_without_inserting_markup(self):
        url = 'https://example.com/post?q="<value>"&edition=1'
        timestamp = 'Run started: <strong>unknown</strong>'
        body = self.render({"instagram": {"status": "published", "url": url}}, timestamp)
        parsed = EditionHeaderParser(body)
        self.assertEqual(parsed.links[0]["href"], url)
        self.assertEqual(parsed.timestamps, [timestamp])
        self.assertIn("&quot;&lt;value&gt;&quot;&amp;edition=1", body)
        self.assertNotIn("<strong>", body)
        self.assertEqual(len(parsed.images), 1)

    def test_links_render_without_timestamp_and_empty_header_is_omitted(self):
        body = self.render({"x": {"status": "published", "url": "http://example.com/post"}}, None)
        self.assertEqual(EditionHeaderParser(body).timestamps, [])
        self.assertEqual(len(EditionHeaderParser(body).links), 1)
        with patch(f"{MODULE}.st.html") as html:
            render_news_edition_header(None, {})
        html.assert_not_called()
