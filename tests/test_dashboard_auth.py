import unittest
from copy import deepcopy
from datetime import date, time
from pathlib import Path
from time import time as timestamp
from unittest.mock import Mock, patch

from streamlit.errors import StreamlitAuthError, StreamlitSecretNotFoundError
from streamlit.testing.v1 import AppTest

from dashboard_test_support import ADMIN_EMAIL, AUTH_SECRETS, configure_admin_app
from ai_editorial_team.infrastructure.aws.dashboard_control import ScheduleDetails
from ai_editorial_team.presentation.dashboard_auth import (
    ACCESS_DENIED,
    _authorized_email,
    _configured_admin_email,
)


DASHBOARD_PATH = Path(__file__).resolve().parents[1] / "dashboard.py"


class AuthorizationClaimsTests(unittest.TestCase):
    def setUp(self):
        self.user = {
            "is_logged_in": True,
            "iss": "https://accounts.google.com",
            "email": ADMIN_EMAIL,
            "email_verified": True,
            "exp": 2000,
        }

    def test_verified_unexpired_google_admin_matches_case_insensitively(self):
        self.user["email"] = ADMIN_EMAIL.upper()
        self.assertEqual(
            _authorized_email(self.user, ADMIN_EMAIL, now=1000), ADMIN_EMAIL.upper()
        )

    def test_each_required_claim_is_mandatory(self):
        for claim in self.user:
            with self.subTest(claim=claim):
                claims = {
                    key: value for key, value in self.user.items() if key != claim
                }
                self.assertIsNone(_authorized_email(claims, ADMIN_EMAIL, now=1000))

    def test_login_and_verification_require_boolean_true(self):
        for claim in ("is_logged_in", "email_verified"):
            for value in (False, None, 1, "true"):
                with self.subTest(claim=claim, value=value):
                    self.assertIsNone(
                        _authorized_email(
                            {**self.user, claim: value}, ADMIN_EMAIL, now=1000
                        )
                    )

    def test_email_matching_is_exact(self):
        for email in (
            "other@example.com",
            " admin@example.com",
            "admin@example.com ",
            "admin+alias@example.com",
            None,
            12,
        ):
            with self.subTest(email=email):
                self.assertIsNone(
                    _authorized_email(
                        {**self.user, "email": email}, ADMIN_EMAIL, now=1000
                    )
                )

    def test_expired_missing_and_malformed_expiration_are_denied(self):
        for expiry in (
            None,
            0,
            999,
            1000,
            True,
            "2000",
            float("inf"),
            float("nan"),
            [],
        ):
            with self.subTest(expiry=expiry):
                self.assertIsNone(
                    _authorized_email(
                        {**self.user, "exp": expiry}, ADMIN_EMAIL, now=1000
                    )
                )

    def test_expiration_is_rechecked_without_cached_authorization(self):
        self.assertEqual(
            _authorized_email(self.user, ADMIN_EMAIL, now=1999), ADMIN_EMAIL
        )
        self.assertIsNone(_authorized_email(self.user, ADMIN_EMAIL, now=2000))

    def test_missing_admin_or_non_google_issuer_is_denied(self):
        self.assertIsNone(_authorized_email(self.user, None, now=1000))
        self.assertIsNone(
            _authorized_email(
                {**self.user, "iss": "https://other.example.com"}, ADMIN_EMAIL, now=1000
            )
        )


class AuthenticationConfigurationTests(unittest.TestCase):
    def test_valid_google_configuration(self):
        with patch("streamlit.secrets", deepcopy(AUTH_SECRETS)):
            self.assertEqual(_configured_admin_email(), ADMIN_EMAIL)

    def test_missing_configuration_values_fail_closed(self):
        for section, keys in (
            ("auth", tuple(AUTH_SECRETS["auth"])),
            ("admin", ("email",)),
        ):
            for key in keys:
                with self.subTest(section=section, key=key):
                    config = deepcopy(AUTH_SECRETS)
                    del config[section][key]
                    with patch("streamlit.secrets", config):
                        self.assertIsNone(_configured_admin_email())

    def test_invalid_configuration_fails_closed(self):
        for section, key, value in (
            ("admin", "email", "YOUR_GMAIL_ADDRESS"),
            ("admin", "email", " admin@example.com"),
            ("admin", "email", 123),
            ("auth", "client_id", "YOUR_GOOGLE_CLIENT_ID"),
            ("auth", "client_secret", ""),
            ("auth", "cookie_secret", None),
            ("auth", "server_metadata_url", "https://other.example.com/config"),
            ("auth", "redirect_uri", "http://localhost:8501/wrong"),
            ("auth", "redirect_uri", "http://localhost:invalid/oauth2callback"),
            ("auth", "redirect_uri", "http://user:password@localhost/oauth2callback"),
        ):
            with self.subTest(section=section, key=key):
                config = deepcopy(AUTH_SECRETS)
                config[section][key] = value
                with patch("streamlit.secrets", config):
                    self.assertIsNone(_configured_admin_email())

    def test_missing_malformed_or_unreadable_sections_fail_closed(self):
        for config in (
            {},
            {"auth": "invalid", "admin": {}},
            {"auth": {}, "admin": "invalid"},
        ):
            with patch("streamlit.secrets", config):
                self.assertIsNone(_configured_admin_email())
        secrets = Mock()
        secrets.__getitem__ = Mock(
            side_effect=StreamlitSecretNotFoundError("sensitive details")
        )
        with patch("streamlit.secrets", secrets):
            self.assertIsNone(_configured_admin_email())


class DashboardAuthenticationTests(unittest.TestCase):
    def setUp(self):
        self.repository = Mock()
        self.repository.get_latest_run.return_value = None
        self.repository.get_latest_published_run.return_value = None
        self.repository_factory = self.enterContext(
            patch(
                "ai_editorial_team.infrastructure.persistence.postgres_dashboard_repository."
                "PostgresDashboardRepository.from_env",
                return_value=self.repository,
            )
        )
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
        self.login = self.enterContext(patch("streamlit.login"))
        self.logout = self.enterContext(patch("streamlit.logout"))

    def app(self, *, logged_in=False):
        app = configure_admin_app(AppTest.from_file(str(DASHBOARD_PATH)))
        if not logged_in:
            app.user = {"is_logged_in": False}
        return app

    def assert_no_admin_access(self, app):
        self.assertFalse(app.exception)
        self.repository_factory.assert_not_called()
        self.repository.get_latest_run.assert_not_called()
        self.factory.assert_not_called()
        self.aws_client.assert_not_called()
        self.assertEqual(self.control.mock_calls, [])
        self.assertFalse(app.metric)
        self.assertFalse(app.code)
        self.assertFalse(app.date_input)

    def test_news_remains_public_even_without_authentication_configuration(self):
        app = self.app()
        app.secrets = {"unrelated": "test"}
        app.run()
        self.assertFalse(app.exception)
        self.assertEqual(app.title[0].value, "AI Editorial Team")
        self.assertEqual(len(app.date_input), 1)
        self.assertFalse(app.button)
        self.factory.assert_not_called()
        self.login.assert_not_called()

    def test_direct_admin_url_requires_sign_in_before_loading_any_admin_services(self):
        app = self.app().switch_page("app_pages/admin.py").run()
        self.assert_no_admin_access(app)
        self.assertEqual(app.title[0].value, "Admin Dashboard")
        self.assertEqual(app.button(key="admin_login").label, "Sign in with Google")
        self.assertFalse(app.button(key="admin_login").disabled)
        self.assertTrue(app.info)

    def test_sign_in_uses_native_google_login_without_extra_permissions(self):
        app = self.app().switch_page("app_pages/admin.py").run()
        app.button(key="admin_login").click().run()
        self.assertFalse(app.exception)
        self.login.assert_called_once_with()
        self.factory.assert_not_called()

    def test_login_returns_to_public_home_then_authorized_admin_is_accessible(self):
        app = self.app(logged_in=True).run()
        self.assertEqual(app.title[0].value, "AI Editorial Team")
        app.switch_page("app_pages/admin.py").run()
        self.assertFalse(app.exception)
        self.assertEqual(app.title[0].value, "AI Editorial Team Dashboard")
        self.assertIn(
            f"Signed in as {ADMIN_EMAIL}", [item.value for item in app.caption]
        )
        self.assertEqual(app.button(key="admin_logout").label, "Log out")
        self.factory.assert_called_once_with()

    def test_authenticated_wrong_unverified_and_expired_accounts_are_denied(self):
        for changes in (
            {"email": "other@example.com"},
            {"email_verified": False},
            {"exp": timestamp() - 1},
            {"iss": "https://other.example.com"},
        ):
            with self.subTest(changes=changes):
                app = self.app(logged_in=True)
                app.user.update(changes)
                app.switch_page("app_pages/admin.py").run()
                self.assert_no_admin_access(app)
                self.assertEqual(app.error[0].value, ACCESS_DENIED)
                self.assertEqual(app.button(key="admin_logout").label, "Log out")

    def test_missing_identity_claims_are_denied_on_admin_page(self):
        for claim in ("email", "email_verified", "exp", "iss"):
            with self.subTest(claim=claim):
                app = self.app(logged_in=True)
                del app.user[claim]
                app.switch_page("app_pages/admin.py").run()
                self.assert_no_admin_access(app)
                self.assertEqual(app.error[0].value, ACCESS_DENIED)

    def test_missing_admin_configuration_denies_authenticated_user(self):
        app = self.app(logged_in=True)
        del app.secrets["admin"]
        app.switch_page("app_pages/admin.py").run()
        self.assert_no_admin_access(app)
        self.assertEqual(app.error[0].value, ACCESS_DENIED)

    def test_missing_auth_configuration_disables_sign_in(self):
        app = self.app()
        del app.secrets["auth"]
        app.switch_page("app_pages/admin.py").run()
        self.assert_no_admin_access(app)
        self.assertTrue(app.button(key="admin_login").disabled)
        self.login.assert_not_called()

    def test_session_boolean_cannot_grant_admin_access(self):
        app = self.app()
        app.session_state["is_admin"] = True
        app.session_state["authorized"] = True
        app.switch_page("app_pages/admin.py").run()
        self.assert_no_admin_access(app)

    def test_logout_clears_admin_state_before_native_logout_and_keeps_public_state(
        self,
    ):
        app = self.app(logged_in=True).switch_page("app_pages/admin.py").run()
        for key, value in {
            "current_task_arn": "arn:aws:ecs:mock:task/example",
            "current_task_status": "test status",
            "run_now_request_id": 3,
            "run_now_processed_id": 2,
            "previous_posts_date": date(2026, 11, 10),
            "previous_posts_run": 1,
            "schedule_update_message": "test update",
            "news_previous_posts_date": date(2026, 11, 9),
        }.items():
            app.session_state[key] = value
        checked_state = []

        def check_cleared_state():
            import streamlit as st

            checked_state.append(dict(st.session_state))

        self.logout.side_effect = check_cleared_state
        self.factory.reset_mock()
        app.button(key="admin_logout").click().run()
        self.assertFalse(app.exception)
        self.logout.assert_called_once_with()
        self.assertEqual(len(checked_state), 1)
        for key in (
            "run_now_request_id",
            "run_now_processed_id",
            "current_task_arn",
            "current_task_status",
            "previous_posts_date",
            "previous_posts_run",
            "schedule_update_message",
            "schedule_posting_time",
            "run_now_button",
        ):
            self.assertNotIn(key, checked_state[0])
        self.assertEqual(
            checked_state[0]["news_previous_posts_date"], date(2026, 11, 9)
        )
        self.factory.assert_not_called()
        self.control.run_now.assert_not_called()

    def test_denied_user_can_log_out(self):
        app = self.app(logged_in=True)
        app.user["email"] = "other@example.com"
        app.switch_page("app_pages/admin.py").run()
        app.button(key="admin_logout").click().run()
        self.logout.assert_called_once_with()
        self.assert_no_admin_access(app)

    def test_stale_run_now_callback_cannot_queue_or_execute_after_expiration(self):
        app = self.app(logged_in=True).switch_page("app_pages/admin.py").run()
        app.user["exp"] = timestamp() - 1
        self.factory.reset_mock()
        self.repository_factory.reset_mock()
        self.control.reset_mock()
        app.button(key="run_now_button").click().run()
        self.assert_no_admin_access(app)
        self.assertEqual(app.error[0].value, ACCESS_DENIED)
        self.assertNotIn("run_now_request_id", app.session_state)

    def test_stale_schedule_refresh_and_history_actions_require_authorization(self):
        for action in ("schedule", "save", "refresh", "history"):
            with self.subTest(action=action):
                self.factory.reset_mock()
                self.repository_factory.reset_mock()
                self.control.reset_mock()
                app = self.app(logged_in=True)
                if action == "refresh":
                    app.session_state[
                        "current_task_arn"
                    ] = "arn:aws:ecs:mock:task/example"
                if action == "history":
                    self.repository.get_latest_run.return_value = {
                        "id": "test",
                        "status": "success",
                        "started_at": None,
                        "duration_seconds": None,
                    }
                    self.repository.get_stories.return_value = []
                    self.repository.get_publications.return_value = []
                    self.repository.get_recent_runs.return_value = []
                app.switch_page("app_pages/admin.py").run()
                self.assertFalse(app.exception)
                app.user["email"] = "other@example.com"
                self.factory.reset_mock()
                self.repository_factory.reset_mock()
                self.control.reset_mock()
                if action == "schedule":
                    app.button(key="schedule_state_button").click().run()
                elif action == "save":
                    app.time_input[0].set_value(time(9))
                    next(
                        button
                        for button in app.button
                        if button.label == "Save Schedule"
                    ).click().run()
                elif action == "refresh":
                    app.button(key="refresh_task_status_button").click().run()
                else:
                    app.date_input(key="previous_posts_date").set_value(
                        date(2026, 11, 10)
                    ).run()
                self.assert_no_admin_access(app)
                self.assertEqual(app.error[0].value, ACCESS_DENIED)

    def test_provider_errors_are_generic_and_do_not_expose_exception_details(self):
        app = self.app().switch_page("app_pages/admin.py").run()
        self.login.side_effect = StreamlitAuthError("sensitive OAuth credentials")
        app.button(key="admin_login").click().run()
        self.assertFalse(app.exception)
        self.assertEqual(
            app.error[0].value, "Google sign-in is unavailable. Please try again later."
        )
        self.factory.assert_not_called()

    def test_anonymous_visitors_can_read_published_news_and_history(self):
        self.repository.get_latest_published_run.return_value = {"id": "published"}
        self.repository.get_stories.return_value = [
            {
                "rank": rank,
                "headline": f"Public story {rank}",
                "domain": "Technology",
                "summary": "Public summary",
                "editorial_reason": "Private reason",
            }
            for rank in range(1, 4)
        ]
        self.repository.get_publications.return_value = [
            {
                "platform": "instagram",
                "status": "published",
                "url": "https://example.com/instagram",
            },
            {"platform": "x", "status": "published", "url": "https://example.com/x"},
        ]
        self.repository.get_runs_for_date.return_value = [{"id": "published"}]
        app = self.app().run()
        self.assertFalse(app.exception)
        self.assertEqual(len(app.subheader), 2)
        self.assertIn("Public story 1", [item.value for item in app.header])
        self.assertEqual(sum(item.proto.body.count('class="news-social-link"') for item in app.get("html")), 2)
        self.assertFalse(app.expander)
        app.date_input(key="news_previous_posts_date").set_value(
            date(2026, 11, 10)
        ).run()
        self.assertFalse(app.exception)
        self.assertEqual(len(app.subheader), 4)
        self.assertEqual(
            [item.value for item in app.header].count("Public story 1"), 2
        )
        self.assertEqual(sum(item.proto.body.count('class="news-social-link"') for item in app.get("html")), 4)
        self.repository.get_runs_for_date.assert_called_once_with(
            date(2026, 11, 10), published_only=True
        )
        self.factory.assert_not_called()
        self.login.assert_not_called()

    def test_expiration_between_schedule_read_and_write_blocks_the_write(self):
        clock = [1000.0]
        app = self.app(logged_in=True)
        app.user["exp"] = 2000
        schedule = self.control.get_schedule.return_value

        def expire_during_read():
            clock[0] = 2000.0
            return schedule

        with patch(
            "ai_editorial_team.presentation.dashboard_auth.time",
            side_effect=lambda: clock[0],
        ):
            app.switch_page("app_pages/admin.py").run()
            self.control.get_schedule.side_effect = expire_during_read
            app.button(key="schedule_state_button").click().run()
        self.assertFalse(app.exception)
        self.assertEqual(app.error[0].value, ACCESS_DENIED)
        self.control.set_schedule_enabled.assert_not_called()
        self.control.update_schedule_time.assert_not_called()
        self.control.run_now.assert_not_called()

    def test_expiration_after_task_submission_blocks_the_following_status_request(self):
        clock = [1000.0]
        app = self.app(logged_in=True)
        app.user["exp"] = 2000

        def start_task_then_expire():
            clock[0] = 2000.0
            return "arn:aws:ecs:mock:task/example"

        self.control.run_now.side_effect = start_task_then_expire
        with patch(
            "ai_editorial_team.presentation.dashboard_auth.time",
            side_effect=lambda: clock[0],
        ):
            app.switch_page("app_pages/admin.py").run()
            app.button(key="run_now_button").click().run()
        self.assertFalse(app.exception)
        self.control.run_now.assert_called_once_with()
        self.control.get_task_status.assert_not_called()
        self.assertEqual(app.error[0].value, ACCESS_DENIED)

    def test_login_callback_rechecks_configuration_before_contacting_provider(self):
        app = self.app().switch_page("app_pages/admin.py").run()
        del app.secrets["admin"]
        app.button(key="admin_login").click().run()
        self.assertFalse(app.exception)
        self.login.assert_not_called()
        self.factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
