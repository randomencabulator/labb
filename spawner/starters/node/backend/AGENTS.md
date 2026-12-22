# The app's server

This file is for coding agents changing the server. It's [Express](https://expressjs.com) 5, in
**TypeScript** run by Node.js 24 (ES modules: `import`), serving the app's JSON API under `/api/` on
port 8080. It doesn't serve the page: `frontend/` is built and served apart, by itself, and the page's
`fetch("/api/…")` calls come here. Never add the page's files or a static file server here.

## Files

| | |
|---|---|
| `server.ts` | the app: uses each part of the API, and `/api/health` (keep it: labb asks it after each build) |
| `items.ts` | the items API: **the example to copy** for each thing the app keeps |
| `db.ts` | the database: `db.query`, `db.one`, `db.execute` (read its top) |
| `../db/migrations/*.sql` | the tables, made by migrations |
| `labb.ts` | calls labb from the server, if the app may use it |
| `storage.ts` | files in the app's storage (uploads, images…), every version kept, once it has storage (read its top) |
| `package.json` | packages, with exact versions |
| `tsconfig.json` | the type check's settings (strict): leave it as it is |
| `Dockerfile` | how the server is built: leave it as it is |

## TypeScript here

Node runs the `.ts` files as they are, by leaving out the types: nothing is compiled, and there's no
`dist/`. So write only TypeScript that is types on top of JavaScript:
- Import other files with their `.ts` ending: `import * as db from "./db.ts"`.
- Import a type with `type`: `import express, { type Request } from "express"`.
- No `enum` (use `const KINDS = ["a", "b"] as const` and `type Kind = (typeof KINDS)[number]`), no
  `namespace`, no constructor parameter properties (`constructor(private x: number)`).
- `import.meta.dirname` is the file's folder (there's no `__dirname`).

Every build checks the types first (`tsc`, strict): a type error fails the build with its file and
line, and the last good build keeps running. Give a table's rows an interface (`Item` in `items.ts`) and
name it in the `db` calls: `db.one<Item>(…)`. A handler that ends early returns nothing:
`return void res.status(404).json({ error: "No such item" })`.

## Adding to the API

To keep something new (notes, say):
1. **A table**: `db/migrations/0002_notes.sql`, like `0001_items.sql`. Never change a migration
   that ran; write the next one. SQL that works in SQLite and Postgres: `id TEXT PRIMARY KEY` (made
   with `crypto.randomUUID()`), `TEXT`, `INTEGER`, `BOOLEAN`, `TIMESTAMP … DEFAULT CURRENT_TIMESTAMP`.
2. **Its routes**: `notes.ts`, a copy of `items.ts` with the names changed: a `Note` interface, an
   `express.Router()` with `async` handlers, `db` calls with `?` for values, `export default router`.
3. **Use it** in `server.ts`: `import notes from "./notes.ts";` and `app.use("/api/notes", notes);`,
   next to items (before the `/api` 404).
4. **The page** calls it with `api("/api/notes")` from `@/lib/api` (see `frontend/AGENTS.md`).

Then build the app, and check it with `look_at_app("/api/notes")`.

## Rules

- Every route is under `/api/`: nothing else reaches the server.
- Say what's wrong with `res.status(400).json({ error: "An item needs a title" })`: the page shows `error`.
- Values in SQL only as `?`, in an array: `db.one<Note>("SELECT * FROM notes WHERE id = ?", [id])`.
- Files the app keeps go in `/data` (the only folder kept; the rest is read-only, but `/tmp`), or, once the app has storage (`S3_BUCKET`
  is set), in it with `storage.ts`: uploads, images, documents; it keeps every version of each, so
  `storage.history(key)` and `storage.restore(key, version)` undo an overwrite or a `storage.remove`.
- Settings and secrets come from the environment (`process.env.NAME`), set on the app's page.
- Packages: add them to `package.json` with an exact version (`"zod": "4.1.12"`): `dependencies` for
  what runs, and their types, when they don't come with their own, as `@types/<name>` in
  `devDependencies`.
