"""Structured failures, bounded retry with backoff, legal transitions, and
"a failed run cannot later report success"."""

from __future__ import annotations

import io
import json
import urllib.error
from datetime import datetime, timedelta, timezone
from email.message import Message
from pathlib import Path
from typing import Any

import pytest
import yaml

from jigga.commands.init import init_runtime
from jigga.core.io import read_json, write_yaml
from jigga.runtime import failures, state_machine
from jigga.runtime import workflow_engine as engine
from jigga.runtime.model_router import (
    ModelCallResult,
    ModelProviderError,
    ModelTransportError,
    RateLimitError,
    error_from_result,
)
from jigga.runtime.workflow import run_workflow

AGENT = "daily_briefing_agent"
T0 = datetime(2026, 12, 21, 22, 5, 27, tzinfo=timezone.utc)


def _events(paths) -> list[dict[str, Any]]:
    path = paths.logs / "events.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []


# --- classification ---------------------------------------------------------


@pytest.mark.parametrize("exc,code,retryable", [
    (RateLimitError("429", status=429), failures.RATE_LIMITED, True),
    (ModelTransportError("reset"), failures.NETWORK_TRANSIENT, True),
    (ModelProviderError("HTTP 503", status=503), failures.PROVIDER_UNAVAILABLE, True),
    (ModelProviderError("HTTP 400 model_not_found", status=400), failures.PROVIDER_ERROR, False),
    (urllib.error.URLError("Temporary failure in name resolution"), failures.NETWORK_TRANSIENT, True),
    (ConnectionResetError(104, "Connection reset by peer"), failures.NETWORK_TRANSIENT, True),
    (PermissionError("Action 'x' is not granted to agent 'a'."), failures.CAPABILITY_MISSING, False),
    (ValueError("boom"), failures.INTERNAL_ERROR, False),
])
def test_classify(exc: BaseException, code: str, retryable: bool) -> None:
    assert failures.classify(exc) == (code, retryable)


def test_model_not_found_is_not_called_a_rate_limit() -> None:
    """The live chat reply said "often a temporary rate limit" for a permanent
    HTTP 400 model_not_found."""
    failure = failures.build_failure(category="provider", status=400, component="agent.model",
                                     error_text="HTTP 400: model_not_found")
    assert failure.code == failures.PROVIDER_ERROR and not failure.retryable
    assert "rate" not in failure.message.lower()


# --- backoff -----------------------------------------------------------------


def test_backoff_is_exponential_jittered_and_capped() -> None:
    policy = failures.RetryPolicy(max_attempts=10, base_seconds=5, cap_seconds=60)
    lows = [failures.backoff_delay(n, policy=policy, rand=lambda: 0.0) for n in range(1, 6)]
    highs = [failures.backoff_delay(n, policy=policy, rand=lambda: 1.0) for n in range(1, 6)]
    assert highs == [5, 10, 20, 40, 60]                    # doubling, then the cap
    assert lows == [2.5, 5, 10, 20, 30]                    # jitter floor is half the window
    assert failures.backoff_delay(3, policy=policy, rand=lambda: 0.5) == 15


def test_retry_after_is_a_floor_even_past_the_cap() -> None:
    policy = failures.RetryPolicy(base_seconds=1, cap_seconds=10)
    assert failures.backoff_delay(1, policy=policy, retry_after=42, rand=lambda: 1.0) == 42
    assert failures.backoff_delay(4, policy=policy, retry_after=0.5, rand=lambda: 1.0) == 8


def test_retry_policy_reads_config_and_ignores_garbage(tmp_path: Path) -> None:
    paths = init_runtime(tmp_path)
    write_yaml(paths.home / "config.yaml", {"retry": {"max_attempts": 2, "base_seconds": "x"}})
    policy = failures.retry_policy(paths.home)
    assert policy.max_attempts == 2 and policy.base_seconds == failures.DEFAULT_BASE_SECONDS


def test_build_failure_schedules_then_exhausts() -> None:
    policy = failures.RetryPolicy(max_attempts=3, base_seconds=10, cap_seconds=100)
    first = failures.build_failure(RateLimitError("429", status=429, retry_after=30), component="c",
                                   attempt=1, policy=policy, rand=lambda: 0.0, now=T0)
    assert first.next_retry_at == (T0 + timedelta(seconds=30)).isoformat()
    assert first.retry_after_seconds == 30 and first.max_attempts == 3
    last = failures.build_failure(RateLimitError("429", status=429), component="c", attempt=3,
                                  policy=policy, now=T0)
    assert last.code == failures.RETRIES_EXHAUSTED and last.next_retry_at is None
    assert last.next_action


# --- redaction ----------------------------------------------------------------


def test_failure_detail_and_user_message_never_carry_secrets() -> None:
    secret = "sk-live-ABCDEFGHIJKLMNOPQRSTUVWX"
    bot = "123456789:AAEhBP0av28QWE7l4Tk0Q4nXhJ3h8ExampleTok"
    failure = failures.build_failure(
        ModelProviderError(f"HTTP 400 for key {secret} via bot {bot} Authorization: Bearer abcdefghijklmnopqrstu",
                           status=400),
        component="agent.model")
    blob = json.dumps(failure.to_dict()) + failure.user_message()
    assert secret not in blob and bot not in blob and "abcdefghijklmnopqrstu" not in blob
    assert secret not in failure.message


def test_user_message_carries_the_correlation_id() -> None:
    failure = failures.StructuredFailure(code="rate_limited", message="m.", retryable=True, component="c",
                                         trace_id="trace_abc", attempt=1, max_attempts=4,
                                         next_retry_at=T0.isoformat())
    text = failure.user_message()
    assert "trace_abc" in text and "[rate_limited]" in text and "attempt 2 of 4" in text


# --- the lifecycle tables -------------------------------------------------------


def test_failed_never_becomes_done_or_completed() -> None:
    assert not state_machine.is_legal("node", "failed", "done")
    assert not state_machine.is_legal("run", "failed", "completed")
    assert not state_machine.is_legal("task", "failed", "completed")
    with pytest.raises(state_machine.IllegalTransition):
        state_machine.check("run", "completed", "running")


def test_legal_paths_stay_open() -> None:
    assert state_machine.is_legal("node", "running", "retry_wait")
    assert state_machine.is_legal("node", "retry_wait", "pending")
    assert state_machine.is_legal("run", "blocked", "running")          # resume
    assert state_machine.is_legal("task", "failed", "pending")          # deliberate retry
    assert state_machine.is_legal("task", "completed", "pending")       # explicit reopen
    assert state_machine.is_legal("task", "weird_legacy", "completed")  # unknown state: don't brick


def test_task_store_refuses_failed_to_completed(tmp_path: Path) -> None:
    from jigga.runtime.tasks import create_task, set_task_state

    paths = init_runtime(tmp_path)
    task = create_task(paths.tasks, title="t")
    set_task_state(paths.tasks, task.id, "failed")
    with pytest.raises(state_machine.IllegalTransition):
        set_task_state(paths.tasks, task.id, "completed")


# --- model router: 429 is a rate limit, with its Retry-After ---------------------


def _http_error(code: int, headers: dict[str, str] | None = None) -> urllib.error.HTTPError:
    msg = Message()
    for key, value in (headers or {}).items():
        msg[key] = value
    return urllib.error.HTTPError("https://x/v1/chat/completions", code, "err", msg,
                                  io.BytesIO(b'{"error": "rate limited"}'))


def _openai_home(tmp_path: Path, monkeypatch):
    paths = init_runtime(tmp_path)
    write_yaml(paths.home / "config.yaml", {"models": {
        "providers": {"p": {"kind": "openai_compatible", "base_url": "https://p.example/v1",
                            "api_key_env": "P_KEY", "default_model": "m"}},
        "profiles": {"default": {"primary": "p", "fallback": []}}}})
    monkeypatch.setenv("P_KEY", "sk-test-not-real-000000000000")
    return paths


def _request():
    from jigga.runtime.model_router import ModelCallItem, ModelCallRequest

    return ModelCallRequest(agent_id="a", role="r", task={"id": "t"},
                            items=[ModelCallItem(role="user", content="hi")])


def test_openai_compatible_429_is_typed_with_retry_after(tmp_path: Path, monkeypatch) -> None:
    from jigga.runtime import model_router

    paths = _openai_home(tmp_path, monkeypatch)

    def _raise(*_a, **_k):
        raise _http_error(429, {"Retry-After": "17"})

    monkeypatch.setattr(model_router.urllib.request, "urlopen", _raise)
    result = model_router.call_model(paths.home, paths.logs, _request())
    assert result.status == "error"
    assert result.error_category == "rate_limit"
    assert result.error_status == 429 and result.retry_after_seconds == 17
    rate_events = [e for e in _events(paths) if e["type"] == "model.rate_limited"]
    assert rate_events and rate_events[0]["details"]["retry_after_seconds"] == 17


def test_network_failure_is_typed_transient(tmp_path: Path, monkeypatch) -> None:
    from jigga.runtime import model_router

    paths = _openai_home(tmp_path, monkeypatch)

    def _raise(*_a, **_k):
        raise urllib.error.URLError(ConnectionResetError(104, "Connection reset by peer"))

    monkeypatch.setattr(model_router.urllib.request, "urlopen", _raise)
    result = model_router.call_model(paths.home, paths.logs, _request())
    assert result.error_category == "network"
    assert failures.classify(error_from_result(result, context="x")) == (failures.NETWORK_TRANSIENT, True)


def test_open_circuit_breaker_is_still_reported_as_a_rate_limit(tmp_path: Path, monkeypatch) -> None:
    from jigga.runtime import model_router, model_throttle

    paths = _openai_home(tmp_path, monkeypatch)
    model_throttle.note_rate_limited(paths.home, "p", now=__import__("time").time(), threshold=1, cooldown=90)
    result = model_router.call_model(paths.home, paths.logs, _request())
    assert result.error_category == "rate_limit"
    assert 0 < result.retry_after_seconds <= 90


def test_error_from_result_keeps_category_and_retry_after() -> None:
    result = ModelCallResult(status="error", provider="p", model="m", content="", dry_run=False,
                             error="429", error_category="rate_limit", error_status=429,
                             retry_after_seconds=9)
    exc = error_from_result(result, context="step x failed")
    assert isinstance(exc, RateLimitError) and exc.retry_after == 9 and exc.provider == "p"


# --- engine: a 429 retries, persists each attempt, then blocks -------------------


@pytest.fixture
def rate_limited_llm(tmp_path: Path, monkeypatch, grant):
    """An llm workflow whose model always answers 429 (Retry-After 7s)."""
    paths = init_runtime(tmp_path, examples=True)
    grant(paths, AGENT, "draft_with_model")
    (paths.workflows / "think.yaml").write_text(yaml.safe_dump({
        "id": "think", "name": "think", "status": "active",
        "nodes": [{"id": "draft", "type": "llm", "agent": AGENT, "input": {"prompt": "hi"}},
                  {"id": "save", "type": "writeback",
                   "input": {"value": "${draft}", "path": "workspaces/demo/out.md"}}],
        "edges": [{"from": "draft", "to": "save"}],
    }), encoding="utf-8")
    calls = {"n": 0}

    def _model(_home, _logs, _request):
        calls["n"] += 1
        if calls.get("succeed_from") and calls["n"] >= calls["succeed_from"]:
            return ModelCallResult(status="ok", provider="p", model="m", content="drafted", dry_run=False)
        return ModelCallResult(status="error", provider="p", model="m", content="", dry_run=False,
                               error="p: rate-limited (HTTP 429)", error_category="rate_limit",
                               error_status=429, retry_after_seconds=7)

    monkeypatch.setattr("jigga.runtime.handlers.call_model", _model)
    clock = {"now": T0}
    monkeypatch.setattr(engine, "_utcnow", lambda: clock["now"])
    monkeypatch.setattr(engine, "_rand", lambda: 0.0)
    write_yaml(paths.home / "config.yaml", {
        **(yaml.safe_load((paths.home / "config.yaml").read_text()) or {}),
        "retry": {"max_attempts": 3, "base_seconds": 5, "cap_seconds": 60}})
    return paths, calls, clock


def test_429_schedules_a_durable_retry_honoring_retry_after(rate_limited_llm) -> None:
    paths, calls, _clock = rate_limited_llm
    record = run_workflow(paths, "think")
    node = record["nodes"]["draft"]
    assert record["status"] == "running"                      # not failed, not completed
    assert node["status"] == "retry_wait" and node["attempts"] == 1
    assert node["next_retry_at"] == (T0 + timedelta(seconds=7)).isoformat()   # Retry-After floor
    assert node["failure"]["code"] == "rate_limited" and node["failure"]["provider"] == "p"
    # Persisted before being announced.
    on_disk = read_json(Path(record["run_dir"]) / "run.json")
    assert on_disk["nodes"]["draft"]["status"] == "retry_wait" and len(on_disk["failures"]) == 1
    [event] = [e for e in _events(paths) if e["type"] == "workflow.node.retry_scheduled"]
    assert event["details"]["attempt"] == 1 and event["details"]["code"] == "rate_limited"
    # Not due yet → an advance does nothing.
    assert engine.advance_run(paths, engine.load_run(paths, record["id"]))["nodes"]["draft"]["attempts"] == 1
    assert calls["n"] == 1


def test_retries_exhaust_into_blocked_with_a_checkpoint(rate_limited_llm) -> None:
    paths, calls, clock = rate_limited_llm
    record = run_workflow(paths, "think")
    for _ in range(5):
        clock["now"] += timedelta(minutes=5)
        record = engine.advance_run(paths, engine.load_run(paths, record["id"]))
        if record["status"] != "running":
            break
    assert calls["n"] == 3                                   # bounded: max_attempts
    assert record["status"] == "blocked"                     # not failed-and-forgotten, not completed
    assert record["nodes"]["draft"]["failure"]["code"] == "retries_exhausted"
    assert record["blocked"]["checkpoint"]["resume_from"] == ["draft"]
    assert "workflow resume" in record["blocked"]["next_action"]
    assert [f["attempt"] for f in record["failures"]] == [1, 2, 3]     # every attempt persisted
    types = [e["type"] for e in _events(paths)]
    assert types.count("workflow.node.retry_scheduled") == 2
    assert "workflow.node.retry_exhausted" in types and "workflow.run.blocked" in types
    assert "workflow.run.completed" not in types
    # A blocked run is not active: the heartbeat leaves it alone.
    assert engine.advance_all_runs(paths)["active"] == 0


def test_resume_after_exhaustion_runs_from_the_checkpoint(rate_limited_llm) -> None:
    paths, calls, clock = rate_limited_llm
    record = run_workflow(paths, "think")
    while record["status"] == "running":
        clock["now"] += timedelta(minutes=5)
        record = engine.advance_run(paths, engine.load_run(paths, record["id"]))
    calls["succeed_from"] = calls["n"] + 1
    resumed = engine.resume_run(paths, record["id"])
    assert resumed["status"] == "completed"
    assert resumed["nodes"]["save"]["status"] == "done"
    assert resumed["resumed_from"]["code"] == "retries_exhausted"
    assert len(resumed["failures"]) == 3                     # history kept across the resume


def test_a_failed_run_cannot_later_report_success(tmp_path: Path) -> None:
    paths = init_runtime(tmp_path, examples=True)
    (paths.workflows / "f.yaml").write_text(yaml.safe_dump({
        "id": "f", "name": "f", "status": "active",
        "nodes": [{"id": "bad", "type": "writeback", "input": {"path": "/etc/nope", "value": "x"}}],
        "edges": []}), encoding="utf-8")
    record = run_workflow(paths, "f")
    assert record["status"] == "failed"

    # Someone (a stale writer, a replayed event) flips the node to done…
    record["nodes"]["bad"]["status"] = "done"
    from jigga.core.config import load_workflows

    engine._finalize(paths, load_workflows(paths.workflows)["f"], record)
    assert record["status"] == "failed"                      # …the verdict does not move.
    assert "workflow.run.transition_refused" in [e["type"] for e in _events(paths)]
    assert engine.advance_run(paths, engine.load_run(paths, record["id"]))["status"] == "failed"
    with pytest.raises(ValueError, match="not reopened"):
        engine.resume_run(paths, record["id"])
    assert "workflow.run.completed" not in [e["type"] for e in _events(paths)]


def test_a_late_success_does_not_overwrite_a_failed_node(tmp_path: Path, monkeypatch, grant) -> None:
    paths = init_runtime(tmp_path, examples=True)
    grant(paths, AGENT, "draft_with_model")
    (paths.workflows / "late.yaml").write_text(yaml.safe_dump({
        "id": "late", "name": "late", "status": "active",
        "nodes": [{"id": "draft", "type": "llm", "agent": AGENT, "input": {"prompt": "hi"}}],
        "edges": []}), encoding="utf-8")
    holder: dict[str, Any] = {}

    def _model(_home, _logs, _request):
        # While this node is "in flight", another writer records it failed.
        holder["record"]["nodes"]["draft"]["status"] = "failed"
        return ModelCallResult(status="ok", provider="p", model="m", content="late", dry_run=False)

    monkeypatch.setattr("jigga.runtime.handlers.call_model", _model)
    from jigga.core.config import load_workflows

    record = engine.start_run(paths, load_workflows(paths.workflows)["late"])
    holder["record"] = record
    engine.advance_run(paths, record)
    assert record["nodes"]["draft"]["status"] == "failed"
    assert "draft" not in record["outputs"]
    assert "workflow.node.late_result_ignored" in [e["type"] for e in _events(paths)]


def test_a_v1_step_that_raises_leaves_a_failed_record(tmp_path: Path, monkeypatch) -> None:
    """Previously: `workflow.run.started`, then nothing — no record, no terminal event."""
    paths = init_runtime(tmp_path, examples=True)
    (paths.workflows / "v1.yaml").write_text(yaml.safe_dump({
        "id": "v1", "name": "v1", "status": "active",
        "steps": [{"id": "read", "agent": AGENT, "action": "calendar.list_events"}]}), encoding="utf-8")

    def _boom(*_a, **_k):
        raise ConnectionResetError(104, "Connection reset by peer")

    monkeypatch.setattr("jigga.runtime.workflow.execute_step", _boom)
    with pytest.raises(ConnectionResetError):
        run_workflow(paths, "v1")
    [run_json] = list((paths.runs / "workflows" / "v1").glob("*/run.json"))
    record = read_json(run_json)
    assert record["status"] == "failed" and record["failed_step"] == "read"
    assert record["failures"][0]["code"] == "network_transient"
    types = [e["type"] for e in _events(paths)]
    assert "workflow.run.failed" in types and "workflow.run.completed" not in types
