"""Structured failures: what went wrong, whether it is worth retrying, and when.

Before this module a temporary failure reached people as one sentence — "I
couldn't finish that just now (often a temporary rate limit)" — and reached the
run record as `error_category: unknown`. Nothing durable said which provider
refused, whether a retry was scheduled, or which log line to read. The audit of
trace_ac4c635ce213 could not tell a revoked credential from a 429 burst.

A `StructuredFailure` is the one shape every failure path writes:

- a stable `code` (``rate_limited``, ``network_transient``, ``capability_missing``…)
  that alarms and tests can match on, independent of provider wording;
- the correlation fields (`trace_id`, `run_id`, `ticket_id`) that join a
  user-visible message to the durable event log;
- `retryable`, `attempt`, `max_attempts`, `next_retry_at` — the retry state, so
  "is anyone going to try again?" has an answer on disk;
- a `message` that is safe to show a user and a `detail` that has been through
  the same secret scrubber the audit log uses.

Retry timing is `backoff_delay`: bounded exponential backoff with full jitter,
never shorter than a provider's `Retry-After`.
"""

from __future__ import annotations

import random
import socket
import urllib.error
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from jigga.runtime.audit import current_trace_id, redact

# --- codes -----------------------------------------------------------------

RATE_LIMITED = "rate_limited"
NETWORK_TRANSIENT = "network_transient"
PROVIDER_UNAVAILABLE = "provider_unavailable"
PROVIDER_ERROR = "provider_error"
AUTH_FAILED = "auth_failed"
BAD_RESPONSE = "bad_response"
CAPABILITY_MISSING = "capability_missing"
POLICY_DENIED = "policy_denied"
RETRIES_EXHAUSTED = "retries_exhausted"
INTERNAL_ERROR = "internal_error"

RETRYABLE_CODES = frozenset({RATE_LIMITED, NETWORK_TRANSIENT, PROVIDER_UNAVAILABLE})

# What a person reads. Never contains provider bodies, URLs, or exception text.
SAFE_MESSAGES = {
    RATE_LIMITED: "The model provider is rate-limiting requests.",
    NETWORK_TRANSIENT: "A network connection to an upstream service failed.",
    PROVIDER_UNAVAILABLE: "The model provider is temporarily unavailable.",
    PROVIDER_ERROR: "The model provider rejected the request.",
    AUTH_FAILED: "A credential was missing, expired, or rejected.",
    BAD_RESPONSE: "The model returned a response that could not be used.",
    CAPABILITY_MISSING: "An agent is missing a capability this work needs.",
    POLICY_DENIED: "A policy blocked this action.",
    RETRIES_EXHAUSTED: "Retries were exhausted for a temporary failure.",
    INTERNAL_ERROR: "An internal error stopped this work.",
}

# --- retry policy ----------------------------------------------------------

DEFAULT_MAX_ATTEMPTS = 4          # first try + 3 retries
DEFAULT_BASE_SECONDS = 5.0
DEFAULT_CAP_SECONDS = 300.0


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    base_seconds: float = DEFAULT_BASE_SECONDS
    cap_seconds: float = DEFAULT_CAP_SECONDS


def retry_policy(home: Path | None) -> RetryPolicy:
    """`retry:` in config.yaml (`max_attempts`, `base_seconds`, `cap_seconds`).
    A malformed value falls back to the default rather than disabling retries."""
    raw: dict[str, Any] = {}
    if home is not None:
        try:
            from jigga.core.config import load_runtime_config

            raw = load_runtime_config(home).get("retry") or {}
        except Exception:  # noqa: BLE001 — an unreadable config must not stop failure recording
            raw = {}

    def _num(key: str, default: float, cast: Callable[[Any], Any]) -> Any:
        try:
            value = cast(raw.get(key, default))
        except (TypeError, ValueError):
            return default
        return value if value > 0 else default

    return RetryPolicy(
        max_attempts=_num("max_attempts", DEFAULT_MAX_ATTEMPTS, int),
        base_seconds=_num("base_seconds", DEFAULT_BASE_SECONDS, float),
        cap_seconds=_num("cap_seconds", DEFAULT_CAP_SECONDS, float),
    )


def backoff_delay(attempt: int, *, policy: RetryPolicy = RetryPolicy(),
                  retry_after: float | None = None,
                  rand: Callable[[], float] = random.random) -> float:
    """Seconds to wait before retry number `attempt` (1-based: the delay after
    the first failure is attempt 1).

    Full jitter over an exponential window (`base * 2**(attempt-1)`, capped) so
    concurrent retriers spread out. A provider's `Retry-After` is a floor: we
    never come back sooner than it asked, even if that exceeds the cap — being
    told when is better information than our guess.
    """
    attempt = max(1, int(attempt))
    window = min(policy.cap_seconds, policy.base_seconds * (2 ** (attempt - 1)))
    delay = window * (0.5 + 0.5 * rand())   # jitter in [window/2, window]
    if retry_after is not None and retry_after > 0:
        delay = max(delay, float(retry_after))
    return round(delay, 3)


# --- the record --------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class StructuredFailure:
    code: str
    message: str
    retryable: bool
    component: str
    provider: str | None = None
    trace_id: str | None = None
    run_id: str | None = None
    ticket_id: str | None = None
    node: str | None = None
    attempt: int = 1
    max_attempts: int = 1
    next_retry_at: str | None = None
    retry_after_seconds: float | None = None
    detail: str | None = None
    created_at: str = field(default_factory=lambda: _now().isoformat())
    next_action: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def user_message(self) -> str:
        """One line a person can act on, carrying the correlation id."""
        parts = [self.message]
        if self.next_retry_at:
            parts.append(f"Retrying automatically at {self.next_retry_at[:19].replace('T', ' ')} UTC "
                         f"(attempt {self.attempt + 1} of {self.max_attempts}).")
        elif self.next_action:
            parts.append(self.next_action)
        ref = self.trace_id or self.run_id or self.ticket_id
        if ref:
            parts.append(f"Ref: {ref} [{self.code}]")
        return " ".join(parts)


def scrub(text: Any, *, limit: int = 500) -> str:
    """Secret-scrubbed, length-bounded text for `detail`."""
    value = redact(str(text))
    return value if len(value) <= limit else value[:limit] + "…"


def _retry_after_of(exc: BaseException) -> float | None:
    value = getattr(exc, "retry_after", None)
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def classify(exc: BaseException | None = None, *, category: str | None = None,
             status: int | None = None, text: str | None = None) -> tuple[str, bool]:
    """(code, retryable) for an exception or an already-categorized failure."""
    category = category or (getattr(exc, "category", None) if exc is not None else None)
    status = status if status is not None else getattr(exc, "status", None)
    message = (text if text is not None else str(exc or "")).lower()
    if category == "rate_limit" or status == 429:
        return RATE_LIMITED, True
    if category == "auth" or status in (401, 403):
        return AUTH_FAILED, False
    if category in {"network", "transport"}:
        return NETWORK_TRANSIENT, True
    if status is not None and int(status) in (500, 502, 503, 504):
        return PROVIDER_UNAVAILABLE, True
    if category == "response":
        return BAD_RESPONSE, False
    if category == "provider":
        return PROVIDER_ERROR, False
    if isinstance(exc, (urllib.error.URLError, ConnectionError, TimeoutError, socket.timeout)):
        return NETWORK_TRANSIENT, True
    if isinstance(exc, PermissionError) or "is not granted to agent" in message:
        return CAPABILITY_MISSING, False
    if "denied by policy" in message or "blocked by policy" in message:
        return POLICY_DENIED, False
    return INTERNAL_ERROR, False


def build_failure(
    exc: BaseException | None = None,
    *,
    component: str,
    category: str | None = None,
    status: int | None = None,
    error_text: str | None = None,
    provider: str | None = None,
    retry_after: float | None = None,
    run_id: str | None = None,
    ticket_id: str | None = None,
    node: str | None = None,
    attempt: int = 1,
    policy: RetryPolicy | None = None,
    rand: Callable[[], float] = random.random,
    now: datetime | None = None,
) -> StructuredFailure:
    """Classify a failure and, when it is retryable and attempts remain, say when
    the next attempt is due. `attempt` is the attempt that just failed."""
    policy = policy or RetryPolicy()
    code, retryable = classify(exc, category=category, status=status, text=error_text)
    retry_after = retry_after if retry_after is not None else (_retry_after_of(exc) if exc else None)
    raw = error_text if error_text is not None else (str(exc) if exc is not None else code)
    failure = StructuredFailure(
        code=code,
        message=SAFE_MESSAGES.get(code, SAFE_MESSAGES[INTERNAL_ERROR]),
        retryable=retryable,
        component=component,
        provider=provider or (getattr(exc, "provider", None) if exc is not None else None),
        trace_id=current_trace_id(),
        run_id=run_id,
        ticket_id=ticket_id,
        node=node,
        attempt=attempt,
        max_attempts=policy.max_attempts if retryable else 1,
        retry_after_seconds=retry_after,
        detail=scrub(raw),
    )
    if retryable and attempt < policy.max_attempts:
        delay = backoff_delay(attempt, policy=policy, retry_after=retry_after, rand=rand)
        failure.next_retry_at = ((now or _now()) + timedelta(seconds=delay)).isoformat()
        failure.next_action = "A retry is scheduled; no action needed unless it keeps failing."
    elif retryable:
        failure.code = RETRIES_EXHAUSTED
        failure.message = (f"{SAFE_MESSAGES[RETRIES_EXHAUSTED]} "
                           f"({SAFE_MESSAGES.get(code, '').rstrip('.')} after {attempt} attempts.)")
        failure.next_action = "Resume once the provider recovers."
    elif code == AUTH_FAILED:
        failure.next_action = "Re-authorize the provider (e.g. `jigga model login`), then retry."
    elif code == CAPABILITY_MISSING:
        failure.next_action = "Grant the missing capability in the agent's `tools:` list, then retry."
    else:
        failure.next_action = "Inspect the run record and event log for this reference."
    return failure


def is_due(next_retry_at: str | None, *, now: datetime | None = None) -> bool:
    if not next_retry_at:
        return True
    try:
        due = datetime.fromisoformat(next_retry_at)
    except ValueError:
        return True
    if due.tzinfo is None:
        due = due.replace(tzinfo=timezone.utc)
    return (now or _now()) >= due
