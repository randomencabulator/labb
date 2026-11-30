// An app's workflows, in its page's Workflows panel: the list (made here or by the app's chat) and
// Studio's builder, the same diagram and API, to look at and change one
import { useEffect, useState } from "react";
import { type Agent, type Model, type Skill, getModels, listAgents, listSkills } from "../api";
import { navigate, pathOf } from "../router";
import { moment } from "../format";
import { type Action, type AppRun, type AppWorkflow, type Catalog, jobText, studio } from "../studioApi";
import { Builder } from "./studio/Builder";
import { toast } from "./Toaster";
import "./studio/studio.css";

// The chat may make or change one while the list is shown
const LIST_MS = 5000;
// While a run goes, how often to ask how it's doing
const LIVE_MS = 3000;


/** The app's workflows that are running now (a job they follow in the app included), and the last that ended */
function Runs({ appId, onOpen }: { appId: string; onOpen: (run: AppRun) => void }) {
  const [runs, setRuns] = useState<{ live: AppRun[]; ended: AppRun[] } | null>(null);
  useEffect(() => {
    let gone = false;
    let timer: ReturnType<typeof setTimeout>;
    const load = () =>
      studio.appWorkflowRuns(appId).then(
        found => {
          if (gone) return;
          setRuns(found);
          timer = setTimeout(load, found.live.length ? LIVE_MS : LIST_MS);
        },
        () => !gone && (timer = setTimeout(load, LIST_MS)),
      );
    load();
    return () => {
      gone = true;
      clearTimeout(timer);
    };
  }, [appId]);
  if (!runs || (!runs.live.length && !runs.ended.length)) return null;
  const stop = (run: AppRun) => studio.stop(run.id).catch(e => toast((e as Error).message));
  return (
    <section className="app-runs">
      <h4>Running now</h4>
      {runs.live.length === 0 && <p className="muted small">Nothing is running.</p>}
      <ul className="app-run-list">
        {runs.live.map(run => (
          <li key={run.id} className="app-run live">
            <span className="run-now-bar" aria-hidden />
            <button type="button" className="link" onClick={() => onOpen(run)}><b>{run.workflow}</b></button>
            <span className="muted small">
              {run.status === "queued" ? "queued" : run.step ? `at ${run.step}` : run.status} · started {moment(run.started_at ?? run.queued_at)}
            </span>
            {run.job && (
              <span className="small app-run-job">
                Job {run.job.status ?? "running"}{jobText(run.job) ? `: ${jobText(run.job)}` : ""}
                {run.job.checked_at && <span className="muted"> (checked {moment(run.job.checked_at)})</span>}
              </span>
            )}
            <button type="button" onClick={() => stop(run)}>Stop</button>
          </li>
        ))}
      </ul>
      {runs.ended.length > 0 && (
        <details>
          <summary className="small">Recent runs ({runs.ended.length})</summary>
          <ul className="app-run-list">
            {runs.ended.map(run => (
              <li key={run.id} className="app-run">
                <span className={`run-badge ${run.status}`}>{run.status}</span>
                <button type="button" className="link" onClick={() => onOpen(run)}>{run.workflow}</button>
                <span className="muted small">{moment(run.finished_at ?? run.queued_at)}</span>
                {run.error && <span className="problem small">{run.error}</span>}
              </li>
            ))}
          </ul>
        </details>
      )}
    </section>
  );
}

type Kit = { catalog: Catalog; agents: Agent[]; models: Model[]; skills: Skill[]; actions: Action[] };

export function AppWorkflows({ appId }: { appId: string }) {
  const [workflows, setWorkflows] = useState<AppWorkflow[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [openId, setOpenId] = useState<string | null>(null);
  const [openRun, setOpenRun] = useState<string | null>(null);
  // Opening it again (after the chat changed it) draws it again from the server
  const [loads, setLoads] = useState(0);
  const [kit, setKit] = useState<Kit | null>(null);
  const [making, setMaking] = useState(false);

  useEffect(() => {
    Promise.all([studio.catalog(), listAgents(), getModels(), listSkills(), studio.actions()]).then(
      ([catalog, agents, models, skills, actions]) => setKit({ catalog, agents, models: models.models, skills, actions }),
      e => setError((e as Error).message),
    );
  }, []);

  useEffect(() => {
    if (openId) return;
    let gone = false;
    const load = () =>
      studio.appWorkflows(appId).then(
        found => !gone && (setWorkflows(found), setError(null)),
        e => !gone && setError((e as Error).message),
      );
    load();
    const timer = setInterval(load, LIST_MS);
    return () => {
      gone = true;
      clearInterval(timer);
    };
  }, [appId, openId]);

  const make = async () => {
    setMaking(true);
    try {
      const made = await studio.newAppWorkflow(appId, "New workflow");
      setOpenId(made.id);
    } catch (e) {
      toast((e as Error).message);
    } finally {
      setMaking(false);
    }
  };

  if (openId && kit) {
    return (
      <div className="app-workflow-open">
        <div className="app-workflow-bar">
          <button type="button" className="link" onClick={() => setOpenId(null)}>← All of the app's workflows</button>
          <span className="app-bar-gap" />
          <button type="button" className="link" onClick={() => setLoads(n => n + 1)}
            title="Draw it again as it's saved now, with what the chat changed">Reload</button>
          <button type="button" className="link" onClick={() => navigate(pathOf("studio", "workflows", openId))}>Open in Studio</button>
        </div>
        <Builder key={`${openId}-${loads}`} id={openId} {...kit} onBack={() => setOpenId(null)} openRunId={openRun}
          onRunChanged={setOpenRun} onOpenChat={threadId => navigate(pathOf("chat", threadId))} />
      </div>
    );
  }

  return (
    <div className="app-workflows">
      <div className="app-workflow-bar">
        <span className="muted small">
          Steps that run by hand, on a schedule or when the app's server starts them, and can call the app's
          server. Ask the chat to make one, or:
        </span>
        <span className="app-bar-gap" />
        <button type="button" className="primary" disabled={making || !kit} onClick={make}>New workflow</button>
      </div>
      {error && <p className="problem">{error}</p>}
      <Runs appId={appId} onOpen={run => kit && (setOpenRun(run.id), setOpenId(run.workflow_id))} />
      {workflows === null && !error && <p className="muted">Loading…</p>}
      {workflows?.length === 0 && <p className="muted">This app has no workflows yet.</p>}
      <ul className="app-workflow-list">
        {workflows?.map(w => (
          <li key={w.id}>
            <button type="button" className="app-workflow-row" disabled={!kit} onClick={() => (setOpenRun(null), setOpenId(w.id))}>
              <span aria-hidden>{w.emoji}</span>
              <b>{w.name}</b>
              <span className="muted small">
                {w.steps} step{w.steps === 1 ? "" : "s"} · {w.published_version ? `published v${w.published_version}` : "not published"}
                {!w.enabled && " · turned off"}
              </span>
              {w.problems > 0 && <span className="problem small">{w.problems} to fix</span>}
            </button>
          </li>
        ))}
      </ul>
    </div>
  );
}
