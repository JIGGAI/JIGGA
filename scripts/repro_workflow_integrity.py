#!/usr/bin/env python3
"""Reproduce the workflow-integrity failures from trace_ac4c635ce213.

Runs entirely against a throwaway JIGGA home (a temp dir) and a local fake
model endpoint — it never touches ~/.jigga and never makes a real model call.

    python scripts/repro_workflow_integrity.py            # all scenarios
    python scripts/repro_workflow_integrity.py --keep     # keep the temp home

Scenarios:

A. missing capability — scaffold the bundled `seven-development-team` recipe as
   `engineering-team` (the live layout), then `team.run` it. On the live box the
   dev agent lacked `draft_with_model`, the `summarize_change` node failed, the
   team run still logged `team.run.completed` (status ok), and the workflow run
   it returned said `running`.
B. rate limit — grant the capability, point the model profile at a local server
   that answers every request with HTTP 429 + `Retry-After: 7`, and run the
   workflow. Shows what a temporary failure leaves behind: its category, whether
   it is retried, and whether anything durable says when/what to do next.

Prints one JSON document; the interesting fields are under each scenario.
"""

from __future__ import annotations

import argparse
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from jigga.commands.init import init_runtime  # noqa: E402
from jigga.core.io import read_yaml, write_yaml  # noqa: E402
from jigga.core.paths import get_paths  # noqa: E402
from jigga.runtime.recipes import load_recipe, scaffold_team  # noqa: E402

TEAM = "engineering-team"


class _RateLimited(http.server.BaseHTTPRequestHandler):
    hits = 0

    def do_POST(self):  # noqa: N802 — http.server API
        type(self).hits += 1
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        body = json.dumps({"error": {"message": "Rate limit reached", "type": "rate_limit"}}).encode()
        self.send_response(429)
        self.send_header("Retry-After", "7")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):  # silence
        return


def _events(paths, *types: str) -> list[dict]:
    found = []
    for log in sorted(paths.logs.glob("events*.jsonl")):
        for line in log.read_text(encoding="utf-8").splitlines():
            event = json.loads(line)
            if not types or event["type"] in types:
                found.append(event)
    return found


def _home(root: Path):
    home = root / "home"
    init_runtime(home)
    paths = get_paths(home)
    recipe = load_recipe(REPO / "examples" / "recipes" / "seven-development-team.md")
    scaffold_team(home, recipe, team_id=TEAM, agents_dir=paths.agents, teams_dir=paths.teams,
                  workflows_dir=paths.workflows)
    return paths


def _strip_grant(paths, agent_id: str, action: str) -> None:
    path = paths.agents / f"{agent_id}.yaml"
    doc = read_yaml(path)
    doc["tools"] = [t for t in doc.get("tools") or [] if t != action]
    write_yaml(path, doc)


def _add_grant(paths, agent_id: str, action: str) -> None:
    path = paths.agents / f"{agent_id}.yaml"
    doc = read_yaml(path)
    doc["tools"] = list(dict.fromkeys([*(doc.get("tools") or []), action]))
    write_yaml(path, doc)


def scenario_missing_capability(root: Path) -> dict:
    from jigga.runtime.team import run_team

    paths = _home(root / "a")
    # Reproduce the live manifest exactly: no draft_with_model on dev or test,
    # whatever the bundled recipe currently grants.
    for member in ("dev", "test"):
        _strip_grant(paths, f"{TEAM}-{member}", "draft_with_model")
    record = run_team(paths, TEAM)
    wf = (record.get("workflow_runs") or [{}])[0]
    run_json = None
    if wf.get("run_dir") and (Path(wf["run_dir"]) / "run.json").exists():
        run_json = json.loads((Path(wf["run_dir"]) / "run.json").read_text())
    team_events = [{"type": e["type"], "status": e["status"]}
                   for e in _events(paths, "team.run.completed", "team.run.failed", "team.run.blocked",
                                    "team.run.incomplete")]
    return {
        "team_record_status": record.get("status"),
        "team_terminal_events": team_events,
        "workflow_status_returned_to_team": wf.get("status"),
        "workflow_status_on_disk": (run_json or {}).get("status"),
        "node_statuses": {k: v.get("status") for k, v in (wf.get("nodes") or {}).items()},
        "blocked_detail": wf.get("blocked"),
        "nodes_started": len(_events(paths, "workflow.node.started")),
        "model_calls": len(_events(paths, "model.call", "model.call.failed")),
        "preflight_events": [e["details"] for e in _events(paths, "workflow.preflight.rejected")],
    }


def scenario_rate_limit(root: Path) -> dict:
    from jigga.runtime.workflow import run_workflow

    paths = _home(root / "b")
    for member in ("dev", "test"):
        _add_grant(paths, f"{TEAM}-{member}", "draft_with_model")

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RateLimited)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    config = read_yaml(paths.home / "config.yaml") or {}
    config.setdefault("models", {})
    config["models"]["providers"] = {
        "fake": {"kind": "openai_compatible", "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                 "api_key_env": "REPRO_FAKE_KEY", "default_model": "fake-model"},
    }
    config["models"]["profiles"] = {"default": {"primary": "fake", "fallback": []}}
    write_yaml(paths.home / "config.yaml", config)
    os.environ["REPRO_FAKE_KEY"] = "sk-repro-not-a-real-key-0000000000"
    # Model-router in-call sleeps are irrelevant to the repro; keep it fast.
    import jigga.runtime.model_router as router
    router.time.sleep = lambda _s: None
    import jigga.runtime.workflow_engine as engine
    exhausted = None
    try:
        record = run_workflow(paths, "ship_a_change", trigger={"ticket": "task_fixture0001"})
        # Fast-forward the engine's clock past each backoff until the retry
        # budget is spent (only possible where the engine has retries).
        if hasattr(engine, "_utcnow") and record.get("status") == "running":
            from datetime import timedelta
            real = engine._utcnow
            offset = timedelta()
            for _ in range(10):
                offset += timedelta(hours=1)
                engine._utcnow = lambda o=offset: real() + o
                record = engine.advance_run(paths, engine.load_run(paths, record["id"]))
                if record.get("status") != "running":
                    break
            engine._utcnow = real
            exhausted = {"status": record.get("status"), "blocked": record.get("blocked"),
                         "attempts": (record.get("nodes") or {}).get("summarize_change", {}).get("attempts")}
    finally:
        server.shutdown()
    node = (record.get("nodes") or {}).get("summarize_change", {})
    failed = _events(paths, "model.call.failed", "model.rate_limited")
    return {
        "provider_hits": _RateLimited.hits,
        "run_status": record.get("status"),
        "node_status": node.get("status"),
        "node_error_category": node.get("error_category"),
        "node_error_code": (node.get("failure") or {}).get("code"),
        "node_retry": {k: node.get(k) for k in ("attempts", "next_retry_at") if k in node},
        "durable_failures_on_run": len(record.get("failures") or []),
        "router_events": [{"type": e["type"], "error_category": e["details"].get("error_category")}
                          for e in failed],
        "retry_events": [e["type"] for e in _events(paths, "workflow.node.retry_scheduled",
                                                     "workflow.node.retry_exhausted")],
        "after_exhaustion": exhausted,
        "secret_leaked_in_logs": any("sk-repro" in log.read_text()
                                     for log in paths.logs.glob("*.jsonl")),
        "secret_leaked_in_run": "sk-repro" in json.dumps(record),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--keep", action="store_true", help="keep the temp home for inspection")
    args = parser.parse_args()
    root = Path(tempfile.mkdtemp(prefix="jigga-repro-"))
    os.environ["JIGGA_NOTIFICATION_MODE"] = "dry_run"
    try:
        out = {
            "home_root": str(root),
            "A_missing_capability": scenario_missing_capability(root),
            "B_rate_limit": scenario_rate_limit(root),
        }
        print(json.dumps(out, indent=2, default=str))
    finally:
        if not args.keep:
            shutil.rmtree(root, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
