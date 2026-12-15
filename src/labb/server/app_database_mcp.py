"""The app database MCP server: how the model in an app's chat sets up the app's database. It turns on a
Postgres database of the app's own (DATABASE_URL, migrations applied) and its API (PostgREST at /rest/,
sign-in for the app's own users at /auth/), the same as the app page's Database tab and labb's
`/apps/{id}/database` and `/apps/{id}/api` routes, through the spawner as the chat's user.

Like the workflow MCP server (studio/mcp_server.py, whose session plumbing it uses), it's for labb's own
model: `toolset_tools(server)` gives its tools as the `app_database` toolset (tools/app_database.py), each
call an in-memory session for the chat's user and app. Nothing listens on the network. Turning things off
(which loses data, or signs people out) stays on the page."""

import logging

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from labb.server import app_tools
from labb.server.studio.mcp_server import ToolError, _caller

NAME = "labb-app-database"
READ_ONLY = ToolAnnotations(readOnlyHint=True)
# Making a database applies its migrations and restarts the app; an API starts a container
DATABASE_SECONDS = 180
API_SECONDS = 300


def _app() -> tuple[str, str]:
    user_id, app_id = _caller.get()
    if not user_id or not app_id:
        raise ToolError("this only works in the chat of one of your apps")
    return app_id, user_id


def _spawner(method: str, path: str, **kwargs) -> dict:
    app_id, user_id = _app()
    try:
        return app_tools.call(method, f"/apps/{app_id}{path}", user_id, **kwargs).json()
    except ValueError as e:
        raise ToolError(str(e))


def described(found: dict) -> str:
    """The database and its API in a few lines, for the model"""
    if not found.get("enabled"):
        if not found.get("available"):
            return "This server has no databases for apps (its admin hasn't set one up), so the app keeps SQLite in /data."
        return ("The app has no database of its own: its server keeps SQLite in /data/app.db. turn_on_database gives it "
                "a Postgres one.")
    lines = [f"Database {found['name']} is on: the app's server has DATABASE_URL ({found['size']:,} of "
             f"{found['limit']:,} bytes used)."]
    api = found.get("api") or {}
    if api.get("enabled"):
        lines.append(f"Its API is on ({api.get('status') or 'not running'}): /rest/ for what migrations grant to anon and "
                     f"authenticated, /auth/ for the app's own users (new ones {'may' if api.get('signups') else 'may not'} "
                     "sign up), /client.js for its pages.")
    else:
        lines.append("Its API is off: turn_on_database_api gives its pages the tables straight (PostgREST) and sign-in "
                     "for the app's own users.")
    applied = [m["name"] for m in found.get("migrations", [])]
    lines.append(f"Migrations applied: {', '.join(applied) or 'none'}"
                 + (f"; not yet (build_app applies them): {', '.join(found['pending'])}" if found.get("pending") else ""))
    tables = [f"{t['schema']}.{t['name']}" for t in found.get("tables", [])]
    lines.append(f"Tables: {', '.join(tables) or 'none yet'} (db_schema has their columns).")
    return "\n".join(lines)


def build() -> FastMCP:
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    server = FastMCP(NAME, instructions="Turn on and look at the database (and its API) of the app this chat belongs to.",
                     log_level="WARNING")
    root.handlers[:] = handlers
    root.setLevel(level)

    @server.tool(annotations=READ_ONLY)
    def database_status() -> str:
        """Whether the app has a database of its own and its API is on, its migrations and its tables."""
        return described(_spawner("GET", "/database"))

    @server.tool()
    def turn_on_database() -> str:
        """Give the app a Postgres database of its own: made, its migrations (db/migrations/*.sql) applied, and the
        app's server restarted with DATABASE_URL, which the starters' db.py/db.ts use instead of SQLite. Rows already
        in SQLite (/data/app.db) aren't moved. Only when the user asks for a database, or agrees to one."""
        found = _spawner("POST", "/database", timeout=DATABASE_SECONDS)
        migrated = found.get("migrated") or {}
        said = ["Turned on its database; the app's server runs again with DATABASE_URL."]
        if migrated.get("ok") is False:
            said.append(f"Its migrations failed: {migrated.get('error') or ''}\n{(migrated.get('log') or '')[-2000:]}\n"
                        "Fix the migration and build_app to apply it.")
        found.pop("migrated", None)
        said.append(described(found))
        return "\n".join(said)

    @server.tool()
    def turn_on_database_api(signups: bool = True) -> str:
        """Turn on the database's API, for the app's pages to use its tables with no server code (PostgREST at
        /rest/, as migrations GRANT to anon and authenticated) and for the app's own users to sign up and in
        (/auth/, /client.js). Needs the database (turn_on_database). signups: whether new users may sign up."""
        state = _spawner("GET", "/database")
        if not state.get("enabled"):
            raise ToolError("the app has no database yet: turn_on_database first")
        if not (state.get("api") or {}).get("enabled"):
            state = _spawner("POST", "/api", timeout=API_SECONDS)
        if bool((state.get("api") or {}).get("signups")) != signups:
            state = _spawner("PATCH", "/api", json={"signups": signups}, timeout=API_SECONDS)
        return "Its API is on.\n" + described(state)

    @server.tool()
    def allow_database_signups(allowed: bool) -> str:
        """Whether new users may sign up on the database's API (its container starts again with it). Those
        who have signed up already keep signing in."""
        state = _spawner("PATCH", "/api", json={"signups": allowed}, timeout=API_SECONDS)
        return described(state)

    return server


server = build()
