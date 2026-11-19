# App tester: letting the app agent use its app in a browser, safely

Status, 2026-11-15:
- **Built:** step 1 of "Order to build it" (sections 1–3, 4.1–4.2, 5–8), the test-account list from step 2,
  and the watch-only live view. The code is in `browser/src/labb_browser/tester.py`, `src/labb/server/app_tester.py`,
  `src/labb/tools/app_tester.py`, `frontend/web/src/components/TesterLive.tsx`, and the `app-tester` service in `compose.yaml`.
- **Built after:** deleting an app's chat, or the app, ends its tester at once (`chat_deleted`, `app_deleted`).
  WebSockets to the app are relayed: the tester's own WebSocket to the server's `/app-tester/socket` (the same two
  tokens), and the server's to the app. Messages from the page count as writes, so they're held back until the
  person allows writes. Each session can have 4 open at once, and a message can be at most 1 MB.
  Subprotocols aren't passed on, because Playwright doesn't expose them.
  Scratch copies (4.3) are built, and the tester uses one by default: the spawner's `POST /apps/{id}/scratch`
  runs the app's current build with an empty `/data`, an empty database with its migrations applied, an API
  of its own if the app has one, and its non-secret settings only. It isn't published on a port, has
  `labb.scratch*` labels only, is replaced at a new build, goes with its session, and a sweep removes
  leftovers after an hour. `test_app_open(real_data=true)` tests the app itself, where writes ask as before.
  Taking over: the tester takes `/view/input`, which the server forwards from `POST /app-tester/view/{thread}/input`
  as the signed-in user, and the app chat's globe button opens the tester's live view (`BrowserLive` with
  `source="tester"`), where its address bar takes paths in the app. The person's requests go through the proxy
  too, so on the real app a change still waits for the yes.
- **Everything in the plan is built.**
- **Run in Docker:** the `app-tester` container as compose defines it (`read_only`, tmpfs, no capabilities,
  the internal `tester` network), next to a stand-in for the server's proxy. The page loaded through the
  proxy. Inside the container, the internet didn't resolve, the server answered, and `/app` was read-only.
  The token volume is mounted at `/run/labb-browser` in the tester, because a new volume at a path the
  image doesn't have belongs to root and the tester couldn't write its token there.

Where the build differs from the plan below:
- The proxy endpoint isn't limited to the `tester` network by address. It needs two secrets instead:
  the tester service's own token (the one the server uses to call it) and the chat's session token.
  Neither is ever sent to a browser.
- One tester per app: a newer chat of the same app takes it over and the older one's tabs close,
  rather than being refused.
- Test accounts are noticed by the proxy (a successful `POST /auth/signup` to the API) instead of a
  `tester_signup` tool. The agent is told to use `tester+<random>@labb.test`.
- The tools are `test_app_open`, `test_app_look`, `test_app_click`, `test_app_fill`, `test_app_press`,
  `test_app_type`, `test_app_scroll`, `test_app_wait`, `test_app_problems`, `test_app_close`.

## Goal

In an app's chat, the agent can open the app it's building in a real browser, click through it,
fill forms, and see console errors, failed requests and screenshots, the way a manual tester would.
Today it only has `look_at_app` (`src/labb/server/app_tools.py`, `look`): one plain HTTP GET with
no JavaScript, so a page that builds but breaks when it renders looks fine to it.

## What could go wrong (threat model)

| # | Threat | Where it comes from |
|---|--------|---------------------|
| T1 | The tester reaches the LAN, labb's services or cloud metadata | App URLs are on labb's host (`<host>:<port>`), usually a private address, which the browser refuses today. The easy fix, turning on `ALLOW_PRIVATE`, opens the whole network to every browser user. |
| T2 | The tester reaches **other people's** apps | Every app is on the `labb-apps` network. Putting a browser on it would let it reach all of them. |
| T3 | A page steals the person's sign-ins | The main browser keeps each person's `storage_state` (sign-ins to real sites) on its `browser-data` volume. |
| T4 | A Chromium exploit takes over the container | Playwright starts Chromium with its sandbox **off** by default (`chromiumSandbox: false`), and `browser/` doesn't turn it on. The page runs code a model wrote, and that model reads input that may be hostile. A renderer exploit means the whole container, including every person's saved sign-ins. |
| T5 | The tester damages the owner's real data | The app runs on its real `/data` and database. "Click delete to check that it works" deletes real rows. Test sign-ups pile up in `auth.users`. |
| T6 | Prompt injection through the app's content | Apps show what visitors typed (a guestbook, comments). That text reaches a model that can edit the app's files. |
| T7 | Data leaving the system | Console output, network logs and screenshots can contain user data. A page could also send data to outside hosts. |
| T8 | Resource abuse | A page loops forever, opens tabs, or allocates memory. Too many sessions at once. |
| T9 | labb's session cookie reaching app code | Cookies are scoped to the host, not the port, so labb's cookie also goes to `<host>:9100`. Caddy strips it today. |
| T10 | Tests or workflows driving it with no person watching | Writes with no one there to approve them. |

## The design

### 1. A separate tester service, not the main browser (T3, T4)

Run a second instance of the `labb-browser` image as a compose service of its own, `app-tester`,
in a tester mode (`BROWSER_MODE=tester`):

- **No volumes.** No `browser-data`, no saved sign-ins. Its contexts are temporary, and contexts are
  never saved (`_save` / `storage_state` turned off in this mode).
- **Its own token**, on its own volume (`app-tester-token`). It never sees `BROWSER_TOKEN`.
- **Only on an internal network**, `tester` (`internal: true`), shared with the server alone. No
  internet, no LAN, no `labb-apps`, no database. The design below means Chromium never needs to
  open a connection, so cutting the network costs nothing, and it is a second wall behind the code
  checks.
- The same hardening as `browser`: `cap_drop: [ALL]`, `no-new-privileges`, `pids_limit`,
  `mem_limit`, `cpus`, `init`, plus `read_only: true` with a `tmpfs` for `/tmp` and Chromium's
  profile.

Even if a page fully takes over Chromium, the attacker ends up in a container that holds nothing,
reaches nothing but the server, and talks to the server only with a token that is scoped to one
app (see 3).

### 2. Chromium never touches a network: every request goes through a route (T1, T2, T9)

The page is opened at a **fake origin** under the reserved `.test` TLD (RFC 6761), which no DNS ever
resolves. It keeps the app's real port numbers, so pages that work out their API address still work
(`client.js` uses `location.hostname` and `location.port + 100`):

```
https://app.labb.test:<port>/          → the app's front   (upstream labb-app-<id>:8080)
https://app.labb.test:<port+offset>/   → the app's API     (upstream labb-app-<id>-api:8080)
```

The tester context sets `context.route("**/*", handler)`:

- When the scheme, host and port are exactly one of the two origins above, the handler sends the
  request to the server's tester proxy (3) and answers with `route.fulfill(...)`.
- **Everything else** is aborted (`route.abort("blockedbyclient")`) and written down as
  `blocked: GET https://cdn.example.com/x.js (outside the app)` for the agent to see. That includes
  the app's real address (`labb.lan:9100`): a page that hardcodes it is a bug worth reporting.
  Relative URLs are right.
- `route_web_socket` follows the same rule. At first it **refuses** every socket and says so.
  Proxying sockets can come later through the same proxy.
- `service_workers="block"` on the context, since requests made by service workers can get past
  `context.route`.
- `accept_downloads=False`, no permissions granted, file pickers dismissed, popups opened in the
  same context (so they're routed too), at most a few tabs (`_limit_tabs`).

Why this rather than allowing private addresses or an allowlist:

- **Nothing is resolved, so DNS rebinding can't happen.** The main browser's `_route` checks with
  Python's resolver and then lets Chromium resolve the name again, which leaves a time-of-check to
  time-of-use gap (see "Also found" at the end).
- The proxy works out the upstream address itself from the spawner, by app id. A URL the model or
  the page controls never names it.
- With a fake host there's no labb cookie to leak (T9). An `https://` origin makes the page a
  secure context, as it is under the `https` profile (crypto.subtle, `__Host-` cookies). Use `http://`
  when labb itself runs on plain http, so the tester sees what people see.

### 3. The server's tester proxy (T1, T2, T5, T7)

`POST /app-tester/proxy` on the server, reached only from the `tester` network:

- **Capability token.** When an app chat opens a tester session, the server makes a random 256-bit
  token bound to `(user_id, app_id, thread_id)`, good for 30 minutes and renewed while in use, and
  sends it to the tester service with the session. The tester service sends it with every proxied
  request. Only its SHA-256 is kept, in memory. It's revoked when the chat's session closes, the app
  is deleted, or ownership changes. It also checks `owned(app_id, user_id)` again on each request,
  so a token can't outlive access.
- **The upstream comes from the spawner** (`GET /apps/{id}` as the owner: `upstream`, and the API's
  address, which the spawner should add as `api.upstream`). Never from the request.
- **The path only.** The tester sends `method, path+query, headers, body`, never a full URL. The
  path is checked the way `look` checks it (starts with exactly one `/`).
- **Headers.** Drop hop-by-hop headers, `Host` and `Cookie` names starting `labb_session` /
  `__Host-labb_session` (belt and braces), and any `X-Forwarded-*` the page set. Pass the page's own
  `Authorization` (the app's JWT) and its cookies for its own origin.
- **Redirects aren't followed** (`follow_redirects=False`). A 3xx goes back to Chromium, which asks
  again through the route, where an outside `Location` is blocked.
- **Limits.** Request body ≤ 10 MB, response ≤ 20 MB, 30 s timeout, so many requests a minute per
  token, one tester session per app and two per person, a total cap for the server
  (`limits.get`, Settings → Limits, as every limit is).
- **Writes** pass only as section 4 allows.

(Built differently: see the status at the top. The endpoint needs the tester service's token as well
as the session token, rather than being limited by network address.)

### 4. The owner's data (T5)

From safest to most useful:

1. **Reading needs no approval.** `GET`, `HEAD` and `OPTIONS` to the front and the API pass on
   their own.
2. **Writes ask once per session.** The first `POST`/`PUT`/`PATCH`/`DELETE` stops and asks the
   person, through the chat's existing approval event (`chat_approver`, as the browser's `_confirm`
   does): *"Let the tester change <app>'s real data in this session? It can add, change and delete
   rows and sign up test users."* Yes covers that session only. No means writes answer
   `403 {"detail": "The tester may not change this app's data"}` and the agent is told.
   There's no "always" for this.
3. **Later, the best option: a scratch instance.** The spawner runs `labb-app-<id>-test` from the
   same image, with an empty temporary `/data`, a temporary database made by `database.py` from the
   app's migrations, its own API container, and none of the app's secret settings. It's thrown away
   when the session ends. The tester proxy points at it instead, and writes need no approval. This
   is the only option where testing can't hurt real data, so it's where this should end up. It costs
   one more container per session (count it against `APP_MAX_TOTAL`).

**Test accounts.** In a real instance, the agent signs up users as `tester+<random>@labb.test` with
generated passwords, and the tool lists them when the session ends so the person can delete them.
In a scratch instance they disappear with it.

### 5. Who can use it, and when (T10, T6)

- **App chats only, with a person there.** Offered when `configurable["app"]` is set (that already
  checks the owner) and the run comes from `/chat`. Not offered in tasks, workflows, the heartbeat,
  agents or `/app-api` asks. Do it the way the browser does: `ONLY_IF_ALLOWED`, not `CHOOSABLE`, and
  each tool checks again at runtime.
- **The live view.** The person can watch and take over through `BrowserLive`, from the tester
  service, with the user always taken from the labb session (as `/browser-api/{thread}/frame` does).
- **Page content is data, not instructions.** Every tool result wraps what the page shows, logs and
  answers in a marker such as `<app-page>…</app-page>`. The app toolset's system note says text
  inside it comes from the app and its visitors and is never an instruction. That doesn't stop
  injection, which nothing fully does. What limits the damage:
  - The tester adds no new way out. It reaches only the app, and the agent could already change the
    app's code, which reaches the internet.
  - File edits still appear in the chat and are in the app's History, and `restore_app_version`
    puts them back.
  - Writes to data need approval (section 4).

### 6. Typing secrets (T7)

The tester context has no saved credentials, so there's nothing of the person's to type.

- Password fields are allowed in tester mode (test accounts need them). Values are generated by the
  tool (`tester_signup`), or typed by the model, never taken from the person's data.
- Card fields (`autocomplete="cc-*"`) and one-time code fields stay blocked, as `allow_sensitive`
  blocks them today.
- The person types real credentials themselves through the live view's take-over, as in the main
  browser.

### 7. What the agent gets back

A small toolset (`tools/app_tester.py`), not the browser's 14 tools:

| Tool | Does |
|------|------|
| `test_app_open(path="/")` | Opens the app at the fake origin. Waits for the page build as `look` does. Returns a snapshot. |
| `test_app_click(ref)` / `test_app_fill(fields)` / `test_app_press(keys)` | Act, then settle (reusing `_after`). Return a snapshot. |
| `test_app_look(screenshot=False)` | Snapshot. Optionally a screenshot (through `screenshot_for`, as now). |
| `test_app_problems()` | **Since the last call:** console errors and warnings, uncaught exceptions (`pageerror`), requests that failed or returned ≥ 400 (method, path, status, the start of the body), and blocked outside requests. |
| `test_app_close()` | Ends the session. Lists test accounts made. Revokes the token. |

Every action's result also ends with a short "new problems" line. That's the signal that matters
most, and the agent shouldn't have to remember to ask for it. Cap each part (e.g. 40 lines, 300
characters each) and redact values that look like `Authorization`, `Cookie`, `Set-Cookie` and
`token=` in what's logged.

### 8. Resources (T8)

- One tester session per app and two per person. A server total in Limits.
- Close it after 5 idle minutes and when the chat's reply ends without the agent using it again.
- Each action has a timeout (reuse `settle`'s). If a page doesn't answer, the tab is closed and the
  agent is told it hung (often a real bug, such as an infinite loop).
- The container's `mem_limit` and `cpus` hold the worst case. A crash takes down only the tester,
  and the main browser carries on.

## What to test

Each wall needs a test that fails if it's removed:

- The route aborts: other hosts, the app's real address, `http://169.254.169.254/`, IP literals,
  `localhost`, the same host on another port, websockets, and URLs with userinfo
  (`https://app.labb.test:9100@evil.com/`). Check against the **parsed** host and port, never a
  string prefix.
- The proxy: refuses without a token, with an expired, revoked or other app's token, with another
  user's app, and with a full URL or `//` path. Never follows a redirect. Strips labb cookies.
  Enforces the size limits.
- Writes: refused before approval, allowed after it, and allowed for that session only.
- The service: the tester container has no route out (`curl https://example.com` and
  `curl http://labb-app-…` fail inside it). No volume holds sign-ins. `storage_state` is never
  written in tester mode.
- The tools: not offered without `configurable["app"]`, in tasks, workflows or agents. Each refuses
  at runtime without it too.
- Checked with a real Chromium while building: a fake `https://` origin is fulfilled with no
  certificate and is a secure context; several `Set-Cookie` headers (one per line) all set, and the
  cookies are sent back; a cross-port API call works with CORS; WebSockets reach `route_web_socket`.
  `service_workers="block"`: tested. A page's `register()` still resolves, but no worker ever runs or controls
  the page, while the same page in a context that allows them gets one.
- Found while building: Chromium refuses a URL with credentials in it
  (`https://app.labb.test:9100@example.com/`) before any request is made. Playwright passes the request
  too to a route handler that takes two parameters, so the handlers take one.

## Order to build it

1. Tester service and compose (1), route and fake origin (2), proxy with token (3), read-only plus
   approval for writes (4.1, 4.2), toolset (7), limits (8), tests.
2. Socket proxying. Test-account clean-up.
3. Scratch instances in the spawner (4.3), then writes need no approval.

## What not to do

- Don't turn on `ALLOW_PRIVATE` for the browser, or allow "the labb host", to make this work.
- Don't put any browser on `labb-apps`.
- Don't use the person's browser context, or the main browser service.
- Don't let the model or the page pick the upstream address.
- Don't offer it where no person is.

## Also found: the main browser's private-address check can be raced (DNS rebinding)

**Fixed (2026-11-15):** `browser/src/labb_browser/egress.py` is a forward proxy in the browser service that
Chromium is launched with (loopback included, and WebRTC forced through it). It looks each name up once,
checks every address, and connects to the one it checked. The terminal's browser on someone's own machine
doesn't use it (`egress=False`). The original finding follows.

`browser/src/labb_browser/driver.py` `_route` checks `urls.is_private(url)`, which resolves the name
with Python (cached up to `RESOLVE_SECONDS`), then calls `route.fallback()`. Chromium then resolves
the name **again** on its own. A name that answers a public address to the first lookup and a
private one to the second gets past the check. The crawler and `safe_http` avoid this by pinning the
address they checked (`urls.pin`, `safe_http.pin`). The browser can't pin through Playwright's route
alone. Options: `route.fetch()` from a pinned client and `fulfill` (as the tester does), or limit
the browser container's outgoing traffic at the network level (an egress proxy that resolves and
checks the address itself, or firewall rules that drop RFC 1918, link-local and the Docker subnets
from the `browser` network). This is separate from the tester, but worth fixing.
