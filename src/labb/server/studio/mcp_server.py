"""The workflow MCP server: how a model makes an app's workflows (server/app_workflows.py). Its
tools are Studio's own: drafts are cleaned by describe.normalize, edits made by assist.apply and
checked by nodes.check, so what the model writes is what the builder opens, draws and lets the
person change.

It's for labb's own model, in the app's chat: `toolset_tools` gives its tools as LangChain tools
(the `app_workflows` toolset, tools/app_workflows.py), and each call opens an in-memory MCP session
to the one server, as the chat's user and app (`_caller`, a context variable the session's tasks
inherit). A tool only reaches that user's workflows of that app. Nothing listens on the network."""

import asyncio
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import StructuredTool
from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import ToolAnnotations

from labb.mcp_client import result_text
from labb.server import auth
from labb.server.studio import assist, describe, engine, nodes, routes, store, triggers

NAME = "labb-workflows"
CALL_SECONDS = 180
# A run's outputs, as a tool shows them, at most
MAX_SHOWN = 20_000
READ_ONLY = ToolAnnotations(readOnlyHint=True)
# Whose call it is: (user id, app id), set by `call` for the session it opens
_caller: ContextVar[tuple[str | None, str | None]] = ContextVar("workflow_mcp_caller", default=(None, None))

GUIDE_EXTRA = """
This workflow belongs to an app, so it can work with the app's own server:

- An "app" step (App request) calls the app's server: {"method": "POST", "path": "/api/…", "body": …}.
  Its output is what the server answers (JSON when it answers JSON). The path starts /api/ and may use
  {{references}}; a body that's one {{reference}} keeps its type, e.g. "{{summary}}".
- Workflows REQUIRE what they call of the app's server: its server answers GET /api/workflow-contract with
  {"endpoints": [{"method": "POST", "path": "/api/scrape", "job": true, "description": "..."}, ...],
   "jobs": {"status": "/api/jobs/{id}", "cancel": "/api/jobs/{id}/cancel"}}, listing every endpoint a workflow
  calls ({name} parts match any value). A step whose endpoint isn't there, or that doesn't follow an endpoint
  the contract calls a job (or follows one that isn't), is a problem: the workflow is broken and doesn't run.
  app_requirements lists what each workflow needs and what's unmet. When something is unmet, the fix is in
  the app's server: add the endpoint, the job and its status address, and the contract (then build_app, and
  check app_requirements again), not to drop the step.
- Something that takes long in the app (reading sites, a big import) is a job the step follows: set
  "follow": true. The workflow then stays running, showing the job's progress, until the job ends; it
  must not end as soon as the job is started. The app's endpoint starts the job in the background and
  answers at once with {"status_url": "/api/jobs/<id>"} (or 202 and a Location header); that address
  answers {"status": "running" | "done" | "failed", "progress": "40 of 120 articles", "message": "Reading
  telegrafi", "result": {...} (when done), "error": "..." (when failed), "cancel_url": "/api/jobs/<id>/cancel"
  (optional: labb POSTs it when the run is stopped)}. The step's output is the job's "result". It fails if
  the job fails, if the app stops, if the status address stops answering, if progress and message don't
  change for "stalled_minutes" (15), or after "job_minutes" (360); "poll_seconds" (10) is how often it asks.
  Keep the job's state where the status address can read it (/data or the database), and update its
  progress as it goes.
- The app's server starts a published workflow with labb's API (the app's "workflows" access, turned on
  on its page): POST {LABB_URL}/app-api/workflows/<id>/runs with {"inputs": {...}, "wait": 60} and
  "Authorization: Bearer {LABB_API_KEY}", and reads a run with GET /app-api/runs/<id>. Its inputs are
  the Start step's inputs, by name; the run's "result" is its Result step's value.
- When the app should pick the model a step uses (per run), give the Start step an input of type "model"
  (e.g. {"name": "model", "type": "model"}) and set the step's "model" to "{{trigger.model}}". The app
  passes "provider:model" in that input (empty: the default model); GET /app-api/workflows lists, for
  each Model input, its "options": the models it may be. Anything else is refused when the run starts.

Build it in small steps: create_workflow with the steps you need, read the problems it gives back and
fix them with edit_workflow, test it with run_workflow (the draft), then publish_workflow so the app can
run it. Prefer edit_workflow to replace_workflow: edits keep the person's own layout and changes."""


class ToolError(ValueError):
    """What a tool says went wrong"""


def _json(value) -> str:
    text = json.dumps(value, indent=1, default=str, ensure_ascii=False)
    return text if len(text) <= MAX_SHOWN else text[:MAX_SHOWN] + "\n… (cut)"


def _problems(workflow: dict, definition: dict | None = None) -> list[dict]:
    """What's wrong with it, by step key (the builder's are by node id)"""
    definition = definition if definition is not None else workflow["draft"]
    keys = {n["id"]: n["key"] for n in definition.get("nodes", [])}
    return [{"step": keys.get(p["node"]), "problem": p["message"]}
            for p in nodes.check(definition, engine.lookups(workflow["owner_id"], workflow))]


def _seen(workflow: dict) -> dict:
    return {"id": workflow["id"], "name": workflow["name"], "description": workflow["description"],
            "published_version": workflow["published_version"], "enabled": workflow["enabled"],
            **assist.as_seen(workflow["draft"]), "problems": _problems(workflow)}


def _view_run(run: dict) -> dict:
    from labb.server import app_workflows
    return app_workflows.run_view(run)


def build() -> FastMCP:
    """The server. Each call is for the user and app in `_caller`, which `call` sets"""

    # FastMCP sets up logging for itself (logging.basicConfig): keep the server's as it was
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    server = FastMCP(NAME, instructions="Make, change, test and publish the workflows of the app this chat belongs to.",
                     log_level="WARNING")
    root.handlers[:] = handlers
    root.setLevel(level)

    def user() -> dict:
        user_id, app_id = _caller.get()
        found = auth.get_user(user_id) if user_id else None
        if found is None or not app_id:
            raise ToolError("this only works in the chat of one of your apps")
        return found

    def choices() -> describe.Choices:
        return describe.choices_for(user())

    def workflow_of(workflow_id: str) -> dict:
        user()
        workflow = store.get_workflow(str(workflow_id), _caller.get()[0])
        if workflow is None or not workflow["mine"] or workflow.get("app_id") != _caller.get()[1]:
            raise ToolError(f"this app has no workflow {workflow_id}: list_app_workflows lists them")
        return workflow

    def save(workflow: dict, definition: dict, **fields) -> dict:
        if len(json.dumps(definition)) > routes.MAX_DEFINITION:
            raise ToolError("that workflow is too big")
        store.update_workflow(workflow["id"], draft={"nodes": definition["nodes"], "edges": definition["edges"]}, **fields)
        return store.get_workflow(workflow["id"], _caller.get()[0])

    def drafted(steps, connections) -> tuple[dict, list[str]]:
        if not isinstance(steps, list) or not steps:
            raise ToolError("steps is a list of steps, each {key, type, label, config}")
        definition = describe.normalize({"nodes": steps, "edges": connections or []}, choices())
        dropped = [str(s.get("type")) for s in steps if not isinstance(s, dict) or s.get("type") not in nodes.CATALOG]
        notes = [f"There's no kind of step called {t}: left out (workflow_guide lists them)" for t in dropped]
        made = {(c.get("source"), c.get("target")) for c in connections or [] if isinstance(c, dict)}
        if len(definition["edges"]) < len(made):
            notes.append("Some connections name steps that aren't there, or a step and itself: left out")
        return definition, notes

    @server.tool(annotations=READ_ONLY)
    def workflow_guide() -> str:
        """How to write a workflow: the kinds of steps and their settings, {{references}}, connections, the
        user's agents, skills and actions, and how a workflow works with this app's server. Read it first."""
        return describe.system_prompt(choices()) + "\n" + GUIDE_EXTRA

    @server.tool(annotations=READ_ONLY)
    def list_app_workflows() -> str:
        """This app's workflows: id, name, whether published, and how many problems each draft has."""
        user()
        found = [{"id": w["id"], "name": w["name"], "description": w["description"],
                  "published_version": w["published_version"], "enabled": w["enabled"],
                  "steps": len(w["draft"].get("nodes", [])), "problems": len(_problems(w))}
                 for w in store.app_workflows(_caller.get()[0], _caller.get()[1])]
        return _json(found) if found else "This app has no workflows yet."

    @server.tool(annotations=READ_ONLY)
    def app_requirements() -> str:
        """What this app's workflows require of its server, step by step, and what it doesn't offer yet (`unmet`):
        each App request needs its endpoint in the app's workflow contract (GET /api/workflow-contract), and an
        endpoint that starts a job needs Follow the job and the job status address. A workflow with unmet
        requirements is broken (it doesn't run): build what's missing in the server, build the app, and check here
        again. Asks the app afresh."""
        user()
        from labb.server import app_workflows
        user_id, app_id = _caller.get()
        app_workflows.forget_contract(app_id)
        contract = app_workflows.contract_for(app_id, user_id)
        rows = app_workflows.requirements(user_id, app_id)
        return _json({
            "contract": contract[0] if contract else None,
            "contract_problem": (contract[1] if contract else "the app isn't running, so its contract couldn't be read"),
            "requirements": rows, "unmet": sum(len(r["unmet"]) for r in rows), "how": nodes.CONTRACT_HELP,
        })

    @server.tool(annotations=READ_ONLY)
    def read_workflow(workflow_id: str) -> str:
        """One of this app's workflows as it is now (the person may have changed it in the builder): its
        steps by key, connections, and what's wrong with it."""
        return _json(_seen(workflow_of(workflow_id)))

    @server.tool()
    def create_workflow(name: str, steps: list[dict], connections: list[dict], description: str = "") -> str:
        """Make a new workflow of this app's. steps: [{"key", "type", "label", "config"}], one of them
        {"key": "trigger", "type": "trigger"} (its config.inputs are what it's run with); connections:
        [{"source": key, "target": key, "handle": null}] (a condition's "true"/"false" or choice, an
        approval's "approved"/"rejected"). Gives back its id, as saved, and its problems to fix."""
        account = user()
        from labb.server import app_tools
        if app_tools.owned(_caller.get()[1], account["id"]) is None:
            raise ToolError("this chat's app isn't there any more")
        name = name.strip()[:routes.MAX_NAME]
        if not name:
            raise ToolError("a workflow needs a name")
        definition, notes = drafted(steps, connections)
        from labb.server import app_workflows
        workflow_id = app_workflows.make(account["id"], _caller.get()[1], name, description.strip()[:routes.MAX_DESCRIPTION], definition)
        seen = _seen(store.get_workflow(workflow_id, _caller.get()[0]))
        return _json({**seen, "notes": notes} if notes else seen)

    @server.tool()
    def edit_workflow(workflow_id: str, edits: list[dict]) -> str:
        """Change a workflow, keeping everything else (and the person's layout) as it is. Each edit is one of:
        {"op": "update", "key": step, "config": {changed settings}, "label": new name};
        {"op": "add", "step": {"type", "key", "label", "config"}, "after": key, "handle": way out of that step};
        {"op": "remove", "key": step}; {"op": "connect" | "disconnect", "source": key, "target": key, "handle": …}.
        Gives back what changed, the workflow as saved and its problems."""
        workflow = workflow_of(workflow_id)
        if not isinstance(edits, list) or not edits:
            raise ToolError("edits is a list of edits")
        changed, changes = assist.apply(workflow["draft"], edits, choices())
        saved = save(workflow, changed) if changes else workflow
        result = {"changes": [c["text"] for c in changes], **_seen(saved)}
        if len(changes) < len(edits):
            result["notes"] = [f"{len(edits) - len(changes)} edit(s) changed nothing: check the keys and ops "
                               "(read_workflow shows them)"]
        return _json(result)

    @server.tool()
    def replace_workflow(workflow_id: str, steps: list[dict], connections: list[dict], name: str = "",
                         description: str = "") -> str:
        """Write a workflow over again from scratch (steps and connections as for create_workflow); the
        steps are laid out again. For a few changes use edit_workflow."""
        workflow = workflow_of(workflow_id)
        definition, notes = drafted(steps, connections)
        fields = {}
        if name.strip():
            fields["name"] = name.strip()[:routes.MAX_NAME]
        if description.strip():
            fields["description"] = description.strip()[:routes.MAX_DESCRIPTION]
        seen = _seen(save(workflow, definition, **fields))
        return _json({**seen, "notes": notes} if notes else seen)

    @server.tool()
    def publish_workflow(workflow_id: str) -> str:
        """Make the draft the version that runs: on its schedule, webhook, and when the app's server starts it."""
        workflow = workflow_of(workflow_id)
        if problems := _problems(workflow):
            raise ToolError(f"fix this first: {problems[0]['problem']}" + (f" (step {problems[0]['step']})" if problems[0]["step"] else ""))
        from labb.server import tasks
        try:
            definition = triggers.clean_schedule(workflow["draft"], tasks.utcnow())
        except tasks.TaskError as e:
            raise ToolError(f"the schedule: {e}")
        version = store.add_version(workflow["id"], definition)
        store.update_workflow(workflow["id"], draft=definition)
        triggers.plan(workflow["id"])
        return f"Published {workflow['name']} as version {version}: the app's server can run it now."

    @server.tool()
    async def run_workflow(workflow_id: str, inputs: dict | None = None, draft: bool = True, wait: int = 60) -> str:
        """Run a workflow to try it: the draft (or the published version, draft=false) with these inputs,
        waiting up to `wait` seconds (at most 170) for it to end. Gives back its status, result and each
        step's output or error; workflow_run asks about it later."""
        workflow = workflow_of(workflow_id)
        try:
            run_id = engine.start(workflow, _caller.get()[0], trigger="test" if draft else "manual", inputs=inputs or {}, draft=draft)
        except engine.RunError as e:
            raise ToolError(str(e))
        run = store.get_run(run_id)
        for _ in range(max(0, min(int(wait), 170)) * 2):
            if run["status"] in ("done", "failed", "stopped", "waiting"):
                break
            await asyncio.sleep(0.5)
            run = store.get_run(run_id)
        return _json(_view_run(run))

    @server.tool(annotations=READ_ONLY)
    def workflow_run(run_id: str) -> str:
        """A run of one of this app's workflows, as it is now: status, result, each step's output or error."""
        run = store.get_run(str(run_id))
        if run is None:
            raise ToolError("there's no such run")
        workflow_of(run["workflow_id"])
        return _json(_view_run(run))

    return server


# --- For labb's model --------------------------------------------------------------------

server = build()
_pool = ThreadPoolExecutor(4, thread_name_prefix="workflow-mcp")


def _wait(coroutine, timeout: float = CALL_SECONDS):
    """Run it on an event loop of its own: the tools are called from the reply's thread"""
    return _pool.submit(asyncio.run, coroutine).result(timeout)


async def _call(user_id: str, app_id: str, name: str, args: dict, of: FastMCP) -> str:
    # Set before the session starts, so the server's tasks (made inside it) see it
    _caller.set((user_id, app_id))
    async with create_connected_server_and_client_session(of) as session:
        result = await session.call_tool(name, args)
    text = result_text([block.model_dump() for block in result.content])
    return f"Error: {text}" if result.isError else text


def call(user_id: str, app_id: str, name: str, args: dict, of: FastMCP | None = None) -> str:
    """One of the server's tools (or another of labb's in-process ones, `of`), for this user and app, over an
    in-memory MCP session"""
    return _wait(_call(user_id, app_id, name, args, of or server))


def _runner(name: str, of: FastMCP):
    def run(config: RunnableConfig, **args) -> str:
        configurable = (config or {}).get("configurable") or {}
        app, user_id = configurable.get("app"), configurable.get("user_id")
        if not app or not user_id:
            return "Error: this only works in the chat of one of your apps, on its page."
        return call(user_id, app["id"], name, args, of)
    return run


def toolset_tools(of: FastMCP | None = None) -> list[StructuredTool]:
    """The server's tools as LangChain tools, for the app_workflows toolset (or another in-process server's,
    `of`, for its toolset: app_database's)"""
    of = of or server

    async def listing():
        async with create_connected_server_and_client_session(of) as session:
            return (await session.list_tools()).tools

    return [StructuredTool(name=t.name, description=t.description or "", args_schema=t.inputSchema, func=_runner(t.name, of),
                           metadata={"read_only": bool(t.annotations and t.annotations.readOnlyHint)})
            for t in _wait(listing(), 30)]
