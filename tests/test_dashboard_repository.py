import unittest
from datetime import date, datetime, timezone
from decimal import Decimal
from unittest.mock import MagicMock, patch
from uuid import UUID

import psycopg
from psycopg.rows import dict_row

from ai_editorial_team.infrastructure.persistence.postgres_dashboard_repository import (
    DASHBOARD_TIMEZONE,
    PostgresDashboardRepository,
    PostgresDashboardRepositoryConfigurationError,
    PostgresDashboardRepositoryError,
)


RUN_ID = UUID("12345678-1234-5678-1234-567812345678")
STARTED_AT = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
LOGGER = "ai_editorial_team.infrastructure.persistence.postgres_dashboard_repository"
SENSITIVE = "DO_NOT_LOG_this_password_or_hostname"


class PostgresDashboardRepositoryTests(unittest.TestCase):
    def test_missing_database_url_logs_configuration_failure_without_environment_values(
        self,
    ):
        with patch(f"{LOGGER}.load_dotenv", return_value=False), patch.dict(
            "os.environ", {"UNRELATED_SECRET": SENSITIVE}, clear=True
        ), self.assertLogs(LOGGER, level="ERROR") as logs:
            with self.assertRaises(PostgresDashboardRepositoryConfigurationError):
                PostgresDashboardRepository.from_env()

        self.assertIn("DATABASE_URL is missing or empty", logs.output[0])
        self.assertIn("root-level Streamlit secret", logs.output[0])
        self.assertNotIn(SENSITIVE, logs.output[0])

    def test_environment_database_url_works_when_dotenv_file_is_absent(self):
        database_url = f"postgresql://readonly:{SENSITIVE}@example.invalid/postgres"
        with patch(f"{LOGGER}.load_dotenv", return_value=False) as dotenv, patch.dict(
            "os.environ", {"DATABASE_URL": database_url}, clear=True
        ), self.assertNoLogs(LOGGER, level="ERROR"):
            repository = PostgresDashboardRepository.from_env()

        self.assertEqual(repository.database_url, database_url)
        dotenv.assert_called_once_with(".env")

    @patch(f"{LOGGER}.psycopg.connect")
    def test_connection_diagnostics_classify_failure_without_exposing_driver_text(
        self, connect
    ):
        repository = PostgresDashboardRepository(f"postgresql://{SENSITIVE}")
        for message, reason in (
            ("could not translate host name", "dns_resolution_failed"),
            ("Network is unreachable", "network_unreachable"),
            ("Connection refused", "connection_refused"),
            ("connection timeout expired", "connection_timeout"),
            ("password authentication failed", "authentication_failed"),
            ("SSL certificate verify failed", "tls_failure"),
            ("invalid connection option", "invalid_connection_settings"),
            ("unrecognized failure", "database_error"),
        ):
            with self.subTest(reason=reason):
                connect.side_effect = psycopg.OperationalError(
                    f"{message}: {SENSITIVE}"
                )
                with self.assertLogs(LOGGER, level="ERROR") as logs:
                    with self.assertRaises(PostgresDashboardRepositoryError):
                        repository.get_latest_published_run()
                self.assertIn(
                    "operation=latest_published_run stage=connect", logs.output[0]
                )
                self.assertIn(
                    "error_type=OperationalError sqlstate=unavailable", logs.output[0]
                )
                self.assertIn(f"reason={reason}", logs.output[0])
                self._assert_logs_are_safe(logs)

    @patch(f"{LOGGER}.psycopg.connect")
    def test_query_permissions_schema_and_authentication_codes_are_logged_safely(
        self, connect
    ):
        repository = PostgresDashboardRepository(f"postgresql://{SENSITIVE}")
        for error, sqlstate, reason in (
            (psycopg.errors.InsufficientPrivilege, "42501", "insufficient_privilege"),
            (psycopg.errors.UndefinedTable, "42P01", "table_not_found_or_not_visible"),
            (psycopg.errors.UndefinedColumn, "42703", "column_not_found"),
            (psycopg.errors.InvalidPassword, "28P01", "authentication_failed"),
        ):
            with self.subTest(sqlstate=sqlstate):
                connection, cursor = _mock_connection(connect)
                cursor.execute.side_effect = error(SENSITIVE)
                with self.assertLogs(LOGGER, level="ERROR") as logs:
                    with self.assertRaises(PostgresDashboardRepositoryError):
                        repository.get_latest_published_run()
                self.assertIn(
                    "operation=latest_published_run stage=execute", logs.output[0]
                )
                self.assertIn(f"sqlstate={sqlstate} reason={reason}", logs.output[0])
                self.assertNotIn("SELECT", logs.output[0])
                connection.close.assert_called_once_with()
                self._assert_logs_are_safe(logs)

    @patch(f"{LOGGER}.psycopg.connect")
    def test_fetch_failure_logs_stage_without_query_parameters(self, connect):
        connection, cursor = _mock_connection(connect)
        cursor.fetchall.side_effect = psycopg.DataError(SENSITIVE)
        repository = PostgresDashboardRepository(f"postgresql://{SENSITIVE}")
        with self.assertLogs(LOGGER, level="ERROR") as logs:
            with self.assertRaises(PostgresDashboardRepositoryError):
                repository.get_stories(RUN_ID)
        self.assertIn("operation=stories stage=fetch", logs.output[0])
        self.assertNotIn(str(RUN_ID), logs.output[0])
        connection.close.assert_called_once_with()
        self._assert_logs_are_safe(logs)

    @patch(f"{LOGGER}.psycopg.connect")
    def test_malformed_sqlstate_cannot_inject_sensitive_text_into_logs(self, connect):
        class InvalidSqlstateError(psycopg.Error):
            sqlstate = f"{SENSITIVE}\nforged log line"

        connect.side_effect = InvalidSqlstateError(SENSITIVE)
        repository = PostgresDashboardRepository(f"postgresql://{SENSITIVE}")
        with self.assertLogs(LOGGER, level="ERROR") as logs:
            with self.assertRaises(PostgresDashboardRepositoryError):
                repository.get_latest_run()
        self.assertIn("sqlstate=unavailable", logs.output[0])
        self.assertNotIn("forged log line", logs.output[0])
        self._assert_logs_are_safe(logs)

    def _assert_logs_are_safe(self, logs):
        self.assertEqual(len(logs.records), 1)
        self.assertNotIn(SENSITIVE, logs.output[0])
        self.assertNotIn("postgresql://", logs.output[0])
        self.assertIsNone(logs.records[0].exc_info)
        self.assertIsNone(logs.records[0].stack_info)

    @patch(
        "ai_editorial_team.infrastructure.persistence."
        "postgres_dashboard_repository.psycopg.connect"
    )
    def test_latest_published_run_filters_publications_before_limiting(self, connect):
        _, cursor = _mock_connection(connect)
        expected = {"id": RUN_ID, "started_at": STARTED_AT}
        cursor.fetchone.return_value = expected
        repository = PostgresDashboardRepository("postgresql://test")

        self.assertIs(repository.get_latest_published_run(), expected)

        statement = cursor.execute.call_args.args[0]
        self.assertIn("EXISTS", statement)
        self.assertIn("p.run_id = runs.id", statement)
        self.assertIn("p.status = 'published'", statement)
        self.assertIn("LOWER(p.platform) IN ('instagram', 'x')", statement)
        self.assertLess(statement.index("EXISTS"), statement.index("LIMIT 1"))
        self.assertIn("ORDER BY started_at DESC NULLS LAST", statement)

    @patch(
        "ai_editorial_team.infrastructure.persistence."
        "postgres_dashboard_repository.psycopg.connect"
    )
    def test_public_history_filters_publications_and_preserves_date_boundaries(
        self, connect
    ):
        _, cursor = _mock_connection(connect)
        cursor.fetchall.return_value = []
        repository = PostgresDashboardRepository("postgresql://test")

        self.assertEqual(
            repository.get_runs_for_date(date(2026, 11, 1), published_only=True), []
        )

        statement, parameters = cursor.execute.call_args.args
        self.assertIn("p.run_id = runs.id", statement)
        self.assertIn("p.status = 'published'", statement)
        self.assertIn("LOWER(p.platform) IN ('instagram', 'x')", statement)
        self.assertIn("ORDER BY started_at ASC", statement)
        self.assertEqual(
            [value.astimezone(timezone.utc) for value in parameters],
            [
                datetime(2026, 11, 1, 4, tzinfo=timezone.utc),
                datetime(2026, 11, 2, 5, tzinfo=timezone.utc),
            ],
        )

    @patch(
        "ai_editorial_team.infrastructure.persistence."
        "postgres_dashboard_repository.psycopg.connect"
    )
    def test_get_latest_run_orders_by_started_at_desc(self, connect):
        connection, cursor = _mock_connection(connect)
        expected = {
            "id": RUN_ID,
            "started_at": STARTED_AT,
            "finished_at": None,
            "status": "running",
            "duration_seconds": None,
        }
        cursor.fetchone.return_value = expected
        repository = PostgresDashboardRepository("postgresql://test")

        actual = repository.get_latest_run()

        statement = cursor.execute.call_args.args[0]
        self.assertIs(actual, expected)
        self.assertIn("FROM runs", statement)
        self.assertIn("ORDER BY started_at DESC", statement)
        self.assertIn("LIMIT 1", statement)
        self.assertEqual(cursor.execute.call_args.kwargs, {"prepare": False})
        connect.assert_called_once_with(
            "postgresql://test",
            prepare_threshold=None,
            row_factory=dict_row,
        )
        connection.close.assert_called_once_with()

    @patch(
        "ai_editorial_team.infrastructure.persistence."
        "postgres_dashboard_repository.psycopg.connect"
    )
    def test_get_stories_filters_by_run_and_orders_by_rank(self, connect):
        _, cursor = _mock_connection(connect)
        expected = [
            {
                "rank": 1,
                "domain": "Sports",
                "headline": "Headline",
                "summary": "Summary",
                "editorial_reason": "Reason",
                "source_url": "https://example.com/sports",
            }
        ]
        cursor.fetchall.return_value = expected
        repository = PostgresDashboardRepository("postgresql://test")

        actual = repository.get_stories(RUN_ID)

        statement, parameters = cursor.execute.call_args.args
        self.assertIs(actual, expected)
        self.assertIn("FROM stories", statement)
        self.assertIn("editorial_reason, source_url", statement)
        self.assertIn("WHERE run_id = %s", statement)
        self.assertIn("ORDER BY rank ASC", statement)
        self.assertEqual(parameters, (RUN_ID,))

    @patch(
        "ai_editorial_team.infrastructure.persistence."
        "postgres_dashboard_repository.psycopg.connect"
    )
    def test_get_publications_filters_by_run(self, connect):
        _, cursor = _mock_connection(connect)
        expected = [
            {
                "platform": "instagram",
                "status": "published",
                "url": "https://instagram.com/p/example",
                "published_at": STARTED_AT,
            },
            {
                "platform": "x",
                "status": "failed",
                "url": None,
                "published_at": None,
            },
        ]
        cursor.fetchall.return_value = expected
        repository = PostgresDashboardRepository("postgresql://test")

        actual = repository.get_publications(RUN_ID)

        statement, parameters = cursor.execute.call_args.args
        self.assertIs(actual, expected)
        self.assertIn("FROM publications", statement)
        self.assertIn("WHERE run_id = %s", statement)
        self.assertIn("LOWER(platform)", statement)
        self.assertEqual(parameters, (RUN_ID,))

    @patch(
        "ai_editorial_team.infrastructure.persistence."
        "postgres_dashboard_repository.psycopg.connect"
    )
    def test_get_runs_for_date_returns_one_run_with_timezone_safe_boundaries(
        self,
        connect,
    ):
        _, cursor = _mock_connection(connect)
        expected = [{"id": RUN_ID, "started_at": STARTED_AT}]
        cursor.fetchall.return_value = expected
        repository = PostgresDashboardRepository("postgresql://test")

        actual = repository.get_runs_for_date(date(2026, 11, 1))

        statement, parameters = cursor.execute.call_args.args
        start_at, end_at = parameters
        self.assertIs(actual, expected)
        self.assertIn("FROM runs", statement)
        self.assertIn("started_at >= %s", statement)
        self.assertIn("started_at < %s", statement)
        self.assertIn("ORDER BY started_at ASC", statement)
        self.assertNotIn("EXISTS", statement)
        self.assertEqual(start_at.tzinfo, DASHBOARD_TIMEZONE)
        self.assertEqual(end_at.tzinfo, DASHBOARD_TIMEZONE)
        self.assertEqual(
            start_at.astimezone(timezone.utc),
            datetime(2026, 11, 1, 4, tzinfo=timezone.utc),
        )
        self.assertEqual(
            end_at.astimezone(timezone.utc),
            datetime(2026, 11, 2, 5, tzinfo=timezone.utc),
        )

    @patch(
        "ai_editorial_team.infrastructure.persistence."
        "postgres_dashboard_repository.psycopg.connect"
    )
    def test_get_runs_for_date_returns_multiple_runs_in_chronological_order(
        self,
        connect,
    ):
        _, cursor = _mock_connection(connect)
        expected = [
            {"id": RUN_ID, "started_at": STARTED_AT},
            {
                "id": UUID("87654321-4321-8765-4321-876543218765"),
                "started_at": STARTED_AT.replace(hour=18),
            },
        ]
        cursor.fetchall.return_value = expected
        repository = PostgresDashboardRepository("postgresql://test")

        actual = repository.get_runs_for_date(date(2026, 11, 10))

        statement = cursor.execute.call_args.args[0]
        self.assertIs(actual, expected)
        self.assertIn("ORDER BY started_at ASC", statement)

    @patch(
        "ai_editorial_team.infrastructure.persistence."
        "postgres_dashboard_repository.psycopg.connect"
    )
    def test_get_runs_for_date_returns_empty_list(self, connect):
        _, cursor = _mock_connection(connect)
        cursor.fetchall.return_value = []
        repository = PostgresDashboardRepository("postgresql://test")

        self.assertEqual(repository.get_runs_for_date(date(2026, 11, 9)), [])

    @patch(
        "ai_editorial_team.infrastructure.persistence."
        "postgres_dashboard_repository.psycopg.connect"
    )
    def test_get_recent_runs_returns_platform_statuses_and_limits_results(
        self,
        connect,
    ):
        _, cursor = _mock_connection(connect)
        expected = [
            {
                "started_at": STARTED_AT,
                "status": "success",
                "duration_seconds": Decimal("12.5"),
                "instagram_status": "published",
                "x_status": "failed",
            }
        ]
        cursor.fetchall.return_value = expected
        repository = PostgresDashboardRepository("postgresql://test")

        actual = repository.get_recent_runs()

        statement, parameters = cursor.execute.call_args.args
        self.assertIs(actual, expected)
        self.assertIn("LEFT JOIN publications", statement)
        self.assertIn("AS instagram_status", statement)
        self.assertIn("AS x_status", statement)
        self.assertIn("ORDER BY r.started_at DESC", statement)
        self.assertIn("LIMIT %s", statement)
        self.assertEqual(parameters, (10,))

    @patch(
        "ai_editorial_team.infrastructure.persistence."
        "postgres_dashboard_repository.psycopg.connect"
    )
    def test_empty_results_are_returned_without_error(self, connect):
        _, cursor = _mock_connection(connect)
        cursor.fetchone.return_value = None
        cursor.fetchall.return_value = []
        repository = PostgresDashboardRepository("postgresql://test")

        self.assertIsNone(repository.get_latest_run())
        self.assertEqual(repository.get_stories(RUN_ID), [])
        self.assertEqual(repository.get_publications(RUN_ID), [])
        self.assertEqual(repository.get_runs_for_date(date(2026, 11, 10)), [])
        self.assertEqual(repository.get_recent_runs(), [])

    @patch(
        "ai_editorial_team.infrastructure.persistence."
        "postgres_dashboard_repository.psycopg.connect"
    )
    def test_database_errors_are_wrapped_without_connection_details(self, connect):
        connect.side_effect = psycopg.OperationalError(
            "connection to secret-user@secret-host failed"
        )
        repository = PostgresDashboardRepository("postgresql://secret")

        with self.assertRaises(PostgresDashboardRepositoryError) as context:
            repository.get_latest_run()

        self.assertEqual(
            str(context.exception),
            "Could not load dashboard data from PostgreSQL.",
        )
        self.assertNotIn("secret", str(context.exception))


def _mock_connection(connect):
    connection = MagicMock()
    cursor = MagicMock()
    connection.cursor.return_value.__enter__.return_value = cursor
    connect.return_value = connection
    return connection, cursor


if __name__ == "__main__":
    unittest.main()
