import unittest
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import UUID

from streamlit.testing.v1 import AppTest
import psycopg

from dashboard_test_support import configure_admin_app, edition_headers

from ai_editorial_team.infrastructure.aws.dashboard_control import ScheduleDetails
from ai_editorial_team.infrastructure.persistence.postgres_dashboard_repository import (
    PostgresDashboardRepository,
    PostgresDashboardRepositoryError,
)


DASHBOARD_PATH = Path(__file__).resolve().parents[1] / "dashboard.py"
RUN_ID = UUID("11111111-1111-1111-1111-111111111111")
OTHER_RUN_ID = UUID("22222222-2222-2222-2222-222222222222")
SELECTED_DATE = date(2026, 11, 10)
STARTED_AT = datetime(2026, 11, 10, 18, tzinfo=timezone.utc)


class DashboardPagesTests(unittest.TestCase):
    def setUp(self):
        self.repository = Mock()
        self.run = {
            "id": RUN_ID,
            "started_at": STARTED_AT,
            "status": "success",
            "duration_seconds": 12,
        }
        self.repository.get_latest_published_run.return_value = self.run
        self.repository.get_latest_run.return_value = self.run
        self.repository.get_stories.return_value = [
            _story(rank) for rank in (3, 1, 2, 4)
        ]
        self.repository.get_publications.return_value = [_publication("instagram")]
        self.repository.get_recent_runs.return_value = [
            {**self.run, "instagram_status": "published", "x_status": "failed"}
        ]
        self.repository.get_runs_for_date.return_value = []
        self.control = Mock()
        self.control.get_schedule.return_value = ScheduleDetails(
            expression="cron(0 18 * * ? *)",
            timezone="America/New_York",
            posting_time=time(18),
            state="ENABLED",
        )
        self.factory = self.enterContext(
            patch(
                "ai_editorial_team.infrastructure.aws.dashboard_control."
                "AwsDashboardControl.from_default_credentials",
                return_value=self.control,
            )
        )
        self.aws_client = self.enterContext(patch("boto3.client"))
        self.enterContext(
            patch(
                "ai_editorial_team.infrastructure.persistence.postgres_dashboard_repository."
                "PostgresDashboardRepository.from_env",
                return_value=self.repository,
            )
        )

    def app(self):
        app = configure_admin_app(AppTest.from_file(str(DASHBOARD_PATH))).run(
            timeout=10
        )
        self.assertFalse(app.exception)
        return app

    def test_news_is_default_and_shows_three_ranked_stories_and_publication(self):
        app = self.app()
        self.assertEqual([item.value for item in app.title], ["AI Editorial Team"])
        self.assertEqual(
            [item.value for item in app.header], ["Headline 1", "Previous editions"]
        )
        self.assertEqual(
            [item.value for item in app.subheader],
            ["Headline 2", "Headline 3"],
        )
        self.assertEqual(
            [timestamp for header in edition_headers(app) for timestamp in header.timestamps],
            ["Published: 2026-11-10 13:00:00 EST"],
        )
        self.assertEqual(
            [item.value for item in app.markdown],
            [
                ":green-badge[Finance]", "Summary 1",
                ":blue-badge[Artificial Intelligence]", "Summary 2",
                ":orange-badge[Sports]", "Summary 3",
            ],
        )
        self.assertEqual(_links(app), ["https://example.com/instagram"])
        self.repository.get_latest_published_run.assert_called_once_with()
        self.repository.get_latest_run.assert_not_called()
        self.repository.get_recent_runs.assert_not_called()
        self.repository.get_runs_for_date.assert_not_called()
        self.assertIsNone(app.date_input(key="news_previous_posts_date").value)
        self.assertFalse(app.button)
        self.assertFalse(app.metric)
        self.assertFalse(app.expander)
        self.assertFalse(app.dataframe)
        self.assertFalse(app.code)
        self.assertFalse(app.error)
        self.factory.assert_not_called()
        self.aws_client.assert_not_called()
        self.assertEqual(self.control.mock_calls, [])
        self.assertEqual(app.get("page_link")[0].proto.label, "Admin Dashboard")

    def test_both_successful_platform_links_render(self):
        self.repository.get_publications.return_value = [
            _publication("instagram"),
            _publication("X"),
        ]
        self.assertEqual(
            _links(self.app()),
            ["https://example.com/instagram", "https://example.com/X"],
        )

    def test_social_logos_are_accessible_and_render_above_story_cards(self):
        self.repository.get_publications.return_value = [_publication("instagram"), _publication("x")]
        app = self.app()
        header = edition_headers(app)[0]
        self.assertEqual([link["aria-label"] for link in header.links], [
            "View this edition on Instagram", "View this edition on X"
        ])
        for link in header.links:
            self.assertEqual(link["title"], link["aria-label"])
            self.assertEqual(link["target"], "_blank")
            self.assertEqual(link["rel"], "noopener noreferrer")
        children = list(app.main.children.values())
        self.assertLess(
            next(index for index, node in enumerate(children) if node.type == "html"),
            next(index for index, node in enumerate(children) if node.type == "flex_container"),
        )
        self.assertEqual(header.images[0]["alt"], "")
        self.assertTrue(header.images[0]["src"].startswith("data:image/svg+xml;base64,"))
        self.assertFalse(app.get("link_button"))

    def test_social_links_use_each_edition_own_posts_and_hide_invalid_urls(self):
        self.repository.get_runs_for_date.return_value = [{**self.run, "id": OTHER_RUN_ID}]
        self.repository.get_publications.side_effect = lambda run_id: [
            {**_publication("instagram"), "url": f"https://example.com/p/{run_id}?a=1&b=2"},
            {**_publication("x"), "url": "javascript:alert(1)"},
        ]
        app = self.app()
        app.date_input(key="news_previous_posts_date").set_value(SELECTED_DATE).run()
        self.assertFalse(app.exception)
        headers = edition_headers(app)
        self.assertEqual(len(headers), 2)
        self.assertEqual([header.links[0]["href"] for header in headers], [
            f"https://example.com/p/{run_id}?a=1&b=2" for run_id in (RUN_ID, OTHER_RUN_ID)
        ])
        self.assertTrue(all(len(header.links) == 1 for header in headers))

    def test_social_header_is_absent_from_admin(self):
        app = self.app().switch_page("app_pages/admin.py").run()
        self.assertFalse(app.exception)
        self.assertEqual(edition_headers(app), [])
        self.assertIn("https://example.com/instagram", _links(app))

    def test_original_links_are_inside_matching_ranked_cards_below_summaries(self):
        self.repository.get_stories.return_value = [
            {**_story(rank), "source_url": f"https://example.com/article-{rank}"}
            for rank in (3, 1, 2, 4)
        ]
        self.repository.get_publications.return_value = [
            _publication("instagram"), _publication("x")
        ]

        app = self.app()

        cards = _news_cards(app)
        self.assertEqual(len(cards), 3)
        for rank, card in enumerate(cards, start=1):
            self.assertEqual(
                [child.type for child in card.children.values()],
                ["markdown", "header" if rank == 1 else "subheader", "markdown", "link_button"],
            )
            self.assertEqual(card.children[1].value, f"Headline {rank}")
            self.assertEqual(card.children[2].value, f"Summary {rank}")
            self.assertEqual(card.get("link_button")[0].proto.label, "Read original story")
            self.assertEqual(card.get("link_button")[0].proto.url, f"https://example.com/article-{rank}")
        self.assertEqual(_links(app)[-2:], ["https://example.com/instagram", "https://example.com/x"])
        self.assertTrue(all(not item.proto.allow_html for item in app.markdown))

    def test_original_links_preserve_latest_and_selected_historical_edition_pairing(self):
        self.repository.get_runs_for_date.return_value = [
            self.run,
            {**self.run, "id": OTHER_RUN_ID, "started_at": STARTED_AT.replace(hour=23)},
        ]
        self.repository.get_stories.side_effect = lambda run_id: [
            {
                **_story(rank),
                "headline": f"{run_id} story {rank}",
                "source_url": f"https://example.com/{run_id}/story-{rank}",
            }
            for rank in (3, 1, 2)
        ]
        app = self.app()
        app.date_input(key="news_previous_posts_date").set_value(SELECTED_DATE).run()
        app.selectbox(key="news_previous_posts_run").set_value(1).run()

        self.assertFalse(app.exception)
        cards = _news_cards(app)
        self.assertEqual(len(cards), 6)
        for card, (run_id, rank) in zip(cards, [
            (run_id, rank) for run_id in (RUN_ID, OTHER_RUN_ID) for rank in (1, 2, 3)
        ]):
            self.assertEqual(card.children[1].value, f"{run_id} story {rank}")
            self.assertEqual(card.get("link_button")[0].proto.url, f"https://example.com/{run_id}/story-{rank}")

    def test_original_link_omits_missing_blank_and_invalid_stored_urls(self):
        for url in (
            None, "", "  ", "/relative", "//example.com/article", "https://",
            "https:///article", "javascript:alert(1)", "data:text/plain,news",
            "ftp://example.com/article", "https://[broken/article",
            "https://example.com:bad/article", "https://example.com:99999/article",
            "https://exa mple.com/article", "https://example.com/a\nb",
        ):
            with self.subTest(url=url):
                self.repository.get_stories.return_value = [
                    _story(1),
                    {**_story(2), "source_url": url},
                    {**_story(3), "source_url": "  http://example.com/sports?x=1&y=2  "},
                ]
                app = self.app()
                cards = _news_cards(app)
                self.assertEqual([len(card.get("link_button")) for card in cards], [0, 0, 1])
                self.assertEqual(_links(app), [
                    "http://example.com/sports?x=1&y=2", "https://example.com/instagram"
                ])

    def test_admin_does_not_render_original_story_links(self):
        self.repository.get_stories.return_value = [
            {**_story(1), "source_url": "https://example.com/article"}
        ]
        app = self.app().switch_page("app_pages/admin.py").run()
        self.assertFalse(app.exception)
        self.assertNotIn("https://example.com/article", _links(app))
        self.assertFalse(any(item.proto.label == "Read original story" for item in app.get("link_button")))

    def test_failed_publication_link_is_hidden_while_successful_content_remains(self):
        self.repository.get_publications.return_value = [
            _publication("instagram", status="failed"),
            _publication("x"),
        ]
        app = self.app()
        self.assertEqual(_links(app), ["https://example.com/x"])
        self.assertEqual(len(_story_headlines(app)), 3)
        self.assertFalse(app.error)

    def test_successful_publication_without_url_still_shows_stories(self):
        self.repository.get_publications.return_value = [
            {**_publication("x"), "url": None}
        ]
        app = self.app()
        self.assertEqual(len(_story_headlines(app)), 3)
        self.assertEqual(_links(app), [])

    def test_unpublished_content_never_renders(self):
        for publications in (
            [],
            [_publication("x", status="failed")],
            [_publication("other")],
        ):
            with self.subTest(publications=publications):
                self.repository.get_publications.return_value = publications
                app = self.app()
                self.assertFalse(app.subheader)
                self.assertEqual(_links(app), [])
        self.repository.get_stories.assert_not_called()

    def test_no_published_runs_still_allows_browsing_history(self):
        self.repository.get_latest_published_run.return_value = None
        app = self.app()
        self.assertEqual(app.info[0].value, "No published news found yet.")
        self.assertEqual(len(app.date_input), 1)
        self.repository.get_stories.assert_not_called()

    def test_public_database_errors_are_generic(self):
        for method in ("get_latest_published_run", "get_stories", "get_publications"):
            with self.subTest(method=method):
                getattr(
                    self.repository, method
                ).side_effect = PostgresDashboardRepositoryError(
                    "internal resource identifier"
                )
                app = self.app()
                self.assertEqual(
                    [item.value for item in app.error],
                    ["News is temporarily unavailable."],
                )
                self.assertFalse(app.subheader)
                getattr(self.repository, method).side_effect = None
        self.factory.assert_not_called()

    def test_repository_initialization_error_is_generic(self):
        with patch(
            "ai_editorial_team.infrastructure.persistence.postgres_dashboard_repository."
            "PostgresDashboardRepository.from_env",
            side_effect=PostgresDashboardRepositoryError("DATABASE_URL internal error"),
        ):
            app = self.app()
        self.assertEqual(app.error[0].value, "News is temporarily unavailable.")
        self.factory.assert_not_called()

    def test_driver_failure_is_logged_safely_while_news_remains_generic(self):
        secret = "NEVER_PRINT_database_password_or_host"
        repository = PostgresDashboardRepository(f"postgresql://{secret}")
        module = (
            "ai_editorial_team.infrastructure.persistence.postgres_dashboard_repository"
        )
        with patch(
            f"{module}.PostgresDashboardRepository.from_env", return_value=repository
        ), patch(
            f"{module}.psycopg.connect",
            side_effect=psycopg.OperationalError(f"Network is unreachable: {secret}"),
        ), self.assertLogs(
            module, level="ERROR"
        ) as logs:
            app = self.app()

        self.assertEqual(app.error[0].value, "News is temporarily unavailable.")
        self.assertFalse(app.exception)
        self.assertIn("stage=connect", logs.output[0])
        self.assertIn("reason=network_unreachable", logs.output[0])
        self.assertNotIn(secret, logs.output[0])
        self.assertNotIn("postgresql://", logs.output[0])
        self.factory.assert_not_called()

    def test_public_history_selects_second_published_run_and_hides_run_status(self):
        self.repository.get_runs_for_date.return_value = [
            self.run,
            {**self.run, "id": OTHER_RUN_ID, "started_at": STARTED_AT.replace(hour=23)},
        ]
        self.repository.get_stories.side_effect = lambda run_id: [
            {**_story(1), "headline": str(run_id)}
        ]
        app = self.app()
        app.date_input(key="news_previous_posts_date").set_value(SELECTED_DATE).run()
        app.selectbox(key="news_previous_posts_run").set_value(1).run()
        self.assertFalse(app.exception)
        self.repository.get_runs_for_date.assert_called_with(
            SELECTED_DATE, published_only=True
        )
        self.repository.get_stories.assert_called_with(OTHER_RUN_ID)
        self.repository.get_publications.assert_called_with(OTHER_RUN_ID)
        self.assertEqual(_story_headlines(app), [str(RUN_ID), str(OTHER_RUN_ID)])
        self.assertTrue(
            all("Success" not in option for option in app.selectbox[0].options)
        )
        self.assertFalse(app.expander)
        self.factory.assert_not_called()

    def test_history_handles_single_run_empty_date_and_errors(self):
        app = self.app()
        app.date_input(key="news_previous_posts_date").set_value(SELECTED_DATE).run()
        self.assertFalse(app.exception)
        self.assertIn(
            "No posts found for this date.", [item.value for item in app.info]
        )
        self.repository.get_runs_for_date.return_value = [self.run]
        app.run()
        self.assertFalse(app.exception)
        self.assertFalse(app.selectbox)
        self.assertEqual(
            _story_headlines(app), ["Headline 1", "Headline 1", "Headline 2", "Headline 3", "Headline 2", "Headline 3"]
        )
        self.repository.get_runs_for_date.side_effect = (
            PostgresDashboardRepositoryError("internal error")
        )
        app.run()
        self.assertFalse(app.exception)
        self.assertEqual(app.error[0].value, "News is temporarily unavailable.")

    def test_history_date_change_resets_run_selection(self):
        self.repository.get_runs_for_date.return_value = [
            self.run,
            {**self.run, "id": OTHER_RUN_ID},
        ]
        app = self.app()
        app.date_input(key="news_previous_posts_date").set_value(SELECTED_DATE).run()
        app.selectbox(key="news_previous_posts_run").set_value(1).run()
        app.date_input(key="news_previous_posts_date").set_value(
            date(2026, 11, 9)
        ).run()
        self.assertFalse(app.exception)
        self.assertEqual(app.selectbox(key="news_previous_posts_run").value, 0)
        self.repository.get_stories.assert_called_with(RUN_ID)

    def test_history_selections_are_independent_and_survive_page_switches(self):
        self.repository.get_runs_for_date.return_value = [
            self.run,
            {**self.run, "id": OTHER_RUN_ID},
        ]
        app = self.app()
        app.date_input(key="news_previous_posts_date").set_value(SELECTED_DATE).run()
        app.selectbox(key="news_previous_posts_run").set_value(1).run()
        app.switch_page("app_pages/admin.py").run()
        self.assertFalse(app.exception)
        self.assertIsNone(app.date_input(key="previous_posts_date").value)
        app.date_input(key="previous_posts_date").set_value(date(2026, 11, 9)).run()
        app.switch_page("app_pages/news.py").run()
        self.assertFalse(app.exception)
        self.assertEqual(
            app.date_input(key="news_previous_posts_date").value, SELECTED_DATE
        )
        self.assertEqual(app.selectbox(key="news_previous_posts_run").value, 1)
        app.switch_page("app_pages/admin.py").run()
        self.assertFalse(app.exception)
        self.assertEqual(
            app.date_input(key="previous_posts_date").value, date(2026, 11, 9)
        )

    def test_admin_preserves_editorial_metrics_history_and_controls(self):
        self.repository.get_publications.return_value.append(
            _publication("x", status="failed")
        )
        app = self.app().switch_page("app_pages/admin.py").run()
        self.assertFalse(app.exception)
        self.assertEqual(app.title[0].value, "AI Editorial Team Dashboard")
        self.assertEqual(
            [item.value for item in app.header],
            [
                "Last Run",
                "Latest Stories",
                "Publishing Status",
                "Previous Posts",
                "Recent Runs",
                "Workflow Controls",
            ],
        )
        self.assertFalse(app.metric)
        self.assertEqual(len(app.expander), 4)
        self.assertEqual(len(app.dataframe), 2)
        self.assertEqual(
            app.dataframe[0].value.to_dict("records"),
            [
                {
                    "Status": "Success",
                    "Started": "2026-11-10 13:00:00 EST",
                    "Duration": "12.00 s",
                    "Stories": 4,
                    "Instagram": "Published",
                    "X": "Failed",
                }
            ],
        )
        self.assertEqual(
            app.button(key="schedule_state_button").label, "Disable Schedule"
        )
        self.assertEqual(app.button(key="run_now_button").label, "Run Now")
        self.assertIn(
            "Timezone: America/New_York", [item.value for item in app.caption]
        )
        self.assertIn("Status: Failed", [item.value for item in app.markdown])
        self.factory.assert_called_once_with()
        self.repository.get_recent_runs.assert_called_once_with()
        self.assertEqual(app.session_state["run_now_request_id"], 0)
        self.assertEqual(app.session_state["run_now_processed_id"], 0)
        self.assertIsNone(app.session_state["current_task_arn"])
        self.assertIsNone(app.session_state["current_task_status"])

    def test_admin_schedule_time_form_still_updates_schedule(self):
        self.control.update_schedule_time.return_value = ScheduleDetails(
            expression="cron(30 9 * * ? *)",
            timezone="America/New_York",
            posting_time=time(9, 30),
            state="ENABLED",
        )
        app = self.app().switch_page("app_pages/admin.py").run()
        app.time_input[0].set_value(time(9, 30))
        next(
            button for button in app.button if button.label == "Save Schedule"
        ).click().run()
        self.assertFalse(app.exception)
        self.control.update_schedule_time.assert_called_once_with(time(9, 30))
        self.assertIn(
            "Schedule updated to 9:30 AM (America/New_York).",
            [item.value for item in app.success],
        )

    def test_returning_to_news_does_not_load_controls_or_expose_stored_task(self):
        app = self.app().switch_page("app_pages/admin.py").run()
        app.session_state["current_task_arn"] = "arn:aws:ecs:internal:task/example"
        self.factory.reset_mock()
        self.control.reset_mock()

        app.switch_page("app_pages/news.py").run()

        self.assertFalse(app.exception)
        self.factory.assert_not_called()
        self.assertEqual(self.control.mock_calls, [])
        self.assertFalse(app.code)
        self.assertFalse(app.button)
        self.assertEqual(
            app.session_state["current_task_arn"], "arn:aws:ecs:internal:task/example"
        )

    def test_edition_uses_latest_successful_publication_time_in_eastern(self):
        self.repository.get_publications.return_value = [
            {**_publication("instagram"), "published_at": STARTED_AT + timedelta(minutes=2)},
            {**_publication("x"), "published_at": STARTED_AT + timedelta(minutes=3)},
            {**_publication("other"), "published_at": STARTED_AT + timedelta(days=1)},
        ]
        app = self.app()
        self.assertEqual(edition_headers(app)[0].timestamps[0], "Published: 2026-11-10 13:03:00 EST")

    def test_run_start_is_labeled_when_successful_publication_dates_are_missing(self):
        self.repository.get_publications.return_value = [
            {**_publication("instagram"), "published_at": None},
            _publication("x", status="failed"),
        ]
        app = self.app()
        self.assertEqual(edition_headers(app)[0].timestamps[0], "Run started: 2026-11-10 13:00:00 EST")

    def test_edition_timestamp_handles_eastern_daylight_time_and_date_boundary(self):
        self.repository.get_publications.return_value = [{
            **_publication("instagram"),
            "published_at": datetime(2026, 7, 2, 1, 30, tzinfo=timezone.utc),
        }]
        app = self.app()
        self.assertEqual(edition_headers(app)[0].timestamps[0], "Published: 2026-07-01 21:30:00 EDT")

    def test_long_rss_text_is_kept_in_full_without_unsafe_html(self):
        headline = "A long headline about a meaningful development " * 6
        summary = ("A complete summary with important context. " * 12).strip()
        self.repository.get_stories.return_value = [
            {**_story(rank), "headline": f"{headline}{rank}", "summary": summary}
            for rank in (3, 1, 2)
        ]
        app = self.app()
        self.assertEqual(_story_headlines(app), [f"{headline}{rank}" for rank in (1, 2, 3)])
        self.assertEqual([item.value for item in app.markdown if item.value == summary], [summary] * 3)
        self.assertTrue(all(not item.proto.allow_html for item in app.markdown))

    def test_empty_published_edition_preserves_story_empty_state_and_links(self):
        self.repository.get_stories.return_value = []
        app = self.app()
        self.assertEqual(app.info[0].value, "No stories available.")
        self.assertEqual(_links(app), ["https://example.com/instagram"])

    def test_unknown_category_remains_readable(self):
        self.repository.get_stories.return_value = [{**_story(1), "domain": "Other"}]
        app = self.app()
        self.assertEqual(app.markdown[0].value, ":gray-badge[Other]")


def _story(rank):
    return {
        "rank": rank,
        "domain": {1: "Finance", 2: "Artificial Intelligence", 3: "Sports"}.get(rank, "Technology"),
        "headline": f"Headline {rank}",
        "summary": f"Summary {rank}",
        "editorial_reason": "Internal editorial reason",
    }


def _publication(platform, *, status="published"):
    return {
        "platform": platform,
        "status": status,
        "url": f"https://example.com/{platform}",
        "published_at": STARTED_AT,
    }


def _links(app):
    return [item.proto.url for item in app.get("link_button")] + [
        link["href"] for header in edition_headers(app) for link in header.links
    ]


def _news_cards(app):
    return [block for block in app.get("flex_container") if block.proto.flex_container.border]


def _story_headlines(app):
    return [item.value for item in app.header if item.value != "Previous editions"] + [
        item.value for item in app.subheader
    ]


if __name__ == "__main__":
    unittest.main()
