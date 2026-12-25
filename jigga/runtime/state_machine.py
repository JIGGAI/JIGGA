"""Legal state transitions, written down.

Run, node and task status used to be plain string assignments, so any writer
could put any state over any other. That is how a run could finish `running`
with a failed node in it, and how nothing stopped a later write from turning a
failed step into a success. The tables below are the whole lifecycle; anything
not listed is illegal and `check` raises rather than writing it.

Terminal states have no exits except where a human explicitly resumes
(`blocked` → `running` for a workflow run, `failed` → `pending` for a task
retried on purpose). `failed` → `done`/`completed` is never legal: a failed
step is retried by going back through `pending`, which leaves the failure on
the record.
"""

from __future__ import annotations

from collections.abc import Mapping


class IllegalTransition(ValueError):
    """A write that would move an entity along an edge the lifecycle forbids."""

    def __init__(self, kind: str, current: str, target: str) -> None:
        super().__init__(f"illegal {kind} transition {current!r} -> {target!r}")
        self.kind = kind
        self.current = current
        self.target = target


# Workflow run (v2 engine). `blocked` = stopped before or during execution for a
# reason a person can fix (missing capability, retries exhausted); it is the only
# terminal-looking state that may be resumed.
RUN_TRANSITIONS: Mapping[str, frozenset[str]] = {
    "running": frozenset({"running", "awaiting_approval", "completed", "failed", "blocked"}),
    "awaiting_approval": frozenset({"awaiting_approval", "running", "completed", "failed", "blocked"}),
    "blocked": frozenset({"blocked", "running", "failed"}),
    "completed": frozenset({"completed"}),
    "failed": frozenset({"failed"}),
}
RUN_TERMINAL = frozenset({"completed", "failed"})

# Workflow node. `retry_wait` parks a node between attempts of a retryable
# failure; it returns to `pending` when due.
NODE_TRANSITIONS: Mapping[str, frozenset[str]] = {
    "pending": frozenset({"pending", "running", "awaiting_approval", "skipped", "failed", "done"}),
    "running": frozenset({"done", "failed", "retry_wait"}),
    "awaiting_approval": frozenset({"awaiting_approval", "running", "done", "failed"}),
    "retry_wait": frozenset({"retry_wait", "pending", "failed"}),
    "done": frozenset({"done"}),
    "failed": frozenset({"failed"}),
    "skipped": frozenset({"skipped"}),
}

# Task / ticket. Deliberately permissive among the live states (the runtime
# moves tickets between them for many legitimate reasons); strict about the two
# things that matter: nothing becomes `completed` straight out of `failed`, and
# `completed`/`archived` are left only by an explicit reopen to `pending`.
_LIVE_TASK_STATES = frozenset({"pending", "claimed", "running", "blocked", "waiting", "needs_approval"})
TASK_TRANSITIONS: Mapping[str, frozenset[str]] = {
    **{state: _LIVE_TASK_STATES | {"failed", "completed", "archived"} for state in _LIVE_TASK_STATES},
    "failed": frozenset({"failed", "pending", "blocked", "archived"}),
    "completed": frozenset({"completed", "pending", "archived"}),
    "archived": frozenset({"archived", "pending"}),
}

_TABLES = {"run": RUN_TRANSITIONS, "node": NODE_TRANSITIONS, "task": TASK_TRANSITIONS}


def is_legal(kind: str, current: str | None, target: str) -> bool:
    table = _TABLES[kind]
    if current is None or current not in table:
        return True  # unknown legacy state on disk: don't brick old records
    return target in table[current]


def check(kind: str, current: str | None, target: str) -> None:
    if not is_legal(kind, current, target):
        raise IllegalTransition(kind, str(current), target)
