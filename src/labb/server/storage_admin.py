"""Every bucket on labb-storage, the apps' S3 service, for admins: the spawner's "Storage, for admins"
routes, called synchronously (the tools run on their own threads, the routes in the threadpool), with
owners' names added. Each bucket comes with its app and owner, how much it holds (its history counts)
and how much history it keeps; admins can make buckets of their own, resize any, give one a new key, and
browse, restore and delete its files.

Who uses it: Settings → Storage (storage_admin_routes.py), and the `storage_admin` toolset for admins'
chats and the MCP server `/mcp/storage` (storage_tools.py, storage_mcp.py). Each checks the user is an
admin; this module doesn't."""

from labb.server import apps, auth

# What the spawner refused, or a name that can't be a bucket's
StorageAdminError = apps.SpawnerError
# Some calls make or drop a bucket and start an app again
TIMEOUT = 180


def enabled() -> bool:
    return bool(apps.SPAWNER_URL)


def bucket_path(name: str) -> str:
    """The bucket's path at the spawner; a name that can't be one is a 404 (never put in its URL)"""
    if not valid_name(name):
        raise StorageAdminError(404, "No such bucket")
    return f"/storage/buckets/{name}"


def valid_name(name: str) -> bool:
    return 3 <= len(name) <= 63 and all(c.islower() or c.isdigit() or c == "-" for c in name) and name[0] != "-" and name[-1] != "-"


def call(method: str, path: str, **kwargs) -> dict:
    """The spawner's answer; what it refuses as StorageAdminError"""
    return apps.call(method, path, timeout=TIMEOUT, **kwargs).json()


def _owners(found: dict) -> dict:
    """Owners' names next to their ids (only admins see this)"""
    names: dict[str, str | None] = {}
    for bucket in found.get("buckets", []):
        if bucket.get("app") and (owner := bucket["app"].get("owner")):
            if owner not in names:
                person = auth.get_user(owner)
                names[owner] = person["username"] if person else None
            bucket["app"]["owner_name"] = names[owner]
    return found


def overview() -> dict:
    return _owners(call("GET", "/storage"))


def bucket(name: str) -> dict:
    return _owners({"buckets": [call("GET", bucket_path(name))]})["buckets"][0]


def make(name: str, max_mb: int | None = None, keep_versions: int | None = None, keep_days: int | None = None) -> dict:
    return call("POST", "/storage/buckets", json={"name": name, "max_mb": max_mb, "keep_versions": keep_versions,
                                                  "keep_days": keep_days})


def change(name: str, max_mb: int | None = None, keep_versions: int | None = None, keep_days: int | None = None) -> dict:
    if max_mb is None and keep_versions is None and keep_days is None:
        raise StorageAdminError(400, "Say what to change: max_mb, keep_versions or keep_days")
    return call("PATCH", bucket_path(name), json={"max_mb": max_mb, "keep_versions": keep_versions, "keep_days": keep_days})


def new_key(name: str) -> dict:
    return call("POST", f"{bucket_path(name)}/keys")


def remove(name: str) -> dict:
    return call("DELETE", bucket_path(name))


def files(name: str, prefix: str = "", cursor: str = "") -> dict:
    return call("GET", f"{bucket_path(name)}/files", params={"prefix": prefix, "cursor": cursor})


def history(name: str, key: str) -> dict:
    return call("GET", f"{bucket_path(name)}/history", params={"key": key})


def restore(name: str, key: str, version: str) -> dict:
    return call("POST", f"{bucket_path(name)}/restore", json={"key": key, "version": version})


def delete_file(name: str, key: str, version: str | None = None) -> dict:
    return call("DELETE", f"{bucket_path(name)}/file", params={"key": key, **({"version": version} if version else {})})
