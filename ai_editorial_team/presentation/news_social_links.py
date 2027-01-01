"""Local platform logos and styling used only by public News edition headers."""

import base64
from functools import lru_cache
from html import escape
from pathlib import Path

import streamlit as st

from ai_editorial_team.infrastructure.research.rss_agents import _valid_source_url


_ASSETS = Path(__file__).resolve().parents[2] / "assets" / "social"
_STYLE = """
<style>
.news-edition-header {
    display: flex; flex-wrap: wrap; align-items: center; gap: 8px 16px;
    margin-bottom: 4px;
}
.news-edition-header .news-edition-timestamp {
    flex: 1 1 19rem; margin: 0; font-size: 0.875rem; line-height: 1.5;
    color: inherit; opacity: 0.75;
}
.news-edition-header .news-edition-social {
    display: flex; gap: 10px; margin-left: auto;
}
.news-edition-header .news-social-link {
    display: inline-flex; align-items: center; justify-content: center;
    width: 44px; height: 44px; flex: 0 0 44px; box-sizing: border-box;
    border: 0; border-radius: 8px; box-shadow: none; background: transparent;
    color: inherit; text-decoration: none;
}
.news-edition-header .news-social-link:hover { background: rgba(128, 128, 128, 0.12); }
.news-edition-header .news-social-link:focus-visible {
    outline: 2px solid currentColor; outline-offset: 2px;
}
.news-edition-header .news-social-logo {
    display: block; width: 24px; height: 24px; object-fit: contain;
}
.news-edition-header .news-social-x {
    mask: var(--news-x-logo) center / contain no-repeat;
    -webkit-mask: var(--news-x-logo) center / contain no-repeat;
    background-color: currentColor;
    background-color: light-dark(#000, #fff);
}
@media (max-width: 600px) {
    .news-edition-header .news-edition-timestamp { flex-basis: 100%; }
}
</style>
"""


@lru_cache(maxsize=3)
def _logo_data_uri(filename: str) -> str:
    encoded = base64.b64encode((_ASSETS / filename).read_bytes()).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"


def render_news_edition_header(timestamp: str | None, publications: dict) -> None:
    links = []
    for platform, label in (("instagram", "Instagram"), ("x", "X")):
        publication = publications.get(platform)
        if not publication or publication.get("status") != "published":
            continue
        url = _valid_source_url(publication.get("url"))
        if url is None:
            continue
        name = f"View this edition on {label}"
        if platform == "instagram":
            logo = f'<img class="news-social-logo" src="{_logo_data_uri("instagram-gradient.svg")}" alt="">'
        else:
            filename = "x-white.svg" if st.context.theme.type == "dark" else "x-black.svg"
            # Use the supplied silhouette as a mask so inherited color-scheme
            # also updates its black/white treatment immediately on theme changes.
            logo = (
                '<span class="news-social-logo news-social-x" aria-hidden="true" '
                f'style="--news-x-logo: url({_logo_data_uri(filename)})"></span>'
            )
        links.append(
            f'<a class="news-social-link" href="{escape(url, quote=True)}" '
            f'target="_blank" rel="noopener noreferrer" aria-label="{name}" title="{name}">{logo}</a>'
        )

    time_html = (
        f'<p class="news-edition-timestamp">{escape(timestamp)}</p>' if timestamp else ""
    )
    links_html = (
        '<nav class="news-edition-social" aria-label="Edition publications">'
        + "".join(links) + "</nav>" if links else ""
    )
    if time_html or links_html:
        st.html(_STYLE + f'<div class="news-edition-header">{time_html}{links_html}</div>')
