import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
import xml.etree.ElementTree as ET

from ai_editorial_team.infrastructure.content.openai_story_newsworthiness_agent import (
    OpenAIStoryNewsworthinessError,
    StoryNewsworthinessAgent,
    StoryNewsworthinessResponse,
)
from ai_editorial_team.infrastructure.research import rss_agents
from ai_editorial_team.infrastructure.research.rss_agents import (
    RssFeedError,
    create_ai_research_agent,
    create_finance_research_agent,
    create_sports_research_agent,
)


NOW = datetime(2026, 12, 30, 18, tzinfo=timezone.utc)
FACTORIES = (
    create_finance_research_agent,
    create_ai_research_agent,
    create_sports_research_agent,
)


def _rss(entries):
    root = ET.Element("rss")
    channel = ET.SubElement(root, "channel")
    for entry in entries:
        headline, summary, published = entry[:3]
        item = ET.SubElement(channel, "item")
        ET.SubElement(item, "title").text = headline
        ET.SubElement(item, "description").text = summary
        if published is not None:
            ET.SubElement(item, "pubDate").text = published
        if len(entry) > 3 and entry[3] is not None:
            ET.SubElement(item, "link").text = entry[3]
    return ET.tostring(root)


def _atom(entries):
    namespace = "{http://www.w3.org/2005/Atom}"
    root = ET.Element(f"{namespace}feed")
    ET.SubElement(root, f"{namespace}link", href="https://example.com/feed.xml", rel="self")
    for headline, links in entries:
        entry = ET.SubElement(root, f"{namespace}entry")
        ET.SubElement(entry, f"{namespace}title").text = headline
        ET.SubElement(entry, f"{namespace}summary").text = "Feed summary."
        for rel, href in links:
            attributes = {}
            if rel is not None:
                attributes["rel"] = rel
            if href is not None:
                attributes["href"] = href
            ET.SubElement(entry, f"{namespace}link", **attributes)
    return ET.tostring(root)


class RssResearchSelectionTests(unittest.TestCase):
    def setUp(self):
        # Every feed request is intercepted; these tests cannot fetch live feeds.
        self.urlopen = self.enterContext(patch.object(rss_agents, "urlopen"))
        self.feed_bodies = {}

        def fetch(request, timeout):
            body = self.feed_bodies[request.full_url]
            if isinstance(body, Exception):
                raise body
            response = Mock()
            response.__enter__ = Mock(return_value=SimpleNamespace(read=lambda: body))
            response.__exit__ = Mock(return_value=False)
            return response

        self.urlopen.side_effect = fetch
        self.client = Mock()
        self.selector = StoryNewsworthinessAgent(client=self.client, model="gpt-test")

    def select(self, story_id, reason="Greater impact than the other candidates."):
        self.client.responses.parse.return_value = SimpleNamespace(
            output_parsed=StoryNewsworthinessResponse(
                selected_story_id=story_id, reason=reason
            )
        )

    def feeds(self, agent, entries_by_feed):
        for feed, entries in zip(agent.config.feeds, entries_by_feed):
            self.feed_bodies[feed.feed_url] = _rss(entries)

    def payload(self):
        self.client.responses.parse.assert_called_once()
        return json.loads(self.client.responses.parse.call_args.kwargs["input"])

    def test_each_category_selects_once_from_at_most_ten_combined_entries(self):
        for factory in FACTORIES:
            for count in (1, 6, 10, 15):
                with self.subTest(factory=factory.__name__, count=count):
                    self.client.reset_mock()
                    self.urlopen.reset_mock()
                    agent = factory(self.selector)
                    entries = [
                        (f"Story {index}", f"Feed summary {index}",
                         (NOW - timedelta(minutes=index)).isoformat())
                        for index in range(count)
                    ]
                    # Feed order is intentionally different from chronological order.
                    self.feeds(agent, [entries[offset::3][::-1] for offset in range(3)])
                    self.select("story_1")
                    before = datetime.now(timezone.utc)

                    story = agent.research()

                    after = datetime.now(timezone.utc)
                    payload = self.payload()
                    candidates = payload["candidates"]
                    self.assertEqual(self.urlopen.call_count, 3)
                    self.assertEqual(payload["category"], agent.config.domain)
                    now = datetime.fromisoformat(payload["current_time_utc"])
                    self.assertEqual(now.utcoffset(), timedelta(0))
                    self.assertLessEqual(before, now)
                    self.assertLessEqual(now, after)
                    self.assertEqual(len(candidates), min(count, 10))
                    self.assertEqual(
                        [item["headline"] for item in candidates],
                        [f"Story {index}" for index in range(min(count, 10))],
                    )
                    for index, candidate in enumerate(candidates):
                        self.assertEqual(candidate, {
                            "id": f"story_{index + 1}",
                            "headline": f"Story {index}",
                            "summary": f"Feed summary {index}",
                            "source": agent.config.feeds[index % 3].source_name,
                            "published_at": (NOW - timedelta(minutes=index)).isoformat(),
                        })
                    self.assertEqual(story["headline"], "Story 0")

    def test_older_more_important_story_wins_over_qualifying_newest_story(self):
        agent = create_finance_research_agent(self.selector)
        self.feeds(agent, [
            [("Retailer reports earnings", "Routine quarterly earnings.", "2026-12-30T09:00:00Z", "https://example.com/earnings"),
             ("Company buys supplier", "A small acquisition announced.", "2026-12-30T11:00:00Z", "https://example.com/acquisition")],
            [("Emergency rate cut", "Central bank cuts rates, affecting millions.", "2026-12-30T10:30:00Z", "https://example.com/rate-cut")],
            [],
        ])
        self.select("story_2", "Both are current business news; the rate cut affects millions.")

        story = agent.research()

        self.assertEqual([c["headline"] for c in self.payload()["candidates"]], [
            "Company buys supplier", "Emergency rate cut", "Retailer reports earnings",
        ])
        self.assertEqual(story, {
            "domain": "Finance",
            "headline": "Emergency rate cut",
            "summary": "Central bank cuts rates, affecting millions.",
            "source_url": "https://example.com/rate-cut",
            "reason": "Selected as the most important qualifying Finance article "
                      "from BBC News Business. Both are current business news; "
                      "the rate cut affects millions.",
        })
        self.assertNotIn("https://example.com/", self.client.responses.parse.call_args.kwargs["input"])

    def test_missing_and_invalid_dates_are_unknown_sorted_last_and_selectable(self):
        agent = create_sports_research_agent(self.selector)
        self.feeds(agent, [
            [("Undated result", "A major result.", None)],
            [("Dated result", "A minor result.", "2026-12-30T09:00:00Z")],
            [("Unparseable date", "Another result.", "bad date")],
        ])
        self.select("story_2")

        story = agent.research()

        candidates = self.payload()["candidates"]
        self.assertEqual([c["headline"] for c in candidates], [
            "Dated result", "Undated result", "Unparseable date",
        ])
        self.assertEqual([c["published_at"] for c in candidates], [
            "2026-12-30T09:00:00+00:00", "unknown", "unknown",
        ])
        self.assertEqual(story["headline"], "Undated result")

    def test_no_qualifying_story_keeps_pending_fallback(self):
        agent = create_sports_research_agent(self.selector)
        self.feeds(agent, [[("Draft guide", "Evergreen rankings.", None, "https://example.com/guide")], [], []])
        self.select(None, "Only an evergreen guide is available.")

        story = agent.research()

        self.payload()
        self.assertEqual(story["headline"], "Sports news pending")
        self.assertIn("Sports news is still coming in", story["summary"])
        self.assertIn("assessing 1 recent article(s)", story["reason"])
        self.assertNotIn("source_url", story)

    def test_unknown_id_raises_without_retry_or_newest_fallback(self):
        agent = create_finance_research_agent(self.selector)
        self.feeds(agent, [[("Earnings", "Current news.", None)], [], []])
        self.select("story_999")

        with self.assertRaisesRegex(OpenAIStoryNewsworthinessError, "unknown story ID 'story_999'"):
            agent.research()

        self.payload()

    def test_id_from_outside_top_ten_is_rejected(self):
        agent = create_ai_research_agent(self.selector)
        self.feeds(agent, [[
            (f"Story {index}", "News.", (NOW - timedelta(minutes=index)).isoformat())
            for index in range(11)
        ], [], []])
        self.select("story_11")

        with self.assertRaisesRegex(OpenAIStoryNewsworthinessError, "unknown story ID 'story_11'"):
            agent.research()

        self.assertEqual(len(self.payload()["candidates"]), 10)

    def test_research_rejects_invalid_id_from_alternative_selector(self):
        selector = Mock()
        selector.select_story.return_value = {"selected_story_id": "invalid", "reason": "Bad ID."}
        agent = create_finance_research_agent(selector)
        self.feeds(agent, [[("Earnings", "Current news.", None)], [], []])

        with self.assertRaisesRegex(RssFeedError, "unknown story ID 'invalid'"):
            agent.research()

        selector.select_story.assert_called_once()

    def test_feed_failure_does_not_prevent_selection_from_other_feeds(self):
        failures = (
            HTTPError("https://example.com", 503, "Unavailable", {}, None),
            URLError("offline"), TimeoutError("timeout"), b"invalid XML", _rss([]),
        )
        for failure in failures:
            with self.subTest(failure=failure):
                self.client.reset_mock()
                agent = create_finance_research_agent(self.selector)
                self.feeds(agent, [[], [("BBC story", "News.", None)], []])
                self.feed_bodies[agent.config.feeds[0].feed_url] = failure
                self.select("story_1")

                story = agent.research()

                self.assertEqual(story["headline"], "BBC story")
                self.assertEqual(len(self.payload()["candidates"]), 1)

    def test_no_usable_feeds_raises_without_llm_call(self):
        agent = create_ai_research_agent(self.selector)
        self.feeds(agent, [[], [], []])

        with self.assertRaisesRegex(RssFeedError, "did not return any articles"):
            agent.research()

        self.client.responses.parse.assert_not_called()

    def test_no_assessor_mode_still_selects_newest(self):
        agent = create_finance_research_agent()
        self.feeds(agent, [
            [("Older", "Older news.", "2026-12-30T09:00:00Z", "https://example.com/older")],
            [("Newest", "Newest news.", "2026-12-30T11:00:00Z", "https://example.com/newest")], [],
        ])

        story = agent.research()

        self.assertEqual(story["headline"], "Newest")
        self.assertIn("most recent article from BBC News Business", story["reason"])
        self.assertEqual(story["source_url"], "https://example.com/newest")
        self.client.responses.parse.assert_not_called()

    def test_candidate_limit_cannot_exceed_ten(self):
        agent = replace(create_ai_research_agent(self.selector), max_newsworthiness_candidates=20)
        self.feeds(agent, [[(f"Story {i}", "News.", None) for i in range(12)], [], []])
        self.select("story_1")

        agent.research()

        self.assertEqual(len(self.payload()["candidates"]), 10)

    def test_rss_uses_item_link_and_preserves_query_and_fragment(self):
        for url in (
            "https://example.com/article?x=1&notin=2#details",
            "http://example.com/article",
            "https://example.com:8443/article",
        ):
            with self.subTest(url=url):
                agent = create_finance_research_agent()
                self.feeds(agent, [[("News", "Summary.", None, f"  {url}  ")], [], []])

                story = agent.research()

                self.assertEqual(story["source_url"], url)

    def test_atom_uses_alternate_or_unqualified_link_href(self):
        for rel in ("alternate", None):
            with self.subTest(rel=rel):
                agent = create_ai_research_agent()
                self.feeds(agent, [[], [], []])
                self.feed_bodies[agent.config.feeds[0].feed_url] = _atom([
                    ("Research news", [
                        ("self", "https://example.com/entry.xml"),
                        ("enclosure", "https://example.com/podcast.mp3"),
                        ("alternate", "/relative-not-accepted"),
                        (rel, "https://example.com/research?x=1&notin=2"),
                    ]),
                ])

                story = agent.research()

                self.assertEqual(story["source_url"], "https://example.com/research?x=1&notin=2")

    def test_missing_and_invalid_links_are_omitted_for_rss_and_atom(self):
        for url in (
            None, "", "/relative", "//example.com/article", "https://",
            "https:///article", "javascript:alert(1)", "data:text/plain,news",
            "ftp://example.com/article", "https://[broken/article",
            "https://example.com:bad/article", "https://example.com:99999/article",
            "https://exa mple.com/article", "https://example.com/a\nb",
        ):
            for kind in ("rss", "atom"):
                with self.subTest(url=url, kind=kind):
                    agent = create_finance_research_agent()
                    self.feeds(agent, [[], [], []])
                    self.feed_bodies[agent.config.feeds[0].feed_url] = (
                        _rss([("News", "Summary.", None, url)])
                        if kind == "rss"
                        else _atom([("News", [("alternate", url)])])
                    )

                    story = agent.research()

                    self.assertNotIn("source_url", story)
                    self.assertEqual(story["headline"], "News")

    def test_atom_never_substitutes_feed_or_self_link_for_missing_article_link(self):
        agent = create_ai_research_agent()
        self.feeds(agent, [[], [], []])
        self.feed_bodies[agent.config.feeds[0].feed_url] = _atom([
            ("Research news", [("self", "https://example.com/entry.xml")]),
        ])

        self.assertNotIn("source_url", agent.research())

    def test_atom_non_first_selection_keeps_original_selected_entry_url(self):
        agent = create_ai_research_agent(self.selector)
        self.feeds(agent, [[], [], []])
        self.feed_bodies[agent.config.feeds[0].feed_url] = _atom([
            ("First article", [("alternate", "https://example.com/first")]),
            ("Selected article", [(None, "https://example.com/selected")]),
        ])
        self.select("story_2")

        story = agent.research()

        self.assertEqual(story["headline"], "Selected article")
        self.assertEqual(story["source_url"], "https://example.com/selected")
        self.assertEqual(len(self.payload()["candidates"]), 2)


if __name__ == "__main__":
    unittest.main()
