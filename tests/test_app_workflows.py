"""Workflows that belong to an app (server/app_workflows.py) and the workflow MCP server that makes
them (server/studio/mcp_server.py): App request steps call the app's server, the app's server runs
them through /app-api, and the chat's model makes them with the same checks the builder shows."""

import json
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from labb.server import app as server
from labb.server import app_keys, app_tools, auth
from labb.server.studio import engine, mcp_server, nodes, store
from labb.tools import app_workflows as toolset, tools_by_name, toolset_of

from test_studio import finished, flow, node, step_of

APP, OTHER = "a1b2c3d4e5f6", "0f0f0f0f0f0f"
JSON = {"Accept": "application/json"}


@pytest.fixture
def owner(accounts, monkeypatch):
    """Someone with the app APP; OTHER is someone else's"""
    user = auth.create_user(f"u{uuid4().hex[:10]}", "a-password")
    key, _ = auth.create_key(user["id"], "laptop")
    apps_of = {APP: user["id"], OTHER: "someone-else"}

    def owned(app_id, user_id):
        if apps_of.get(app_id) != user_id:
            return None
        return {"id": app_id, "status": "running", "detail": "", "upstream": f"http://labb-app-{app_id}:8080"}

    monkeypatch.setattr(app_tools, "owned", owned)
    return user, TestClient(server.app, headers={"Authorization": f"Bearer {key}", **JSON})


@pytest.fixture
def app_server(monkeypatch):
    """The app's server: answers every request with what it got"""
    seen = []

    def request(method, url, headers=None, timeout=None, json=None, **kwargs):
        seen.append({"method": method, "url": url, "json": json, "headers": headers or {}})
        return httpx.Response(201, json={"saved": json}, request=httpx.Request(method, url))

    monkeypatch.setattr(httpx, "request", request)
    return seen


def mcp(user: dict, tool: str, app: str = APP, **args) -> str:
    return mcp_server.call(user["id"], app, tool, args)


STEPS = [
    {"key": "trigger", "type": "trigger", "config": {"inputs": [{"name": "title", "label": "Title", "type": "text"}]}},
    {"key": "save", "type": "app", "label": "Save it", "config": {"method": "POST", "path": "/api/items",
                                                                   "body": '{"title": "{{trigger.title}}"}'}},
    {"key": "done", "type": "respond", "config": {"value": "{{save.saved.title}}"}},
]
CONNECTIONS = [{"source": "trigger", "target": "save"}, {"source": "save", "target": "done"}]


def test_app_request_steps_are_checked():
    bad = flow(node("save", "app", path="/admin"), ("trigger", "save"))
    assert any("starting /api/" in p["message"] for p in nodes.check(bad))
    templated = flow(node("save", "app", path="/api/items/{{trigger.id}}"), ("trigger", "save"),
                     inputs=[{"name": "id", "type": "text"}])
    assert nodes.check(templated) == []
    # Only an app's workflows have an app to call
    assert any("app's workflows" in p["message"] for p in nodes.check(templated, nodes.Lookups(app=False)))
    assert nodes.check(templated, nodes.Lookups(app=True)) == []


def test_the_tools_come_from_the_mcp_server_and_only_for_an_apps_chat(owner):
    names = {t.name for t in toolset.TOOLS}
    assert {"workflow_guide", "create_workflow", "edit_workflow", "run_workflow", "publish_workflow"} <= names
    assert all(toolset_of[n] == "app_workflows" and n in tools_by_name for n in names)
    from labb.tools import offered_for
    assert "app_workflows" in offered_for({"configurable": {"user_id": owner[0]["id"], "app": {"id": APP}}})
    assert "app_workflows" not in (offered_for({"configurable": {"user_id": owner[0]["id"]}}) or set())
    # Called without an app's chat, it says so
    assert tools_by_name["list_app_workflows"].invoke({}, {"configurable": {"user_id": owner[0]["id"]}}).startswith("Error")


def test_the_chat_makes_tries_changes_and_publishes_a_workflow(owner, app_server):
    user, client = owner
    assert "App request" in mcp(user, "workflow_guide") or '"app"' in mcp(user, "workflow_guide")
    made = json.loads(mcp(user, "create_workflow", name="Save items", steps=STEPS, connections=CONNECTIONS))
    assert made["problems"] == [] and [s["key"] for s in made["steps"]] == ["trigger", "save", "done"]
    workflow = store.get_workflow(made["id"])
    assert workflow["app_id"] == APP
    # Laid out for the builder, which opens it like any other
    assert len({(n["position"]["x"], n["position"]["y"]) for n in workflow["draft"]["nodes"]}) == 3
    opened = client.get(f"/studio/workflows/{made['id']}").json()
    assert opened["app_id"] == APP and opened["problems"] == []

    tried = json.loads(mcp(user, "run_workflow", workflow_id=made["id"], inputs={"title": "Milk"}, wait=10))
    assert tried["status"] == "done" and tried["result"] == "Milk"
    assert app_server[-1]["url"] == f"http://labb-app-{APP}:8080/api/items" and app_server[-1]["json"] == {"title": "Milk"}
    assert app_server[-1]["headers"]["X-Labb-Run"] == tried["id"]

    edited = json.loads(mcp(user, "edit_workflow", workflow_id=made["id"], edits=[
        {"op": "update", "key": "save", "config": {"path": "/api/lists/{{trigger.title}}"}},
        {"op": "update", "key": "nothing_here", "label": "x"}]))
    assert edited["changes"] and edited["notes"]
    assert store.get_workflow(made["id"])["draft"]["nodes"][1]["config"]["path"] == "/api/lists/{{trigger.title}}"
    # The person's own layout stays
    assert [n["position"] for n in store.get_workflow(made["id"])["draft"]["nodes"]] == \
           [n["position"] for n in workflow["draft"]["nodes"]]

    assert "version 1" in mcp(user, "publish_workflow", workflow_id=made["id"])
    listed = json.loads(mcp(user, "list_app_workflows"))
    assert [(w["id"], w["published_version"]) for w in listed] == [(made["id"], 1)]


def test_what_the_chat_writes_wrong_comes_back_to_fix(owner):
    user, _ = owner
    made = json.loads(mcp(user, "create_workflow", name="Broken", connections=[{"source": "trigger", "target": "ask"}],
                          steps=[{"key": "ask", "type": "prompt", "config": {"prompt": "{{later}}"}},
                                 {"key": "x", "type": "teleport"}]))
    assert any("teleport" in n for n in made["notes"])
    assert any(p["step"] == "ask" and "later" in p["problem"] for p in made["problems"])
    assert mcp(user, "publish_workflow", workflow_id=made["id"]).startswith("Error")


def test_other_apps_and_people_are_out_of_reach(owner, accounts):
    user, client = owner
    made = json.loads(mcp(user, "create_workflow", name="Mine", steps=STEPS, connections=CONNECTIONS))
    # The same person in another app's chat, or someone else's app
    assert mcp(user, "read_workflow", app=OTHER, workflow_id=made["id"]).startswith("Error")
    assert mcp(user, "create_workflow", app=OTHER, name="X", steps=STEPS, connections=CONNECTIONS).startswith("Error")
    other = accounts["member"][0]
    assert mcp(other, "read_workflow", workflow_id=made["id"]).startswith("Error")
    assert client.get(f"/apps/{OTHER}/workflows").status_code == 404


def test_a_workflow_without_an_app_cant_call_one(owner):
    _, client = owner
    definition = flow(node("save", "app", path="/api/items"), ("trigger", "save"))
    workflow = client.post("/studio/workflows", json={"name": "Loose", "draft": definition}).json()
    assert any("app's workflows" in p["message"] for p in workflow["problems"])
    assert client.post(f"/studio/workflows/{workflow['id']}/runs", json={"inputs": {}, "draft": True}).status_code == 400


def test_an_app_that_doesnt_answer_well_fails_the_step(owner, monkeypatch):
    user, _ = owner
    made = json.loads(mcp(user, "create_workflow", name="Fails", steps=STEPS, connections=CONNECTIONS))
    monkeypatch.setattr(httpx, "request", lambda method, url, **kw: httpx.Response(500, text="boom", request=httpx.Request(method, url)))
    run = finished(engine.start(store.get_workflow(made["id"]), user["id"], trigger="test", inputs={"title": "x"}, draft=True))
    assert run["status"] == "failed" and "500" in step_of(run, "save")["error"] and "boom" in step_of(run, "save")["error"]


def test_the_apps_page_lists_and_makes_them(owner):
    user, client = owner
    made = client.post(f"/apps/{APP}/workflows", json={"name": "From the page"})
    assert made.status_code == 201 and made.json()["app_id"] == APP
    assert [w["name"] for w in client.get(f"/apps/{APP}/workflows").json()] == ["From the page"]
    # It's an ordinary workflow to the builder, which changes it with the same API
    changed = client.patch(f"/studio/workflows/{made.json()['id']}", json={"name": "Renamed"}).json()
    assert changed["name"] == "Renamed" and changed["app_id"] == APP


def test_the_apps_server_runs_its_published_workflows(owner, app_server):
    user, _ = owner
    made = json.loads(mcp(user, "create_workflow", name="Save items", steps=STEPS, connections=CONNECTIONS))
    app = TestClient(server.app, headers={"Authorization": f"Bearer {app_keys.make(APP, user['id'], ['workflows'])}", **JSON})
    listed = app.get("/app-api/workflows").json()
    assert listed == [{"id": made["id"], "name": "Save items", "description": "", "published": False, "enabled": True,
                       "inputs": [{"name": "title", "label": "Title", "type": "text", "required": False}]}]
    # Only what's published runs
    assert app.post(f"/app-api/workflows/{made['id']}/runs", json={"inputs": {"title": "Tea"}}).status_code == 400
    mcp(user, "publish_workflow", workflow_id=made["id"])
    ran = app.post(f"/app-api/workflows/{made['id']}/runs", json={"inputs": {"title": "Tea"}, "wait": 10})
    assert ran.status_code == 202 and ran.json()["status"] == "done" and ran.json()["result"] == "Tea"
    assert app.get(f"/app-api/runs/{ran.json()['id']}").json()["steps"][1]["output"] == {"saved": {"title": "Tea"}}
    assert store.get_run(ran.json()["id"])["trigger"] == "app"

    # Without the scope, or as another app, it's not there
    unscoped = TestClient(server.app, headers={"Authorization": f"Bearer {app_keys.make(APP, user['id'], ['ask'])}", **JSON})
    assert unscoped.get("/app-api/workflows").status_code == 403
    other = TestClient(server.app, headers={"Authorization": f"Bearer {app_keys.make(OTHER, user['id'], ['workflows'])}", **JSON})
    assert other.get("/app-api/workflows").json() == []
    assert other.post(f"/app-api/workflows/{made['id']}/runs", json={}).status_code == 404
    assert other.get(f"/app-api/runs/{ran.json()['id']}").status_code == 404


@pytest.fixture
def spawner_deletes(monkeypatch):
    """The spawner, removing the app when asked"""
    from labb.server import apps
    monkeypatch.setattr(apps, "SPAWNER_URL", "http://spawner:4100")
    monkeypatch.setattr(apps, "client", httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(204))))


@pytest.mark.parametrize("choice", ["delete", "keep", None])
def test_removing_the_app_deletes_or_keeps_its_workflows_as_asked(owner, app_server, spawner_deletes, choice):
    user, client = owner
    mine = json.loads(mcp(user, "create_workflow", name="Save items", steps=STEPS, connections=CONNECTIONS))["id"]
    loose = client.post("/studio/workflows", json={"name": "Not the app's"}).json()["id"]
    run = engine.start(store.get_workflow(mine), user["id"], trigger="test", inputs={"title": "x"}, draft=True)
    finished(run)
    removed = client.delete(f"/apps/{APP}" + (f"?workflows={choice}" if choice else ""))
    assert removed.status_code == 204
    if choice == "delete":
        assert store.get_workflow(mine) is None and store.get_run(run) is None
    else:
        # Kept (also when not said): a plain workflow now, whose App request step needs an app
        kept = client.get(f"/studio/workflows/{mine}").json()
        assert kept["app_id"] is None and any("app's workflows" in p["message"] for p in kept["problems"])
    assert store.get_workflow(loose) is not None
    assert client.delete(f"/apps/{APP}?workflows=everything").status_code == 422
