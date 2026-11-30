// Apps from GitHub: importing a repository as an app (its own Dockerfile builds it), and the app
// page's GitHub panel, which gives its changes back as pull requests from labb/… branches. Nothing
// is ever pushed to the repository's main branch: the server refuses any branch that isn't labb's.
import { type FormEvent, useCallback, useEffect, useState } from "react";
import {
  type App,
  type AppGitHub,
  type GitHubRepo,
  appGithub,
  appPullRequest,
  appUpdateFromGithub,
  buildApp,
  forgetGithubToken,
  getRunSetup,
  putRunSetup,
  type RunSetup as Setup,
  githubRepos,
  githubToken,
  importFromGithub,
  saveGithubToken,
} from "../api";
import { toast } from "./Toaster";

const NEW_TOKEN = "https://github.com/settings/personal-access-tokens/new";

/** Giving labb a GitHub token, kept encrypted on the server and only ever sent to GitHub */
function TokenForm({ onSaved, onCancel }: { onSaved: (login: string) => void; onCancel?: () => void }) {
  const [token, setToken] = useState("");
  const [saving, setSaving] = useState(false);
  const save = async (event: FormEvent) => {
    event.preventDefault();
    setSaving(true);
    try {
      onSaved((await saveGithubToken(token.trim())).login);
      setToken("");
    } catch (e) {
      toast((e as Error).message);
    } finally {
      setSaving(false);
    }
  };
  return (
    <form className="github-token" onSubmit={save}>
      <p className="hint">
        labb uses a GitHub token of yours to read the repository and open pull requests. Make a{" "}
        <a href={NEW_TOKEN} target="_blank" rel="noreferrer">fine-grained personal access token</a> for the repositories you
        want, with <b>Contents</b> and <b>Pull requests</b> set to <b>Read and write</b>. It's kept encrypted, only sent to
        GitHub, and labb only ever pushes to branches of its own (labb/…), never to main.
      </p>
      <div className="app-new-row">
        <input type="password" autoComplete="off" value={token} placeholder="github_pat_…" aria-label="GitHub token"
          onChange={e => setToken(e.target.value)} disabled={saving} />
        <button type="submit" className="primary" disabled={!token.trim() || saving}>{saving ? "Checking…" : "Save token"}</button>
        {onCancel && <button type="button" onClick={onCancel} disabled={saving}>Cancel</button>}
      </div>
    </form>
  );
}

/** New app → From GitHub: a repository (and branch) to run here */
export function GitHubImport({ onMade, onCancel }: { onMade: (app: App) => void; onCancel: () => void }) {
  const [login, setLogin] = useState<string | null | undefined>(undefined);
  const [repos, setRepos] = useState<GitHubRepo[]>([]);
  const [repo, setRepo] = useState("");
  const [branch, setBranch] = useState("");
  const [name, setName] = useState("");
  const [importing, setImporting] = useState(false);

  useEffect(() => {
    githubToken().then(found => setLogin(found.login), e => (toast((e as Error).message), setLogin(null)));
  }, []);
  useEffect(() => {
    if (login) githubRepos().then(setRepos, e => toast((e as Error).message));
  }, [login]);

  const start = async (event: FormEvent) => {
    event.preventDefault();
    if (!repo.trim() || importing) return;
    setImporting(true);
    try {
      onMade(await importFromGithub(repo.trim(), branch.trim(), name.trim()));
    } catch (e) {
      toast((e as Error).message);
    } finally {
      setImporting(false);
    }
  };

  if (login === undefined) return <p className="muted">Loading…</p>;
  if (login === null) return <TokenForm onSaved={setLogin} onCancel={onCancel} />;
  const picked = repos.find(r => r.full_name === repo);
  return (
    <form className="app-new" onSubmit={start}>
      <p className="hint">
        As <b>{login}</b> on GitHub. The repository runs here with its own Dockerfile (at its top, or backend/Dockerfile),
        serving on <code>$PORT</code> (8080). Change it in its chat or its files, then give the changes back as a pull request.{" "}
        <button type="button" className="link" onClick={() => forgetGithubToken().then(() => setLogin(null))}>Use another token</button>
      </p>
      <div className="app-new-row">
        <input autoFocus list="github-repos" value={repo} placeholder="owner/repository" aria-label="Repository"
          onChange={e => setRepo(e.target.value)} disabled={importing} />
        <datalist id="github-repos">
          {repos.map(r => <option key={r.full_name} value={r.full_name}>{r.private ? "private" : "public"}</option>)}
        </datalist>
        <input value={branch} placeholder={picked ? picked.default_branch : "branch (its default)"} aria-label="Branch"
          onChange={e => setBranch(e.target.value)} disabled={importing} />
        <input value={name} maxLength={60} placeholder="Name (the repository's)" aria-label="The app's name"
          onChange={e => setName(e.target.value)} disabled={importing} />
      </div>
      <div className="app-new-row">
        <button type="submit" className="primary" disabled={!repo.trim() || importing}>{importing ? "Importing…" : "Import"}</button>
        <button type="button" onClick={onCancel} disabled={importing}>Cancel</button>
      </div>
      {importing && <p className="hint">Downloading it and building it with its Dockerfile: a first build can take a few minutes.</p>}
    </form>
  );
}

/** An imported app with no Dockerfile yet: how labb should run it, as the person picks. Written as labb's
 * own .labb/Dockerfile (never in its pull requests), then built. */
export function RunSetup({ appId, onBuilt }: { appId: string; onBuilt: (app: App) => void }) {
  const [setup, setSetup] = useState<Setup | null>(null);
  const [kind, setKind] = useState<string>("static");
  const [folder, setFolder] = useState(".");
  const [spa, setSpa] = useState(false);
  const [start, setStart] = useState("");
  const [build, setBuild] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    getRunSetup(appId).then(
      found => {
        setSetup(found);
        setKind(found.suggested);
        setFolder(found.folders[0] ?? ".");
        setStart(found.start);
        setBuild(found.build);
      },
      e => setError((e as Error).message),
    );
  }, [appId]);

  const go = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await putRunSetup(appId, { kind, folder, spa, start, build });
      const built = await buildApp(appId);
      if (!built.ok) setError(`It didn't build: ${built.error}. Change the choice below, or ask its chat to fix .labb/Dockerfile.`);
      onBuilt(built.app);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  if (error && !setup) return <div className="problem app-message">{error}</div>;
  if (!setup || setup.dockerfile) return null;
  return (
    <form className="run-setup" onSubmit={go}>
      <h3>How should labb run it?</h3>
      <p className="hint">
        The repository has no Dockerfile, so labb needs to know what it is. Your pick is written as labb's own{" "}
        <code>.labb/Dockerfile</code>, which is never part of its pull requests. Or ask its chat to write one.
      </p>
      <div className="app-starters" role="radiogroup" aria-label="What it is">
        {setup.kinds.map(k => (
          <label key={k.name} className={k.name === kind ? "app-starter on" : "app-starter"}>
            <input type="radio" name="run-kind" value={k.name} checked={k.name === kind} onChange={() => setKind(k.name)} disabled={busy} />
            <b>{k.name === "static" ? "Static website" : k.name === "node" ? "Node.js server" : "Python server"}</b>
            <span className="muted">{k.description}</span>
          </label>
        ))}
      </div>
      {kind === "static" ? (
        <div className="app-new-row">
          <input value={build} onChange={e => setBuild(e.target.value)} placeholder="Build command (optional), e.g. npm run build"
            aria-label="Build command" title="For a site that's built to files first (a Next.js export, Vite): Node runs it, then its folder is served"
            disabled={busy} />
          <label className="field-inline">
            {build.trim() ? "It builds to" : "Its files are in"}
            <input list="run-folders" value={folder} onChange={e => setFolder(e.target.value)} aria-label="Folder" size={14} disabled={busy} />
            <datalist id="run-folders">
              {setup.folders.map(f => <option key={f} value={f}>{f === "." ? "the top folder" : `${f}/`}</option>)}
            </datalist>
          </label>
          <label className="field-inline">
            <input type="checkbox" checked={spa} onChange={e => setSpa(e.target.checked)} disabled={busy} />
            Single-page app (other addresses get index.html)
          </label>
        </div>
      ) : (
        <div className="app-new-row">
          <input value={build} onChange={e => setBuild(e.target.value)} placeholder="Build command (optional), e.g. npm run build"
            aria-label="Build command" disabled={busy} />
          <input value={start} onChange={e => setStart(e.target.value)} required
            placeholder={kind === "node" ? "npm start" : "uvicorn main:app --host 0.0.0.0 --port $PORT"} aria-label="Start command" disabled={busy} />
        </div>
      )}
      {error && <p className="problem">{error}</p>}
      <div className="app-new-row">
        <button type="submit" className="primary" disabled={busy || (kind !== "static" && !start.trim())}>
          {busy ? "Building…" : "Set it up and build"}
        </button>
        {kind !== "static" && <span className="muted small">Its server has to listen on $PORT (8080).</span>}
      </div>
    </form>
  );
}

/** The app page's GitHub panel: where it's from, what isn't on GitHub yet, and its pull request */
export function GitHubPanel({ appId, onUpdated }: { appId: string; onUpdated: () => void }) {
  const [found, setFound] = useState<AppGitHub | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [needsToken, setNeedsToken] = useState(false);
  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const [busy, setBusy] = useState<"push" | "update" | null>(null);

  const load = useCallback(() => {
    appGithub(appId).then(
      got => (setFound(got), setError(null), setNeedsToken(false)),
      e => {
        const message = (e as Error).message;
        setError(message);
        setNeedsToken(/token/i.test(message));
      },
    );
  }, [appId]);
  useEffect(load, [load]);

  const push = async (event: FormEvent) => {
    event.preventDefault();
    setBusy("push");
    try {
      const made = await appPullRequest(appId, title, body);
      toast(`Pushed to ${made.branch}: pull request #${made.number}`);
      setTitle("");
      setBody("");
      load();
    } catch (e) {
      toast((e as Error).message);
    } finally {
      setBusy(null);
    }
  };
  const update = async () => {
    setBusy("update");
    try {
      const done = await appUpdateFromGithub(appId);
      toast(`Updated to ${done.base_sha.slice(0, 7)}: rebuild it to run the new files`);
      load();
      onUpdated();
    } catch (e) {
      toast((e as Error).message);
    } finally {
      setBusy(null);
    }
  };

  if (needsToken) return <div className="app-github"><TokenForm onSaved={load} /></div>;
  if (error) return <div className="app-github"><p className="problem">{error}</p><button type="button" onClick={load}>Try again</button></div>;
  if (!found) return <div className="app-github"><p className="muted">Asking GitHub…</p></div>;

  const { unpushed, pull_request: pull } = found;
  const listed = [
    ...unpushed.added.map(p => ["added", p]),
    ...unpushed.changed.map(p => ["changed", p]),
    ...unpushed.removed.map(p => ["removed", p]),
  ];
  const repoUrl = `https://github.com/${found.repo}`;
  const why = pull && found.open ? `its pull request #${pull.number} is open` : listed.length ? "it has changes that aren't on GitHub" : "";
  return (
    <div className="app-github">
      <div className="app-workflow-bar">
        <span>
          <a href={repoUrl} target="_blank" rel="noreferrer"><b>{found.repo}</b></a> · {found.base_branch} at{" "}
          <a href={`${repoUrl}/commit/${found.base_sha}`} target="_blank" rel="noreferrer"><code>{found.base_sha.slice(0, 7)}</code></a>
          {found.behind > 0 && <span className="muted"> · {found.behind} newer commit{found.behind === 1 ? "" : "s"} on {found.base_branch}</span>}
        </span>
        <span className="app-bar-gap" />
        <button type="button" onClick={load} disabled={busy !== null}>Refresh</button>
        <button type="button" onClick={update} disabled={busy !== null || Boolean(why)}
          title={why ? `Not while ${why}` : `Take ${found.base_branch} as it is now`}>
          {busy === "update" ? "Updating…" : "Update from GitHub"}
        </button>
      </div>
      {pull && (
        <p>
          Pull request <a href={pull.url} target="_blank" rel="noreferrer">#{pull.number} {pull.title}</a>{" "}
          <span className={`github-state ${pull.state}`}>{pull.state}</span> <span className="muted">from {pull.branch}</span>
        </p>
      )}
      <h4>Not on GitHub yet</h4>
      {listed.length === 0 ? (
        <p className="muted">Nothing: its files are as GitHub has them.</p>
      ) : (
        <ul className="github-changes">
          {listed.map(([kind, path]) => <li key={`${kind}-${path}`}><span className={`github-kind ${kind}`}>{kind}</span> <code>{path}</code></li>)}
        </ul>
      )}
      {listed.length > 0 && (
        <form className="github-pr" onSubmit={push}>
          <input value={title} maxLength={200} placeholder="What the change does" aria-label="Pull request title"
            onChange={e => setTitle(e.target.value)} disabled={busy !== null} />
          <textarea value={body} rows={3} placeholder="Why, and how it was checked (optional)" aria-label="Pull request description"
            onChange={e => setBody(e.target.value)} disabled={busy !== null} />
          <div className="app-new-row">
            <button type="submit" className="primary" disabled={busy !== null || (!title.trim() && !(pull && found.open))}>
              {busy === "push" ? "Pushing…" : pull && found.open ? `Add to pull request #${pull.number}` : "Open pull request"}
            </button>
            <span className="muted small">To a branch of labb's own, never to {found.base_branch}.</span>
          </div>
        </form>
      )}
    </div>
  );
}
