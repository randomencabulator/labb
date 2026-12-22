import { type FormEvent, useCallback, useEffect, useMemo, useState } from "react";
import {
  type BucketKey,
  type StorageBucket,
  type StorageOverview,
  adminBucketFiles,
  changeBucket,
  makeBucket,
  newBucketKey,
  removeBucket,
  storageOverview,
} from "../api";
import { size } from "../format";
import { Link } from "../router";
import { CopyButton } from "./CopyButton";
import { KeepHistory, StorageBrowser, StorageMeter } from "./StorageBrowser";
import { toast } from "./Toaster";

const MB = 1024 * 1024;

/** Whose a bucket is, in words */
function Owner({ bucket }: { bucket: StorageBucket }) {
  if (bucket.app) {
    return (
      <>
        <Link to={`/apps/${bucket.app.id}`}>{bucket.app.name || bucket.app.id}</Link>
        <span className="muted"> · {bucket.app.owner_name ?? "someone gone"}</span>
      </>
    );
  }
  if (bucket.kind === "app") return <span className="muted">An app that's gone</span>;
  if (bucket.kind === "scratch") return <span className="muted">A test copy (goes by itself)</span>;
  return <span>Admins'</span>;
}

/** A key, shown once, with what an S3 client needs beside it */
function ShownKey({ found, endpoint, onDone }: { found: BucketKey; endpoint?: string; onDone: () => void }) {
  const variables = [
    `S3_ENDPOINT=${endpoint ?? ""}`,
    `S3_BUCKET=${found.bucket}`,
    `AWS_ACCESS_KEY_ID=${found.access_key_id}`,
    `AWS_SECRET_ACCESS_KEY=${found.secret_access_key}`,
    `AWS_REGION=${found.region}`,
  ].join("\n");
  return (
    <div className="secret">
      <div>
        The key for <b>{found.bucket}</b>. Copy it now: it won't be shown again. Put it in an app's settings (Settings tab, as
        secrets), or anything else on the apps' network; clients use path-style addressing.
      </div>
      <code className="storage-key">{variables}</code>
      <div className="secret-actions">
        <CopyButton getText={() => variables} label="Copy" />
        <button type="button" onClick={onDone}>
          Done
        </button>
      </div>
    </div>
  );
}

/** Making a bucket of the admins' own */
function NewBucket({ onMade }: { onMade: (made: StorageBucket & { key: BucketKey; endpoint: string }) => void }) {
  const [name, setName] = useState("");
  const [megabytes, setMegabytes] = useState("");
  const [busy, setBusy] = useState(false);
  const make = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    try {
      onMade(await makeBucket({ name: name.trim(), ...(megabytes ? { max_mb: Number(megabytes) } : {}) }));
      setName("");
      setMegabytes("");
    } catch (error) {
      toast((error as Error).message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <form className="inline-form" onSubmit={make}>
      <input placeholder="New bucket's name, e.g. team-files" value={name} onChange={e => setName(e.target.value.toLowerCase())}
        pattern="[a-z0-9][a-z0-9\-]{1,61}[a-z0-9]" title="3-63 lowercase letters, digits and dashes" required />
      <input className="storage-size-input" type="number" min={1} placeholder="Size, MB" value={megabytes}
        onChange={e => setMegabytes(e.target.value)} aria-label="Size in MB" />
      <button type="submit" className="primary" disabled={busy}>
        {busy ? "Making…" : "Make bucket"}
      </button>
    </form>
  );
}

/** One bucket: its settings, a new key, removing it, and its files */
function BucketView({ name, overview, onChanged, onClose }: {
  name: string;
  overview: StorageOverview;
  onChanged: () => Promise<unknown>;
  onClose: () => void;
}) {
  const bucket = overview.buckets.find(b => b.name === name);
  const store = useMemo(() => adminBucketFiles(name), [name]);
  const [limit, setLimit] = useState("");
  const [shownKey, setShownKey] = useState<{ key: BucketKey; endpoint?: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const maxBytes = bucket?.max_bytes;
  useEffect(() => setLimit(maxBytes ? String(Math.round(maxBytes / MB)) : ""), [maxBytes]);

  if (!bucket) return <p className="hint">There's no bucket called {name} any more. <button type="button" className="link" onClick={onClose}>All buckets</button></p>;
  const doing = async (work: () => Promise<unknown>, done: string) => {
    setBusy(true);
    try {
      await work();
      await onChanged();
      toast(done);
    } catch (e) {
      toast((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  const resize = (e: FormEvent) => {
    e.preventDefault();
    const wanted = Number(limit);
    if (!Number.isInteger(wanted) || wanted < 1) return toast("A size is a whole number of MB");
    doing(() => changeBucket(name, { max_mb: wanted }), `${name} can hold ${size(wanted * MB)} now`);
  };
  const replaceKey = () => {
    const what = bucket.kind === "app" ? `${bucket.app?.name ?? "The app"} gets the new key and starts again with it.` : "The new key is shown once.";
    if (!window.confirm(`Give ${name} a new key? The one it has stops working at once. ${what}`)) return;
    doing(async () => {
      const answer = await newBucketKey(name);
      if (answer.key) setShownKey({ key: answer.key, endpoint: answer.endpoint });
    }, bucket.kind === "app" ? "The app has its new key" : "It has a new key");
  };
  const remove = () => {
    const what = bucket.kind === "app" ? ` It's ${bucket.app?.name ?? "an app"}'s storage: the app starts again without it.` : "";
    const typed = window.prompt(`Delete ${name}, every file in it and all their history? It can't be undone.${what} Type its name to delete it:`);
    if (typed === null) return;
    if (typed.trim() !== name) return toast("The name didn't match: nothing was deleted");
    doing(async () => {
      await removeBucket(name);
      onClose();
    }, `${name} is gone`);
  };

  return (
    <div className="storage-bucket">
      <div className="storage-bucket-head">
        <button type="button" className="link" onClick={onClose}>
          ← All buckets
        </button>
        <b>{name}</b>
        <span className="storage-owner">
          <Owner bucket={bucket} />
        </span>
      </div>
      {shownKey && <ShownKey found={shownKey.key} endpoint={shownKey.endpoint ?? overview.endpoint} onDone={() => setShownKey(null)} />}
      <div className="storage-browser-frame">
        <StorageBrowser
          store={store}
          onChanged={onChanged}
          side={
            <>
              <StorageMeter bytes={bucket.bytes} limit={bucket.max_bytes} files={bucket.files} versions={bucket.versions} />
              <b>Size</b>
              <form className="app-storage-keep" onSubmit={resize}>
                <label>
                  <input type="number" min={1} value={limit} onChange={e => setLimit(e.target.value)} /> MB
                  {bucket.own_size ? <span className="muted"> (its own)</span> : <span className="muted"> (the server's)</span>}
                </label>
                {limit !== String(Math.round(bucket.max_bytes / MB)) && (
                  <button type="submit" disabled={busy}>
                    Save
                  </button>
                )}
                {bucket.own_size && bucket.kind === "app" && (
                  <button type="button" className="link" disabled={busy}
                    onClick={() => doing(() => changeBucket(name, { max_mb: 0 }), "Back to the server's size for apps")}>
                    Use the server's
                  </button>
                )}
              </form>
              <b>History</b>
              <KeepHistory versions={bucket.keep_versions} days={bucket.keep_days} busy={busy}
                onSave={(versions, days) => doing(() => changeBucket(name, { keep_versions: versions, keep_days: days }), "Saved: older versions past that are gone")} />
              {bucket.kind !== "scratch" && (
                <>
                  <button type="button" onClick={replaceKey} disabled={busy}>
                    New key…
                  </button>
                  <button type="button" className="link" onClick={remove} disabled={busy}>
                    Delete bucket
                  </button>
                </>
              )}
            </>
          }
        />
      </div>
    </div>
  );
}

/** How to reach the same through MCP */
function McpHelp() {
  const url = `${window.location.origin}/mcp/storage`;
  const config = JSON.stringify({ mcpServers: { "labb-storage": { url, headers: { Authorization: "Bearer lb_…" } } } }, null, 2);
  return (
    <details className="storage-mcp">
      <summary>Manage it through an agent (MCP)</summary>
      <p className="hint">
        In your chats here, labb already has these as tools (admins only): ask it to list the buckets, make one, resize it or
        restore a file. Anything that changes storage asks you first. For labb in the terminal, Claude Code or any other MCP client, the
        same tools are an MCP server at <code>{url}</code>, opened with an admin's{" "}
        <Link to="/settings/keys">API key</Link>. In labb's <code>.labb/settings.json</code>:
      </p>
      <pre className="storage-config">{config}</pre>
      <CopyButton getText={() => config} label="Copy" />
    </details>
  );
}

/** Settings → Storage: every bucket on the apps' storage, whose it is and how much it holds */
export function StorageTab({ open, onOpen }: { open?: string; onOpen: (name: string | null) => void }) {
  const [overview, setOverview] = useState<StorageOverview | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [made, setMade] = useState<{ key: BucketKey; endpoint: string } | null>(null);
  const load = useCallback(
    () =>
      storageOverview().then(
        found => {
          setOverview(found);
          setProblem(null);
        },
        e => setProblem((e as Error).message),
      ),
    [],
  );
  useEffect(() => {
    load();
  }, [load]);

  if (problem && !overview) return <div className="problem">{problem}</div>;
  if (!overview) return <p className="hint">Loading…</p>;
  if (!overview.available) return <p className="hint">This server has no storage for apps (the apps-storage service isn't set up).</p>;
  if (open) return <BucketView name={open} overview={overview} onChanged={load} onClose={() => onOpen(null)} />;

  const sorted = [...overview.buckets].sort((a, b) => b.bytes - a.bytes);
  return (
    <>
      <p className="hint">
        The apps' storage (labb-storage, S3), with every version of every file kept. Each app that turns it on gets a bucket, sized{" "}
        {size(overview.default_bytes ?? 0)} by default (Limits → Apps); a bucket of your own can be given to apps through their
        settings. Sizes count every version kept.
      </p>
      <div className="storage-total">
        <b>{size(overview.bytes ?? 0)}</b> in {overview.buckets.length} {overview.buckets.length === 1 ? "bucket" : "buckets"}
      </div>
      {made ? <ShownKey found={made.key} endpoint={made.endpoint} onDone={() => setMade(null)} /> : <NewBucket onMade={found => (setMade(found), load())} />}
      {problem && <div className="problem">{problem}</div>}
      {sorted.length === 0 ? (
        <p className="hint">No buckets yet: an app gets one when storage is turned on, on its Storage tab.</p>
      ) : (
        <table className="settings-table storage-table">
          <thead>
            <tr>
              <th>Bucket</th>
              <th>Belongs to</th>
              <th>Used</th>
              <th>Files</th>
              <th>History</th>
            </tr>
          </thead>
          <tbody>
            {sorted.map(bucket => {
              const used = bucket.max_bytes ? bucket.bytes / bucket.max_bytes : 0;
              return (
                <tr key={bucket.name}>
                  <td>
                    <button type="button" className="link" onClick={() => onOpen(bucket.name)}>
                      {bucket.name}
                    </button>
                  </td>
                  <td>
                    <Owner bucket={bucket} />
                  </td>
                  <td className="storage-used">
                    <div className="app-meter" aria-hidden="true">
                      <span style={{ width: `${Math.min(100, used * 100)}%` }} className={used > 0.9 ? "bad" : undefined} />
                    </div>
                    <span title={`${size(bucket.current_bytes)} in the files as they are now`}>
                      {size(bucket.bytes)} <span className="muted">of {size(bucket.max_bytes)}</span>
                    </span>
                  </td>
                  <td>
                    {bucket.files.toLocaleString()} <span className="muted">· {bucket.versions.toLocaleString()} versions</span>
                  </td>
                  <td className="muted">
                    {bucket.keep_versions} versions, {bucket.keep_days ? `${bucket.keep_days} days` : "however old"}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
      <McpHelp />
    </>
  );
}
