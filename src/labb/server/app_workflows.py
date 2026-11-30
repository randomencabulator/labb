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
import time

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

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
        return response.json() if len(response.content) <= MAX_ANSWER else text
    except ValueError:
        return text


# --- The app's server starting them (/app-api) -----------------------------------------

app_api = APIRouter(prefix="/app-api")


class StartRun(BaseModel):
    inputs: dict = Field(default_factory=dict)
    # Wait this many seconds for it to end (0: answer at once, with its id to ask about later)
    wait: int = Field(0, ge=0, le=MAX_WAIT)


def inputs_of(definition: dict) -> list[dict]:
    trigger = nodes.trigger_of(definition) or {}
    return [{k: i.get(k) for k in ("name", "label", "type", "required")} for i in (trigger.get("config") or {}).get("inputs") or []]


def listed(workflow: dict) -> dict:
    published = store.get_version(workflow["id"], workflow["published_version"]) if workflow["published_version"] else None
    return {"id": workflow["id"], "name": workflow["name"], "description": workflow["description"],
            "published": published is not None, "enabled": workflow["enabled"],
            "inputs": inputs_of(published or workflow["draft"])}


def run_view(run: dict) -> dict:
    """A run as an app sees it: how it went, its result, and each step's output or error"""
    return {"id": run["id"], "workflow_id": run["workflow_id"], "status": run["status"], "result": run.get("result"),
            "error": run.get("error"), "queued_at": run.get("queued_at"), "finished_at": run.get("finished_at"),
            "steps": [{"key": s["key"], "status": s["status"], "output": s.get("output"), "error": s.get("error")}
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
