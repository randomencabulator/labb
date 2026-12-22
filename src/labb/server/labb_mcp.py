"""labb's MCP server: `POST /mcp`, for Claude's apps (a custom connector), Claude Code or any MCP
client, to use all of labb as you. Signing in is OAuth (oauth.py): the client is sent to labb's page,
you approve it, and it gets tokens for this address only; nothing else takes them.

Its tools are labb's own API, so everything the web page can do, and only what you could do there:
- `find_labb_routes` searches the API's routes (FastAPI's OpenAPI document), with their parameters
- `labb_get`, `labb_send` (POST, PUT, PATCH) and `labb_delete` call one, split so a client can let
  reading run by itself and ask before the rest
- `chat_with_labb`, `wait_for_labb` and `answer_labb_approval` talk to labb's agent: a chat like the
  page's, listed with your chats, whose tools ask for approval in it as they do there

Calls go to the app in this process (`inside`), with the user in the ASGI scope (auth_routes.MCP_USER),
which no request from outside can set, so every route checks them as it checks anyone: an admin's
routes for admins, owners for their own things. They count as the page, not as a key (PCs' routes
and approvals included), since you signed in and approved in the page. What makes keys and sign-ins
is left out (BLOCKED): a client could otherwise turn its hour-long token into a key for good."""

import asyncio
import json
import time
from urllib.parse import quote, unquote, urlencode

from fastapi import APIRouter, HTTPException, Request

from labb.server import mcp_protocol, oauth, oauth_routes
from labb.server.auth_routes import MCP_USER, bearer_key

router = APIRouter()

# Routes the tools don't reach: signing in (labb's, and apps' hand-off from it), keys, OAuth, MCP
# itself, and installing labb on a PC
BLOCKED = ("/auth", "/app-auth", "/__labb", "/keys", "/oauth", "/mcp", "/.well-known", "/admin/keys", "/install.sh", "/wheels")
MAX_BYTES = 2_000_000
MAX_CHARS = 60_000
CALL_SECONDS = 120
CHAT_SECONDS = 90

INSTRUCTIONS = (
    "labb is a self-hosted AI workspace: chats with its agent, agents, tasks, workflows (Studio), apps it builds and "
    "runs, web pages (artifacts), documents, memories, notes, skills, connected PCs, and its admin settings. These "
    "tools use its HTTP API as the signed-in user. Find a route with find_labb_routes (search words like 'apps "
    "files' or 'tasks'), then call it with labb_get, labb_send or labb_delete. To have labb's own agent do "
    "something (build an app, run a task in a chat), use chat_with_labb; its tools may wait for approval, which "
    "answer_labb_approval gives once the user says so. Ids come from list routes (GET /apps, /threads, /agents…).")

_QUERY = {"type": "object", "description": "Query parameters, e.g. {\"thread_id\": \"…\"}",
          "additionalProperties": {"type": ["string", "number", "boolean"]}}
_PATH = {"type": "string", "description": "The route's path with its ids filled in, e.g. /apps/1a2b3c4d5e6f/files"}

TOOLS = [
    {"name": "find_labb_routes", "title": "Find labb API routes",
     "description": "Search labb's HTTP API: each route's method, path and what it does; with a few matches, their "
                    "parameters and body fields too. Leave query empty for an overview of every route.",
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "Words to look for, e.g. 'app storage' or 'tasks run'"}}},
     "annotations": {"readOnlyHint": True}},
    {"name": "labb_get", "title": "Read from labb",
     "description": "GET a labb API route: lists, details, settings, logs, files. Read-only.",
     "inputSchema": {"type": "object", "properties": {"path": _PATH, "query": _QUERY}, "required": ["path"]},
     "annotations": {"readOnlyHint": True}},
    {"name": "labb_send", "title": "Change something in labb",
     "description": "POST, PUT or PATCH a labb API route with a JSON body: make, change, start, run. Find the body's "
                    "fields with find_labb_routes first.",
     "inputSchema": {"type": "object", "properties": {
         "method": {"type": "string", "enum": ["POST", "PUT", "PATCH"]}, "path": _PATH, "query": _QUERY,
         "body": {"description": "The JSON body, if the route takes one"}}, "required": ["method", "path"]},
     "annotations": {"readOnlyHint": False, "destructiveHint": False}},
    {"name": "labb_delete", "title": "Delete something in labb",
     "description": "DELETE a labb API route: removes what it names (a chat, an app, a task…). Most can't be undone.",
     "inputSchema": {"type": "object", "properties": {"path": _PATH, "query": _QUERY}, "required": ["path"]},
     "annotations": {"readOnlyHint": False, "destructiveHint": True}},
    {"name": "chat_with_labb", "title": "Chat with labb's agent",
     "description": "Send a message to labb's own agent, in a new chat or an existing one (thread_id), and get its "
                    "reply. It uses labb's tools (web, documents, apps, tasks…); one that needs approval stops the "
                    "wait with status waiting_for_approval. A long reply comes back as still_writing: call "
                    "wait_for_labb.",
     "inputSchema": {"type": "object", "properties": {
         "message": {"type": "string"},
         "thread_id": {"type": "string", "description": "An existing chat's id; leave out for a new chat"},
         "agent_id": {"type": "string", "description": "A new chat's agent (GET /agents); leave out for labb's assistant"},
         "app_id": {"type": "string", "description": "Chat in one of your apps (GET /apps), to build or change it"},
         "model": {"type": "string", "description": "<provider>:<model>, e.g. ollama:qwen3.5:9b; leave out for the default"},
         "wait_seconds": {"type": "integer", "minimum": 5, "maximum": 300, "default": CHAT_SECONDS}},
         "required": ["message"]},
     "annotations": {"readOnlyHint": False, "destructiveHint": False}},
    {"name": "wait_for_labb", "title": "Wait for labb's reply",
     "description": "The reply labb is writing in a chat, from its start: done, still_writing or waiting_for_approval.",
     "inputSchema": {"type": "object", "properties": {
         "thread_id": {"type": "string"},
         "wait_seconds": {"type": "integer", "minimum": 5, "maximum": 300, "default": CHAT_SECONDS}},
         "required": ["thread_id"]},
     "annotations": {"readOnlyHint": True}},
    {"name": "answer_labb_approval", "title": "Answer labb's approval",
     "description": "Allow or refuse a tool call labb's agent is waiting on (from waiting_for_approval), then wait for "
                    "the reply to go on. Only allow what the user agreed to.",
     "inputSchema": {"type": "object", "properties": {
         "thread_id": {"type": "string"}, "approval_id": {"type": "string"}, "allow": {"type": "boolean"},
         "reason": {"type": "string", "description": "Why not, or what to do instead, for labb's agent"},
         "wait_seconds": {"type": "integer", "minimum": 5, "maximum": 300, "default": CHAT_SECONDS}},
         "required": ["thread_id", "approval_id", "allow"]},
     "annotations": {"readOnlyHint": False, "destructiveHint": False}},
]
for _tool in TOOLS:
    _tool["annotations"] = {"title": _tool["title"], "openWorldHint": False, **_tool["annotations"]}


# --- Calling labb in this process ----------------------------------------------------------------

# What routes are still doing after their caller stopped waiting, kept so they aren't collected
_running: set[asyncio.Task] = set()

class Answer:
    """A route's answer as it comes: its status, headers and body, in pieces"""

    def __init__(self, status: int, headers: dict, messages: asyncio.Queue, done: asyncio.Event, task: asyncio.Task):
        self.status, self.headers = status, headers
        self._messages, self._done, self._task = messages, done, task

    async def pieces(self, until: float):
        """The body's pieces, until it ends or the time's up (time.monotonic())"""
        while (left := until - time.monotonic()) > 0:
            try:
                message = await asyncio.wait_for(self._messages.get(), left)
            except TimeoutError:
                return
            if message is None:
                return
            if message.get("body"):
                yield message["body"]
            if not message.get("more_body"):
                return

    async def close(self):
        """Hang up, as a browser closing the page: a stream ends, and what a route was doing (a build, a
        reply) goes on to its end without anyone waiting"""
        self._done.set()


async def inside(app, user: dict, method: str, path: str, query: dict | None = None, body=None,
                 seconds: float | None = None) -> Answer:
    """A request to labb itself, made as `user` (see the module's docstring)"""
    raw = b"" if body is None else json.dumps(body).encode()
    headers = [(b"host", b"labb.internal"), (b"accept", b"application/json"), (b"content-length", str(len(raw)).encode())]
    if body is not None:
        headers.append((b"content-type", b"application/json"))
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
             "path": unquote(path), "raw_path": path.encode(), "root_path": "",
             "query_string": urlencode(query or {}, doseq=True).encode(), "headers": headers,
             "client": ("mcp", 0), "server": ("labb.internal", 80), MCP_USER: user}
    messages: asyncio.Queue = asyncio.Queue()
    done = asyncio.Event()
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": raw, "more_body": False}
        await done.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        await messages.put(message)

    async def run():
        try:
            await app(scope, receive, send)
        except Exception as e:
            await messages.put({"type": "labb.failed", "error": f"{type(e).__name__}: {e}"})
        finally:
            await messages.put(None)

    seconds = CALL_SECONDS if seconds is None else seconds
    task = asyncio.create_task(run())
    _running.add(task)
    task.add_done_callback(_running.discard)
    try:
        first = await asyncio.wait_for(messages.get(), seconds)
    except TimeoutError:
        # Still working (a build takes minutes): it goes on, and the answer says how to see how it went
        done.set()
        going_on: asyncio.Queue = asyncio.Queue()
        await going_on.put({"body": json.dumps({"detail": f"No answer within {seconds} seconds: it's still going on in labb. "
                                                          "Look at how it went with the matching GET route (e.g. "
                                                          "GET /apps/<id>/build) in a minute."}).encode()})
        await going_on.put(None)
        return Answer(202, {"content-type": "application/json"}, going_on, done, task)
    if first is None or first.get("type") != "http.response.start":
        done.set()
        error = (first or {}).get("error", "the route gave no answer")
        failed: asyncio.Queue = asyncio.Queue()
        await failed.put({"body": json.dumps({"detail": error}).encode()})
        await failed.put(None)
        return Answer(500, {"content-type": "application/json"}, failed, done, task)
    answer_headers = {k.decode().lower(): v.decode("latin-1") for k, v in first.get("headers", [])}
    return Answer(first["status"], answer_headers, messages, done, task)


def checked_path(path: str) -> str:
    """A route's path the tools may call: one of labb's, not one of BLOCKED"""
    if not isinstance(path, str) or not path.startswith("/") or any(c in path for c in "?#\\") or "//" in path:
        raise ValueError("path should be a route's path, like /apps or /apps/<id>/files, with query parameters in query")
    plain = unquote(path)
    if any(part in (".", "..") for part in plain.split("/")):
        raise ValueError("path can't have . or .. in it")
    if any(plain == root or plain.startswith(root + "/") for root in BLOCKED):
        raise ValueError(f"{path} isn't open to MCP clients: signing in and keys are only in labb's page")
    return quote(plain, safe="/:@-._~!$&'()*+,;=")


def shown(raw: bytes, content_type: str, cut: bool) -> str:
    """A body as text for the model: JSON compact, other text as it is, binary only described"""
    kind = content_type.split(";")[0].strip().lower()
    if kind == "application/json":
        try:
            text = json.dumps(json.loads(raw), ensure_ascii=False, separators=(",", ":"))
        except ValueError:
            text = raw.decode("utf-8", "replace")
    elif kind.startswith("text/") or kind in ("application/x-ndjson", "application/javascript", "application/xml", ""):
        text = raw.decode("utf-8", "replace")
    else:
        return f"({kind}, {len(raw)} bytes{' or more' if cut else ''}: not shown)"
    if len(text) > MAX_CHARS:
        return text[:MAX_CHARS] + f"\n… (cut at {MAX_CHARS} characters: ask for less, e.g. one folder or a page of it)"
    return text + ("\n… (the answer went on: cut)" if cut else "")


async def call_route(context: dict, method: str, path: str, query: dict | None, body=None) -> tuple[str, bool]:
    answer = await inside(context["app"], context["user"], method, checked_path(path), query, body)
    raw, cut = b"", False
    try:
        async for piece in answer.pieces(time.monotonic() + CALL_SECONDS):
            raw += piece
            if len(raw) > MAX_BYTES:
                raw, cut = raw[:MAX_BYTES], True
                break
    finally:
        await answer.close()
    text = shown(raw, answer.headers.get("content-type", ""), cut)
    return f"{answer.status}\n{text}" if answer.status >= 400 else text, answer.status >= 400


# --- The routes, for find_labb_routes ------------------------------------------------------------

def _schema_of(spec: dict, schema: dict, depth: int = 0) -> object:
    """A request body's fields, briefly (references followed twice)"""
    if "$ref" in schema:
        if depth > 1:
            return schema["$ref"].rsplit("/", 1)[-1]
        schema = spec.get("components", {}).get("schemas", {}).get(schema["$ref"].rsplit("/", 1)[-1], {})
    if "anyOf" in schema:
        return " | ".join(str(_schema_of(spec, part, depth + 1)) for part in schema["anyOf"])
    if schema.get("type") == "object" and "properties" in schema:
        required = set(schema.get("required", []))
        return {name + ("" if name in required else "?"): _schema_of(spec, field, depth + 1)
                for name, field in schema["properties"].items()}
    if schema.get("type") == "array":
        return [_schema_of(spec, schema.get("items", {}), depth + 1)]
    if "enum" in schema:
        return " | ".join(map(str, schema["enum"]))
    return schema.get("type", "any")


def routes(app) -> list[dict]:
    spec = app.openapi()
    found = []
    for path, methods in spec.get("paths", {}).items():
        if any(path == root or path.startswith(root + "/") for root in BLOCKED):
            continue
        for method, operation in methods.items():
            if method not in ("get", "post", "put", "patch", "delete"):
                continue
            about = (operation.get("description") or operation.get("summary") or "").strip()
            params = {p["name"] + ("" if p.get("required") else "?"): p.get("in") for p in operation.get("parameters", [])
                      if p.get("in") in ("query", "path")}
            body = None
            if content := operation.get("requestBody", {}).get("content", {}):
                schema = (content.get("application/json") or next(iter(content.values()))).get("schema", {})
                body = _schema_of(spec, schema)
            found.append({"method": method.upper(), "path": path, "about": " ".join(about.split()), "params": params,
                          "body": body})
    return found


def find(app, query: str) -> str:
    every = routes(app)
    words = query.lower().split()
    matches = [r for r in every if all(w in f"{r['method']} {r['path']} {r['about']}".lower() for w in words)]
    if not words:
        groups: dict[str, int] = {}
        for r in every:
            root = "/" + r["path"].strip("/").split("/")[0]
            groups[root] = groups.get(root, 0) + 1
        listed = ", ".join(f"{root} ({count})" for root, count in sorted(groups.items()))
        return f"{len(every)} routes, by where they start: {listed}. Search with words to see them."
    if not matches:
        return "No routes match; try fewer or other words (find_labb_routes with no query lists where they start)."
    detailed = len(matches) <= 10
    lines = []
    for r in matches[:60]:
        line = f"{r['method']} {r['path']}" + (f": {r['about'][:300]}" if r["about"] else "")
        if detailed:
            if r["params"]:
                line += f"\n  params: {json.dumps(r['params'])}"
            if r["body"] is not None:
                line += f"\n  body: {json.dumps(r['body'], ensure_ascii=False)[:1500]}"
        lines.append(line)
    more = f"\n… and {len(matches) - 60} more: narrow it down" if len(matches) > 60 else ""
    hint = "" if detailed else "\n(Search with more words to see a route's parameters and body.)"
    return "\n".join(lines) + more + hint


# --- Chatting with labb's agent ------------------------------------------------------------------

def _waiting(approval_id: str) -> bool:
    from labb.server import app as web
    return approval_id in web.approvals


async def follow(answer: Answer, thread_id: str | None, seconds: int) -> str:
    """What a reply's stream says, up to its end, a question waiting for an answer, or the time"""
    text, mark, tools, status, problem, approval = "", 0, [], "still_writing", None, None
    buffer = b""
    try:
        async for piece in answer.pieces(time.monotonic() + seconds):
            buffer += piece
            *lines, buffer = buffer.split(b"\n")
            for line in lines:
                if not line.strip():
                    continue
                event = json.loads(line)
                kind = event.get("type")
                if kind == "thread":
                    thread_id = event["thread_id"]
                elif kind == "token":
                    text += event.get("content") or ""
                elif kind in ("tool_call", "tool_result"):
                    mark = len(text)
                    if kind == "tool_call" and event.get("name") not in tools:
                        tools.append(event.get("name"))
                elif kind == "retry":
                    text = text[:mark]
                elif kind == "error":
                    problem = event.get("message")
                elif kind in ("done", "stopped"):
                    status = kind
                elif kind == "approval" and _waiting(event["id"]):
                    approval = {"approval_id": event["id"], "title": event.get("title"), "detail": event.get("detail")}
                    status = "waiting_for_approval"
                    break
            if status != "still_writing":
                break
    finally:
        await answer.close()
    found = {"thread_id": thread_id, "status": status, "reply": text.strip(), "tools_used": tools}
    if problem:
        found["error"] = problem
    if approval:
        found["approval"] = approval
        found["next"] = "Ask the user, then call answer_labb_approval with their answer."
    elif status == "still_writing":
        found["next"] = "Call wait_for_labb with this thread_id."
    return json.dumps(found, ensure_ascii=False)


async def refused(answer: Answer) -> tuple[str, bool]:
    """A route's refusal, as a failed tool's result"""
    raw = b"".join([piece async for piece in answer.pieces(time.monotonic() + 10)])
    await answer.close()
    return f"{answer.status}\n{shown(raw, answer.headers.get('content-type', ''), False)}", True


async def chat(context: dict, args: dict) -> tuple[str, bool]:
    body = {"message": args["message"], **{key: args[key] for key in ("thread_id", "agent_id", "app_id", "model") if args.get(key)}}
    answer = await inside(context["app"], context["user"], "POST", "/chat", body=body)
    if answer.status >= 400:
        return await refused(answer)
    return await follow(answer, args.get("thread_id"), args.get("wait_seconds") or CHAT_SECONDS), False


async def wait(context: dict, args: dict) -> tuple[str, bool]:
    thread_id = args["thread_id"]
    answer = await inside(context["app"], context["user"], "GET", "/chat/live", {"thread_id": thread_id})
    if answer.status == 204:
        await answer.close()
        return json.dumps({"thread_id": thread_id, "status": "done", "reply": None,
                           "next": "Nothing is being written there now: read the chat with labb_get /history "
                                   "(query thread_id)."}), False
    if answer.status >= 400:
        return await refused(answer)
    return await follow(answer, thread_id, args.get("wait_seconds") or CHAT_SECONDS), False


async def approve(context: dict, args: dict) -> tuple[str, bool]:
    body = {"id": args["approval_id"], "allow": bool(args["allow"]), **({"reason": args["reason"]} if args.get("reason") else {})}
    text, failed = await call_route(context, "POST", "/chat/approve", None, body)
    if failed:
        return text, True
    return await wait(context, args)


async def run(name: str, args: dict, context: dict) -> tuple[str, bool]:
    try:
        if name == "find_labb_routes":
            return find(context["app"], str(args.get("query") or "")), False
        if name == "labb_get":
            return await call_route(context, "GET", args["path"], args.get("query"))
        if name == "labb_send":
            if args.get("method") not in ("POST", "PUT", "PATCH"):
                return "method should be POST, PUT or PATCH", True
            return await call_route(context, args["method"], args["path"], args.get("query"), args.get("body"))
        if name == "labb_delete":
            return await call_route(context, "DELETE", args["path"], args.get("query"))
        if name == "chat_with_labb":
            return await chat(context, args)
        if name == "wait_for_labb":
            return await wait(context, args)
        if name == "answer_labb_approval":
            return await approve(context, args)
    except KeyError as e:
        return f"{e.args[0]} is needed", True
    except ValueError as e:
        return str(e), True
    return f"No tool called {name}", True


server = mcp_protocol.Server("labb", "labb", INSTRUCTIONS, lambda: TOOLS, run)


def _challenge(request: Request, problem: str | None = None) -> HTTPException:
    """401 with where to sign in (RFC 9728), which is how a client finds labb's OAuth"""
    header = f'Bearer resource_metadata="{oauth_routes.resource_metadata_url(request)}"'
    if problem:
        header += f', error="invalid_token", error_description="{problem}"'
    return HTTPException(401, problem or "Sign in with OAuth: add this server as a connector, and approve it in labb",
                         headers={"WWW-Authenticate": header})


@router.post("/mcp")
async def mcp(request: Request):
    if not (token := bearer_key(request)):
        raise _challenge(request)
    user = oauth.user_for_access(token, oauth_routes.resource(request))
    if user is None:
        raise _challenge(request, "The token isn't valid or ran out")
    return await server.handle(request, {"app": request.app, "user": user})


@router.get("/mcp")
@router.delete("/mcp")
async def no_stream():
    return mcp_protocol.no_stream()
