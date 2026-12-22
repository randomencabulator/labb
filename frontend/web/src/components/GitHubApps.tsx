// Apps and GitHub: importing a repository as an app (its own Dockerfile builds it), and the app
// page's GitHub panel, which gives an imported app's changes back as pull requests from labb/… branches
// (never pushed to its main branch: the server refuses any branch that isn't labb's), or makes an app
// made here a private repository of its own (a new one, or one of the person's it's connected to), which
// labb pushes to directly and keeps up to date. labb reaches GitHub with a token the person gave it, else
// with their GitHub account connected in Settings → Integrations.
import { type FormEvent, useCallback, useEffect, useState } from "react";
import {
  type App,
  type AppGitHub,
  type AppGitHubLinked,
  type GitHubRepo,
  type GitHubVia,
  appConnectRepo,
  appCreateRepo,
  appForgetGithub,
  appGithub,
  appGithubAutoPush,
  appPullRequest,
  appPushToGithub,
  appUnpushedDiff,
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
  type PushHow,
} from "../api";
import { Diff } from "./Diff";
import { moment } from "../format";
import { navigate } from "../router";
import { toast } from "./Toaster";

const NEW_TOKEN = "https://github.com/settings/personal-access-tokens/new";

const INTEGRATIONS = "/settings/integrations";

/** A link to Settings → Integrations, where the person connects their GitHub account */
function IntegrationsLink({ children }: { children: string }) {
  return <a href={INTEGRATIONS} onClick={e => (e.preventDefault(), navigate(INTEGRATIONS))}>{children}</a>;
}

/** Giving labb a GitHub token, kept encrypted on the server and only ever sent to GitHub; or, where the
 * server offers it, connecting the person's GitHub account in Settings → Integrations instead */
function TokenForm({ onSaved, onCancel, creating }: { onSaved: (login: string) => void; onCancel?: () => void; creating?: boolean }) {
  const [token, setToken] = useState("");
  const [saving, setSaving] = useState(false);
  const [integration, setIntegration] = useState(false);
  useEffect(() => {
    githubToken().then(found => setIntegration(found.integration), () => {});
  }, []);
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
      {integration && (
        <p className="hint">
          <IntegrationsLink>Connect your GitHub account</IntegrationsLink> in Settings → Integrations and labb uses it here
          too. Or give labb a token of its own for apps:
        </p>
      )}
      {creating ? (
        <p className="hint">
          labb uses a GitHub token of yours to make the app a private repository and push its code there. Make a{" "}
          <a href={NEW_TOKEN} target="_blank" rel="noreferrer">fine-grained personal access token</a> with access to{" "}
          <b>All repositories</b> and <b>Administration</b> and <b>Contents</b> set to <b>Read and write</b> (add{" "}
          <b>Pull requests</b> too, to open them). It's kept encrypted and only sent to GitHub.
        </p>
      ) : (
      <p className="hint">
        labb uses a GitHub token of yours to read the repository and open pull requests. Make a{" "}
        <a href={NEW_TOKEN} target="_blank" rel="noreferrer">fine-grained personal access token</a> for the repositories you
        want, with <b>Contents</b> and <b>Pull requests</b> set to <b>Read and write</b>. It's kept encrypted, only sent to
        GitHub, and labb only ever pushes to branches of its own (labb/…), never to main.
      </p>
      )}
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
  const [via, setVia] = useState<GitHubVia>(null);
  const [repos, setRepos] = useState<GitHubRepo[]>([]);
  const [repo, setRepo] = useState("");
  const [branch, setBranch] = useState("");
  const [name, setName] = useState("");
  const [importing, setImporting] = useState(false);

  useEffect(() => {
    githubToken().then(found => (setLogin(found.login), setVia(found.via)), e => (toast((e as Error).message), setLogin(null)));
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
  if (login === null) return <TokenForm onSaved={found => (setLogin(found), setVia("token"))} onCancel={onCancel} />;
  const picked = repos.find(r => r.full_name === repo);
  return (
    <form className="app-new" onSubmit={start}>
      <p className="hint">
        The repository runs here with its own Dockerfile (at its top, or backend/Dockerfile), serving on <code>$PORT</code>{" "}
        (8080). Change it in its chat or its files, then give the changes back as a pull request.{" "}
        <Who login={login} via={via} onOtherToken={() => (via === "integration" ? setLogin(null) : forgetGithubToken().then(() => setLogin(null)))} />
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

/** Who labb is on GitHub, and how: the connected account, or a token (which another can replace) */
function Who({ login, via, onOtherToken }: { login: string; via: GitHubVia; onOtherToken: () => void }) {
  return via === "integration" ? (
    <>
      As <b>{login}</b>, your account <IntegrationsLink>connected in Settings → Integrations</IntegrationsLink>.{" "}
      <button type="button" className="link" onClick={onOtherToken}>Use a token instead</button>
    </>
  ) : (
    <>
      As <b>{login}</b>.{" "}
      <button type="button" className="link" onClick={onOtherToken}>Use another token</button>
    </>
  );
}

/** An app made here with no repository yet: a new private one of the person's, with its files, or one
 * they have already */
function NoRepo({ appId, login, via, suggested, onMade, onOtherToken }: {
  appId: string; login: string; via: GitHubVia; suggested: string; onMade: () => void; onOtherToken: () => void;
}) {
  const [mode, setMode] = useState<"new" | "existing">("new");
  const [name, setName] = useState(suggested);
  const [repo, setRepo] = useState("");
  const [repos, setRepos] = useState<GitHubRepo[] | null>(null);
  const [autoPush, setAutoPush] = useState(true);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    if (mode === "existing" && repos === null) githubRepos().then(setRepos, e => (toast((e as Error).message), setRepos([])));
  }, [mode, repos]);
  const make = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true);
    try {
      if (mode === "new") {
        const made = await appCreateRepo(appId, name.trim(), autoPush);
        toast(`Made ${made.repo} and pushed ${made.files} file${made.files === 1 ? "" : "s"}`);
      } else {
        const made = await appConnectRepo(appId, repo.trim(), autoPush);
        toast(made.own
          ? `Connected to ${made.repo} and pushed ${made.files} file${made.files === 1 ? "" : "s"} to ${made.branch}`
          : `Connected to ${made.repo}: it has code of its own, so the app's files go back as a pull request`);
      }
      onMade();
    } catch (e) {
      toast((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <form className="github-pr" onSubmit={make}>
      <h4>Keep its code on GitHub</h4>
      <p className="hint"><Who login={login} via={via} onOtherToken={onOtherToken} /></p>
      <div className="app-starters" role="radiogroup" aria-label="Which repository">
        <label className={mode === "new" ? "app-starter on" : "app-starter"}>
          <input type="radio" name="github-mode" checked={mode === "new"} onChange={() => setMode("new")} disabled={busy} />
          <b>A new private repository</b>
          <span className="muted">labb makes it, pushes the app's files, and keeps pushing its changes there.</span>
        </label>
        <label className={mode === "existing" ? "app-starter on" : "app-starter"}>
          <input type="radio" name="github-mode" checked={mode === "existing"} onChange={() => setMode("existing")} disabled={busy} />
          <b>A repository you have</b>
          <span className="muted">
            An empty one (or with only a README, LICENSE or .gitignore) gets the app's files and its changes; one with
            code of its own is linked, and the app's files go back to it as a pull request.
          </span>
        </label>
      </div>
      {mode === "new" ? (
        <div className="app-new-row">
          <span className="muted">{login} /</span>
          <input value={name} maxLength={100} pattern="[A-Za-z0-9_.\-]+" placeholder={suggested} aria-label="Repository name"
            onChange={e => setName(e.target.value)} disabled={busy} />
          <button type="submit" className="primary" disabled={busy}>{busy ? "Making it…" : "Create private repository"}</button>
        </div>
      ) : (
        <div className="app-new-row">
          <input autoFocus list="github-connect-repos" value={repo} placeholder="owner/repository" aria-label="Repository"
            onChange={e => setRepo(e.target.value)} disabled={busy} />
          <datalist id="github-connect-repos">
            {(repos ?? []).map(r => <option key={r.full_name} value={r.full_name}>{r.private ? "private" : "public"}</option>)}
          </datalist>
          <button type="submit" className="primary" disabled={busy || !repo.trim()}>{busy ? "Connecting…" : "Connect"}</button>
        </div>
      )}
      <label className="field-inline">
        <input type="checkbox" checked={autoPush} onChange={e => setAutoPush(e.target.checked)} disabled={busy} />
        Push each good build by itself
      </label>
    </form>
  );
}

/** An app's own repository: pushed by itself after each good build, or let go of */
function OwnRepoSettings({ appId, found, busy, onChanged }: {
  appId: string; found: AppGitHubLinked; busy: string | null; onChanged: () => void;
}) {
  const autoPush = async (on: boolean) => {
    try {
      await appGithubAutoPush(appId, on);
      onChanged();
    } catch (e) {
      toast((e as Error).message);
    }
  };
  const forget = async () => {
    if (!window.confirm(`Stop keeping ${found.repo} up to date? The repository stays on GitHub.`)) return;
    try {
      await appForgetGithub(appId);
      onChanged();
    } catch (e) {
      toast((e as Error).message);
    }
  };
  return (
    <div className="app-new-row">
      <label className="field-inline" title={`Each good build's versions go to ${found.base_branch} as one commit, unless a pull request of labb's is open`}>
        <input type="checkbox" checked={found.auto_push} onChange={e => autoPush(e.target.checked)} disabled={busy !== null} />
        Push each good build to {found.base_branch} by itself
      </label>
      <span className="app-bar-gap" />
      <button type="button" className="link" onClick={forget} disabled={busy !== null}>Stop keeping it on GitHub</button>
    </div>
  );
}

/** What a push takes as one commit's title: the one version's message, or the first that isn't only a build and how many more */
function squashedTitle(versions: AppGitHubLinked["versions"], pending: boolean): string {
  const all = [...versions.map(v => v.message.split("\n")[0]), ...(pending ? ["Changes not saved yet"] : [])];
  if (!all.length) return "Changes from labb";
  const named = all.find(m => !/^Build \d+( \(.*\))?$/.test(m)) ?? all[0];
  return all.length === 1 ? named : `${named} (and ${all.length - 1} more)`;
}

/** The merging step: the versions since the last push (and changes not saved yet), seen as one diff, then
 * pushed as one commit straight to the branch (an app's own repository) or as a pull request */
function PushStep({ appId, found, busy, setBusy, onPushed }: {
  appId: string; found: AppGitHubLinked; busy: string | null; setBusy: (busy: "push" | "update" | null) => void; onPushed: () => void;
}) {
  const pull = found.pull_request;
  const openPull = pull && found.open ? pull : null;
  // Straight to the branch only for its own repository, with nothing newer on GitHub and no pull request open
  const mainOk = found.own && found.behind === 0 && !openPull;
  const [how, setHow] = useState<PushHow>(mainOk ? "main" : "pull_request");
  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const [diff, setDiff] = useState<string | null>(null);
  const [showDiff, setShowDiff] = useState(false);
  useEffect(() => setHow(mainOk ? "main" : "pull_request"), [mainOk]);
  useEffect(() => {
    if (!showDiff) return;
    setDiff(null);
    appUnpushedDiff(appId).then(d => setDiff(d.diff), e => toast((e as Error).message));
  }, [appId, showDiff, found]);

  const pending = found.pending.length > 0;
  const count = found.versions.length + (pending ? 1 : 0);
  const suggested = squashedTitle(found.versions, pending);
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setBusy("push");
    try {
      if (how === "pull_request") {
        const made = await appPullRequest(appId, title, body);
        toast(`Pushed to ${made.branch}: pull request #${made.number}`);
      } else {
        const pushed = await appPushToGithub(appId, title, "main");
        toast(`Pushed to ${pushed.branch} (${pushed.commit.slice(0, 7)})`);
      }
      setTitle("");
      setBody("");
      setShowDiff(false);
      onPushed();
    } catch (e) {
      toast((e as Error).message);
    } finally {
      setBusy(null);
    }
  };

  return (
    <form className="github-pr github-push" onSubmit={submit}>
      <h4>Push</h4>
      <p className="muted">
        {count} version{count === 1 ? "" : "s"} since the last push, as one commit:
      </p>
      <ol className="github-versions">
        {found.versions.map(v => (
          <li key={v.id}>
            <span>{v.message.split("\n")[0]}</span> <span className="muted">{moment(v.at)} · {v.id.slice(0, 8)}</span>
          </li>
        ))}
        {pending && <li><span>Changes not saved yet</span> <span className="muted">{found.pending.length} file{found.pending.length === 1 ? "" : "s"}, saved as a version first</span></li>}
      </ol>
      <button type="button" className="link" onClick={() => setShowDiff(on => !on)}>
        {showDiff ? "Hide the changes" : "Show the changes, as one diff"}
      </button>
      {showDiff && (diff === null ? <p className="muted">Loading…</p> : <div className="github-diff"><Diff text={diff} /></div>)}
      <div className="app-starters github-how" role="radiogroup" aria-label="How to push">
        <label className={how === "main" ? "app-starter on" : "app-starter"} title={mainOk ? "" : !found.own
          ? "This repository isn't one labb made for the app: its changes go back as a pull request"
          : openPull ? `Pull request #${openPull.number} is open: merge or close it first` : `${found.base_branch} has commits made elsewhere`}>
          <input type="radio" name="github-how" checked={how === "main"} onChange={() => setHow("main")} disabled={busy !== null || !mainOk} />
          <b>Push to {found.base_branch}</b>
          <span className="muted">Straight onto it, after what labb pushed last.</span>
        </label>
        <label className={how === "pull_request" ? "app-starter on" : "app-starter"}>
          <input type="radio" name="github-how" checked={how === "pull_request"} onChange={() => setHow("pull_request")} disabled={busy !== null} />
          <b>{openPull ? `Add to pull request #${openPull.number}` : "Open a pull request"}</b>
          <span className="muted">On a branch of labb's own, to merge on GitHub.</span>
        </label>
      </div>
      <input value={title} maxLength={200} placeholder={openPull ? "What the change does (optional)" : suggested}
        aria-label="Commit message" onChange={e => setTitle(e.target.value)} disabled={busy !== null} />
      {how === "pull_request" && !openPull && (
        <textarea value={body} rows={3} placeholder="Why, and how it was checked (optional): the versions are listed below it"
          aria-label="Pull request description" onChange={e => setBody(e.target.value)} disabled={busy !== null} />
      )}
      <div className="app-new-row">
        <button type="submit" className="primary" disabled={busy !== null}>
          {busy === "push" ? "Pushing…" : how === "main" ? `Push to ${found.base_branch}` : openPull ? `Add to #${openPull.number}` : "Open pull request"}
        </button>
        {!mainOk && found.own && found.behind > 0 && (
          <span className="muted small">{found.base_branch} has commits made elsewhere: update from GitHub to push to it.</span>
        )}
      </div>
    </form>
  );
}

/** The app page's GitHub panel: where it's from (or a repository of its own), what isn't on GitHub yet,
 * and its pull request */
export function GitHubPanel({ appId, onUpdated }: { appId: string; onUpdated: () => void }) {
  const [found, setFound] = useState<AppGitHub | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [needsToken, setNeedsToken] = useState(false);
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

  if (needsToken) return <div className="app-github"><TokenForm onSaved={load} onCancel={found ? () => setNeedsToken(false) : undefined} /></div>;
  if (error) return <div className="app-github"><p className="problem">{error}</p><button type="button" onClick={load}>Try again</button></div>;
  if (!found) return <div className="app-github"><p className="muted">Asking GitHub…</p></div>;
  if (found.repo === null) {
    if (found.legacy) return <div className="app-github"><p className="muted">It has no files of its own to keep on GitHub.</p></div>;
    if (!found.login) return <div className="app-github"><TokenForm creating onSaved={load} /></div>;
    return (
      <div className="app-github">
        <NoRepo appId={appId} login={found.login} via={found.via} suggested={found.name} onMade={load}
          onOtherToken={() => (found.via === "integration" ? setNeedsToken(true) : forgetGithubToken().then(load))} />
      </div>
    );
  }

  const { unpushed, pull_request: pull } = found;
  const listed = [
    ...unpushed.added.map(p => ["added", p]),
    ...unpushed.changed.map(p => ["changed", p]),
    ...unpushed.removed.map(p => ["removed", p]),
  ];
  const repoUrl = `https://github.com/${found.repo}`;
  const why = pull && found.open ? `its pull request #${pull.number} is open` : listed.length ? "it has changes that aren't on GitHub" : "";
  const own = found.own;
  return (
    <div className="app-github">
      <div className="app-workflow-bar">
        <span>
          <a href={repoUrl} target="_blank" rel="noreferrer"><b>{found.repo}</b></a> · {found.base_branch} at{" "}
          <a href={`${repoUrl}/commit/${found.base_sha}`} target="_blank" rel="noreferrer"><code>{found.base_sha.slice(0, 7)}</code></a>
          {found.behind > 0 && <span className="muted"> · {found.behind} newer commit{found.behind === 1 ? "" : "s"} on {found.base_branch}</span>}
          {own && <span className="muted"> · its own</span>}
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
      {(listed.length > 0 || found.versions.length > 0 || found.pending.length > 0) && (
        <PushStep appId={appId} found={found} busy={busy} setBusy={setBusy} onPushed={load} />
      )}
      {own && <OwnRepoSettings appId={appId} found={found} busy={busy} onChanged={load} />}
      {!own && !found.imported && (
        <div className="app-new-row">
          <span className="app-bar-gap" />
          <button type="button" className="link" disabled={busy !== null} onClick={async () => {
            if (!window.confirm(`Disconnect it from ${found.repo}? The repository stays on GitHub.`)) return;
            try {
              await appForgetGithub(appId);
              load();
            } catch (e) {
              toast((e as Error).message);
            }
          }}>Disconnect from it</button>
        </div>
      )}
    </div>
  );
}
