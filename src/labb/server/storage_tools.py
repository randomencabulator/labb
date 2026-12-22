"""The `storage_admin` toolset's backend (tools/storage_admin.py) and the tools' runner the MCP server
`/mcp/storage` shares (storage_mcp.py): storage_admin.py's calls, their answers put the way a model
reads them (sizes as people say them, what it doesn't need left out). The user must be an admin,
looked up again on every call, whatever the run says."""

import json

from labb.server import auth
from labb.server.storage_admin import (StorageAdminError, change, delete_file, enabled, files, history, make, new_key, overview,
                                       remove, restore)
from labb.tools import storage_admin as toolset

MB = 1024 * 1024


def _megabytes(size: int | None) -> float | None:
    return None if size is None else round(size / MB, 2)


def _shown(size: int | None) -> str | None:
    """A size as people read it, so a few KB isn't 0.0 MB"""
    if size is None:
        return None
    for unit, step in (("GB", 1024 * MB), ("MB", MB), ("KB", 1024)):
        if size >= step:
            return f"{size / step:.1f} {unit}".replace(".0 ", " ")
    return f"{size} bytes"


def _listing(found: dict) -> dict:
    """Overview, said in MB, without what the model doesn't need"""
    shown = []
    for b in found.get("buckets", []):
        app = b.get("app") or {}
        shown.append({"bucket": b["name"], "kind": b["kind"],
                      **({"app": app.get("name"), "app_id": app.get("id"), "owner": app.get("owner_name")} if app else {}),
                      "used": _shown(b["bytes"]), "used_bytes": b["bytes"], "current_files": _shown(b["current_bytes"]),
                      "limit": _shown(b["max_bytes"]), "limit_mb": _megabytes(b["max_bytes"]), "own_limit": b.get("own_size", False),
                      "files": b["files"],
                      "versions": b["versions"], "keep_versions": b["keep_versions"], "keep_days": b["keep_days"]})
    return {"available": found.get("available", False), "endpoint": found.get("endpoint"),
            "default_limit_mb": _megabytes(found.get("default_bytes")), "used": _shown(found.get("bytes", 0)),
            "buckets": shown}


def run_tool(name: str, args: dict) -> str:
    """A storage tool, by name, for an admin; its result as text (StorageAdminError if refused)"""
    if name == "list_storage_buckets":
        result = _listing(overview())
    elif name == "list_bucket_files":
        result = files(args["bucket"], args.get("prefix", ""), args.get("cursor", ""))
    elif name == "bucket_file_history":
        result = history(args["bucket"], args["key"])
    elif name == "create_storage_bucket":
        made = make(args["name"], args.get("max_mb"), args.get("keep_versions"), args.get("keep_days"))
        result = {"bucket": made["name"], "limit_mb": _megabytes(made["max_bytes"]), "keep_versions": made["keep_versions"],
                  "keep_days": made["keep_days"], "endpoint": made["endpoint"], "key": made["key"],
                  "note": "The key is shown only now. Apps reach the bucket at the endpoint, path-style."}
    elif name == "configure_storage_bucket":
        changed = change(args["bucket"], args.get("max_mb"), args.get("keep_versions"), args.get("keep_days"))
        result = {"bucket": changed["name"], "limit_mb": _megabytes(changed["max_bytes"]), "used": _shown(changed["bytes"]),
                  "keep_versions": changed["keep_versions"], "keep_days": changed["keep_days"]}
    elif name == "new_storage_bucket_key":
        result = new_key(args["bucket"])
        if result.get("to_app"):
            result["note"] = "The app has the new key and started again with it."
    elif name == "delete_storage_bucket":
        result = remove(args["bucket"])
    elif name == "restore_bucket_file":
        result = restore(args["bucket"], args["key"], args["version"])
    elif name == "delete_bucket_file":
        result = delete_file(args["bucket"], args["key"], args.get("version"))
    else:
        raise StorageAdminError(404, f"No tool called {name}")
    return json.dumps(result, ensure_ascii=False)


def is_admin(user_id: str | None) -> bool:
    person = auth.get_user(user_id) if user_id else None
    return bool(person and person["role"] == "admin" and not person["disabled"])


class Backend:
    """tools/storage_admin.py's: the run's user must be an admin, whatever the run says"""

    def run(self, config, name: str, args: dict) -> str:
        if not is_admin(((config or {}).get("configurable") or {}).get("user_id")):
            raise ValueError("only admins can manage the server's storage")
        try:
            return run_tool(name, args)
        except StorageAdminError as e:
            raise ValueError(str(e))
        except KeyError as e:
            raise ValueError(f"{e.args[0]} is needed")


toolset.backend = Backend() if enabled() else None
