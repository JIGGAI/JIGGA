from __future__ import annotations

from pathlib import Path
from typing import Any

from jigga.core.io import ensure_dir, write_json
from jigga.core.models import AgentConfig, now_iso
from jigga.runtime.audit import new_id
from jigga.runtime.policy import evaluate_filesystem, evaluate_shell


class ProcessPolicyError(RuntimeError):
    pass


def run_safe_process(
    agent: AgentConfig,
    command: list[str],
    cwd: Path,
    artifacts_dir: Path,
    timeout_seconds: int = 30,
    apply: bool = False,
    home: Path | None = None,
) -> dict[str, Any]:
    if not command:
        raise ValueError("command must not be empty")

    shell_command = " ".join(command)
    shell_decision = evaluate_shell(agent, shell_command)
    cwd_decision = evaluate_filesystem(agent, cwd, operation="execute")
    run_id = new_id("process")
    run_dir = artifacts_dir / run_id
    ensure_dir(run_dir)

    record: dict[str, Any] = {
        "id": run_id,
        "command": command,
        "cwd": str(cwd),
        "started_at": now_iso(),
        "policy": {"shell": shell_decision.to_dict(), "cwd": cwd_decision.to_dict()},
        "dry_run": not apply,
    }

    blocked = [decision for decision in (shell_decision, cwd_decision) if decision.status == "deny"]
    approvals = [decision for decision in (shell_decision, cwd_decision) if decision.status == "ask"]
    if blocked:
        record["status"] = "denied"
        record["completed_at"] = now_iso()
        write_json(run_dir / "process.json", record)
        raise ProcessPolicyError(blocked[0].reason or "Process denied by policy.")
    if approvals or not apply:
        record["status"] = "needs_approval" if approvals else "planned"
        record["completed_at"] = now_iso()
        write_json(run_dir / "process.json", record)
        return record

    # E2b: execute through the shared sandbox seam — restricted env always;
    # kernel-enforced fs/env bounds when `sandbox.backend: bwrap` is active.
    # Under bwrap the repo containing cwd (its real gitdir, scoped) and a
    # generated HOME are mounted; `git push` and granted `gh` calls are
    # performed by JIGGA itself (git_access) so credentials never enter.
    import shutil

    from jigga.runtime import git_access
    from jigga.runtime.sandbox import SandboxSpec, run_sandboxed, sandbox_backend

    mounts: list[tuple[str, str, str]] = []
    extra_env: dict[str, str] = {"GIT_TERMINAL_PROMPT": "0"}
    sandbox_home: Path | None = None
    if sandbox_backend(home) == "bwrap":
        git_mounts, skipped = git_access.sandbox_git_mounts(agent, Path(cwd))
        mounts += git_mounts
        if skipped:
            record["git_binds"] = skipped
        sandbox_home = git_access.make_sandbox_home(git_access.GitPermissions.from_agent(agent))
        mounts.append(("bind", str(sandbox_home), git_access.SANDBOX_HOME))
        extra_env["HOME"] = git_access.SANDBOX_HOME

    def _spec(argv: list[str]) -> SandboxSpec:
        return SandboxSpec(command=argv[0], args=list(argv[1:]), cwd=Path(cwd),
                           timeout_seconds=timeout_seconds, mounts=mounts, extra_env=extra_env)

    def _run_in_sandbox(argv: list[str]):
        return run_sandboxed(_spec(argv), home=home)

    try:
        kind = git_access.classify(command)
        completed = None
        if kind is not None:
            try:
                completed, details, _ = git_access.mediate(
                    kind, agent, command, Path(cwd), _run_in_sandbox, timeout_seconds, home=home)
            except (git_access.GitAccessError, PermissionError) as exc:
                record.update({"status": "denied", "git": {"mediated": kind, "refused": str(exc)},
                               "completed_at": now_iso()})
                write_json(run_dir / "process.json", record)
                raise ProcessPolicyError(str(exc)) from exc
            record["git"] = details
        if completed is None:
            completed = _run_in_sandbox(command)
    finally:
        if sandbox_home is not None:
            shutil.rmtree(sandbox_home, ignore_errors=True)
    (run_dir / "stdout.txt").write_text(completed.stdout, encoding="utf-8")
    (run_dir / "stderr.txt").write_text(completed.stderr, encoding="utf-8")
    record.update(
        {
            "status": "completed" if completed.returncode == 0 else "failed",
            "returncode": completed.returncode,
            "stdout": str(run_dir / "stdout.txt"),
            "stderr": str(run_dir / "stderr.txt"),
            "completed_at": now_iso(),
        }
    )
    write_json(run_dir / "process.json", record)
    return record
