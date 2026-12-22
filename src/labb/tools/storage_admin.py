"""Storage, for admins: the buckets on labb-storage (the apps' S3 service, every file's history kept).
List them with whose they are and how much they hold, look inside, make buckets, change their size and
how much history they keep, give one a new key, restore or delete files, and remove buckets.

Offered only to admins (`configurable["admin"]`, which /chat sets) in the web chat, and the server
checks again on every call that the user is one. The same tools are labb's MCP server for storage,
`/mcp/storage` (server/storage_mcp.py), for MCP clients with an admin's API key. This module stays
free of the server's code: server/storage_admin.py sets `backend`."""

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from labb import mcp_client

LABEL = "Storage (admins)"
DESCRIPTION = "See and manage every app's storage bucket, and buckets of your own"
# Not in "all tools", not for agents: offered_for adds it for admins
ONLY_IF_ALLOWED = True
DEFERRABLE = True
RUN_TOGETHER = ("list_storage_buckets", "list_bucket_files", "bucket_file_history")

# Set by the server: `run(config, name, args)` gives the result's text, raising ValueError with what went wrong
backend = None

# What only reads, so runs without asking (and is the MCP server's readOnlyHint)
READ_ONLY = {"list_storage_buckets", "list_bucket_files", "bucket_file_history"}
# What can't be undone
DESTRUCTIVE = {"delete_storage_bucket", "delete_bucket_file", "new_storage_bucket_key"}

PROMPT = (
    "You can manage the server's storage buckets (S3, on labb-storage, where every version of every file is kept): "
    "`list_storage_buckets` shows each with its app and owner, how much it holds (its history counts) and how much "
    "history it keeps. Apps' buckets are `app-<id>`; others are made with `create_storage_bucket`, whose key is shown "
    "only then. Sizes are in MB. Deleting a bucket deletes all its files and their history: say so before you do it."
)


def enabled() -> bool:
    return backend is not None


def _run(config: RunnableConfig | None, tool_name: str, /, **args) -> str:
    configurable = (config or {}).get("configurable") or {}
    if backend is None or not configurable.get("admin"):
        return "Error: only admins can manage the server's storage, in the web chat."
    args = {key: value for key, value in args.items() if value is not None and value != ""}
    if refusal := mcp_client.ask_in_chat(tool_name, args, tool_name in READ_ONLY, configurable):
        return refusal
    try:
        return backend.run(config, tool_name, args)
    except ValueError as e:
        return f"Error: {e}"


@tool
def list_storage_buckets(config: RunnableConfig = None) -> str:
    """Every storage bucket on the server: whose it is (an app and its owner, a scratch copy's, or one of the
    admins'), its size limit, how much it holds with its history, its files and versions, and how much history
    it keeps."""
    return _run(config, "list_storage_buckets")


@tool
def list_bucket_files(bucket: str, prefix: str = "", cursor: str = "", config: RunnableConfig = None) -> str:
    """The files and folders in a bucket, one folder at a time.

    Args:
        bucket: the bucket's name, e.g. app-1a2b3c4d5e6f
        prefix: the folder, ending in /, e.g. photos/ ("" for the top)
        cursor: where to go on from, as an earlier answer gave it
    """
    return _run(config, "list_bucket_files", bucket=bucket, prefix=prefix, cursor=cursor)


@tool
def bucket_file_history(bucket: str, key: str, config: RunnableConfig = None) -> str:
    """Every version kept of a file in a bucket, newest first, deletions too, with each version's id.

    Args:
        bucket: the bucket's name
        key: the file's path in it, e.g. photos/cover.png
    """
    return _run(config, "bucket_file_history", bucket=bucket, key=key)


@tool
def create_storage_bucket(name: str, max_mb: int | None = None, keep_versions: int | None = None,
                          keep_days: int | None = None, config: RunnableConfig = None) -> str:
    """Make a bucket of the admins' own, and get its key (shown only now), for an app's settings or anything else
    on the apps' network.

    Args:
        name: 3-63 lowercase letters, digits and dashes; not starting app- or scratch-
        max_mb: its size limit in MB, its history included (default: the server's app storage size)
        keep_versions: older versions kept of each file (default 20)
        keep_days: how many days older versions are kept, 0 for however old (default 30)
    """
    return _run(config, "create_storage_bucket", name=name, max_mb=max_mb, keep_versions=keep_versions, keep_days=keep_days)


@tool
def configure_storage_bucket(bucket: str, max_mb: int | None = None, keep_versions: int | None = None,
                             keep_days: int | None = None, config: RunnableConfig = None) -> str:
    """Change a bucket's size limit or how much history it keeps. Older versions past the new history settings are
    deleted now. Leave out what stays as it is.

    Args:
        bucket: the bucket's name
        max_mb: its size limit in MB, its history included; 0 puts an app's bucket back to the server's size
        keep_versions: older versions kept of each file
        keep_days: how many days older versions are kept, 0 for however old
    """
    return _run(config, "configure_storage_bucket", bucket=bucket, max_mb=max_mb, keep_versions=keep_versions, keep_days=keep_days)


@tool
def new_storage_bucket_key(bucket: str, config: RunnableConfig = None) -> str:
    """Replace a bucket's key: the old one stops working at once. An app's new key goes to the app, which starts
    again with it; for an admins' bucket the new key is shown now.

    Args:
        bucket: the bucket's name
    """
    return _run(config, "new_storage_bucket_key", bucket=bucket)


@tool
def delete_storage_bucket(bucket: str, config: RunnableConfig = None) -> str:
    """Delete a bucket with every file in it and all their history; it can't be undone. An app's bucket is its
    storage: the app starts again without it.

    Args:
        bucket: the bucket's name
    """
    return _run(config, "delete_storage_bucket", bucket=bucket)


@tool
def restore_bucket_file(bucket: str, key: str, version: str, config: RunnableConfig = None) -> str:
    """Bring back a version of a file as its newest; the versions after it stay in its history.

    Args:
        bucket: the bucket's name
        key: the file's path in it
        version: the version's id, from bucket_file_history
    """
    return _run(config, "restore_bucket_file", bucket=bucket, key=key, version=version)


@tool
def delete_bucket_file(bucket: str, key: str, version: str = "", config: RunnableConfig = None) -> str:
    """Delete a file (its history is kept, so it can be restored), or, with a version, remove that version for good.

    Args:
        bucket: the bucket's name
        key: the file's path in it
        version: a version's id to remove for good; "" to delete the file
    """
    return _run(config, "delete_bucket_file", bucket=bucket, key=key, version=version)


TOOLS = [list_storage_buckets, list_bucket_files, bucket_file_history, create_storage_bucket, configure_storage_bucket,
         new_storage_bucket_key, delete_storage_bucket, restore_bucket_file, delete_bucket_file]
