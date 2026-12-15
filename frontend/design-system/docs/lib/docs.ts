// labb's own documentation, from the Markdown files in the repository: README.md is the home page,
// docs/guide.md is a page per section (its ## headings), and docs/app-tester-design.md a page of its
// own. Read when the site is built, so the site and GitHub show the same words.
import { readdirSync, readFileSync, statSync } from "node:fs";
import path from "node:path";
import { Marked, type Token, type Tokens } from "marked";
import { highlight, langOf } from "./highlight";

export const REPO = "https://github.com/randomencabulator/labb";
// The repository's root: this site is frontend/design-system/docs
export const ROOT = path.join(process.cwd(), "..", "..", "..");

export type DocPage = {
  path: string;
  title: string;
  lede: string;
  // The repository file it comes from, and its part of it as Markdown
  file: string;
  source: string;
  // The ids its headings get, in order, and how far down they move (a section's ### becomes an h2)
  ids: string[];
  shift: number;
  group: "docs" | "notes";
};

const md = new Marked({ gfm: true });

// GitHub's heading ids: the text in lower case, without punctuation, spaces as hyphens, a number
// after a repeat. Kept the same so links that work on GitHub work here
function slugger() {
  const seen = new Map<string, number>();
  return (text: string) => {
    let base = plain(text)
      .toLowerCase()
      .replace(/[^\p{L}\p{N}\s_-]/gu, "")
      .replace(/\s/g, "-");
    const n = seen.get(base) ?? 0;
    seen.set(base, n + 1);
    if (n) base = `${base}-${n}`;
    return base;
  };
}

// Inline Markdown as plain text
export function plain(text: string) {
  return (md.parseInline(text) as string)
    .replace(/<[^>]+>/g, "")
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&amp;/g, "&")
    .trim();
}

// The first sentence of the first paragraph that isn't the start of a list
function ledeOf(tokens: Token[]) {
  for (const t of tokens) {
    if (t.type !== "paragraph" || t.raw.trimStart().startsWith("<")) continue;
    const text = plain((t as Tokens.Paragraph).text).replace(/\s+/g, " ");
    if (text.endsWith(":")) continue;
    const end = text.search(/\.(\s|$)/);
    return end > 0 ? text.slice(0, end + 1) : text;
  }
  return "";
}

const headings = (tokens: Token[]) => {
  const found: Tokens.Heading[] = [];
  md.walkTokens(tokens, (t) => {
    if (t.type === "heading") found.push(t as Tokens.Heading);
  });
  return found;
};

// What each page is about, for the guide's index, llms.txt and <meta>. A section without one gets
// the first sentence of its first paragraph
const SUMMARIES: Record<string, string> = {
  "/": "Your own AI assistant, self-hosted: a web chat for everyone at home, an agent in every terminal, and apps it builds for you, all on your own models.",
  "/guide": "Everything about labb in detail: settings, tools, the terminal, the web chat, the server and its API.",
  "/guide/running-from-a-checkout": "Running labb from a git checkout with uv: the terminal agent, the web server and the web app.",
  "/guide/settings": "The settings in .env: models and providers, keys, Ollama and the services labb uses.",
  "/guide/tools": "The toolsets the model can use, where each one works, and how to turn them on and off.",
  "/guide/the-browser": "A real browser the agent can use, what it asks you before acting, and taking over from it.",
  "/guide/terminal": "The terminal agent: its commands, permissions, plan mode, goals, loops, engines and settings files.",
  "/guide/web-chat": "The web chat: running it, and what it does with your chats, files and replies.",
  "/guide/server": "labb's server in Docker: accounts, HTTPS, models, documents, agents, tasks, Studio, apps, sites, integrations and the API.",
  "/guide/how-it-works": "How labb saves conversations, runs tools together, keeps going when a reply ends too early, and fits it all in the model's context.",
  "/guide/development": "Working on labb itself: the tests, the checks and where things are.",
  "/app-tester": "How an app's chat uses its app in a browser, and what keeps that safe.",
};

const read = (file: string) => readFileSync(path.join(ROOT, file), "utf8");

let cache: { pages: DocPage[]; anchors: Map<string, { path: string; id?: string }> } | undefined;

function load() {
  if (cache && process.env.NODE_ENV === "production") return cache;
  const pages: DocPage[] = [];
  // Where each heading of each file is: "docs/guide.md#apps" → its page and id
  const anchors = new Map<string, { path: string; id?: string }>();

  // The home page: the README, whole
  {
    const source = read("README.md");
    const slug = slugger();
    const ids = headings(md.lexer(source)).map((h) => slug(h.text));
    pages.push({ path: "/", title: "labb", lede: "", file: "README.md", source, ids, shift: 0, group: "docs" });
    ids.forEach((id) => anchors.set(`README.md#${id}`, { path: "/", id }));
  }

  // The guide: the part before its first ## is /guide, then a page per ## section
  {
    const tokens = md.lexer(read("docs/guide.md"));
    const slug = slugger();
    let current: { title: string; path: string; tokens: Token[]; ids: string[]; shift: number } = { title: "Guide", path: "/guide", tokens: [], ids: [], shift: 0 };
    const parts = [current];
    for (const t of tokens) {
      if (t.type === "heading" && t.depth === 1) {
        // The guide's own title: the page is called Guide
        slug(t.text);
        continue;
      }
      if (t.type === "heading" && t.depth === 2) {
        const id = slug(t.text);
        current = { title: plain(t.text), path: `/guide/${id}`, tokens: [], ids: [], shift: 1 };
        parts.push(current);
        anchors.set(`docs/guide.md#${id}`, { path: current.path });
        continue;
      }
      for (const h of headings([t])) {
        const id = slug(h.text);
        current.ids.push(id);
        anchors.set(`docs/guide.md#${id}`, { path: current.path, id });
      }
      current.tokens.push(t);
    }
    anchors.set("docs/guide.md", { path: "/guide" });
    for (const p of parts) {
      pages.push({ path: p.path, title: p.title, lede: ledeOf(p.tokens), file: "docs/guide.md", source: p.tokens.map((t) => t.raw).join("").trim() + "\n", ids: p.ids, shift: p.shift, group: "docs" });
    }
  }

  // Design notes: a page each, titled by its # heading
  for (const [file, at] of [["docs/app-tester-design.md", "/app-tester"]]) {
    const tokens = md.lexer(read(file));
    const slug = slugger();
    const h1 = tokens.find((t) => t.type === "heading" && t.depth === 1) as Tokens.Heading | undefined;
    const body = tokens.filter((t) => t !== h1);
    if (h1) slug(h1.text);
    const ids = headings(body).map((h) => slug(h.text));
    anchors.set(file, { path: at });
    ids.forEach((id) => anchors.set(`${file}#${id}`, { path: at, id }));
    pages.push({ path: at, title: h1 ? plain(h1.text).replace(/:.*/, "") : at, lede: ledeOf(body), file, source: body.map((t) => t.raw).join("").trim() + "\n", ids, shift: 0, group: "notes" });
  }

  for (const p of pages) p.lede = SUMMARIES[p.path] ?? p.lede;
  cache = { pages, anchors };
  return cache;
}

export const docPages = () => load().pages;
export const docPage = (at: string) => load().pages.find((p) => p.path === at);
export const guidePages = () => load().pages.filter((p) => p.path.startsWith("/guide/"));

// A link in a file, as where it goes on this site (`page(path, id)`), or on GitHub for files that
// aren't pages, so nothing points at a file the site doesn't have
function resolve(target: string, from: string, page: (at: string, id?: string) => string, asset: (at: string) => string) {
  if (/^[a-z][a-z0-9+.-]*:/i.test(target) || target.startsWith("//")) return target;
  const [file, hash] = target.split("#") as [string, string | undefined];
  const repoPath = file ? path.posix.normalize(path.posix.join(path.posix.dirname(from), file)) : from;
  const { anchors } = load();
  if (repoPath.startsWith("docs/images/")) return asset(`/images/${repoPath.slice("docs/images/".length)}`);
  const found = anchors.get(hash ? `${repoPath}#${hash}` : repoPath) ?? (hash ? anchors.get(repoPath) : undefined);
  if (repoPath === "README.md" && !hash) return page("/");
  if (found) return page(found.path, found.id ?? (anchors.has(`${repoPath}#${hash}`) ? undefined : hash));
  let kind = "blob";
  try {
    if (statSync(path.join(ROOT, repoPath)).isDirectory()) kind = "tree";
  } catch {
    // Not in this checkout: GitHub says so
  }
  return `${REPO}/${kind}/main/${repoPath}${hash ? `#${hash}` : ""}`;
}

// The Markdown with every link and image pointed where it goes, outside code blocks
export function rewriteLinks(source: string, from: string, page: (at: string, id?: string) => string, asset: (at: string) => string) {
  const go = (t: string) => resolve(t, from, page, asset);
  let fenced = false;
  return source
    .split("\n")
    .map((line) => {
      if (/^\s*(```|~~~)/.test(line)) fenced = !fenced;
      if (fenced || /^\s*(```|~~~)/.test(line)) return line;
      return line
        .replace(/(\]\()([^)\s]+)(\))/g, (_, a, t, b) => a + go(t) + b)
        .replace(/\b(src|href|srcset)="([^"]+)"/g, (_, attr, t) => `${attr}="${go(t)}"`);
    })
    .join("\n");
}

const basePath = () => process.env.PAGES_BASE_PATH ?? "";
const pageHref = (at: string, id?: string) => `${basePath()}${at === "/" ? "/" : `${at}/`}${id ? `#${id}` : ""}`;

const escape = (s: string) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

// A page's Markdown as HTML: headings with GitHub's ids, code highlighted like the rest of the site
export async function renderPage(p: DocPage) {
  const tokens = md.lexer(rewriteLinks(p.source, p.file, pageHref, (at) => `${basePath()}${at}`));
  const code = new Map<Token, string>();
  const ids = new Map<Token, string>();
  let n = 0;
  const pending: Promise<void>[] = [];
  md.walkTokens(tokens, (t) => {
    if (t.type === "heading") ids.set(t, p.ids[n++] ?? "");
    if (t.type === "code") {
      const c = t as Tokens.Code;
      const lang = langOf(c.lang);
      pending.push(
        (lang ? highlight(c.text, lang) : Promise.resolve(`<pre class="shiki"><code>${escape(c.text)}</code></pre>`)).then((html) => {
          code.set(t, `<div class="docs-code"><div class="docs-code-head"><span>${escape(c.lang || "text")}</span></div><div class="docs-code-body">${html}</div></div>`);
        }),
      );
    }
  });
  await Promise.all(pending);
  const renderer = new Marked({
    gfm: true,
    renderer: {
      heading(t) {
        const depth = Math.max(2, t.depth - p.shift);
        const id = ids.get(t) ?? "";
        return `<h${depth} id="${id}"><a class="docs-anchor" href="#${id}">${this.parser.parseInline(t.tokens)}</a></h${depth}>\n`;
      },
      code(t) {
        return code.get(t) ?? `<pre><code>${escape(t.text)}</code></pre>`;
      },
    },
  });
  const html = renderer.parser(tokens);
  return html.replace(/<table>/g, '<div class="docs-table"><table>').replace(/<\/table>/g, "</table></div>");
}

// The page's second-level headings, for "On this page"
export function outline(p: DocPage) {
  const out: { id: string; text: string }[] = [];
  let n = 0;
  md.walkTokens(md.lexer(p.source), (t) => {
    if (t.type !== "heading") return;
    const id = p.ids[n++];
    if (Math.max(2, (t as Tokens.Heading).depth - p.shift) === 2) out.push({ id, text: plain((t as Tokens.Heading).text) });
  });
  return out;
}

// The images docs/ has, served at /images/…
export function images() {
  const dir = path.join(ROOT, "docs", "images");
  return readdirSync(dir).filter((f) => statSync(path.join(dir, f)).isFile());
}

export const imageFile = (name: string) => readFileSync(path.join(ROOT, "docs", "images", path.basename(name)));
