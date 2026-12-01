"""Workflows that belong to an app (Studio's `workflows.app_id`), and how the two work together:

- A workflow's App request steps (studio/nodes.py's "app") call its app's server: `request` sends
  them to the app's front on the apps' network (`upstream`, labb-app-<id>:8080), which passes
  /api/… to the server. Only the workflow owner's own app, and only its /api/… addresses.
- The app's server starts its workflows and reads their runs through /app-api (the "workflows"
  scope of its key, app_keys.py): `GET /app-api/workflows`, `POST /app-api/workflows/{id}/runs`,
  `GET /app-api/runs/{id}`. Only the published version runs, as the app's owner.
- The app's page lists and makes them (`/apps/{id}/workflows`); the Studio builder edits them.

The app's chat makes them with the workflow MCP server (studio/mcp_server.py)."""

import json
import math
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from labb.chats import conn, lock
from labb.server import app_keys, app_tools, apps
from labb.server.auth_routes import current_user
from labb.server.studio import engine, nodes, store, templates
from labb.server import limits

# What an App request step keeps of an answer, at most
MAX_ANSWER = 200_000
# How long a request waits for an app that was stopped to answer once it's started again
START_WAIT = 20
# How long POST /app-api/workflows/{id}/runs may wait for the run to end
MAX_WAIT = 120
ENDED = ("done", "failed", "stopped")


# --- Workflows calling their app ------------------------------------------------------

def _body(value):
    """A body written as JSON text goes as that JSON; anything else as it is"""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def request(app_id: str, user_id: str, method: str, path: str, body=None, timeout: float = 60,
            headers: dict | None = None):
    """The answer of the user's app to a request to its /api/…: JSON when it answers JSON, else
    its text. Raises ValueError with what went wrong, said for whoever built the workflow."""
    return exchange(app_id, user_id, method, path, body, timeout, headers)[0]


def exchange(app_id: str, user_id: str, method: str, path: str, body=None, timeout: float = 60,
             headers: dict | None = None) -> tuple[object, httpx.Response]:
    """request's answer, with the response it came in (for its status and headers)"""

    if method not in nodes.APP_METHODS:
        raise ValueError(f"The method is one of {', '.join(nodes.APP_METHODS)}")
    if not nodes.APP_PATH.match(path) or any(part in (".", "..") for part in path.split("?")[0].split("/")):
        raise ValueError(f"{path!r} isn't one of the app's addresses: they start /api/")
    app = app_tools.owned(app_id, user_id)
    if app is None:
        raise ValueError("The app this workflow belongs to isn't there any more")
    if app.get("status") in ("exited", "created"):
        app = app_tools.call("POST", f"/apps/{app_id}/start", user_id, timeout=180).json()
    upstream = app.get("upstream")
    if not upstream:
        raise ValueError("The app has no address yet: build it first")
    sent = {"json": _body(body)} if body is not None else {}
    deadline = time.monotonic() + START_WAIT
    while True:
        try:
            response = httpx.request(method, f"{upstream}{path}", headers=headers or {}, timeout=timeout, **sent)
            break
        except httpx.ConnectError:
            # Just started (or restarted by a build): it takes a moment to listen
            if time.monotonic() > deadline:
                raise ValueError(f"The app isn't answering ({app.get('detail') or app.get('status')}): look at its logs")
            time.sleep(1)
        except httpx.TimeoutException:
            raise ValueError(f"The app didn't answer within {timeout:g} seconds")
        except httpx.HTTPError as e:
            raise ValueError(f"Couldn't reach the app: {e}")
    text = response.text[:MAX_ANSWER]
    if response.status_code >= 400:
        raise ValueError(f"The app answered {response.status_code} to {method} {path}: {text[:1000]}")
    try:
        return (response.json() if len(response.content) <= MAX_ANSWER else text), response
    except ValueError:
        return text, response


# --- The app's workflow contract ----------------------------------------------------------------
#
# What the app's server offers workflows, as it says at GET /api/workflow-contract (nodes.CONTRACT_HELP):
# its App request steps require it (nodes.contract_problems), so a workflow whose app doesn't offer
# what it calls, or doesn't say an endpoint is a job it should follow, is shown as broken and doesn't
# run until the app does. Asked of the running app at most every CONTRACT_SECONDS (and at once after
# a new build), and kept in `app_contracts` for when the app isn't running (stopped, idle).

CONTRACT_SECONDS = 20
MAX_CONTRACT = 100_000
_contracts: dict[str, tuple[float, str, tuple]] = {}

with lock, conn:
    conn.execute("CREATE TABLE IF NOT EXISTS app_contracts (app_id TEXT PRIMARY KEY, build TEXT NOT NULL, "
                 "contract TEXT, error TEXT, checked_at TEXT NOT NULL)")


def _clean_contract(found) -> dict:
    """The contract as the checks read it; ValueError with what's wrong with it"""
    if not isinstance(found, dict) or not isinstance(found.get("endpoints"), list):
        raise ValueError("its answer isn't {\"endpoints\": [...], \"jobs\": {...}}")
    endpoints = []
    for e in found["endpoints"][:200]:
        if not isinstance(e, dict) or not isinstance(e.get("path"), str) or not nodes.APP_PATH.match(e["path"]):
            raise ValueError(f"an endpoint isn't {{\"method\", \"path\": \"/api/…\", \"job\"}}: {json.dumps(e)[:200]}")
        endpoints.append({"method": str(e.get("method") or "GET").upper(), "path": e["path"], "job": bool(e.get("job")),
                          "description": str(e.get("description") or "")[:300]})
    jobs = found.get("jobs") if isinstance(found.get("jobs"), dict) else {}
    return {"endpoints": endpoints, "jobs": {k: jobs[k] for k in ("status", "cancel") if isinstance(jobs.get(k), str)}}


def _ask_contract(upstream: str) -> tuple[dict | None, str | None]:
    try:
        response = httpx.request("GET", f"{upstream}{nodes.CONTRACT_PATH}", timeout=5)
    except httpx.HTTPError as e:
        return None, f"its server didn't answer GET {nodes.CONTRACT_PATH} ({type(e).__name__})"
    if response.status_code == 404:
        return None, f"the app has no workflow contract: its server doesn't answer GET {nodes.CONTRACT_PATH}"
    if response.status_code >= 400 or len(response.content) > MAX_CONTRACT:
        return None, f"its GET {nodes.CONTRACT_PATH} answered {response.status_code}"
    try:
        return _clean_contract(response.json()), None
    except ValueError as e:
        return None, f"its workflow contract (GET {nodes.CONTRACT_PATH}) can't be read: {e}"


def contract_for(app_id: str, user_id: str) -> tuple[dict | None, str | None] | None:
    """The app's contract (or None and why there's none), for checking its workflows; None when
    nothing is known (the app isn't running and was never asked)"""
    now_at = time.monotonic()
    held = _contracts.get(app_id)
    if held and held[0] > now_at:
        return held[2]
    app = app_tools.owned(app_id, user_id)
    if app is None:
        return None, "the app isn't there any more"
    build = str(app.get("build", ""))
    if held and held[1] == build and app.get("status") != "running":
        return held[2]
    if app.get("status") == "running" and app.get("upstream"):
        found = _ask_contract(app["upstream"])
        with lock, conn:
            conn.execute("DELETE FROM app_contracts WHERE app_id = ?", (app_id,))
            conn.execute("INSERT INTO app_contracts (app_id, build, contract, error, checked_at) VALUES (?, ?, ?, ?, ?)",
                         (app_id, build, json.dumps(found[0]) if found[0] else None, found[1], now()))
    else:
        with lock:
            row = conn.execute("SELECT contract, error FROM app_contracts WHERE app_id = ?", (app_id,)).fetchone()
        if row is None:
            return None
        found = (json.loads(row[0]) if row[0] else None, row[1])
    _contracts[app_id] = (now_at + CONTRACT_SECONDS, build, found)
    return found


def forget_contract(app_id: str):
    """Asked again at the next check (after a build, say)"""
    _contracts.pop(app_id, None)


def requirements(user_id: str, app_id: str) -> list[dict]:
    """What each of the app's workflows needs of its server, step by step, and whether it has it"""
    contract = contract_for(app_id, user_id)
    found = []
    for workflow in store.app_workflows(user_id, app_id):
        for node in workflow["draft"].get("nodes", []):
            config = node.get("config") or {}
            if node.get("type") == "foreach" and config.get("step_type") == "app":
                config = config.get("step") or {}
            elif node.get("type") != "app":
                continue
            method, path = config.get("method") or "POST", config.get("path") or ""
            endpoint = nodes.contract_endpoint(contract[0], method, path) if contract and contract[0] else None
            found.append({"workflow": workflow["name"], "workflow_id": workflow["id"], "step": node.get("key"),
                          "method": method, "path": path, "follow": bool(config.get("follow")),
                          "in_contract": endpoint is not None, "job": bool(endpoint and endpoint.get("job")),
                          "unmet": nodes.contract_problems(config, *contract) if contract else []})
    return found


# --- Following a job the app runs ----------------------------------------------------------
#
# A request can start something that takes long in the app's server (reading sites, say). Then the
# app answers at once with where to ask about it: `status_url` in its JSON (or `job.status_url`), or
# a 202 with a Location header. That address answers {"status": "running" | "done" | "failed",
# "progress": …, "message": "…", "result": …, "error": "…"}, and may say `cancel_url`, which labb
# POSTs when the run is stopped. The step keeps running, and its run with it, until the job ends.

RUNNING = {"queued", "pending", "running", "started", "in_progress", "working", "active", "waiting"}
DONE = {"done", "succeeded", "success", "completed", "complete", "finished", "ok"}
FAILED = {"failed", "error", "errored", "cancelled", "canceled", "stopped", "crashed", "aborted"}
# How long the status address may not answer (while the app still runs) before the step fails
UNANSWERED_SECONDS = 120


class JobStopped(Exception):
    """The run was stopped while it followed the job"""


def app_path(address) -> str | None:
    """An address the app gave (a path, or a full URL of its own) as one of its /api/… paths"""
    if not isinstance(address, str) or not address.strip():
        return None
    parts = urlsplit(address.strip())
    path = parts.path + (f"?{parts.query}" if parts.query else "")
    return path if nodes.APP_PATH.match(path) else None


def job_address(answer, response: httpx.Response) -> str | None:
    """Where the app says to ask about the job it started"""
    if isinstance(answer, dict):
        for found in (answer.get("status_url"), (answer.get("job") or {}).get("status_url") if isinstance(answer.get("job"), dict) else None):
            if path := app_path(found):
                return path
    if response.status_code == 202:
        return app_path(response.headers.get("location"))
    return None


def _status_of(job) -> str:
    if not isinstance(job, dict):
        raise ValueError("The job's status address didn't answer JSON: it answers {\"status\": \"running\" | \"done\" | \"failed\", …}")
    status = str(job.get("status") or job.get("state") or "").strip().lower()
    if status in RUNNING:
        return "running"
    if status in DONE:
        return "done"
    if status in FAILED:
        return "failed"
    raise ValueError(f"The job's status is {status or 'missing'!r}: it's running, done or failed")


def follow(app_id: str, user_id: str, status_path: str, *, poll_seconds: float, stalled_minutes: float, job_minutes: float,
           stopped, report, headers: dict | None = None, sleep=time.sleep, clock=time.monotonic):
    """Ask the app how the job goes until it ends: its result when it's done; ValueError when it fails,
    stalls, takes too long, or the app stops answering; JobStopped (after cancelling it, if the app
    can) when `stopped()` says the run was stopped. `report(job)` gets each answer, to show it."""
    started = clock()
    last_change, last_seen, failures, cancel = started, None, 0, None
    allowed_failures = max(3, math.ceil(UNANSWERED_SECONDS / poll_seconds))

    def cancelled(why: Exception):
        if cancel:
            try:
                exchange(app_id, user_id, "POST", cancel, None, 30, headers)
            except ValueError:
                pass
        raise why

    while True:
        if stopped():
            cancelled(JobStopped())
        try:
            job, _ = exchange(app_id, user_id, "GET", status_path, None, min(60, max(10, poll_seconds * 3)), headers)
            failures = 0
        except ValueError as e:
            if " 404 " in str(e) or "answered 404" in str(e):
                raise ValueError(f"The app doesn't know the job any more ({status_path} answered 404): did it restart?")
            app = app_tools.owned(app_id, user_id) or {}
            if app.get("status") not in ("running", None) or app.get("detail"):
                raise ValueError(f"The app stopped while the job ran ({app.get('detail') or app.get('status')}): look at its logs")
            failures += 1
            if failures >= allowed_failures:
                raise ValueError(f"The job's status address hasn't answered for {UNANSWERED_SECONDS // 60} minutes: {e}")
            sleep(poll_seconds)
            continue
        status = _status_of(job)
        cancel = app_path(job.get("cancel_url")) or cancel
        report(job)
        if status == "done":
            return job["result"] if "result" in job else job
        if status == "failed":
            raise ValueError(f"The job failed: {job.get('error') or job.get('message') or 'the app said so'}")
        seen = json.dumps([job.get("progress"), job.get("message")], default=str)
        if seen != last_seen:
            last_seen, last_change = seen, clock()
        elif stalled_minutes and clock() - last_change > stalled_minutes * 60:
            cancelled(ValueError(f"The job has shown no progress for {stalled_minutes:g} minutes: it looks stuck"))
        if clock() - started > job_minutes * 60:
            cancelled(ValueError(f"The job took longer than {job_minutes:g} minutes"))
        sleep(poll_seconds)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --- The app's server starting them (/app-api) -----------------------------------------

app_api = APIRouter(prefix="/app-api")


class StartRun(BaseModel):
    inputs: dict = Field(default_factory=dict)
    # Wait this many seconds for it to end (0: answer at once, with its id to ask about later)
    wait: int = Field(0, ge=0, le=MAX_WAIT)


def inputs_of(definition: dict, user_id: str | None = None) -> list[dict]:
    """The Start step's inputs; a Model input with the models it may be (the owner's), for the app to pick from"""
    trigger = nodes.trigger_of(definition) or {}
    found = []
    for i in (trigger.get("config") or {}).get("inputs") or []:
        item = {k: i.get(k) for k in ("name", "label", "type", "required")}
        if i.get("type") == "model" and user_id:
            item["options"] = engine.usable_models(user_id)
        found.append(item)
    return found


def listed(workflow: dict) -> dict:
    published = store.get_version(workflow["id"], workflow["published_version"]) if workflow["published_version"] else None
    return {"id": workflow["id"], "name": workflow["name"], "description": workflow["description"],
            "published": published is not None, "enabled": workflow["enabled"],
            "inputs": inputs_of(published or workflow["draft"], workflow.get("owner_id"))}


def run_view(run: dict) -> dict:
    """A run as an app sees it: how it went, its result, and each step's output or error"""
    return {"id": run["id"], "workflow_id": run["workflow_id"], "status": run["status"], "result": run.get("result"),
            "error": run.get("error"), "queued_at": run.get("queued_at"), "finished_at": run.get("finished_at"),
            "steps": [{"key": s["key"], "status": s["status"], "output": s.get("output"), "error": s.get("error"),
                       # A job in the app the step follows: how it was going at the last look
                       **({"job": s["input"]["job"]} if isinstance(s.get("input"), dict) and s["input"].get("job") else {})}
                      for s in store.steps(run["id"])]}


def _apps_workflow(workflow_id: str, caller: dict) -> dict:
    workflow = store.get_workflow(workflow_id, caller["user_id"])
    if workflow is None or not workflow["mine"] or workflow.get("app_id") != caller["app_id"]:
        raise HTTPException(404, "This app has no such workflow")
    return workflow


@app_api.get("/workflows")
def list_for_app(caller: dict = Depends(app_keys.scope("workflows"))):
    """This app's workflows, with the inputs each one takes"""
    return [listed(w) for w in store.app_workflows(caller["user_id"], caller["app_id"])]


@app_api.post("/workflows/{workflow_id}/runs", status_code=202)
def start_for_app(workflow_id: str, body: StartRun, caller: dict = Depends(app_keys.scope("workflows"))):
    """Run its published version with these inputs, as the app's owner; with `wait`, until it ends"""
    workflow = _apps_workflow(workflow_id, caller)
    if not workflow["enabled"]:
        raise HTTPException(409, f"{workflow['name']} is turned off")
    try:
        run_id = engine.start(workflow, caller["user_id"], trigger="app", inputs=body.inputs)
    except engine.RunError as e:
        raise HTTPException(400, str(e))
    deadline = time.monotonic() + body.wait
    run = store.get_run(run_id)
    while body.wait and run["status"] not in ENDED + ("waiting",) and time.monotonic() < deadline:
        time.sleep(0.5)
        run = store.get_run(run_id)
    return run_view(run)


@app_api.get("/runs/{run_id}")
def run_for_app(run_id: str, caller: dict = Depends(app_keys.scope("workflows"))):
    run = store.get_run(run_id)
    if run is None:
        raise HTTPException(404, "There's no such run")
    _apps_workflow(run["workflow_id"], caller)
    return run_view(run)


# --- The app's page --------------------------------------------------------------------

page = APIRouter(prefix="/apps")


class NewWorkflow(BaseModel):
    name: str = Field("New workflow", min_length=1, max_length=80)
    description: str = Field("", max_length=300)


def owned_app(app_id: str, user: dict) -> dict:
    app = app_tools.owned(apps.checked(app_id), user["id"])
    if app is None:
        raise HTTPException(404, "No such app")
    return app


def summary(workflow: dict) -> dict:
    problems = nodes.check(workflow["draft"], engine.lookups(workflow["owner_id"], workflow))
    return {**{k: v for k, v in workflow.items() if k != "draft"}, "steps": len(workflow["draft"].get("nodes", [])),
            "problems": len(problems)}


@page.get("/{app_id}/workflows")
def list_on_page(app_id: str, user: dict = Depends(current_user)):
    owned_app(app_id, user)
    return [summary(w) for w in store.app_workflows(user["id"], app_id)]


LIVE = ("queued", "running", "waiting")


def run_summary(run: dict, workflow: dict) -> dict:
    """A run as the app's page lists it: where it is now, and the job it follows, if any"""
    labels = {n["id"]: n.get("label") or n["key"] for n in (run.get("definition") or {}).get("nodes", [])}
    current = next((s for s in store.steps(run["id"]) if s["status"] in ("running", "waiting")), None)
    job = (current.get("input") or {}).get("job") if current and isinstance(current.get("input"), dict) else None
    return {"id": run["id"], "workflow_id": workflow["id"], "workflow": workflow["name"], "status": run["status"],
            "trigger": run["trigger"], "queued_at": run["queued_at"], "started_at": run.get("started_at"),
            "finished_at": run.get("finished_at"), "error": run.get("error"),
            "step": labels.get(current["node_id"], current["key"]) if current else None,
            "job": {k: job.get(k) for k in ("status", "progress", "message", "started_at", "checked_at")} if job else None}


@page.get("/{app_id}/workflow-runs")
def runs_on_page(app_id: str, user: dict = Depends(current_user)):
    """The app's workflows' runs: those going now, and the last few that ended"""
    owned_app(app_id, user)
    live, ended = [], []
    for workflow in store.app_workflows(user["id"], app_id):
        for run in store.list_runs(workflow["id"], limit=20):
            (live if run["status"] in LIVE else ended).append(run_summary(run, workflow))
    ended.sort(key=lambda r: r["finished_at"] or r["queued_at"], reverse=True)
    return {"live": sorted(live, key=lambda r: r["queued_at"]), "ended": ended[:10]}


@page.post("/{app_id}/workflows", status_code=201)
def make_on_page(app_id: str, body: NewWorkflow, user: dict = Depends(current_user)):
    """A new, empty workflow of this app's, to open in the builder"""
    owned_app(app_id, user)
    workflow_id = make(user["id"], app_id, body.name.strip(), body.description.strip(), templates.blank())
    return summary(store.get_workflow(workflow_id, user["id"]))


def app_deleted(user_id: str, app_id: str, delete: bool) -> int:
    """The app is gone: its workflows go too (their runs stopped), or stay as plain workflows,
    whose App request steps then say they need an app. How many there were."""
    if not delete:
        return store.unlink_app(user_id, app_id)
    gone = store.app_workflows(user_id, app_id)
    for workflow in gone:
        for run_id in store.delete_workflow(workflow["id"]):
            engine.stop(run_id)
    return len(gone)


def make(user_id: str, app_id: str, name: str, description: str, definition: dict, emoji: str = "⚙️") -> str:
    """A workflow of the app's (the caller checked the app is the user's)"""
    if store.count_workflows(user_id) >= (most := limits.get("workflows_per_person")):
        raise HTTPException(400, f"You have {most} workflows already; delete one first")
    return store.insert_workflow(user_id, name, emoji, description, definition, False, app_id=app_id)
