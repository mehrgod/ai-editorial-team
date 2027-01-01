from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import html
import re
from typing import Iterable, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

from ai_editorial_team.domain.models import MISSING_RSS_SUMMARY, Story, StoryCandidate
from ai_editorial_team.domain.ports import ResearchAgent, StoryNewsworthinessAgent


MAX_NEWSWORTHINESS_CANDIDATES = 10


class RssFeedError(RuntimeError):
    """Raised when a feed cannot produce a candidate story."""


@dataclass(frozen=True)
class RssFeedConfig:
    source_name: str
    feed_url: str


@dataclass(frozen=True)
class RssResearchConfig:
    domain: str
    feeds: List[RssFeedConfig]


@dataclass(frozen=True)
class RssArticle:
    title: str
    summary: str
    published_at: Optional[datetime]
    source_name: str
    source_url: Optional[str] = None


@dataclass(frozen=True)
class RssResearchAgent:
    """Research agent backed by one or more RSS feeds."""

    config: RssResearchConfig
    newsworthiness_agent: StoryNewsworthinessAgent | None = None
    max_newsworthiness_candidates: int = MAX_NEWSWORTHINESS_CANDIDATES
    timeout_seconds: float = 6.0

    def research(self) -> Story:
        articles, failures = self._fetch_all_articles()
        if not articles:
            raise RssFeedError(
                f"{self.config.domain} RSS feeds did not return any articles. "
                f"Failures: {'; '.join(failures)}"
            )

        sorted_articles = self._sort_recent_articles(articles)
        if self.newsworthiness_agent is None:
            return self._story_from_article(
                sorted_articles[0],
                f"Selected as the most recent article from {sorted_articles[0].source_name}.",
            )

        return self._select_newsworthy_story(sorted_articles)

    def _fetch_all_articles(self) -> Tuple[List[RssArticle], List[str]]:
        if not self.config.feeds:
            return [], [f"No RSS feeds configured for {self.config.domain}."]

        articles: List[RssArticle] = []
        failures: List[str] = []

        for feed in self.config.feeds:
            try:
                articles.extend(self._fetch_articles(feed))
            except RssFeedError as exc:
                failures.append(str(exc))

        return articles, failures

    def _fetch_articles(self, feed: RssFeedConfig) -> List[RssArticle]:
        request = Request(
            feed.feed_url,
            headers={"User-Agent": "ai-editorial-team/0.1"},
        )

        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                body = response.read()
        except HTTPError as exc:
            raise RssFeedError(
                f"{self.config.domain} RSS feed unavailable "
                f"from {feed.source_name} "
                f"({exc.code} {exc.reason}): {feed.feed_url}"
            ) from exc
        except URLError as exc:
            raise RssFeedError(
                f"{self.config.domain} RSS feed unavailable "
                f"from {feed.source_name} "
                f"({exc.reason}): {feed.feed_url}"
            ) from exc
        except TimeoutError as exc:
            raise RssFeedError(
                f"{self.config.domain} RSS feed timed out "
                f"from {feed.source_name}: {feed.feed_url}"
            ) from exc

        try:
            root = ET.fromstring(body)
        except ET.ParseError as exc:
            raise RssFeedError(
                f"{self.config.domain} RSS feed returned invalid XML "
                f"from {feed.source_name}: {feed.feed_url}"
            ) from exc

        articles = self._parse_rss_articles(root, feed.source_name)
        if articles:
            return articles

        articles = self._parse_atom_articles(root, feed.source_name)
        if articles:
            return articles

        raise RssFeedError(
            f"{self.config.domain} RSS feed returned no articles "
            f"from {feed.source_name}: {feed.feed_url}"
        )

    def _select_newsworthy_story(self, articles: List[RssArticle]) -> Story:
        limit = max(
            0, min(self.max_newsworthiness_candidates, MAX_NEWSWORTHINESS_CANDIDATES)
        )
        assessed_articles = articles[:limit]
        if not assessed_articles:
            return self._pending_story(0)

        candidates: List[StoryCandidate] = [
            {
                "id": f"story_{index + 1}",
                "headline": article.title,
                "summary": article.summary,
                "source": article.source_name,
                "published_at": article.published_at,
            }
            for index, article in enumerate(assessed_articles)
        ]
        decision = self.newsworthiness_agent.select_story(
            self.config.domain, candidates, datetime.now(timezone.utc)
        )
        selected_id = decision["selected_story_id"]
        if selected_id is None:
            return self._pending_story(len(assessed_articles))

        articles_by_id = {
            candidate["id"]: article
            for candidate, article in zip(candidates, assessed_articles)
        }
        if selected_id not in articles_by_id:
            raise RssFeedError(
                f"{self.config.domain} story selection returned unknown story ID "
                f"{selected_id!r}; expected one of: {', '.join(articles_by_id)}."
            )

        article = articles_by_id[selected_id]
        return self._story_from_article(
            article,
            f"Selected as the most important qualifying {self.config.domain} article "
            f"from {article.source_name}. {decision['reason']}",
        )

    @staticmethod
    def _sort_recent_articles(articles: Iterable[RssArticle]) -> List[RssArticle]:
        return sorted(
            articles,
            key=lambda article: article.published_at
            or datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        )

    def _story_from_article(self, article: RssArticle, reason: str) -> Story:
        story: Story = {
            "domain": self.config.domain,
            "headline": article.title,
            "summary": article.summary,
            "reason": reason,
        }
        if article.source_url is not None:
            story["source_url"] = article.source_url
        return story

    def _pending_story(self, assessed_count: int) -> Story:
        domain = self.config.domain
        return {
            "domain": domain,
            "headline": f"{domain} news pending",
            "summary": (
                f"{domain} news is still coming in. The latest RSS candidates "
                "were reviewed, but none were timely and on-topic enough to "
                "publish yet."
            ),
            "reason": (
                f"No timely, on-topic {domain} RSS candidate was found after "
                f"assessing {assessed_count} recent article(s)."
            ),
        }

    def _parse_rss_articles(
        self, root: ET.Element, source_name: str
    ) -> List[RssArticle]:
        articles: List[RssArticle] = []

        for item in root.findall(".//channel/item"):
            title = _element_text(item, "title")
            summary = _element_text(item, "description")
            published = _element_text(item, "pubDate") or _element_text(
                item, "{http://purl.org/dc/elements/1.1/}date"
            )
            article = _build_article(
                title, summary, published, source_name, item.findtext("link")
            )
            if article:
                articles.append(article)

        return articles

    def _parse_atom_articles(
        self, root: ET.Element, source_name: str
    ) -> List[RssArticle]:
        articles: List[RssArticle] = []

        for entry in root.findall(".//{http://www.w3.org/2005/Atom}entry"):
            title = _element_text(entry, "{http://www.w3.org/2005/Atom}title")
            summary = _element_text(
                entry, "{http://www.w3.org/2005/Atom}summary"
            ) or _element_text(entry, "{http://www.w3.org/2005/Atom}content")
            published = _element_text(
                entry, "{http://www.w3.org/2005/Atom}updated"
            ) or _element_text(entry, "{http://www.w3.org/2005/Atom}published")
            source_url = None
            for link in entry.findall("{http://www.w3.org/2005/Atom}link"):
                if link.get("rel") in (None, "alternate"):
                    source_url = _valid_source_url(link.get("href"))
                    if source_url is not None:
                        break
            article = _build_article(title, summary, published, source_name, source_url)
            if article:
                articles.append(article)

        return articles


def create_finance_research_agent(
    newsworthiness_agent: StoryNewsworthinessAgent | None = None,
) -> ResearchAgent:
    return RssResearchAgent(
        RssResearchConfig(
            domain="Finance",
            feeds=[
                RssFeedConfig(
                    source_name="CBS News MoneyWatch",
                    feed_url="https://www.cbsnews.com/latest/rss/moneywatch",
                ),
                RssFeedConfig(
                    source_name="BBC News Business",
                    feed_url="https://feeds.bbci.co.uk/news/business/rss.xml",
                ),
                RssFeedConfig(
                    source_name="CNA Business",
                    feed_url=(
                        "https://www.channelnewsasia.com/api/v1/"
                        "rss-outbound-feed?_format=xml&category=6936"
                    ),
                ),
            ],
        ),
        newsworthiness_agent=newsworthiness_agent,
    )


def create_ai_research_agent(
    newsworthiness_agent: StoryNewsworthinessAgent | None = None,
) -> ResearchAgent:
    return RssResearchAgent(
        RssResearchConfig(
            domain="Artificial Intelligence",
            feeds=[
                RssFeedConfig(
                    source_name="MIT News Artificial Intelligence",
                    feed_url=(
                        "https://news.mit.edu/topic/"
                        "mitartificial-intelligence2-rss.xml"
                    ),
                ),
                RssFeedConfig(
                    source_name="Google AI Blog",
                    feed_url="https://blog.google/technology/ai/rss/",
                ),
                RssFeedConfig(
                    source_name="Hugging Face Blog",
                    feed_url="https://huggingface.co/blog/feed.xml",
                ),
            ],
        ),
        newsworthiness_agent=newsworthiness_agent,
    )


def create_sports_research_agent(
    newsworthiness_agent: StoryNewsworthinessAgent | None = None,
) -> ResearchAgent:
    return RssResearchAgent(
        RssResearchConfig(
            domain="Sports",
            feeds=[
                RssFeedConfig(
                    source_name="ESPN Top Headlines",
                    feed_url="https://www.espn.com/espn/rss/news",
                ),
                RssFeedConfig(
                    source_name="BBC Sport",
                    feed_url="https://feeds.bbci.co.uk/sport/rss.xml",
                ),
                RssFeedConfig(
                    source_name="CBS Sports General Headlines",
                    feed_url="https://www.cbssports.com/rss/headlines/",
                ),
            ],
        ),
        newsworthiness_agent=newsworthiness_agent,
    )


def _element_text(parent: ET.Element, name: str) -> str:
    element = parent.find(name)
    if element is None or element.text is None:
        return ""
    return _clean_text(element.text)


def _build_article(
    title: str,
    summary: str,
    published: str,
    source_name: str,
    source_url: str | None = None,
) -> Optional[RssArticle]:
    if not title:
        return None

    return RssArticle(
        title=title,
        summary=summary or MISSING_RSS_SUMMARY,
        published_at=_parse_datetime(published),
        source_name=source_name,
        source_url=_valid_source_url(source_url),
    )


def _valid_source_url(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip()
    if any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in value):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return None
        # Accessing port also rejects malformed and out-of-range port numbers.
        parsed.port
    except ValueError:
        return None
    return value


def _parse_datetime(value: str) -> Optional[datetime]:
    if not value:
        return None

    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None

    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _clean_text(value: str) -> str:
    without_tags = re.sub(r"<[^>]+>", " ", value)
    without_entities = html.unescape(without_tags)
    return " ".join(without_entities.split())
