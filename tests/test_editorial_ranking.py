import io
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

from ai_editorial_team.application.workflow import EditorialWorkflow
from ai_editorial_team.domain.models import MISSING_RSS_SUMMARY, Story
from ai_editorial_team.presentation.cli import run_cli
from ai_editorial_team.infrastructure.content.openai_story_newsworthiness_agent import (
    StoryNewsworthinessAgent,
    StoryNewsworthinessResponse,
)
from ai_editorial_team.infrastructure.research.rss_agents import (
    RssArticle,
    RssResearchAgent,
    create_ai_research_agent,
    create_finance_research_agent,
    create_sports_research_agent,
)
from ai_editorial_team.infrastructure.content.openai_story_summary_agent import (
    StorySummaryAgent,
    StorySummaryResponse,
)
from ai_editorial_team.infrastructure.editor.openai_chief_editor import (
    EditorialRankingResponse,
    LLMChiefEditor,
    RankedStoryResponse,
)


class FakeResearchAgent:
    def __init__(self, story: Story) -> None:
        self._story = story

    def research(self) -> Story:
        return self._story


class RecordingChiefEditor:
    def __init__(self) -> None:
        self.received_stories = []

    def rank_stories(self, stories):
        self.received_stories = list(stories)
        stories_by_domain = {story["domain"]: story for story in stories}
        ranked_order = [
            stories_by_domain["Sports"],
            stories_by_domain["Artificial Intelligence"],
            stories_by_domain["Finance"],
        ]
        return [
            {
                "rank": index + 1,
                "story": story,
                "editorial_reason": f"Reason {index + 1}",
            }
            for index, story in enumerate(ranked_order)
        ]


class RecordingStorySummaryAgent:
    def __init__(self) -> None:
        self.received_stories = []

    def summarize_story(self, story: Story):
        self.received_stories.append(story)
        return f"Generated summary for {story['headline']}"


class RecordingInstagramContentAgent:
    def __init__(self) -> None:
        self.received_stories = []

    def generate_caption(self, story: Story):
        self.received_stories.append(story)
        return {"caption": f"Caption for {story['headline']}"}


class RecordingXContentAgent:
    def __init__(self) -> None:
        self.received_ranked_stories = []

    def generate_post(self, ranked_stories):
        self.received_ranked_stories.append(list(ranked_stories))
        return {"post": ("1/ Sports headline 2/ AI headline " "3/ Finance headline")}


class RecordingImagePromptAgent:
    def __init__(self) -> None:
        self.received_stories = []

    def generate_image_prompt(self, story: Story):
        self.received_stories.append(story)
        return {"image_prompt": f"Image prompt for {story['headline']}"}


class RecordingImageGenerator:
    def __init__(self) -> None:
        self.received_prompts = []

    def generate(self, image_prompt: str):
        self.received_prompts.append(image_prompt)
        return {
            "file_path": f"output/images/generated_{len(self.received_prompts)}.png"
        }


class RecordingTemplateImageRenderer:
    def __init__(self) -> None:
        self.received_story_contents = []

    def render(self, story_content):
        self.received_story_contents.append(story_content)
        return {
            "file_path": (f"output/images/template_rank_{story_content['rank']}.png")
        }


class RecordingImageStorage:
    def __init__(self) -> None:
        self.received_file_paths = []

    def store(self, local_file_path: str):
        self.received_file_paths.append(local_file_path)
        index = len(self.received_file_paths)
        return {
            "object_key": f"images/generated_{index}.png",
            "public_url": f"https://example.com/generated_{index}.png",
        }


class RecordingInstagramPublisher:
    def __init__(self) -> None:
        self.received_publications = []

    def publish(self, publication):
        self.received_publications.append(publication)
        return {
            "platform": "Instagram",
            "publication_id": "carousel-123",
            "publication_url": "https://instagram.com/p/carousel-123",
        }


class RecordingXPublisher:
    def __init__(self) -> None:
        self.received_publications = []

    def publish(self, publication):
        self.received_publications.append(publication)
        return {
            "platform": "X",
            "publication_id": "x-post-123",
            "publication_url": "https://x.com/i/web/status/x-post-123",
        }


class FailingPublisher:
    def __init__(self, message: str) -> None:
        self.message = message
        self.received_publications = []

    def publish(self, publication):
        self.received_publications.append(publication)
        raise RuntimeError(self.message)


class EditorialRankingWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.finance_story = {
            "domain": "Finance",
            "headline": "Finance headline",
            "summary": "Finance summary",
            "reason": "Finance reason",
        }
        self.ai_story = {
            "domain": "Artificial Intelligence",
            "headline": "AI headline",
            "summary": "AI summary",
            "reason": "AI reason",
        }
        self.sports_story = {
            "domain": "Sports",
            "headline": "Sports headline",
            "summary": "Sports summary",
            "reason": "Sports reason",
        }
        self.story_summary_agent = RecordingStorySummaryAgent()
        self.chief_editor = RecordingChiefEditor()
        self.instagram_content_agent = RecordingInstagramContentAgent()
        self.x_content_agent = RecordingXContentAgent()
        self.image_prompt_agent = RecordingImagePromptAgent()
        self.image_generator = RecordingImageGenerator()
        self.template_image_renderer = RecordingTemplateImageRenderer()
        self.image_storage = RecordingImageStorage()
        self.instagram_publisher = RecordingInstagramPublisher()
        self.x_publisher = RecordingXPublisher()
        self.workflow = self._build_workflow()

    def _build_workflow(self, *, instagram_publisher=None, x_publisher=None):
        return EditorialWorkflow(
            finance_research_agent=FakeResearchAgent(self.finance_story),
            ai_research_agent=FakeResearchAgent(self.ai_story),
            sports_research_agent=FakeResearchAgent(self.sports_story),
            story_summary_agent=self.story_summary_agent,
            chief_editor=self.chief_editor,
            x_content_agent=self.x_content_agent,
            instagram_content_agent=self.instagram_content_agent,
            image_prompt_agent=self.image_prompt_agent,
            image_generator=self.image_generator,
            template_image_renderer=self.template_image_renderer,
            image_storage=self.image_storage,
            instagram_publisher=instagram_publisher or self.instagram_publisher,
            x_publisher=x_publisher or self.x_publisher,
        )

    def test_all_three_stories_are_passed_to_chief_editor(self):
        self.workflow.run()

        self.assertEqual(len(self.chief_editor.received_stories), 3)
        self.assertEqual(
            {story["headline"] for story in self.chief_editor.received_stories},
            {"Finance headline", "AI headline", "Sports headline"},
        )

    def test_batch_research_passes_one_result_per_category_including_pending(self):
        clients = [Mock() for _ in range(3)]
        agents = []
        factories = (
            create_finance_research_agent,
            create_ai_research_agent,
            create_sports_research_agent,
        )
        for index, (factory, client) in enumerate(zip(factories, clients)):
            client.responses.parse.return_value = SimpleNamespace(
                output_parsed=StoryNewsworthinessResponse(
                    selected_story_id=None if index == 2 else "story_2",
                    reason="Greater impact, or no qualifying sports story.",
                )
            )
            agents.append(factory(StoryNewsworthinessAgent(client=client, model="gpt-test")))
        workflow = replace(
            self.workflow,
            finance_research_agent=agents[0],
            ai_research_agent=agents[1],
            sports_research_agent=agents[2],
        )
        articles = [
            RssArticle("Newest", "Minor development.", datetime(2026, 12, 30, 12, tzinfo=timezone.utc), "Feed"),
            RssArticle("Important", "Major development.", datetime(2026, 12, 30, 11, tzinfo=timezone.utc), "Feed"),
        ]
        with patch.object(
            RssResearchAgent,
            "_fetch_articles",
            autospec=True,
            side_effect=lambda agent, feed: (
                articles if feed == agent.config.feeds[0] else []
            ),
        ):
            workflow.run()

        stories = self.chief_editor.received_stories
        self.assertEqual(len(stories), 3)
        self.assertEqual({story["domain"]: story["headline"] for story in stories}, {
            "Finance": "Important",
            "Artificial Intelligence": "Important",
            "Sports": "Sports news pending",
        })
        for story in stories:
            self.assertEqual(set(story), {"domain", "headline", "summary", "reason"})
        for client in clients:
            client.responses.parse.assert_called_once()

    def test_selected_feed_urls_survive_summary_and_ranking_into_final_package(self):
        for kind in ("rss", "atom"):
            for missing_summary in (False, True):
                with self.subTest(kind=kind, missing_summary=missing_summary):
                    clients = [Mock() for _ in range(3)]
                    agents = []
                    for factory, client in zip((
                        create_finance_research_agent,
                        create_ai_research_agent,
                        create_sports_research_agent,
                    ), clients):
                        client.responses.parse.return_value = SimpleNamespace(
                            output_parsed=StoryNewsworthinessResponse(
                                selected_story_id="story_2", reason="More important."
                            )
                        )
                        agents.append(factory(StoryNewsworthinessAgent(client=client, model="gpt-test")))

                    summary_client = Mock()
                    summary_client.responses.parse.return_value = SimpleNamespace(
                        output_parsed=StorySummaryResponse(summary="Generated summary.")
                    )
                    editor_client = Mock()
                    editor_client.responses.parse.return_value = SimpleNamespace(
                        output_parsed=EditorialRankingResponse(ranked_stories=[
                            RankedStoryResponse(rank=rank, story_id=f"story_{index}", editorial_reason="Ranked by impact.")
                            for index, rank in ((1, 3), (2, 1), (3, 2))
                        ])
                    )
                    workflow = replace(
                        self.workflow,
                        finance_research_agent=agents[0],
                        ai_research_agent=agents[1],
                        sports_research_agent=agents[2],
                        story_summary_agent=StorySummaryAgent(client=summary_client, model="gpt-test"),
                        chief_editor=LLMChiefEditor(client=editor_client, model="gpt-test"),
                    )

                    def fetch_articles(agent, feed):
                        if feed != agent.config.feeds[0]:
                            return []
                        namespace = "{http://www.w3.org/2005/Atom}" if kind == "atom" else ""
                        root = ET.Element(f"{namespace}feed" if kind == "atom" else "rss")
                        parent = root if kind == "atom" else ET.SubElement(root, "channel")
                        domain = agent.config.domain
                        slug = domain.lower().replace(" ", "-")
                        for label, hour in (("Newest", 12), ("Selected", 11)):
                            entry = ET.SubElement(parent, f"{namespace}entry" if kind == "atom" else "item")
                            ET.SubElement(entry, f"{namespace}title").text = f"{label} {domain}"
                            if not missing_summary or label == "Newest":
                                ET.SubElement(entry, f"{namespace}summary" if kind == "atom" else "description").text = "Original feed summary."
                            ET.SubElement(entry, f"{namespace}published" if kind == "atom" else "pubDate").text = f"2027-01-01T{hour}:00:00Z"
                            url = f"https://example.com/{slug}/{label.lower()}"
                            if kind == "atom":
                                ET.SubElement(entry, f"{namespace}link", href=url, rel="alternate")
                            else:
                                ET.SubElement(entry, "link").text = url
                        parser = agent._parse_atom_articles if kind == "atom" else agent._parse_rss_articles
                        return parser(ET.fromstring(ET.tostring(root)), feed.source_name)

                    with patch.object(RssResearchAgent, "_fetch_articles", autospec=True, side_effect=fetch_articles):
                        result = workflow.run()

                    contents = result["instagram_story_contents"]
                    self.assertEqual([item["rank"] for item in contents], [1, 2, 3])
                    self.assertEqual(len(contents), 3)
                    for item in contents:
                        story = item["story"]
                        slug = story["domain"].lower().replace(" ", "-")
                        self.assertEqual(story["source_url"], f"https://example.com/{slug}/selected")
                        self.assertEqual(story["headline"], f"Selected {story['domain']}")
                        self.assertEqual(story["summary"], "Generated summary." if missing_summary else "Original feed summary.")
                    self.assertEqual(summary_client.responses.parse.call_count, 3 if missing_summary else 0)
                    editor_client.responses.parse.assert_called_once()
                    self.assertNotIn("source_url", editor_client.responses.parse.call_args.kwargs["input"])
                    for client in clients:
                        client.responses.parse.assert_called_once()
                        self.assertNotIn("source_url", client.responses.parse.call_args.kwargs["input"])
                    for call in summary_client.responses.parse.call_args_list:
                        self.assertNotIn("source_url", call.kwargs["input"])

    def test_missing_rss_summary_is_generated_before_editorial_work(self):
        self.finance_story["summary"] = MISSING_RSS_SUMMARY

        self.workflow.run()

        self.assertEqual(len(self.story_summary_agent.received_stories), 1)
        self.assertEqual(
            self.story_summary_agent.received_stories[0]["headline"],
            "Finance headline",
        )
        finance_story = next(
            story
            for story in self.chief_editor.received_stories
            if story["domain"] == "Finance"
        )
        self.assertEqual(
            finance_story["summary"],
            "Generated summary for Finance headline",
        )

    def test_null_rss_summary_is_generated_before_editorial_work(self):
        self.finance_story["summary"] = "null"

        self.workflow.run()

        self.assertEqual(len(self.story_summary_agent.received_stories), 1)
        finance_story = next(
            story
            for story in self.chief_editor.received_stories
            if story["domain"] == "Finance"
        )
        self.assertEqual(
            finance_story["summary"],
            "Generated summary for Finance headline",
        )

    def test_existing_rss_summary_does_not_call_summary_agent(self):
        self.workflow.run()

        self.assertEqual(self.story_summary_agent.received_stories, [])

    def test_all_three_stories_are_returned_with_exact_ranks_no_duplicates(self):
        result = self.workflow.run()
        ranked_stories = result["instagram_story_contents"]

        self.assertEqual(len(ranked_stories), 3)
        self.assertEqual(
            [ranked_story["rank"] for ranked_story in ranked_stories],
            [1, 2, 3],
        )
        self.assertEqual(
            {ranked_story["story"]["headline"] for ranked_story in ranked_stories},
            {"Finance headline", "AI headline", "Sports headline"},
        )

    def test_instagram_agent_is_called_once_for_each_ranked_story_in_order(self):
        self.workflow.run()

        self.assertEqual(len(self.instagram_content_agent.received_stories), 3)
        self.assertEqual(
            [
                story["headline"]
                for story in self.instagram_content_agent.received_stories
            ],
            ["Sports headline", "AI headline", "Finance headline"],
        )

    def test_x_content_agent_receives_all_ranked_stories_in_order(self):
        self.workflow.run()

        self.assertEqual(len(self.x_content_agent.received_ranked_stories), 1)
        ranked_stories = self.x_content_agent.received_ranked_stories[0]
        self.assertEqual(
            [ranked_story["rank"] for ranked_story in ranked_stories],
            [1, 2, 3],
        )
        self.assertEqual(
            [ranked_story["story"]["headline"] for ranked_story in ranked_stories],
            ["Sports headline", "AI headline", "Finance headline"],
        )

    def test_combined_x_post_contains_all_stories_in_rank_order(self):
        result = self.workflow.run()
        post = result["x_content"]["post"]

        self.assertLessEqual(len(post), 250)
        self.assertIn("Sports headline", post)
        self.assertIn("AI headline", post)
        self.assertIn("Finance headline", post)
        self.assertLess(post.index("Sports headline"), post.index("AI headline"))
        self.assertLess(post.index("AI headline"), post.index("Finance headline"))

    def test_every_ranked_story_has_caption_with_no_duplicates_or_drops(self):
        result = self.workflow.run()
        story_contents = result["instagram_story_contents"]

        self.assertEqual(
            [story_content["rank"] for story_content in story_contents],
            [1, 2, 3],
        )
        self.assertEqual(
            [
                story_content["instagram_content"]["caption"]
                for story_content in story_contents
            ],
            [
                "Caption for Sports headline",
                "Caption for AI headline",
                "Caption for Finance headline",
            ],
        )
        self.assertEqual(
            {story_content["story"]["headline"] for story_content in story_contents},
            {"Finance headline", "AI headline", "Sports headline"},
        )

    def test_image_prompt_agent_is_disabled_when_ai_images_are_disabled(self):
        self.workflow.run()

        self.assertEqual(self.image_prompt_agent.received_stories, [])

    def test_every_ranked_story_has_image_prompt_with_no_duplicates_or_drops(self):
        result = self.workflow.run()
        story_contents = result["instagram_story_contents"]

        self.assertEqual(
            [story_content["rank"] for story_content in story_contents],
            [1, 2, 3],
        )
        self.assertEqual(
            [
                story_content["image_prompt"]["image_prompt"]
                for story_content in story_contents
            ],
            [
                "",
                "",
                "",
            ],
        )
        self.assertEqual(
            {story_content["story"]["headline"] for story_content in story_contents},
            {"Finance headline", "AI headline", "Sports headline"},
        )

    def test_ai_image_generator_is_disabled(self):
        self.workflow.run()

        self.assertEqual(self.image_generator.received_prompts, [])

    def test_template_renderer_is_called_for_all_three_stories(self):
        self.workflow.run()

        self.assertEqual(len(self.template_image_renderer.received_story_contents), 3)
        self.assertEqual(
            [
                story_content["rank"]
                for story_content in self.template_image_renderer.received_story_contents
            ],
            [1, 2, 3],
        )
        self.assertEqual(
            [
                story_content["story"]["headline"]
                for story_content in self.template_image_renderer.received_story_contents
            ],
            ["Sports headline", "AI headline", "Finance headline"],
        )

    def test_every_ranked_story_has_generated_image_with_no_duplicates_or_drops(self):
        result = self.workflow.run()
        story_contents = result["instagram_story_contents"]

        self.assertEqual(
            [story_content["rank"] for story_content in story_contents],
            [1, 2, 3],
        )
        self.assertEqual(
            [
                story_content["generated_image"]["file_path"]
                for story_content in story_contents
            ],
            [
                "output/images/template_rank_1.png",
                "output/images/template_rank_2.png",
                "output/images/template_rank_3.png",
            ],
        )
        self.assertEqual(
            {story_content["story"]["headline"] for story_content in story_contents},
            {"Finance headline", "AI headline", "Sports headline"},
        )

    def test_image_storage_is_called_once_for_each_generated_image_in_order(self):
        self.workflow.run()

        self.assertEqual(len(self.image_storage.received_file_paths), 3)
        self.assertEqual(
            self.image_storage.received_file_paths,
            [
                "output/images/template_rank_1.png",
                "output/images/template_rank_2.png",
                "output/images/template_rank_3.png",
            ],
        )

    def test_every_ranked_story_has_stored_image_with_no_duplicates_or_drops(self):
        result = self.workflow.run()
        story_contents = result["instagram_story_contents"]

        self.assertEqual(
            [story_content["rank"] for story_content in story_contents],
            [1, 2, 3],
        )
        self.assertEqual(
            [
                story_content["stored_image"]["object_key"]
                for story_content in story_contents
            ],
            [
                "images/generated_1.png",
                "images/generated_2.png",
                "images/generated_3.png",
            ],
        )
        self.assertEqual(
            [
                story_content["stored_image"]["public_url"]
                for story_content in story_contents
            ],
            [
                "https://example.com/generated_1.png",
                "https://example.com/generated_2.png",
                "https://example.com/generated_3.png",
            ],
        )
        self.assertEqual(
            {story_content["story"]["headline"] for story_content in story_contents},
            {"Finance headline", "AI headline", "Sports headline"},
        )

    def test_instagram_publisher_receives_rank_ordered_carousel_once(self):
        self.workflow.run()

        self.assertEqual(len(self.instagram_publisher.received_publications), 1)
        self.assertEqual(
            self.instagram_publisher.received_publications[0],
            {
                "caption": (
                    "1. Caption for Sports headline\n\n"
                    "2. Caption for AI headline\n\n"
                    "3. Caption for Finance headline"
                ),
                "image_urls": [
                    "https://example.com/generated_1.png",
                    "https://example.com/generated_2.png",
                    "https://example.com/generated_3.png",
                ],
            },
        )

    def test_instagram_carousel_caption_combines_all_captions_in_rank_order(self):
        self.workflow.run()

        self.assertEqual(len(self.instagram_publisher.received_publications), 1)
        caption = self.instagram_publisher.received_publications[0]["caption"]

        self.assertIn("1. Caption for Sports headline", caption)
        self.assertIn("2. Caption for AI headline", caption)
        self.assertIn("3. Caption for Finance headline", caption)
        self.assertLess(
            caption.index("1. Caption for Sports headline"),
            caption.index("2. Caption for AI headline"),
        )
        self.assertLess(
            caption.index("2. Caption for AI headline"),
            caption.index("3. Caption for Finance headline"),
        )

    def test_final_publication_result_is_returned(self):
        result = self.workflow.run()

        self.assertEqual(
            result["instagram_publication"],
            {
                "platform": "Instagram",
                "publication_id": "carousel-123",
                "publication_url": "https://instagram.com/p/carousel-123",
            },
        )

    def test_instagram_publish_failure_does_not_stop_x_publishing(self):
        failing_instagram_publisher = FailingPublisher("Instagram token expired")
        workflow = self._build_workflow(instagram_publisher=failing_instagram_publisher)

        result = workflow.run()

        self.assertEqual(
            result["instagram_publication"],
            {
                "platform": "Instagram",
                "publication_id": "",
                "publication_url": "",
                "status": "failed",
                "error": "Instagram token expired",
            },
        )
        self.assertEqual(result["x_publication"]["publication_id"], "x-post-123")
        self.assertEqual(len(self.x_publisher.received_publications), 1)

    def test_x_publisher_receives_combined_post_and_ranked_image_paths_once(self):
        self.workflow.run()

        self.assertEqual(len(self.x_publisher.received_publications), 1)
        self.assertEqual(
            self.x_publisher.received_publications[0],
            {
                "text": ("1/ Sports headline 2/ AI headline " "3/ Finance headline"),
                "image_paths": [
                    "output/images/template_rank_1.png",
                    "output/images/template_rank_2.png",
                    "output/images/template_rank_3.png",
                ],
            },
        )

    def test_final_x_publication_result_is_returned(self):
        result = self.workflow.run()

        self.assertEqual(
            result["x_publication"],
            {
                "platform": "X",
                "publication_id": "x-post-123",
                "publication_url": "https://x.com/i/web/status/x-post-123",
            },
        )

    def test_x_publish_failure_does_not_discard_instagram_result(self):
        failing_x_publisher = FailingPublisher("X token refresh failed")
        workflow = self._build_workflow(x_publisher=failing_x_publisher)

        result = workflow.run()

        self.assertEqual(
            result["instagram_publication"]["publication_id"],
            "carousel-123",
        )
        self.assertEqual(
            result["x_publication"],
            {
                "platform": "X",
                "publication_id": "",
                "publication_url": "",
                "status": "failed",
                "error": "X token refresh failed",
            },
        )

    def test_cli_shows_ranked_order(self):
        output = io.StringIO()

        with redirect_stdout(output):
            run_cli(self.workflow)

        rendered_output = output.getvalue()
        self.assertIn("Rank 1", rendered_output)
        self.assertIn("Domain: Sports", rendered_output)
        self.assertIn("Headline: Sports headline", rendered_output)
        self.assertIn("Editorial Reason: Reason 1", rendered_output)
        self.assertIn("Instagram Caption: Caption for Sports headline", rendered_output)
        self.assertIn("Image Prompt: ", rendered_output)
        self.assertIn(
            "Generated Image: output/images/template_rank_1.png", rendered_output
        )
        self.assertIn("S3 Object Key: images/generated_1.png", rendered_output)
        self.assertIn(
            "Presigned Image URL: https://example.com/generated_1.png",
            rendered_output,
        )
        self.assertIn("Rank 2", rendered_output)
        self.assertIn("Domain: Artificial Intelligence", rendered_output)
        self.assertIn("Instagram Caption: Caption for AI headline", rendered_output)
        self.assertIn("Image Prompt: ", rendered_output)
        self.assertIn(
            "Generated Image: output/images/template_rank_2.png", rendered_output
        )
        self.assertIn("S3 Object Key: images/generated_2.png", rendered_output)
        self.assertIn(
            "Presigned Image URL: https://example.com/generated_2.png",
            rendered_output,
        )
        self.assertIn("Rank 3", rendered_output)
        self.assertIn("Domain: Finance", rendered_output)
        self.assertIn(
            "Instagram Caption: Caption for Finance headline", rendered_output
        )
        self.assertIn("Image Prompt: ", rendered_output)
        self.assertIn(
            "Generated Image: output/images/template_rank_3.png", rendered_output
        )
        self.assertIn("S3 Object Key: images/generated_3.png", rendered_output)
        self.assertIn(
            "Presigned Image URL: https://example.com/generated_3.png",
            rendered_output,
        )
        self.assertIn("Instagram Carousel Published", rendered_output)
        self.assertIn("Platform: Instagram", rendered_output)
        self.assertIn("Publication ID: carousel-123", rendered_output)
        self.assertIn("URL: https://instagram.com/p/carousel-123", rendered_output)
        self.assertIn("X Post", rendered_output)
        self.assertIn(
            "1/ Sports headline 2/ AI headline 3/ Finance headline",
            rendered_output,
        )
        self.assertIn("X Published", rendered_output)
        self.assertIn("Publication ID: x-post-123", rendered_output)
        self.assertIn("URL: https://x.com/i/web/status/x-post-123", rendered_output)
