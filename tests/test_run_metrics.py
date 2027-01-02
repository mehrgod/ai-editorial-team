from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import json
from threading import Barrier, Lock
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch
from uuid import UUID

import psycopg

from ai_editorial_team.application.run_metrics import api_call, record_node, run_metrics
from ai_editorial_team.application.run_tracking import RunTrackedEditorialWorkflow
from ai_editorial_team.application.workflow import (
    AI_IMAGE_GENERATION_ENABLED,
    AI_NODE,
    FINANCE_NODE,
    IMAGE_GENERATOR_NODE,
    IMAGE_PROMPT_NODE,
    INSTAGRAM_NODE,
    INSTAGRAM_PUBLISHER_NODE,
    SPORTS_NODE,
    X_PUBLISHER_NODE,
    EditorialWorkflow,
)
from ai_editorial_team.domain.models import MISSING_RSS_SUMMARY
from ai_editorial_team.infrastructure.content.openai_instagram_content_agent import (
    InstagramCaptionResponse,
    InstagramContentAgent,
)
from ai_editorial_team.infrastructure.openai.structured_agent import (
    OpenAIStructuredAgentError,
)
from ai_editorial_team.infrastructure.content.openai_story_summary_agent import (
    StorySummaryAgent,
    StorySummaryResponse,
)
from ai_editorial_team.infrastructure.image_generation.openai_image_generator import (
    OpenAIImageGenerationError,
    OpenAIImageGenerator,
)
from ai_editorial_team.infrastructure.persistence.postgres_run_step_repository import (
    PostgresRunStepRepository,
)


RUN_ID = UUID("12345678-1234-5678-1234-567812345678")
LOGGER = "ai_editorial_team.application.run_metrics"
DB_CONNECT = "ai_editorial_team.infrastructure.persistence.postgres_run_step_repository.psycopg.connect"


class MemorySteps:
    def __init__(self):
        self.rows = {}
        self.history = []
        self.lock = Lock()

    def insert_step(self, snapshot):
        with self.lock:
            if snapshot["id"] in self.rows:
                raise AssertionError("Duplicate step insertion")
            self.rows[snapshot["id"]] = deepcopy(snapshot)
            self.history.append(("insert", deepcopy(snapshot)))

    def update_step(self, snapshot):
        with self.lock:
            if snapshot["id"] not in self.rows:
                raise AssertionError("Missing step")
            self.rows[snapshot["id"]] = deepcopy(snapshot)
            self.history.append(("update", deepcopy(snapshot)))

    def named(self, name):
        return next(row for row in self.rows.values() if row["step_name"] == name)


def text_usage(inputs=10, outputs=5, cached=0, reasoning=0):
    return SimpleNamespace(
        input_tokens=inputs,
        output_tokens=outputs,
        total_tokens=inputs + outputs,
        input_tokens_details=SimpleNamespace(
            cached_tokens=cached, cache_write_tokens=0
        ),
        output_tokens_details=SimpleNamespace(reasoning_tokens=reasoning),
    )


def make_workflow():
    stories = [
        {
            "domain": domain,
            "headline": f"{domain} headline",
            "summary": "Summary",
            "reason": "Reason",
        }
        for domain in ("Finance", "Artificial Intelligence", "Sports")
    ]
    agents = [Mock(research=Mock(return_value=story)) for story in stories]
    editor = Mock()
    editor.rank_stories.side_effect = lambda candidates: [
        {"rank": index, "story": story, "editorial_reason": "Reason"}
        for index, story in enumerate(
            sorted(candidates, key=lambda story: story["domain"]), 1
        )
    ]
    template = Mock()
    template.render.side_effect = lambda content: {
        "file_path": f"template-{content['rank']}.png"
    }
    return EditorialWorkflow(
        finance_research_agent=agents[0],
        ai_research_agent=agents[1],
        sports_research_agent=agents[2],
        story_summary_agent=Mock(),
        chief_editor=editor,
        x_content_agent=Mock(
            generate_post=Mock(return_value={"post": "Editorial post"})
        ),
        instagram_content_agent=Mock(
            generate_caption=Mock(return_value={"caption": "Caption"})
        ),
        image_prompt_agent=Mock(),
        image_generator=OpenAIImageGenerator(Mock(), "gpt-image-test"),
        template_image_renderer=template,
        image_storage=Mock(
            store=Mock(
                return_value={
                    "public_url": "https://example.test/image",
                    "object_key": "image",
                }
            )
        ),
        instagram_publisher=Mock(
            publish=Mock(
                return_value={
                    "platform": "Instagram",
                    "publication_id": "ig",
                    "publication_url": "https://example.test/ig",
                }
            )
        ),
        x_publisher=Mock(
            publish=Mock(
                return_value={
                    "platform": "X",
                    "publication_id": "x",
                    "publication_url": "https://example.test/x",
                }
            )
        ),
    )


class RunMetricsTests(unittest.TestCase):
    def setUp(self):
        self.steps = MemorySteps()
        self.required = Mock()
        self.workflow = make_workflow()

    def track(self, workflow=None, steps=None):
        return RunTrackedEditorialWorkflow(
            workflow=workflow or self.workflow,
            run_repository=self.required,
            step_repository=self.steps if steps is None else steps,
            uuid_factory=lambda: RUN_ID,
        ).run()

    def test_all_nodes_share_existing_run_id_and_template_path_has_no_ai_calls(self):
        self.assertFalse(AI_IMAGE_GENERATION_ENABLED)
        result = self.track()

        self.assertEqual(len(self.steps.rows), 11)
        for row in self.steps.rows.values():
            self.assertEqual(row["run_id"], RUN_ID)
            self.assertEqual(row["attempt"], 1)
            self.assertEqual(row["status"], "success")
            self.assertTrue(row["metrics_complete"])
            self.assertIsNone(row["sanitized_error"])
            self.assertEqual(row["started_at"].tzinfo, timezone.utc)
            self.assertGreaterEqual(row["finished_at"], row["started_at"])
            self.assertGreaterEqual(row["duration_seconds"], 0)
            self.assertEqual(row["api_calls"], [])
        self.required.create_run.assert_called_once()
        self.assertEqual(self.required.create_run.call_args.args[0], RUN_ID)
        self.assertEqual(self.required.finish_run.call_args.args[2], "success")
        self.assertEqual(len(result["instagram_story_contents"]), 3)
        self.workflow.template_image_renderer.render.assert_called()
        self.assertEqual(self.workflow.template_image_renderer.render.call_count, 3)
        self.workflow.image_generator.client.images.generate.assert_not_called()
        self.workflow.image_prompt_agent.generate_image_prompt.assert_not_called()
        self.assertEqual(self.steps.named(IMAGE_GENERATOR_NODE)["api_calls"], [])
        self.assertEqual(self.steps.named(IMAGE_PROMPT_NODE)["api_calls"], [])

    def test_concurrent_research_uses_separate_contexts_on_shared_agent_and_client(
        self,
    ):
        barrier = Barrier(3)
        client = Mock()
        tokens = {"Finance": 11, "Artificial Intelligence": 22, "Sports": 33}

        def parse(**kwargs):
            # All three calls must be registered before any returns.
            barrier.wait(timeout=5)
            domain = next(
                domain for domain in tokens if f"{domain} headline" in kwargs["input"]
            )
            return SimpleNamespace(
                output_parsed=StorySummaryResponse(summary="Summary"),
                usage=text_usage(tokens[domain]),
            )

        client.responses.parse.side_effect = parse
        for agent in (
            self.workflow.finance_research_agent,
            self.workflow.ai_research_agent,
            self.workflow.sports_research_agent,
        ):
            agent.research.return_value["summary"] = MISSING_RSS_SUMMARY
        workflow = replace(
            self.workflow, story_summary_agent=StorySummaryAgent(client, "gpt-test")
        )
        self.track(workflow)

        rows = [self.steps.named(name) for name in (FINANCE_NODE, AI_NODE, SPORTS_NODE)]
        self.assertEqual(
            [row["api_calls"][0]["usage"]["input_tokens"] for row in rows], [11, 22, 33]
        )
        self.assertTrue(all(len(row["api_calls"]) == 1 for row in rows))
        self.assertEqual(len({row["api_calls"][0]["call_id"] for row in rows}), 3)
        self.assertLess(
            max(row["started_at"] for row in rows),
            min(row["finished_at"] for row in rows),
        )
        self.assertEqual(client.responses.parse.call_count, 3)

    def test_later_caption_failure_preserves_usage_before_output_validation(self):
        client = Mock()
        client.responses.parse.side_effect = [
            SimpleNamespace(
                output_parsed=InstagramCaptionResponse(caption="First"),
                usage=text_usage(10, 4),
            ),
            SimpleNamespace(output_parsed=None, usage=text_usage(20, 8)),
        ]
        workflow = replace(
            self.workflow,
            instagram_content_agent=InstagramContentAgent(client, "gpt-test"),
        )
        with self.assertRaises(OpenAIStructuredAgentError):
            self.track(workflow)

        row = self.steps.named(INSTAGRAM_NODE)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["sanitized_error"], "node_failed")
        self.assertTrue(row["metrics_complete"])
        self.assertEqual(
            [call["usage"]["input_tokens"] for call in row["api_calls"]], [10, 20]
        )
        self.assertEqual(
            [call["outcome"] for call in row["api_calls"]], ["success", "success"]
        )
        self.assertTrue(
            any(
                snapshot["status"] == "running"
                and len(snapshot["api_calls"]) == 2
                and snapshot["api_calls"][1]["usage"] is not None
                for _, snapshot in self.steps.history
            )
        )
        self.assertEqual(self.required.finish_run.call_args.args[2], "failed")
        workflow.instagram_publisher.publish.assert_not_called()
        workflow.x_publisher.publish.assert_not_called()

    def test_missing_usage_and_reported_zero_are_distinct_and_allowlisted(self):
        def node(state):
            for usage in (None, text_usage(0, 0), SimpleNamespace(input_tokens=4)):
                with api_call("text", "gpt-test") as returned:
                    returned(
                        SimpleNamespace(
                            usage=usage,
                            model="gpt-test-snapshot",
                            secret="DO-NOT-STORE",
                        )
                    )
            return state

        with run_metrics(RUN_ID, self.steps):
            record_node("usage", node)({})
        calls = self.steps.named("usage")["api_calls"]
        self.assertIsNone(calls[0]["usage"])
        self.assertEqual(calls[1]["usage"]["input_tokens"], 0)
        self.assertEqual(calls[1]["usage"]["input_tokens_details"]["cached_tokens"], 0)
        self.assertEqual(
            calls[1]["usage"]["output_tokens_details"]["reasoning_tokens"], 0
        )
        self.assertIsNone(calls[2]["usage"]["output_tokens"])
        self.assertIsNone(calls[2]["usage"]["input_tokens_details"]["cached_tokens"])
        self.assertEqual(
            set(calls[0]), {"call_id", "api_kind", "model", "outcome", "usage"}
        )
        self.assertNotIn("DO-NOT-STORE", json.dumps(self.steps.history, default=str))

    def test_repeated_snapshots_do_not_append_or_add_cached_and_reasoning_tokens(self):
        response = SimpleNamespace(usage=text_usage(100, 20, cached=30, reasoning=10))

        def node(state):
            with api_call("text", "gpt-test") as returned:
                returned(response)
                returned(response)  # Repeated observation replaces the same entry.
            return state

        with run_metrics(RUN_ID, self.steps):
            record_node("repeat", node)({})
        row = self.steps.named("repeat")
        self.assertEqual(len(row["api_calls"]), 1)
        self.assertEqual(row["api_calls"][0]["usage"]["total_tokens"], 120)
        self.assertEqual(
            len(self.steps.history), 5
        )  # insert, attempted call, two returns, exit
        self.assertEqual(self.steps.history[0][1]["api_calls"], [])
        self.assertIsNone(self.steps.history[1][1]["api_calls"][0]["usage"])
        self.assertEqual(len({snapshot["id"] for _, snapshot in self.steps.history}), 1)

    def test_returned_publisher_failure_does_not_fail_run_or_retry_publishing(self):
        self.workflow.instagram_publisher.publish.return_value = {
            "platform": "Instagram",
            "status": "failed",
            "publication_id": "",
            "publication_url": "",
            "error": "PRIVATE-PUBLISHER-ERROR",
        }
        result = self.track()

        row = self.steps.named(INSTAGRAM_PUBLISHER_NODE)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["sanitized_error"], "publication_failed")
        self.assertEqual(
            result["instagram_publication"]["error"], "PRIVATE-PUBLISHER-ERROR"
        )
        self.assertEqual(self.steps.named(X_PUBLISHER_NODE)["status"], "success")
        self.assertEqual(self.required.finish_run.call_args.args[2], "success")
        self.workflow.instagram_publisher.publish.assert_called_once()
        self.workflow.x_publisher.publish.assert_called_once()
        self.assertNotIn(
            "PRIVATE-PUBLISHER-ERROR", json.dumps(self.steps.history, default=str)
        )

    def test_attempts_have_distinct_rows_and_context_is_reset_on_failure(self):
        error = RuntimeError("PRIVATE-ERROR")
        attempts = Mock(side_effect=[error, {"ok": True}])
        with run_metrics(RUN_ID, self.steps):
            recorded = record_node("retried", attempts)
            with self.assertRaises(RuntimeError) as caught:
                recorded({})
            self.assertIs(caught.exception, error)
            self.assertEqual(recorded({}), {"ok": True})
            # Outside the worker wrapper there must be no active step.
            with api_call("text", "outside-worker") as returned:
                returned(SimpleNamespace(usage=text_usage()))
        with api_call("text", "outside-run") as returned:
            returned(SimpleNamespace(usage=text_usage()))
        rows = list(self.steps.rows.values())
        self.assertEqual([row["attempt"] for row in rows], [1, 2])
        self.assertEqual([row["status"] for row in rows], ["failed", "success"])
        self.assertTrue(all(row["api_calls"] == [] for row in rows))
        self.assertNotIn("PRIVATE-ERROR", json.dumps(self.steps.history, default=str))

    def test_sdk_exception_is_registered_before_invocation_and_usage_stays_unknown(
        self,
    ):
        error = RuntimeError("PRIVATE-SDK-ERROR")
        client = Mock()

        def parse(**kwargs):
            call = self.steps.named("sdk")["api_calls"][0]
            self.assertEqual(call["outcome"], "running")
            self.assertIsNone(call["usage"])
            raise error

        client.responses.parse.side_effect = parse
        agent = InstagramContentAgent(client, "gpt-test")
        with run_metrics(RUN_ID, self.steps), self.assertRaises(RuntimeError) as caught:
            record_node(
                "sdk",
                lambda state: agent.generate_caption(
                    {
                        "headline": "secret",
                        "summary": "secret",
                        "domain": "Finance",
                        "reason": "secret",
                    }
                ),
            )({})
        self.assertIs(caught.exception, error)
        call = self.steps.named("sdk")["api_calls"][0]
        self.assertEqual(call["outcome"], "failed")
        self.assertIsNone(call["usage"])
        client.responses.parse.assert_called_once()
        self.assertNotIn(
            "PRIVATE-SDK-ERROR", json.dumps(self.steps.history, default=str)
        )

    def test_image_usage_survives_decoding_failure_without_storing_image_data(self):
        client = Mock()
        client.images.generate.return_value = SimpleNamespace(
            data=[SimpleNamespace(b64_json="a")],
            quality="high",
            size="1024x1024",
            usage=SimpleNamespace(
                input_tokens=4,
                output_tokens=8,
                total_tokens=12,
                input_tokens_details=SimpleNamespace(text_tokens=4, image_tokens=0),
                output_tokens_details=None,
            ),
        )
        generator = OpenAIImageGenerator(client, "gpt-image-test")
        with run_metrics(RUN_ID, self.steps), self.assertRaises(
            OpenAIImageGenerationError
        ):
            record_node(
                "image", lambda state: generator.generate("PRIVATE-IMAGE-PROMPT")
            )({})
        row = self.steps.named("image")
        call = row["api_calls"][0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(call["outcome"], "success")
        self.assertEqual(call["api_kind"], "image")
        self.assertEqual(
            call["usage"]["input_tokens_details"], {"text_tokens": 4, "image_tokens": 0}
        )
        self.assertIsNone(call["usage"]["output_tokens_details"]["image_tokens"])
        self.assertEqual(
            (call["size"], call["quality"], call["image_count"]),
            ("1024x1024", "high", 1),
        )
        serialized = json.dumps(self.steps.history, default=str)
        self.assertNotIn("PRIVATE-IMAGE-PROMPT", serialized)
        self.assertNotIn("b64_json", serialized)
        client.images.generate.assert_called_once()

    def test_collection_failure_cannot_break_successful_api_or_node(self):
        class BadUsage:
            @property
            def input_tokens(self):
                raise RuntimeError("PRIVATE-COLLECTOR-ERROR")

        def node(state):
            with api_call("text", "gpt-test") as returned:
                returned(SimpleNamespace(usage=BadUsage()))
            return "ok"

        with run_metrics(RUN_ID, self.steps), self.assertLogs(
            LOGGER, level="WARNING"
        ) as logs:
            self.assertEqual(record_node("capture", node)({}), "ok")
        row = self.steps.named("capture")
        self.assertEqual(row["status"], "success")
        self.assertFalse(row["metrics_complete"])
        self.assertNotIn("PRIVATE-COLLECTOR-ERROR", str(logs.output))

    def test_node_setup_failure_falls_back_without_changing_result(self):
        with run_metrics(RUN_ID, self.steps), patch(
            f"{LOGGER}.RunMetrics.new_step", side_effect=RuntimeError("secret")
        ), self.assertLogs(LOGGER):
            self.assertEqual(record_node("setup", lambda state: "ok")({}), "ok")
        self.assertEqual(self.steps.rows, {})

    @patch(DB_CONNECT, side_effect=psycopg.OperationalError("PRIVATE-DATABASE-URL"))
    def test_metrics_database_failure_cannot_change_success_or_retry_publishers(
        self, connect
    ):
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            result = self.track(steps=PostgresRunStepRepository("postgresql://fixture"))
        self.assertEqual(result["x_content"], {"post": "Editorial post"})
        self.assertEqual(self.required.finish_run.call_args.args[2], "success")
        self.workflow.instagram_publisher.publish.assert_called_once()
        self.workflow.x_publisher.publish.assert_called_once()
        self.assertEqual(connect.call_count, 11)  # No retry of an uncertain INSERT.
        self.assertNotIn("PRIVATE-DATABASE-URL", str(logs.output))

    def test_update_failure_does_not_mask_original_exception_and_flags_incomplete(self):
        original = RuntimeError("PRIVATE-BUSINESS-ERROR")
        original_update = self.steps.update_step
        update = Mock(side_effect=[psycopg.OperationalError("PRIVATE-DB-ERROR"), None])

        def update_step(snapshot):
            update(snapshot)
            original_update(snapshot)

        self.steps.update_step = update_step

        def node(state):
            with api_call("text", "gpt-test"):
                raise original

        # First update fails at registration; later snapshots still target the
        # same row and can report the loss of metrics completeness.
        update.side_effect = [psycopg.OperationalError("PRIVATE-DB-ERROR"), None, None]
        with run_metrics(RUN_ID, self.steps), self.assertLogs(
            LOGGER
        ) as logs, self.assertRaises(RuntimeError) as caught:
            record_node("failure", node)({})
        self.assertIs(caught.exception, original)
        row = self.steps.named("failure")
        self.assertEqual(row["status"], "failed")
        self.assertFalse(row["metrics_complete"])
        self.assertEqual(len(row["api_calls"]), 1)
        self.assertNotIn("PRIVATE-", str(logs.output))

    def test_duration_uses_monotonic_clock(self):
        with run_metrics(RUN_ID, self.steps), patch(
            f"{LOGGER}.perf_counter", side_effect=[100.0, 102.5]
        ):
            record_node("timed", lambda state: state)({})
        self.assertEqual(self.steps.named("timed")["duration_seconds"], 2.5)

    def test_simultaneous_runs_do_not_share_steps_or_attempt_counters(self):
        barrier = Barrier(2)
        other_id = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")

        def execute(run_id):
            def node(state):
                with api_call("text", "gpt-test") as returned:
                    barrier.wait(timeout=5)
                    returned(SimpleNamespace(usage=text_usage()))
                return state

            with run_metrics(run_id, self.steps):
                record_node("same-node", node)({})

        with ThreadPoolExecutor(max_workers=2) as executor:
            list(executor.map(execute, (RUN_ID, other_id)))
        rows = list(self.steps.rows.values())
        self.assertEqual({row["run_id"] for row in rows}, {RUN_ID, other_id})
        self.assertTrue(all(row["attempt"] == 1 for row in rows))
        self.assertTrue(all(len(row["api_calls"]) == 1 for row in rows))

    def test_final_metrics_update_failure_never_masks_business_exception(self):
        steps = Mock()
        steps.update_step.side_effect = psycopg.OperationalError("PRIVATE-DB-ERROR")
        original = RuntimeError("PRIVATE-BUSINESS-ERROR")
        with run_metrics(RUN_ID, steps), self.assertLogs(
            LOGGER
        ) as logs, self.assertRaises(RuntimeError) as caught:
            record_node("exit", Mock(side_effect=original))({})
        self.assertIs(caught.exception, original)
        steps.insert_step.assert_called_once()
        steps.update_step.assert_called_once()
        self.assertEqual(steps.update_step.call_args.args[0]["status"], "failed")
        self.assertNotIn("PRIVATE-", str(logs.output))


class PostgresRunStepRepositoryTests(unittest.TestCase):
    def setUp(self):
        self.repository = PostgresRunStepRepository("postgresql://fixture")
        self.snapshot = {
            "id": RUN_ID,
            "run_id": RUN_ID,
            "step_name": "Node",
            "attempt": 1,
            "started_at": datetime.now(timezone.utc),
            "finished_at": None,
            "duration_seconds": None,
            "status": "running",
            "sanitized_error": None,
            "api_calls": [],
            "metrics_complete": False,
        }

    @patch(DB_CONNECT)
    def test_parameterized_snapshots_use_separate_bounded_transactions(self, connect):
        connections = [MagicMock(), MagicMock(), MagicMock()]
        for connection in connections:
            connection.__enter__.return_value.cursor.return_value.__enter__.return_value.rowcount = (
                1
            )
        connect.side_effect = connections
        self.repository.insert_step(self.snapshot)
        self.snapshot.update(
            status="success",
            finished_at=datetime.now(timezone.utc),
            duration_seconds=0.5,
            api_calls=[{"call_id": "same-call", "usage": None}],
            metrics_complete=True,
        )
        self.repository.update_step(self.snapshot)
        self.repository.update_step(self.snapshot)

        self.assertEqual(connect.call_count, 3)
        for call in connect.call_args_list:
            self.assertEqual(call.args, ("postgresql://fixture",))
            self.assertEqual(
                call.kwargs,
                {
                    "prepare_threshold": None,
                    "connect_timeout": 2,
                    "options": "-c statement_timeout=2000 -c lock_timeout=1000",
                },
            )
        executions = [
            connection.__enter__.return_value.cursor.return_value.__enter__.return_value.execute.call_args
            for connection in connections
        ]
        self.assertIn("INSERT INTO public.run_steps", executions[0].args[0])
        self.assertEqual(executions[0].args[1][0], RUN_ID)
        for execution in executions[1:]:
            sql, parameters = execution.args
            self.assertIn("UPDATE public.run_steps", sql)
            self.assertIn("api_calls = %s", sql)
            self.assertIn("WHERE id = %s", sql)
            self.assertNotIn("||", sql)
            self.assertEqual(parameters[-1], RUN_ID)
            self.assertEqual(
                parameters[4].obj, [{"call_id": "same-call", "usage": None}]
            )
            self.assertEqual(execution.kwargs, {"prepare": False})
        for connection in connections:
            connection.__exit__.assert_called_once_with(None, None, None)

    @patch(DB_CONNECT)
    def test_commit_failure_is_isolated_by_recorder(self, connect):
        connection = connect.return_value
        connection.__enter__.return_value.cursor.return_value.__enter__.return_value.rowcount = (
            1
        )
        connection.__exit__.side_effect = psycopg.OperationalError(
            "PRIVATE-COMMIT-ERROR"
        )
        with run_metrics(RUN_ID, self.repository), self.assertLogs(LOGGER) as logs:
            self.assertEqual(record_node("commit", lambda state: "ok")({}), "ok")
        self.assertNotIn("PRIVATE-COMMIT-ERROR", str(logs.output))

    @patch(DB_CONNECT)
    def test_silently_hidden_update_is_a_metrics_failure(self, connect):
        connection = connect.return_value
        connection.__enter__.return_value.cursor.return_value.__enter__.return_value.rowcount = (
            0
        )
        with self.assertRaises(RuntimeError):
            self.repository.update_step(self.snapshot)
        self.assertIs(connection.__exit__.call_args.args[0], RuntimeError)


if __name__ == "__main__":
    unittest.main()
