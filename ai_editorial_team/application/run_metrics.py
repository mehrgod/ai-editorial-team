"""Best-effort metrics with a separate context for every node invocation.

Only this module constructs persisted call metadata. Never pass request payloads
or exception objects to a repository. Missing usage is deliberately not zero.
metrics_complete means the node finalized without recorder failures; returned
usage can still be missing. API outcomes describe SDK calls, not later output
validation or image decoding.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime, timezone
import logging
import re
from threading import Lock
from time import perf_counter
from typing import Any, Callable, Iterator, Protocol
from uuid import UUID, uuid4


logger = logging.getLogger(__name__)


class RunStepRepository(Protocol):
    def insert_step(self, snapshot: dict[str, Any]) -> None:
        ...

    def update_step(self, snapshot: dict[str, Any]) -> None:
        ...


_run: ContextVar["RunMetrics | None"] = ContextVar("run_metrics", default=None)
_step: ContextVar["StepMetrics | None"] = ContextVar("step_metrics", default=None)


def _warn() -> None:
    # Neither driver errors nor tracebacks are safe diagnostic payloads.
    try:
        logger.warning("Run metrics collection failed.")
    except Exception:
        pass


def _safe(action: Callable, step: "StepMetrics | None" = None):
    try:
        return action()
    except Exception:
        if step is not None:
            step.healthy = False
        _warn()
        return None


@contextmanager
def run_metrics(run_id: UUID, repository: RunStepRepository | None) -> Iterator[None]:
    recorder = (
        _safe(lambda: RunMetrics(run_id, repository))
        if repository is not None
        else None
    )
    token = _run.set(recorder)
    try:
        yield
    finally:
        _run.reset(token)


class RunMetrics:
    def __init__(self, run_id: UUID, repository: RunStepRepository) -> None:
        self.run_id = run_id
        self.repository = repository
        self._attempts: dict[str, int] = {}
        self._lock = Lock()

    def new_step(self, name: str) -> "StepMetrics":
        with self._lock:
            attempt = self._attempts.get(name, 0) + 1
            self._attempts[name] = attempt
        return StepMetrics(self, name, attempt)


def record_node(
    name: str, node: Callable, *, publication_key: str | None = None
) -> Callable:
    """Capture the run here, but set the step context inside the graph worker."""
    run = _run.get()
    if run is None:
        return node

    def recorded(state):
        step = _safe(lambda: run.new_step(name))
        token = _step.set(step)
        try:
            if step is not None:
                step.write(insert=True)
            try:
                result = node(state)
            except BaseException as exc:
                if step is not None:
                    category = (
                        "cancelled" if not isinstance(exc, Exception) else "node_failed"
                    )
                    _safe(lambda: step.finish("failed", category), step)
                raise
            if step is not None:

                def finish():
                    failed = (
                        publication_key is not None
                        and result[publication_key].get("status") == "failed"
                    )
                    step.finish(
                        "failed" if failed else "success",
                        "publication_failed" if failed else None,
                    )

                _safe(finish, step)
            return result
        finally:
            _step.reset(token)

    return recorded


class StepMetrics:
    def __init__(self, run: RunMetrics, name: str, attempt: int) -> None:
        self.repository = run.repository
        self.healthy = True
        self.inserted = False
        self.started_timer = perf_counter()
        self.snapshot = {
            "id": uuid4(),
            "run_id": run.run_id,
            "step_name": name,
            "attempt": attempt,
            "started_at": datetime.now(timezone.utc),
            "finished_at": None,
            "duration_seconds": None,
            "status": "running",
            "sanitized_error": None,
            "api_calls": [],
            "metrics_complete": False,
        }

    def write(self, *, insert: bool = False) -> None:
        try:
            self.snapshot["metrics_complete"] = (
                self.healthy and self.snapshot["finished_at"] is not None
            )
            snapshot = deepcopy(self.snapshot)
            if insert:
                self.repository.insert_step(snapshot)
                self.inserted = True
            elif self.inserted:
                self.repository.update_step(snapshot)
        except Exception:
            self.healthy = False
            _warn()
            # An uncertain INSERT is never retried. Subsequent UPDATE failures
            # may recover on the next snapshot, using the same row and call IDs.

    def finish(self, status: str, category: str | None) -> None:
        self.snapshot.update(
            finished_at=datetime.now(timezone.utc),
            duration_seconds=perf_counter() - self.started_timer,
            status=status,
            sanitized_error=category,
        )
        self.write()

    def begin_call(
        self, kind: str, model: str, size: str | None, output_format: str | None
    ) -> dict:
        call = {
            "call_id": str(uuid4()),
            "api_kind": kind,
            "model": _model(model),
            "outcome": "running",
            "usage": None,
        }
        if kind == "image":
            call.update(
                size=_choice(size, ("1024x1024", "1024x1536", "1536x1024", "auto")),
                output_format=_choice(output_format, ("png", "jpeg", "webp")),
                quality=None,
                image_count=None,
            )
        self.snapshot["api_calls"].append(call)
        self.write()
        return call


def _field(value, name):
    return value.get(name) if isinstance(value, dict) else getattr(value, name, None)


def _number(value):
    return value if type(value) is int and value >= 0 else None


def _choice(value, allowed):
    return value if type(value) is str and value in allowed else None


def _model(value):
    return (
        value
        if type(value) is str
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,199}", value)
        else None
    )


def _usage(response, kind):
    usage = _field(response, "usage")
    if usage is None:
        return None
    result = {
        key: _number(_field(usage, key))
        for key in ("input_tokens", "output_tokens", "total_tokens")
    }
    inputs = _field(usage, "input_tokens_details")
    outputs = _field(usage, "output_tokens_details")
    input_keys = (
        ("cached_tokens", "cache_write_tokens")
        if kind == "text"
        else ("text_tokens", "image_tokens")
    )
    output_keys = (
        ("reasoning_tokens",) if kind == "text" else ("text_tokens", "image_tokens")
    )
    result["input_tokens_details"] = {
        key: _number(_field(inputs, key)) for key in input_keys
    }
    result["output_tokens_details"] = {
        key: _number(_field(outputs, key)) for key in output_keys
    }
    return result


@contextmanager
def api_call(
    kind: str, model: str, *, size: str | None = None, output_format: str | None = None
) -> Iterator[Callable]:
    """Register before SDK execution; yield a safe returned-response observer."""
    step = _step.get()
    call = (
        _safe(lambda: step.begin_call(kind, model, size, output_format), step)
        if step
        else None
    )

    def returned(response):
        if call is None:
            return

        def capture():
            call.update(outcome="success", usage=_usage(response, kind))
            actual_model = _model(_field(response, "model"))
            if actual_model is not None:
                call["model"] = actual_model
            if kind == "image":
                call["quality"] = _choice(
                    _field(response, "quality"), ("low", "medium", "high", "auto")
                )
                actual_size = _choice(
                    _field(response, "size"),
                    ("1024x1024", "1024x1536", "1536x1024", "auto"),
                )
                if actual_size is not None:
                    call["size"] = actual_size
                data = _field(response, "data")
                call["image_count"] = len(data) if isinstance(data, list) else None
            step.write()

        _safe(capture, step)

    try:
        yield returned
    except BaseException:
        if call is not None:

            def failed():
                call["outcome"] = "failed"
                step.write()

            _safe(failed, step)
        raise
