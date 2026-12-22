"""The `apps` toolset's backend (tools/apps.py): the spawner, asked as the chat's user about the
chat's app, so a tool only ever reaches that person's own app. Tools run in the reply's thread,
so these calls wait (a plain HTTP client, not the server's async one)."""

import re
import time
from urllib.parse import quote

import httpx
from fastapi import HTTPException

from labb.server import apps
from labb.tools import apps as app_toolset

# A build can take minutes (its base image, packages)
BUILD_TIMEOUT = 660
LOG_LINES_BACK = 40
# How far back app_logs and look_at_app look for the latest error, and how much before it they show
ERROR_SEARCH_LINES = 300
BEFORE_ERROR = 5
# A line that says what went wrong: Node's and Python's errors, and Python's tracebacks
ERROR_LINE = re.compile(r"\b(\w*Error|\w*Exception|Traceback \(most recent call last\))\b")
# After a build that runs: how often, and how far apart, to ask it before saying it doesn't answer
ANSWER_TRIES, ANSWER_WAIT = 5, 1.0
# What a write says next, by where the file is: the page goes live by itself, the server at a build
NEXT = {"page": "The page builds and goes live by itself in a few seconds: check it with look_at_app.",
        "server": "Build the app (build_app) to run it."}


def part_of(path: str) -> str | None:
    """Which part of the app a file is: its page (frontend/), its server (backend/, db/), or neither"""
    if path.startswith("frontend/"):
        return "page"
    if path.startswith(("backend/", "db/")) or path == "Dockerfile":
        return "server"
    return None


def latest_error(lines: list[str]) -> str:
    """The latest error in the lines, with the few before it (where Node says the file and line), or """""
    found = next((i for i in range(len(lines) - 1, -1, -1) if ERROR_LINE.search(lines[i])), None)
    return "" if found is None else "\n".join(lines[max(0, found - BEFORE_ERROR):found + 1])


# Where an error is in the app's own files: a server's (/app/… in its container: Python's `File "/app/main.py",
# line 9`, Node's `/app/server.ts:12`), the server's type check's (`items.ts(12,5): error TS2322`), or the
# page's build's (`src/App.jsx:3:5`)
SERVER_PLACE = re.compile(r"/app/([\w./-]+\.py)\", line (\d+)|/app/([\w./-]+\.(?:ts|mts|cts|js|cjs|mjs|py))(?::(\d+))?")
TYPE_ERROR = re.compile(r"(?<![\w/])([\w./-]+\.(?:ts|mts|cts))\((\d+),\d+\): error TS\d+: .*")
# How many of a type check's errors a failed build gives back
TYPE_ERRORS_SHOWN = 10
PAGE_PLACE = re.compile(r"(?<![\w/])(?:frontend/)?(src/[\w./-]+\.(?:jsx|js|tsx|ts|mjs|css)):(\d+)")


def type_errors(log: str) -> str:
    """A type check's errors in a build's log (each once, the first few), or """""
    found = list(dict.fromkeys(m.group(0).strip() for m in TYPE_ERROR.finditer(log)))
    more = len(found) - TYPE_ERRORS_SHOWN
    return "\n".join(found[:TYPE_ERRORS_SHOWN]) + (f"\n…and {more} more" if more > 0 else "")


def where_in_app(error: str) -> tuple[str, int | None, bool] | None:
    """(the file, its line, whether it's the page's) an error is about: for Python, the last of the app's
    frames (where it went wrong), else the first place named"""
    if typed := TYPE_ERROR.search(error):
        return typed.group(1), int(typed.group(2)), False
    server = list(SERVER_PLACE.finditer(error))
    python = [m for m in server if m.group(1)]
    if python:
        return python[-1].group(1), int(python[-1].group(2)), False
    if server:
        first = server[0]
        return first.group(3), int(first.group(4)) if first.group(4) else app_toolset.error_line(error), False
    if page := PAGE_PLACE.search(error):
        return page.group(1), int(page.group(2)), True
    return None


# A reply's commit: its message's first line (what was asked), and how much of the reply goes in its body
SUBJECT_CHARS = 72
REPLY_CHARS = 1500


def commit_message(asked: str, answer: str, thread_id: str, title: str = "") -> str:
    """A chat reply's commit message: what was asked as its subject, then which session and what the reply said"""
    words = " ".join(asked.split()) or "Changes from the app's chat"
    subject = words if len(words) <= SUBJECT_CHARS else words[:SUBJECT_CHARS - 1].rstrip() + "…"
    body = f"Session: {title.strip() or thread_id} ({thread_id})"
    if answer.strip():
        said = answer.strip()
        body += "\n\n" + (said if len(said) <= REPLY_CHARS else said[:REPLY_CHARS - 1].rstrip() + "…")
    return f"{subject}\n\n{body}"


def commit_reply(app_id: str, user_id: str, thread_id: str, asked: str, answer: str, title: str = "") -> str | None:
    """The app's files saved as a version at the end of a chat reply that changed them: the version's id,
    or None when nothing changed (or the spawner couldn't be asked: the next version takes the changes)"""
    try:
        return call("POST", f"/apps/{app_id}/versions", user_id,
                    json={"message": commit_message(asked, answer, thread_id, title)}).json()["version"]
    except (ValueError, KeyError, httpx.HTTPError):
        return None


def _who(config) -> tuple[str, str]:
    configurable = (config or {}).get("configurable") or {}
    return configurable["app"]["id"], configurable["user_id"]


def call(method: str, path: str, user_id: str, timeout: float = 60, **kwargs) -> httpx.Response:
    """The spawner, as `user_id`; what it refuses as ValueError, said for the model"""
    params = {"owner": user_id, **kwargs.pop("params", {})}
    try:
        return apps.call(method, path, timeout=timeout, params=params, **kwargs)
    except apps.SpawnerError as e:
        raise ValueError(e.detail)


def owned(app_id: str, user_id: str) -> dict | None:
    """The app, if it's this user's"""
    try:
        return call("GET", f"/apps/{apps.checked(app_id)}", user_id).json()
    except (ValueError, HTTPException):
        return None


def _unmet(app_id: str, user_id: str) -> str:
    """What the app's workflows still need of its server, after a build: nothing, or what to add"""
    from labb.server import app_workflows
    try:
        unmet = [f"- {r['workflow']}, step {r['step']} ({r['method']} {r['path']}): {p}"
                 for r in app_workflows.requirements(user_id, app_id) for p in r["unmet"]]
    except Exception:
        return ""
    if not unmet:
        return ""
    return "\n\nThe app's workflows still need this of its server (app_requirements has the details):\n" + "\n".join(unmet[:20])


def _file(app_id: str, path: str) -> str:
    return f"/apps/{app_id}/files/{quote(path)}"


def sized(size: int) -> str:
    return f"{size:,} bytes" if size < 10_000 else f"{size / 1_000_000:,.1f} MB" if size >= 1_000_000 else f"{size / 1000:,.0f} kB"


def upload_view(found: dict, numbered: bool = False) -> str:
    """An upload as the model sees it: where, how big, and what's in it (its lines, an archive's files)"""
    head = f"{found['path']} ({sized(found['size'])}"
    if found.get("kind") != "text":
        head += f", {found.get('kind', 'binary')}"
        if "files" in found:
            more = found["file_count"] - len(found["files"])
            listed = "\n".join(f"  {f['name']} ({sized(f['size'])})" for f in found["files"])
            return f"{head}, {found['file_count']:,} files):\n{listed}" + (f"\n  … and {more:,} more" if more else "")
        return head + ")"
    if "total_lines" in found:
        head += f", {found['total_lines']:,} lines"
    lines = found.get("lines") or []
    if not lines:
        return head + "): no lines there"
    start = found.get("start_line", 1)
    shown = "\n".join(f"{start + i}| {line}" if numbered else line for i, line in enumerate(lines))
    return f"{head}), lines {start}-{start + len(lines) - 1}:\n{shown}"


def upload_note(found: dict) -> str:
    """What goes in the user's message for a file they uploaded to the app: where it is and how it starts,
    never all of it"""
    return (f"Uploaded to the app (not in this message): {upload_view(found)}\n"
            "read_upload reads more of it, copy_upload puts it into the app's files, and the app's server can read it "
            "at that path.")


class Backend:
    def files(self, config) -> str:
        app_id, user_id = _who(config)
        app = call("GET", f"/apps/{app_id}", user_id).json()
        listed = call("GET", f"/apps/{app_id}/files", user_id).json()
        state = app["status"] + (f" ({app['detail']})" if app.get("detail") else "")
        lines = [f"App {app['name']!r}: build {app['build']} runs, {state}."]
        if app.get("own_build"):
            from labb.server import github_apps
            link = github_apps.link_of(app_id, user_id)
            lines.append(f"Imported from GitHub ({link['repo']}, branch {link['base_branch']}): " if link else "Imported: ")
            lines[-1] += ("its own Dockerfile builds all of it, at build_app; changes go back as a pull request "
                          "(github_status, open_pull_request).")
            if not {f["path"] for f in listed} & set(github_apps.DOCKERFILES):
                lines.append("It has no Dockerfile yet, so it doesn't run: the user can pick how to run it on its page, or "
                             "write .labb/Dockerfile (labb's own, never in pull requests) that builds it and serves it on "
                             "$PORT (8080), then build_app.")
        elif not app.get("legacy"):
            page = self._page(app_id, user_id)
            if page and page.get("page"):
                how = ("its latest build failed (look_at_app says why), so the one before is what's served" if page.get("ok") is False
                       else "it's building now" if page.get("pending") else "it's built and live")
                lines.append(f"Its page (frontend/) builds and goes live by itself after each change: {how}.")
            lines.append("Its server is backend/ (only its /api/), which build_app builds and runs." if app.get("server")
                         else "It has no server (no backend/): it's its page only.")
            from labb.server import github_apps
            if (link := github_apps.link_of(app_id, user_id)) and link["own"]:
                lines.append(f"Its code is kept in its own GitHub repository, {link['repo']} ({link['base_branch']}): "
                             + ("each good build is pushed there by itself." if link["auto_push"] else "push_to_github pushes it."))
        if app.get("legacy"):
            lines.append("It was made before apps had files of their own, so it can't be changed: the user can make a new one.")
        lines += [f"{f['path']}  ({f['size']:,} bytes)" for f in listed] or ["(no files)"]
        if not app.get("legacy"):
            found = call("GET", f"/apps/{app_id}/settings", user_id).json()
            names = [v["name"] + (" (secret)" if v["secret"] else "") for v in found["variables"]]
            lines.append(f"Its environment variables, set by the user on its page: {', '.join(names) if names else 'none'}.")
            lines.append(f"Its data in /data: {found['data']['size']:,} of {found['data']['limit']:,} bytes.")
            lines.append("It has a database (DATABASE_URL in its environment): see db_schema." if app.get("database")
                         else "It has no database (the user can turn one on, on its page).")
            lines.append("It has storage (S3_BUCKET and the rest in its environment), every file's history kept: see storage_files."
                         if app.get("storage") else "It has no storage for files (the user can turn it on, on its page: Storage).")
            from labb.server import app_keys
            key = app_keys.current(app_id, user_id)
            if key and key["scopes"]:
                lines.append(f"It may use labb, as the user ({', '.join(key['scopes'])}): LABB_URL and LABB_API_KEY are in its "
                             "environment. Call it from the app's server with the starters' labb.py or labb.ts.")
                picked = app_keys.model_of(app_id)
                lines.append(f"Its questions to labb go to {picked}, picked by the user on its page" if picked else
                             "Its questions to labb go to labb's default model (the user can pick one on its page)")
            else:
                lines.append("It may not use labb (the user turns that on, on its page: Settings → Use labb).")
        return "\n".join(lines)

    def read_text(self, config, path: str) -> str:
        app_id, user_id = _who(config)
        return call("GET", _file(app_id, path), user_id).json()["content"]

    def write(self, config, path: str, content: str) -> str:
        app_id, user_id = _who(config)
        written = call("PUT", _file(app_id, path), user_id, json={"content": content}).json()
        return f"Wrote {written['path']} ({written['size']:,} bytes). {NEXT.get(part_of(path), '')}".strip()

    def delete(self, config, path: str) -> str:
        app_id, user_id = _who(config)
        call("DELETE", _file(app_id, path), user_id)
        return f"Deleted {path}. {NEXT.get(part_of(path), '')}".strip()

    def _page(self, app_id: str, user_id: str, wait: bool = False) -> dict | None:
        """Its page's last build (waiting for one that's pending, with `wait`), or None if it can't say"""
        try:
            return call("GET", f"/apps/{app_id}/page", user_id, timeout=BUILD_TIMEOUT,
                        params={"wait": "true" if wait else "false"}).json()
        except ValueError:
            return None

    def _page_failed(self, app_id: str, user_id: str, error: str) -> str:
        return (f"The page didn't build, so the last good one is still served (the user sees that one): "
                f"{self._with_file_lines(app_id, user_id, error)}\nFix that, and the page builds again by itself.")

    def _not_answering(self, app: dict, page: bool) -> str | None:
        """What's wrong when a build that runs doesn't answer: its page at /, its server at /api/health
        (any answer but a 5xx will do, as some servers have no such path)"""
        paths = (["/"] if page else []) + (["/api/health"] if app.get("server") else [])
        problem = None
        for attempt in range(ANSWER_TRIES):
            if attempt:
                time.sleep(ANSWER_WAIT)
            problem = None
            for path in paths:
                try:
                    response = httpx.get(f"{app['upstream']}{path}", timeout=10, follow_redirects=False)
                except httpx.HTTPError as e:
                    problem = f"{path} didn't answer ({e})"
                    break
                if response.status_code >= 500:
                    problem = f"{path} answered {response.status_code} {response.reason_phrase}: {app_toolset.cut(response.text, 400)}"
                    break
            if problem is None:
                return None
        return problem

    def build(self, config) -> str:
        app_id, user_id = _who(config)
        # The reply saves its changes as a version when it ends (commit_reply), not each build in it
        built = call("POST", f"/apps/{app_id}/build", user_id, timeout=BUILD_TIMEOUT, params={"save": "false"}).json()
        from labb.server import app_workflows, github_apps
        app_workflows.forget_contract(app_id)
        github_apps.after_build(app_id, user_id, built)
        said_unmet = _unmet(app_id, user_id)
        page = built.get("page")
        server = built.get("server") or {"ok": built["ok"], "error": built["error"]}
        said = self._server_built(app_id, user_id, built, server, page)
        if page and not page["ok"]:
            said += "\n\n" + self._page_failed(app_id, user_id, page["error"] or "")
        return said + said_unmet

    def _server_built(self, app_id: str, user_id: str, built: dict, server: dict, page: dict | None) -> str:
        """What a build says about its server (and, for an app that's only its page, about it)"""
        log = built["log"].split("\n\nThe server:\n", 1)[-1] if page and not page["ok"] else built["log"]
        tail = "".join(log.splitlines(keepends=True)[-LOG_LINES_BACK:]).strip()
        if server["ok"]:
            number = built["app"]["build"]
            if problem := self._not_answering(built["app"], page is not None):
                why = f"Build {number} runs, but doesn't answer as it should: {problem}"
                if error := latest_error(self._log_lines(app_id, user_id, ERROR_SEARCH_LINES)):
                    why += f"\nIts latest error:\n{self._with_file_lines(app_id, user_id, error)}"
                return why + "\nFix that, then build again."
            if not built["app"].get("server") and page is not None:
                return f"Build {number} worked: the page is built and live (the user's page shows it). Check it with look_at_app."
            return (f"Build {number} worked: it started and runs now (the user's page shows it). "
                    f"Check it with look_at_app and app_logs.\nThe end of its log:\n{tail}")
        built = {**built, "error": server["error"]}
        if (built["error"] or "").startswith("It built, but"):
            # The build's log says nothing about it: what the app wrote does, and the lines it names
            error = self._with_file_lines(app_id, user_id, built["error"])
            back = built["app"]["build"]
            if built.get("before_crashing"):
                after = (f"Build {back}, the one before it, runs again, but it was crashing too, so app_logs shows build "
                         f"{back}'s errors, not this one's: go by the error above.")
            else:
                after = f"So the last build that worked (build {back}) runs again."
            return f"The build failed. {error}\n{after} Fix the error, then build again."
        if typed := type_errors(log):
            # A Node server's type check (tsc, in its Dockerfile): its errors, and the lines of the first
            return (f"The build failed: the server's TypeScript doesn't type-check, so it wasn't run. "
                    f"{self._with_file_lines(app_id, user_id, typed)}\nThe last good build (build {built['app']['build']}) "
                    f"still runs. Fix the types, then build again.")
        return (f"The build failed: {built['error']}\nThe last good build (build {built['app']['build']}) still runs.\n"
                f"The end of its log:\n{tail}")

    def _with_file_lines(self, app_id: str, user_id: str, error: str) -> str:
        """An error with the lines of the app's file it names, when that's one file: a crash's (/app/server.ts
        is backend/server.ts in the files, as the starters' Dockerfiles copy backend/ to /app), or the
        page's build's (src/App.jsx:12:5 is frontend/src/App.jsx)"""
        found = where_in_app(error)
        if found is None:
            return error
        name, line, page = found
        try:
            paths = [f["path"] for f in call("GET", f"/apps/{app_id}/files", user_id).json()]
            matches = [p for p in paths if p == "frontend/" + name] if page else [p for p in paths if p == name or p.endswith("/" + name)]
            if len(matches) != 1:
                return error
            content = call("GET", _file(app_id, matches[0]), user_id).json()["content"]
        except ValueError:
            return error
        if line is None or not (shown := app_toolset.around(content, line)):
            return error
        return f"{error}\n{matches[0]} around line {line}:\n{shown}"

    def helper(self, config, language: str) -> str:
        app_id, user_id = _who(config)
        written = call("POST", f"/apps/{app_id}/labb-helper", user_id, params={"language": language}).json()
        return f"Wrote {written['path']} ({written['size']:,} bytes): import it in the app's server code. Build to see it run."

    def storage_helper(self, config, language: str) -> str:
        app_id, user_id = _who(config)
        written = call("POST", f"/apps/{app_id}/storage-helper", user_id, params={"language": language}).json()
        return f"Wrote {written['path']} ({written['size']:,} bytes): import it in the app's server code. Build to see it run."

    def _bucket(self, app_id: str, user_id: str) -> dict:
        found = call("GET", f"/apps/{app_id}/storage", user_id).json()
        if not found.get("enabled"):
            raise ValueError("the app has no storage. The user turns it on, on its page (Storage tab); then it gets S3_BUCKET "
                             "and the rest" if found.get("available") else "this server has no storage for apps")
        return found

    def storage_files(self, config, prefix: str) -> str:
        app_id, user_id = _who(config)
        found = self._bucket(app_id, user_id)
        lines = [f"Storage {found['bucket']}: {found['files']:,} files, {found['bytes']:,} of {found['limit']:,} bytes with their "
                 f"history ({found['versions']:,} versions; it keeps {found['keep_versions']} older versions of each, "
                 + (f"for {found['keep_days']} days)." if found["keep_days"] else "however old).")]
        listed = call("GET", f"/apps/{app_id}/storage/files", user_id, params={"prefix": prefix}).json()
        lines += [f"{folder}  (folder)" for folder in listed["folders"]]
        lines += [f"{f['key']}  {f['size']:,} bytes, {f['modified']}, {f['content_type'] or 'no type'}"
                  + (f", {f['versions']} versions" if f["versions"] > 1 else "") for f in listed["files"]]
        if not listed["folders"] and not listed["files"]:
            lines.append(f"Nothing under {prefix!r}." if prefix else "It's empty.")
        if listed["next"]:
            lines.append("… more not shown: look in a folder.")
        return app_toolset.cut("\n".join(lines))

    def storage_history(self, config, key: str) -> str:
        app_id, user_id = _who(config)
        self._bucket(app_id, user_id)
        found = call("GET", f"/apps/{app_id}/storage/history", user_id, params={"key": key}).json()["versions"]
        lines = [f"{v['version']}  {v['modified']}  " + ("deleted" if v["deleted"] else f"{v['size']:,} bytes")
                 + ("  (newest)" if v["latest"] else "") for v in found]
        return "\n".join(lines)

    def storage_restore(self, config, key: str, version: str) -> str:
        app_id, user_id = _who(config)
        self._bucket(app_id, user_id)
        made = call("POST", f"/apps/{app_id}/storage/restore", user_id, json={"key": key, "version": version.strip()}).json()
        return f"{key} is as it was in {version.strip()} again, as its newest version ({made['version']}); the ones after it stay in its history."

    def github_status(self, config) -> str:
        from labb.server import github_apps
        app_id, user_id = _who(config)
        found = github_apps.status(app_id, user_id)
        if found["repo"] is None:
            return ("It has no repository on GitHub. When the user asks, create_github_repo makes a private one with its files, "
                    "and connect_github_repo links it to one of theirs" + (f" (as {found['login']} on GitHub)." if found["login"] else
                    ", once they've connected GitHub in Settings → Integrations or given labb a token on the app's GitHub tab."))
        unpushed = found["unpushed"]
        lines = [f"{found['repo']}, from {found['base_branch']} at {found['base_sha'][:7]}"
                 + (f" ({found['behind']} newer commit(s) on {found['base_branch']})" if found["behind"] else "")]
        listed = [f"{kind} {path}" for kind in ("added", "changed", "removed") for path in unpushed[kind]]
        lines.append("Not on GitHub yet: " + (", ".join(listed[:40]) + (" …" if len(listed) > 40 else "") if listed else "nothing"))
        taken = found.get("versions") or []
        if taken or found.get("pending"):
            lines.append(f"A push takes {len(taken)} version(s) since the last one, as one commit: "
                         + "; ".join(v["message"].split("\n")[0] for v in taken[-10:])
                         + (" (and changes not saved yet)" if found.get("pending") else ""))
        pull = found["pull_request"]
        if found["own"]:
            lines.append("Its own repository (labb made it): push_to_github commits to " + found["base_branch"]
                         + ", or opens a pull request with how='pull_request'"
                         + (", and each good build is pushed by itself" if found["auto_push"] else ""))
            if pull:
                lines.append(f"Pull request #{pull['number']} ({pull['state']}, {pull['branch']}): {pull['url']}")
        else:
            lines.append(f"Pull request #{pull['number']} ({pull['state']}, {pull['branch']}): {pull['url']}" if pull else "No pull request yet")
        return "\n".join(lines)

    def create_github_repo(self, config, name: str) -> str:
        from labb.server import github_apps
        app_id, user_id = _who(config)
        made = github_apps.create_repo(app_id, user_id, name)
        return (f"Made the private repository {made['repo']} ({made['url']}) and pushed {made['files']} files to "
                f"{made['branch']}; each good build is pushed there by itself.")

    def connect_github_repo(self, config, repo: str) -> str:
        from labb.server import github_apps
        app_id, user_id = _who(config)
        made = github_apps.connect_repo(app_id, user_id, repo)
        if not made["own"]:
            unpushed = made["unpushed"]
            counts = ", ".join(f"{len(paths)} {kind}" for kind, paths in unpushed.items() if paths) or "none"
            return (f"Connected to {made['repo']} ({made['branch']}), which has code of its own: nothing was pushed. The app's "
                    f"files differ from it ({counts}): open_pull_request gives them back as a pull request, when the user asks.")
        taken = f" Took {', '.join(made['taken'])} from GitHub into the app." if made["taken"] else ""
        return (f"Connected to {made['repo']} and pushed {made['files']} files to {made['branch']} ({made['url']}); each good "
                f"build is pushed there by itself.{taken}")

    def push_to_github(self, config, message: str, how: str = "main") -> str:
        from labb.server import github_apps
        app_id, user_id = _who(config)
        pushed = github_apps.push(app_id, user_id, message, how)
        counts = ", ".join(f"{n} {kind}" for kind, n in pushed["files"].items() if n)
        if pushed.get("how") == "pull_request":
            return f"Pushed {counts} to {pushed['branch']}: pull request #{pushed['number']}, {pushed['url']}"
        return f"Pushed {counts} to {pushed['branch']} as one commit: {pushed['url']}"

    def open_pull_request(self, config, title: str, description: str) -> str:
        from labb.server import github_apps
        app_id, user_id = _who(config)
        made = github_apps.pull_request(app_id, user_id, title, description)
        counts = ", ".join(f"{n} {kind}" for kind, n in made["files"].items() if n)
        return f"Pushed {counts} to {made['branch']}: pull request #{made['number']}, {made['url']}"

    def history(self, config) -> str:
        app_id, user_id = _who(config)
        found = call("GET", f"/apps/{app_id}/versions", user_id).json()
        lines = []
        if found["unsaved"]:
            lines.append(f"Changed since the current version (saved when this reply ends): {', '.join(found['unsaved'])}")
        line = lambda v, mark: (f"{mark}{v['id'][:12]}  {v['at']}  {v['message']}  ("
                                + (", ".join(v["files"][:6]) + (f" and {len(v['files']) - 6} more" if len(v["files"]) > 6 else "")
                                   or "no files") + ")")
        for v in found["versions"][:30]:
            lines.append(line(v, "* " if v.get("current") else ("> " if v.get("ahead") else "  ")))
        if any(v.get("ahead") for v in found["versions"]):
            lines.append("* is where the files are; > are newer versions to go forward to (restore_app_version).")
        for aside in found.get("aside", [])[:3]:
            lines.append("Set aside (a change was saved while back before them; still there to go to):")
            lines += [line(v, "  ") for v in aside["versions"][:5]]
        return "\n".join(lines) or "No versions yet."

    def _version(self, app_id: str, user_id: str, version: str) -> str:
        """A version's whole id, from its start as app_history gives it"""
        version = version.strip().lower()
        if len(version) < 7:
            raise ValueError("give at least the first 7 characters of the version, as app_history lists it")
        found = call("GET", f"/apps/{app_id}/versions", user_id).json()
        listed = found["versions"] + [v for aside in found.get("aside", []) for v in aside["versions"]]
        matches = [v["id"] for v in listed if v["id"].startswith(version)]
        if len(matches) != 1:
            raise ValueError(f"no single version starts with {version!r}: see app_history")
        return matches[0]

    def version_diff(self, config, version: str) -> str:
        app_id, user_id = _who(config)
        if version.strip().lower() in ("unsaved", "changes", ""):
            found = call("GET", f"/apps/{app_id}/versions/unsaved/diff", user_id).json()["diff"]
            return found or "Nothing changed since the last version."
        full = self._version(app_id, user_id, version)
        return call("GET", f"/apps/{app_id}/versions/{full}/diff", user_id).json()["diff"] or "(no changes)"

    def restore(self, config, version: str) -> str:
        app_id, user_id = _who(config)
        full = self._version(app_id, user_id, version)
        moved = call("POST", f"/apps/{app_id}/versions/{full}/go", user_id).json()
        ahead = sum(1 for v in moved["versions"] if v.get("ahead"))
        kept = " (changes not saved yet were saved as a version first)" if moved.get("saved") else ""
        return (f"The files are as they were in {full[:12]} again{kept}: the page goes live by itself; build the app "
                "to run its server." + (f" {ahead} newer version{'s' if ahead != 1 else ''} can be gone forward to again "
                                        "with restore_app_version." if ahead else ""))

    def list_uploads(self, config) -> str:
        app_id, user_id = _who(config)
        found = call("GET", f"/apps/{app_id}/uploads", user_id).json()
        lines = [f"{u['path']} ({sized(u['size'])}, {u['at']})" for u in found["uploads"]]
        return "\n".join(lines or ["Nothing uploaded."]) + f"\nRoom for uploads now: {sized(found['room'])}."

    def read_upload(self, config, name: str, start_line: int = 1, end_line: int = 0) -> str:
        app_id, user_id = _who(config)
        found = call("GET", f"/apps/{app_id}/uploads/{quote(name, safe='')}", user_id,
                     params={"start_line": start_line, "end_line": end_line}).json()
        return app_toolset.cut(upload_view(found, numbered=True))

    def copy_upload(self, config, name: str, to: str) -> str:
        app_id, user_id = _who(config)
        copied = call("POST", f"/apps/{app_id}/uploads/{quote(name, safe='')}/copy", user_id, json={"to": to}).json()
        return (f"Copied to {copied['path']} ({sized(copied['size'])})" + (": the page goes live by itself."
                if copied["path"].startswith("frontend/") else ": build_app to use it in the server."))

    def db_schema(self, config) -> str:
        app_id, user_id = _who(config)
        found = call("GET", f"/apps/{app_id}/database", user_id).json()
        if not found.get("enabled"):
            return ("It has no database: turn_on_database gives it one (DATABASE_URL), as does its page's Database tab."
                    if found.get("available") else "This server has no databases for apps.")
        lines = [f"Database {found['name']}: {found['size']:,} of {found['limit']:,} bytes."]
        api = found.get("api") or {}
        if api.get("enabled"):
            users = call("GET", f"/apps/{app_id}/users", user_id).json()["total"]
            lines.append("Its API is on, at its port + 100: /rest/ for what migrations grant to anon and authenticated, "
                         f"/auth/ sign-in for its own users ({users:,} so far; new ones "
                         f"{'can' if api.get('signups') else 'can not'} sign up), /client.js for its pages.")
        else:
            lines.append("Its API is off (turn_on_database_api turns it on). Migrations can still refer to "
                         "auth.users and auth.uid().")
        applied = [m["name"] for m in found["migrations"]]
        lines.append(f"Migrations applied: {', '.join(applied) or 'none'}" + (f"; not yet (build to apply): {', '.join(found['pending'])}" if found["pending"] else ""))
        for t in found["tables"]:
            columns = ", ".join(f"{c['name']} {c['type']}{'' if c['nullable'] else ' not null'}" for c in t["columns"])
            lines.append(f"{t['kind']} {t['schema']}.{t['name']} (~{t['rows']} rows): {columns}")
        return "\n".join(lines)

    def db_query(self, config, sql: str) -> str:
        app_id, user_id = _who(config)
        found = call("POST", f"/apps/{app_id}/database/query", user_id, json={"sql": sql, "write": False}).json()
        if not found["columns"]:
            return f"Done ({found['rowcount']} rows)."
        rows = [" | ".join(found["columns"])] + [" | ".join("NULL" if v is None else str(v) for v in r) for r in found["rows"]]
        return app_toolset.cut("\n".join(rows) + ("\n… (more rows not shown)" if found["truncated"] else ""))

    def _log_lines(self, app_id: str, user_id: str, lines: int) -> list[str]:
        return call("GET", f"/apps/{app_id}/logs", user_id, params={"tail": lines}).json()["lines"].splitlines()

    def logs(self, config, lines: int) -> str:
        app_id, user_id = _who(config)
        found = self._log_lines(app_id, user_id, max(lines, ERROR_SEARCH_LINES))
        shown = found[-lines:]
        if not "\n".join(shown).strip():
            return "(nothing written yet)"
        text = "\n".join(shown)
        # Node writes an error before its stack, so the last lines can be only the stack
        if not any(ERROR_LINE.search(line) for line in shown) and (error := latest_error(found[:-lines])):
            text = f"The latest error, from before these lines:\n{error}\n…\nThe last {len(shown)} lines:\n{text}"
        return app_toolset.cut(text)

    def look(self, config, path: str) -> str:
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError('the path has to start with one "/", e.g. "/" or "/api/items"')
        app_id, user_id = _who(config)
        app = call("GET", f"/apps/{app_id}", user_id).json()
        # A page that's being built is waited for, and one that failed says why
        failed = ""
        if not path.startswith("/api") and not app.get("legacy"):
            page = self._page(app_id, user_id, wait=True)
            if page and page.get("page") and page.get("ok") is False:
                failed = self._page_failed(app_id, user_id, page.get("error") or "") + "\n\nWhat's served now:\n"
        if app["status"] != "running":
            why = f"the app isn't running ({app['status']}{': ' + app['detail'] if app.get('detail') else ''})"
            if error := latest_error(self._log_lines(app_id, user_id, ERROR_SEARCH_LINES)):
                why += f". Its latest error:\n{error}"
            raise ValueError(why)
        try:
            response = httpx.get(f"{app['upstream']}{path}", timeout=20, follow_redirects=False)
        except httpx.HTTPError as e:
            raise ValueError(f"the app didn't answer: {e}. Look at app_logs")
        kind = response.headers.get("content-type", "")
        head = f"{response.status_code} {response.reason_phrase} · {kind or 'no content type'}"
        if location := response.headers.get("location"):
            head += f" · goes to {location}"
        if kind and not any(t in kind for t in ("text", "json", "javascript", "xml", "svg")):
            return f"{failed}{head}\n({len(response.content):,} bytes, not text)"
        return f"{failed}{head}\n\n{app_toolset.cut(response.text)}"


app_toolset.backend = Backend()


# What a fresh start carries over from the session it leaves: the user's last messages, each cut
FRESH_ASKS, FRESH_ASK_CHARS, FRESH_ERROR_CHARS = 4, 400, 1200


def fresh_start(app_id: str, user_id: str, thread_id: str) -> str:
    """The first message of a session that starts again from a stuck one: what the user asked
    there, the steps left, and where the app is now, but none of what the model concluded"""
    from labb.agent import chat_agent
    from labb.tools import todo

    app = call("GET", f"/apps/{app_id}", user_id).json()
    messages = chat_agent.get_state({"configurable": {"thread_id": thread_id}}).values.get("messages", [])
    asked = [m.text.strip() for m in messages if m.type == "human" and m.text.strip()]
    # The first (what it's for) and the latest ones
    picked = asked[:1] + [a for a in asked[1:][-(FRESH_ASKS - 1):] if a != asked[0]] if asked else []
    lines = ["Let's start fresh on this app. An earlier session got stuck going round in circles, so don't go by what "
             "it concluded or by notes it wrote: look at the files as they are now."]
    if picked:
        lines.append("What I asked for there:\n" + "\n".join(
            "- " + (a if len(a) <= FRESH_ASK_CHARS else a[:FRESH_ASK_CHARS] + "…").replace("\n", " ") for a in picked))
    steps = todo.open_items(todo.items_for({"configurable": {"thread_id": thread_id, "user_id": user_id}}))
    if steps:
        lines.append("Steps it hadn't finished:\n" + "\n".join(f"- {step['task']}" for step in steps))
    state = app["status"] + (f" ({app['detail']})" if app.get("detail") else "")
    now = f"Where the app is now: build {app['build']} runs, {state}."
    build = call("GET", f"/apps/{app_id}/build", user_id).json()
    error = ""
    if build.get("ok") is False and build.get("error"):
        error = f"Its last build (build {build['build']}) failed: {build['error']}"
    elif app["status"] != "running" or app.get("detail"):
        if found := latest_error(Backend()._log_lines(app_id, user_id, ERROR_SEARCH_LINES)):
            error = f"Its latest error:\n{found}"
    if error:
        # Node's stack and version say nothing about the app: the lines of its file do
        kept = [line for line in error.splitlines() if not line.lstrip().startswith("at ") and not line.startswith("Node.js v")]
        error = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()
        error = error if len(error) <= FRESH_ERROR_CHARS else error[:FRESH_ERROR_CHARS] + "…"
        now += "\n" + Backend()._with_file_lines(app_id, user_id, error)
        lines.append(now)
        lines.append("Start with that error: read the file it names around the line it names, fix it, build, and check "
                     "the app with look_at_app. Then go on with what I asked for.")
    else:
        lines.append(now)
        lines.append("Check how it works now with look_at_app, then go on with what I asked for.")
    return "\n\n".join(lines)
