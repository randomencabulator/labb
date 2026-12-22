"""The app database MCP server (server/app_database_mcp.py): the model in an app's chat turns on the
app's database and its API, through the spawner as the chat's user, as the page does."""

import httpx
import pytest

from labb.server import app as server  # noqa: F401  (registers the toolset's tools, as at the server's start)
from labb.server import app_database_mcp, app_tools
from labb.server.studio import mcp_server
from labb.tools import offered_for, tools_by_name, toolset_of

APP, OTHER, ME = "a1b2c3d4e5f6", "0f0f0f0f0f0f", "me"


class FakeSpawner:
    """One app's database and API, as the spawner keeps them"""

    def __init__(self):
        self.database = self.api = False
        self.signups = True
        self.migrations_fail = False
        self.calls = []

    def state(self):
        if not self.database:
            return {"available": True, "enabled": False}
        return {"available": True, "enabled": True, "name": f"app_{APP}", "size": 8_000_000, "limit": 500_000_000,
                "api": {"enabled": self.api, "port": 9200, "status": "running" if self.api else None,
                        "signups": self.signups if self.api else None},
                "tables": [{"schema": "public", "name": "items", "kind": "table", "rows": 0, "columns": []}] if self.database else [],
                "migrations": [{"name": "0001_items.sql"}], "pending": []}

    def call(self, method, path, user_id, timeout=60, **kwargs):
        self.calls.append((method, path, user_id))
        request = httpx.Request(method, "http://spawner" + path)
        if not path.startswith(f"/apps/{APP}/") or user_id != ME:
            raise ValueError("No such app")
        rest = path.removeprefix(f"/apps/{APP}")
        if rest == "/database" and method == "GET":
            return httpx.Response(200, json=self.state(), request=request)
        if rest == "/database" and method == "POST":
            if self.database:
                raise ValueError("It has a database already")
            self.database = True
            migrated = {"ok": False, "log": "ERROR: syntax error at or near \"TABL\"", "error": "0002_bad.sql failed"} \
                if self.migrations_fail else {"ok": True, "log": "", "error": None}
            return httpx.Response(200, json={**self.state(), "app": {"id": APP}, "migrated": migrated}, request=request)
        if rest == "/api" and method == "POST":
            if not self.database:
                raise ValueError("It needs a database first")
            self.api = True
            return httpx.Response(200, json=self.state(), request=request)
        if rest == "/api" and method == "PATCH":
            if not self.api:
                raise ValueError("It has no API")
            self.signups = kwargs["json"]["signups"]
            return httpx.Response(200, json=self.state(), request=request)
        raise AssertionError(f"not faked: {method} {path}")


@pytest.fixture
def spawner(monkeypatch):
    fake = FakeSpawner()
    monkeypatch.setattr(app_tools, "call", fake.call)
    return fake


def mcp(tool: str, app: str = APP, user: str = ME, **args) -> str:
    return mcp_server.call(user, app, tool, args, app_database_mcp.server)


def in_chat(tool: str, **args) -> str:
    return tools_by_name[tool].invoke(args, {"configurable": {"user_id": ME, "app": {"id": APP}}})


def test_the_chat_turns_on_the_database_then_its_api(spawner):
    assert "has no database of its own" in mcp("database_status")
    # Not the API before the database
    assert mcp("turn_on_database_api").startswith("Error") and "turn_on_database first" in mcp("turn_on_database_api")
    made = mcp("turn_on_database")
    assert "Turned on its database" in made and "DATABASE_URL" in made and "Its API is off" in made
    assert "public.items" in made and "0001_items.sql" in made
    # Twice is refused, by the spawner, as an error the model reads
    assert "has a database already" in mcp("turn_on_database")
    api = mcp("turn_on_database_api", signups=False)
    assert "Its API is on" in api and "may not sign up" in api and spawner.signups is False
    # Turned on again: nothing new is made, only what's asked changes
    assert spawner.calls.count(("POST", f"/apps/{APP}/api", ME)) == 1
    assert "may sign up" in mcp("allow_database_signups", allowed=True) and spawner.signups


def test_a_failed_migration_is_said(spawner):
    spawner.migrations_fail = True
    made = mcp("turn_on_database")
    assert "migrations failed: 0002_bad.sql failed" in made and "syntax error" in made and "build_app" in made


def test_only_the_chats_own_app(spawner):
    assert "No such app" in mcp("turn_on_database", app=OTHER)
    assert "No such app" in mcp("turn_on_database", user="someone-else")
    assert not spawner.database
    assert mcp("database_status", app="", user=ME).startswith("Error")


def test_its_tools_are_the_app_chats_only(spawner):
    assert {"database_status", "turn_on_database", "turn_on_database_api", "allow_database_signups"} <= set(tools_by_name)
    assert toolset_of["turn_on_database"] == "app_database"
    assert "app_database" in offered_for({"configurable": {"user_id": ME, "app": {"id": APP}}})
    assert "app_database" not in (offered_for({"configurable": {"user_id": ME}}) or set())
    # Through the chat's tools, as the model calls them
    assert "Turned on its database" in in_chat("turn_on_database")
    assert tools_by_name["database_status"].invoke({}, {"configurable": {"user_id": ME}}).startswith("Error")
