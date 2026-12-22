import { type ReactNode, useCallback, useEffect, useRef, useState } from "react";
import type { BucketFiles, StorageListing, StoredVersion } from "../api";
import { moment, size } from "../format";
import { DownloadIcon, FileIcon, FolderIcon, TrashIcon } from "./Icons";
import { toast } from "./Toaster";

const IMAGE = /^image\/(png|jpeg|gif|webp|avif)$/;
const when = (iso: string) => new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });

/** A bucket's folders and files, and a picked file's versions: download, restore, delete. `side` goes under the
 * list (how full it is, its settings); `onChanged` is called after anything changes, to load the totals again. */
export function StorageBrowser({ store, side, onChanged }: { store: BucketFiles; side?: ReactNode; onChanged?: () => unknown }) {
  const [prefix, setPrefix] = useState("");
  const [listing, setListing] = useState<StorageListing | null>(null);
  const [picked, setPicked] = useState<string | null>(null);
  const [versions, setVersions] = useState<StoredVersion[] | null>(null);
  const [shown, setShown] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const upload = useRef<HTMLInputElement>(null);

  const list = useCallback(
    (cursor = "") =>
      store.files(prefix, cursor).then(
        found => {
          setProblem(null);
          setListing(before => (cursor && before ? { ...found, folders: [...before.folders, ...found.folders], files: [...before.files, ...found.files] } : found));
        },
        e => setProblem((e as Error).message),
      ),
    [store, prefix],
  );
  const history = useCallback(
    (key: string) =>
      store.history(key).then(
        found => {
          setVersions(found.versions);
          setShown(found.versions.find(v => !v.deleted)?.version ?? null);
        },
        () => setVersions([]),
      ),
    [store],
  );
  useEffect(() => {
    list();
  }, [list]);
  useEffect(() => {
    setVersions(null);
    if (picked) history(picked);
  }, [picked, history]);

  const doing = async (work: () => Promise<unknown>, done: string) => {
    setBusy(true);
    try {
      await work();
      await Promise.all([list(), picked ? history(picked) : null, onChanged?.()]);
      toast(done);
    } catch (e) {
      toast((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const sendFiles = (files: FileList | null) => {
    if (!files?.length) return;
    const chosen = Array.from(files);
    doing(async () => {
      for (const file of chosen) await store.upload(prefix + file.name, file);
    }, chosen.length === 1 ? `Uploaded ${chosen[0].name}` : `Uploaded ${chosen.length} files`);
  };
  const forget = (version: StoredVersion) => {
    if (!window.confirm(`Remove this version of ${version.key} for good? It can't be restored after.`)) return;
    doing(() => store.remove(version.key, version.version), "That version is gone");
  };
  const restore = (version: StoredVersion) =>
    doing(() => store.restore(version.key, version.version), `${version.key.split("/").pop()} is back as it was ${moment(version.modified)}`);

  const open = (folder: string) => {
    setPrefix(folder);
    setPicked(null);
  };
  const parent = prefix.replace(/[^/]*\/$/, "");
  const current = versions?.find(v => v.version === shown) ?? null;
  return (
    <div className="app-files">
      <div className="app-file-list app-db-side">
        <ul>
          {prefix && (
            <li>
              <button type="button" className="app-tree-folder" onClick={() => open(parent)} title="Up a folder">
                <FolderIcon /> ../ <span className="muted app-db-count">{prefix}</span>
              </button>
            </li>
          )}
          {listing?.folders.map(folder => (
            <li key={folder}>
              <button type="button" className="app-tree-folder" onClick={() => open(folder)}>
                <FolderIcon /> {folder.slice(prefix.length)}
              </button>
            </li>
          ))}
          {listing?.files.map(f => (
            <li key={f.key}>
              <button type="button" className={picked === f.key ? "on" : undefined} onClick={() => setPicked(f.key)}
                title={`${f.key}\n${size(f.size)}, ${when(f.modified)}`}>
                <FileIcon /> {f.key.slice(prefix.length)}
                {f.versions > 1 && <span className="muted app-db-count" title="Versions kept">{f.versions}</span>}
              </button>
            </li>
          ))}
          {listing && !listing.folders.length && !listing.files.length && (
            <li className="hint app-db-note">{prefix ? "Nothing here." : "No files yet."}</li>
          )}
          {listing?.next && (
            <li>
              <button type="button" className="link" onClick={() => list(listing.next!)}>
                More…
              </button>
            </li>
          )}
        </ul>
        <div className="app-db-meta">
          <input ref={upload} type="file" multiple hidden onChange={e => (sendFiles(e.target.files), (e.target.value = ""))} />
          <button type="button" onClick={() => upload.current?.click()} disabled={busy}>
            Upload{prefix ? ` to ${prefix}` : ""}
          </button>
          {side}
        </div>
      </div>
      <div className="app-file">
        {problem && <div className="problem app-message">{problem}</div>}
        {!picked ? (
          <p className="hint app-message">Pick a file to see its versions: download one, or bring it back.</p>
        ) : !versions ? (
          <p className="hint app-message">Loading…</p>
        ) : (
          <>
            <div className="app-file-head">
              <span className="app-file-path">
                <b title={picked}>{picked}</b>
              </span>
              <span className="app-bar-gap" />
              {versions[0] && !versions[0].deleted && (
                <button type="button" className="icon-text" disabled={busy} title="Its history is kept"
                  onClick={() => doing(() => store.remove(picked), "Deleted: its history is kept, so it can be restored")}>
                  <TrashIcon /> Delete
                </button>
              )}
            </div>
            <div className="app-result">
              <table className="app-storage-versions">
                <thead>
                  <tr>
                    <th>When</th>
                    <th>Size</th>
                    <th />
                  </tr>
                </thead>
                <tbody>
                  {versions.map(v => (
                    <tr key={v.version} className={v.version === shown ? "on" : undefined} onClick={() => !v.deleted && setShown(v.version)}>
                      <td title={v.version}>
                        {when(v.modified)} {v.latest && <span className="app-storage-tag">{v.deleted ? "deleted now" : "now"}</span>}
                      </td>
                      <td>{v.deleted ? <span className="muted">deleted</span> : size(v.size)}</td>
                      <td className="app-storage-actions">
                        {!v.deleted && (
                          <a href={store.downloadUrl(v.key, v.version)} download title="Download this version">
                            <DownloadIcon />
                          </a>
                        )}
                        {!v.deleted && !v.latest && (
                          <button type="button" className="link" onClick={() => restore(v)} disabled={busy} title="Make this the newest version again">
                            Restore
                          </button>
                        )}
                        <button type="button" className="link" onClick={() => forget(v)} disabled={busy} title="Remove this version for good">
                          Remove
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {versions.length === 0 && <p className="hint app-message">Nothing of it is kept any more.</p>}
              {current?.content_type && IMAGE.test(current.content_type) && (
                <img className="app-storage-preview" src={store.downloadUrl(picked, current.version)} alt={picked} />
              )}
            </div>
          </>
        )}
      </div>
    </div>
  );
}

/** How much history a bucket keeps, as a small form; `onSave` gets whole numbers */
export function KeepHistory({ versions, days, busy, onSave }: { versions: number; days: number; busy: boolean; onSave: (versions: number, days: number) => unknown }) {
  const [keep, setKeep] = useState({ versions: String(versions), days: String(days) });
  useEffect(() => setKeep({ versions: String(versions), days: String(days) }), [versions, days]);
  const changed = keep.versions !== String(versions) || keep.days !== String(days);
  return (
    <form
      className="app-storage-keep"
      onSubmit={e => {
        e.preventDefault();
        const v = Number(keep.versions), d = Number(keep.days);
        if (!Number.isInteger(v) || v < 0 || !Number.isInteger(d) || d < 0) return toast("Versions and days are whole numbers, 0 or more");
        onSave(v, d);
      }}
    >
      <label>
        Keep <input type="number" min={0} max={10000} value={keep.versions} onChange={e => setKeep({ ...keep, versions: e.target.value })} /> older
        versions of each file
      </label>
      <label>
        for <input type="number" min={0} max={36500} value={keep.days} onChange={e => setKeep({ ...keep, days: e.target.value })} /> days
        <span className="muted"> (0: however old)</span>
      </label>
      {changed && (
        <button type="submit" disabled={busy}>
          Save
        </button>
      )}
    </form>
  );
}

/** How full a bucket is, its history included */
export function StorageMeter({ bytes, limit, files, versions }: { bytes: number; limit: number; files: number; versions: number }) {
  const used = limit ? bytes / limit : 0;
  return (
    <>
      <div className="app-meter" role="meter" aria-valuenow={bytes} aria-valuemin={0} aria-valuemax={limit} aria-label="Storage used">
        <span style={{ width: `${Math.min(100, used * 100)}%` }} className={used > 0.9 ? "bad" : undefined} />
      </div>
      <span className="muted">
        {size(bytes)} of {size(limit)}, history included
      </span>
      <span className="muted">
        {files.toLocaleString()} files, {versions.toLocaleString()} versions
      </span>
    </>
  );
}
