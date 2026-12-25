"""Agent tasks: a temporary failure is recorded, retried with backoff, and
told to the user honestly; a run's own verdict reflects its tasks."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from jigga.commands.init import init_runtime
from jigga.core.io import read_yaml, write_yaml
from jigga.runtime.agent import run_agent
from jigga.runtime.channel_listener import channel_failure_text, ingest_once
from jigga.runtime.model_router import ModelCallResult
from jigga.runtime.tasks import create_task, find_task, list_tasks, pending_summary, tasks_for_agent

AGENT = "daily_briefing_agent"


def _events(paths) -> list[dict]:
    path = paths.logs / "events.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []


def _rate_limited(retry_after: float | None = 20) -> ModelCallResult:
    return ModelCallResult(status="error", provider="chatgpt", model="m", content="", dry_run=False,
                           error="chatgpt: ChatGPT rate-limited (429), retries exhausted",
                           error_category="rate_limit", error_status=429, retry_after_seconds=retry_after)


def _enable_telegram(paths) -> None:
    config = read_yaml(paths.config)
    config["channels"] = {"telegram": {"enabled": True, "allowed_chat_ids": ["111"], "default_agent": AGENT}}
    config["retry"] = {"max_attempts": 2, "base_seconds": 5, "cap_seconds": 60}
    write_yaml(paths.config, config)


def _run(paths):
    return run_agent(paths.home, paths.logs, paths.tasks, paths.agents, AGENT)


def test_rate_limited_task_is_retried_later_not_failed(tmp_path: Path) -> None:
    paths = init_runtime(tmp_path, examples=True)
    task = create_task(paths.tasks, title="brief me", assignee=AGENT)
    with patch("jigga.runtime.agent.call_model", return_value=_rate_limited()):
        record = _run(paths)
    after = find_task(paths.tasks, task.id)
    assert after.state == "pending"
    retry = after.metadata["retry"]
    assert retry["attempts"] == 1 and retry["next_retry_at"]
    failure = after.metadata["last_failure"]
    assert failure["code"] == "rate_limited" and failure["retryable"] and failure["trace_id"]
    assert failure["ticket_id"] == task.id and failure["provider"] == "chatgpt"
    # Not due yet: hidden from the agent and from the supervisor's wake list.
    assert tasks_for_agent(paths.tasks, AGENT) == []
    assert AGENT not in pending_summary(paths.tasks)[0]
    # Honest run verdict and durable events.
    assert record["status"] == "partial"
    types = [e["type"] for e in _events(paths)]
    assert "task.failure.recorded" in types and "task.retry.scheduled" in types
    [completed] = [e for e in _events(paths) if e["type"] == "agent.run.completed"]
    assert completed["status"] == "error" and completed["details"]["retrying_tasks"] == [task.id]


def test_retries_are_bounded_and_end_failed(tmp_path: Path, monkeypatch) -> None:
    paths = init_runtime(tmp_path, examples=True)
    write_yaml(paths.config, {**read_yaml(paths.config), "retry": {"max_attempts": 2}})
    task = create_task(paths.tasks, title="brief me", assignee=AGENT)
    with patch("jigga.runtime.agent.call_model", return_value=_rate_limited()):
        _run(paths)
        # Make the retry due by rewriting the scheduled time into the past.
        from jigga.runtime.tasks import update_task

        meta = find_task(paths.tasks, task.id).metadata
        meta["retry"]["next_retry_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        update_task(paths.tasks, task.id, metadata=meta)
        assert [t.id for t in tasks_for_agent(paths.tasks, AGENT)] == [task.id]
        record = _run(paths)
    after = find_task(paths.tasks, task.id)
    assert after.state == "failed"
    assert after.metadata["retry"]["exhausted"] is True and after.metadata["retry"]["attempts"] == 2
    assert after.metadata["last_failure"]["code"] == "retries_exhausted"
    assert record["status"] == "failed"
    assert "task.retry.exhausted" in [e["type"] for e in _events(paths)]


def test_permanent_failure_is_not_retried_and_not_called_a_rate_limit(tmp_path: Path, monkeypatch) -> None:
    """Live: a permanent HTTP 400 model_not_found went out as "often a temporary rate limit"."""
    paths = init_runtime(tmp_path, examples=True)
    _enable_telegram(paths)
    sent: list[tuple] = []
    monkeypatch.setattr("jigga.runtime.telegram.send_message",
                        lambda home, chat_id, text: sent.append((chat_id, text)) or {"sent": True})
    not_found = ModelCallResult(status="error", provider="chatgpt", model="gpt-5.5", content="", dry_run=False,
                                error="ChatGPT request failed: HTTP 400: model_not_found",
                                error_category="provider", error_status=400)
    msg = {"channel": "telegram", "chat_id": 111, "sender": "a", "sender_id": 111, "text": "hi", "message_id": 1}
    with patch("jigga.runtime.telegram.poll_messages", return_value={"status": "ok", "messages": [msg]}), \
         patch("jigga.runtime.agent.call_model", return_value=not_found):
        ingest_once(paths.home, paths.logs, paths.tasks, paths.agents, long_poll_seconds=0, process_agents=True)
    [task] = list_tasks(paths.tasks)
    assert task.state == "failed" and "next_retry_at" not in task.metadata["retry"]
    [(chat, text)] = sent                                  # exactly one reply, despite two notify paths
    assert chat == 111
    assert "rate limit" not in text.lower() and "rate-limit" not in text.lower()
    assert "[provider_error]" in text and task.metadata["last_failure"]["trace_id"] in text
    assert "model_not_found" not in text                   # raw provider text stays in the logs


def test_rate_limited_channel_task_says_when_it_will_retry(tmp_path: Path, monkeypatch) -> None:
    paths = init_runtime(tmp_path, examples=True)
    _enable_telegram(paths)
    sent: list[tuple] = []
    monkeypatch.setattr("jigga.runtime.telegram.send_message",
                        lambda home, chat_id, text: sent.append((chat_id, text)) or {"sent": True})
    msg = {"channel": "telegram", "chat_id": 111, "sender": "a", "sender_id": 111, "text": "hi", "message_id": 1}
    with patch("jigga.runtime.telegram.poll_messages", return_value={"status": "ok", "messages": [msg]}), \
         patch("jigga.runtime.agent.call_model", return_value=_rate_limited()):
        ingest_once(paths.home, paths.logs, paths.tasks, paths.agents, long_poll_seconds=0, process_agents=True)
    [(_chat, text)] = sent
    assert "rate-limiting" in text and "retry automatically" in text and "attempt 2 of 2" in text
    assert "[rate_limited]" in text


def test_notification_failure_is_logged_not_fatal(tmp_path: Path, monkeypatch) -> None:
    paths = init_runtime(tmp_path, examples=True)
    _enable_telegram(paths)

    def _boom(*_a, **_k):
        raise RuntimeError("telegram down")

    monkeypatch.setattr("jigga.runtime.telegram.send_message", _boom)
    msg = {"channel": "telegram", "chat_id": 111, "sender": "a", "sender_id": 111, "text": "hi", "message_id": 1}
    with patch("jigga.runtime.telegram.poll_messages", return_value={"status": "ok", "messages": [msg]}), \
         patch("jigga.runtime.agent.call_model", return_value=_rate_limited()):
        ingest_once(paths.home, paths.logs, paths.tasks, paths.agents, long_poll_seconds=0, process_agents=True)
    errors = [e for e in _events(paths) if e["type"] == "channel.failure_notify_error"]
    assert errors and errors[0]["details"]["code"] == "rate_limited"


def test_failure_text_without_a_structured_record_does_not_guess_a_cause() -> None:
    text = channel_failure_text(None)
    assert "rate limit" not in text.lower() and "try again" in text.lower()


def test_successful_run_is_ok(tmp_path: Path) -> None:
    paths = init_runtime(tmp_path, examples=True)
    create_task(paths.tasks, title="brief me", assignee=AGENT)
    ok = ModelCallResult(status="ok", provider="x", model="m", content="done", dry_run=False)
    with patch("jigga.runtime.agent.call_model", return_value=ok):
        record = _run(paths)
    assert record["status"] == "ok"
    [completed] = [e for e in _events(paths) if e["type"] == "agent.run.completed"]
    assert completed["status"] == "ok"


def test_agent_completing_a_code_change_without_evidence_blocks_it(tmp_path: Path) -> None:
    paths = init_runtime(tmp_path, examples=True)
    task = create_task(paths.tasks, title="ship it", assignee=AGENT, metadata={"kind": "code_change"})
    ok = ModelCallResult(status="ok", provider="x", model="m", content="All done!", dry_run=False)
    with patch("jigga.runtime.agent.call_model", return_value=ok):
        _run(paths)
    after = find_task(paths.tasks, task.id)
    assert after.state == "blocked"                        # INCOMPLETE, never COMPLETE
    assert "pr_url" in after.metadata["completion"]["missing"]
    types = [e["type"] for e in _events(paths)]
    assert "ticket.evidence.rejected" in types and "task.completed" not in types
