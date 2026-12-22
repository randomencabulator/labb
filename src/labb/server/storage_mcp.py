"""labb's MCP server for storage: `POST /mcp/storage`, MCP's Streamable HTTP transport without sessions
(mcp_protocol.py). Its tools are the `storage_admin` toolset's
(tools/storage_admin.py), with their names, descriptions and schemas, run by storage_tools.run_tool
as the web chat's are: list the buckets, look inside, make, resize and delete buckets, new keys,
restore and delete files.

Only an admin's API key opens it (`Authorization: Bearer lb_…`; never the browser's session), and it
acts as that admin. For labb in the terminal, in .labb/settings.json:

    {"mcpServers": {"labb-storage": {"url": "https://labb.example/mcp/storage",
                                     "headers": {"Authorization": "Bearer lb_…"}}}}

Tools marked readOnlyHint only read; the client asks before the rest as it does for any MCP tool."""

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from labb.server import mcp_protocol, storage_admin, storage_tools
from labb.server.auth_routes import authenticate, bearer_key
from labb.tools import storage_admin as toolset

router = APIRouter()

INSTRUCTIONS = (
    "The buckets of this labb server's storage for apps (S3, with every version of every file kept). Apps' buckets are "
    "app-<id>; scratch-<id> belong to test copies; other names are buckets admins made. Sizes are in MB and count "
    "every version kept. Deleting a bucket deletes all its files and their history.")

TITLES = {"list_storage_buckets": "List buckets", "list_bucket_files": "List a bucket's files",
          "bucket_file_history": "A file's versions", "create_storage_bucket": "Make a bucket",
          "configure_storage_bucket": "Change a bucket's size or history", "new_storage_bucket_key": "Give a bucket a new key",
          "delete_storage_bucket": "Delete a bucket", "restore_bucket_file": "Restore a file's version",
          "delete_bucket_file": "Delete a file or a version"}


def tools() -> list[dict]:
    """The toolset's tools, as MCP lists them"""
    listed = []
    for tool in toolset.TOOLS:
        schema = tool.tool_call_schema.model_json_schema()
        schema.pop("title", None)
        for field in schema.get("properties", {}).values():
            field.pop("title", None)
        listed.append({"name": tool.name, "title": TITLES.get(tool.name, tool.name), "description": tool.description,
                       "inputSchema": schema,
                       "annotations": {"title": TITLES.get(tool.name, tool.name), "readOnlyHint": tool.name in toolset.READ_ONLY,
                                       "destructiveHint": tool.name in toolset.DESTRUCTIVE, "openWorldHint": False}})
    return listed


async def _call(name: str, args: dict, context: dict) -> tuple[str, bool]:
    try:
        return await run_in_threadpool(storage_tools.run_tool, name, args), False
    except storage_admin.StorageAdminError as e:
        return f"Error: {e}", True
    except KeyError as e:
        return f"Error: {e.args[0]} is needed", True


server = mcp_protocol.Server("labb-storage", "labb storage", INSTRUCTIONS, tools, _call)


@router.post("/mcp/storage")
async def mcp_storage(request: Request):
    if not bearer_key(request):
        raise HTTPException(401, "This needs an admin's API key: Authorization: Bearer lb_…",
                            headers={"WWW-Authenticate": "Bearer"})
    user = authenticate(request)
    if user is None:
        raise HTTPException(401, "That API key isn't valid", headers={"WWW-Authenticate": "Bearer"})
    if user["role"] != "admin":
        raise HTTPException(403, "Only admins' keys can manage the server's storage")
    if not storage_admin.enabled():
        raise HTTPException(503, "This server has no spawner, so no storage for apps")
    return await server.handle(request, {"user": user})


@router.get("/mcp/storage")
@router.delete("/mcp/storage")
async def no_stream():
    return mcp_protocol.no_stream()
