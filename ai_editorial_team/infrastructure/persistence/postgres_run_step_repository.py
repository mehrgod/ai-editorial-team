"""Metrics-only PostgreSQL transactions; no required persistence is shared."""

from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg.types.json import Jsonb


@dataclass(frozen=True)
class PostgresRunStepRepository:
    database_url: str

    def insert_step(self, snapshot: dict[str, Any]) -> None:
        self._execute(
            """
            INSERT INTO public.run_steps (
                id, run_id, step_name, attempt, started_at, finished_at,
                duration_seconds, status, sanitized_error, api_calls, metrics_complete
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                snapshot["id"],
                snapshot["run_id"],
                snapshot["step_name"],
                snapshot["attempt"],
                snapshot["started_at"],
                snapshot["finished_at"],
                snapshot["duration_seconds"],
                snapshot["status"],
                snapshot["sanitized_error"],
                Jsonb(snapshot["api_calls"]),
                snapshot["metrics_complete"],
            ),
        )

    def update_step(self, snapshot: dict[str, Any]) -> None:
        self._execute(
            """
            UPDATE public.run_steps
            SET finished_at = %s, duration_seconds = %s, status = %s,
                sanitized_error = %s, api_calls = %s, metrics_complete = %s
            WHERE id = %s
            """,
            (
                snapshot["finished_at"],
                snapshot["duration_seconds"],
                snapshot["status"],
                snapshot["sanitized_error"],
                Jsonb(snapshot["api_calls"]),
                snapshot["metrics_complete"],
                snapshot["id"],
            ),
        )

    def _execute(self, statement: str, parameters: tuple) -> None:
        # Startup options bound lock waits, statements, and COMMIT. No metric
        # connection, transaction, or retry is shared with required run writes.
        with psycopg.connect(
            self.database_url,
            prepare_threshold=None,
            connect_timeout=2,
            options="-c statement_timeout=2000 -c lock_timeout=1000",
        ) as connection:
            with connection.cursor() as cursor:
                cursor.execute(statement, parameters, prepare=False)
                if cursor.rowcount != 1:
                    # RLS can silently hide an UPDATE target. Do not report a
                    # successful metrics write when no row was persisted.
                    raise RuntimeError("Metrics write did not affect one row.")
