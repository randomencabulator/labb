"""The database of the app a chat belongs to: turning it on, and its API. The tools come from the
server's app database MCP server (server/app_database_mcp.py), which fills TOOLS when the server starts
(`tools.register`); in the terminal there are none. Offered only in an app's own chat
(`configurable["app"]`), like the `apps` toolset."""

LABEL = "This app's database"
DESCRIPTION = "Turn on the database of the app this chat belongs to, and its API"
# Not in "all tools": only the app's own chat has it
ONLY_IF_ALLOWED = True
RUN_TOGETHER = ("database_status",)

PROMPT = (
    "The app can have a Postgres database of its own: `database_status` says whether it has one. When the user wants "
    "one (or data that outgrows SQLite, or many people using the app at once), `turn_on_database` makes it and restarts "
    "the server with DATABASE_URL (db.py/db.ts switch to it by themselves; rows in SQLite stay there). When its pages "
    "should use tables with no server code, or the app needs its own users to sign up and in, `turn_on_database_api` "
    "(after the database). Say what you turned on. Turning either off is the user's, on the app's page."
)

# Filled by the server (server/app_database_mcp.py, through studio/mcp_server.py's toolset_tools)
TOOLS: list = []


def enabled() -> bool:
    return bool(TOOLS)
