// Call labb from this app's server, as the app's owner, for what they let it use (on the app's
// page: Settings → Use labb). labb gives the app LABB_URL and LABB_API_KEY in its environment then.
//
// Only ever from the server: the key is the app's secret. A page in the browser asks this app's own
// server, which asks labb.
//
//   import * as labb from "./labb.ts";
//   const answer = await labb.ask("Write a haiku about autumn"); // { text, conversation, model, ... }
//   await labb.ask("Another", { conversation: answer.conversation });
//   await labb.searchDocuments("invoice from March");
//   await labb.recall("favourite food"); await labb.remember("Likes pears");
//   await labb.agents(); await labb.askAgent(agentId, "What's new?");
//   await labb.workflows();                                // this app's workflows, with their inputs
//   const run = await labb.runWorkflow(workflowId, { title: "Milk" }, { wait: 60 }); // { status, result, steps, ... }
//   await labb.workflowRun(run.id);                        // how it's going, later

const URL = (process.env.LABB_URL || "").replace(/\/+$/, "");
const KEY = process.env.LABB_API_KEY || "";
// A model's answer can take a while (labb waits up to 5 minutes)
const TIMEOUT_MS = 330_000;

export class LabbError extends Error {}

export interface Answer {
  text: string;
  conversation: string;
  model: string;
  input_tokens: number;
  output_tokens: number;
}

export interface WorkflowRun {
  id: string;
  status: string;
  result: unknown;
  error: string | null;
  steps: unknown[];
}

export const available = (): boolean => Boolean(URL && KEY);

export async function call<T = any>(method: string, path: string, body?: unknown): Promise<T> {
  if (!available()) throw new LabbError("This app can't use labb yet: its owner turns that on, on its page (Settings → Use labb)");
  let response: Response;
  try {
    response = await fetch(URL + path, {
      method,
      headers: { Authorization: `Bearer ${KEY}`, "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
  } catch (error) {
    throw new LabbError(`Couldn't reach labb at ${URL}: ${(error as Error).message}`);
  }
  const data = await response.json().catch(() => null);
  if (!response.ok) throw new LabbError(`labb said ${response.status}: ${data?.detail ?? response.statusText}`);
  return data as T;
}

/** A model's answer (no tools); model: a spec from models(), else the one picked for the app on its page */
export const ask = (message: string, { conversation, model }: { conversation?: string; model?: string } = {}) =>
  call<Answer>("POST", "/app-api/ask", { message, conversation, model });
/** The models the app may ask; model is where ask goes without one (picked for the app on its page, else labb's default) */
export const models = () =>
  call<{ model: string; picked: boolean; models: { spec: string; name: string; vision: boolean | null }[] }>("GET", "/app-api/models");
export const agents = () => call("GET", "/app-api/agents");
/** One of the owner's agents answers, with its own tools */
export const askAgent = (agentId: string, message: string, { conversation }: { conversation?: string } = {}) =>
  call<Answer>("POST", `/app-api/agents/${encodeURIComponent(agentId)}/ask`, { message, conversation });
export const searchDocuments = (query: string, k = 5) => call("POST", "/app-api/documents/search", { query, k });
export const memories = () => call("GET", "/app-api/memories");
export const recall = (query: string, k = 5) => call("POST", "/app-api/memories/recall", { query, k });
export const remember = (text: string) => call("POST", "/app-api/memories", { text });
/** This app's workflows (made on its page or by its chat): id, name, published, inputs */
export const workflows = () => call("GET", "/app-api/workflows");
/** Run a published workflow of this app's; with wait (up to 120 seconds), once it ends */
export const runWorkflow = (workflowId: string, inputs: Record<string, unknown> = {}, { wait = 0 }: { wait?: number } = {}) =>
  call<WorkflowRun>("POST", `/app-api/workflows/${encodeURIComponent(workflowId)}/runs`, { inputs, wait });
export const workflowRun = (runId: string) => call<WorkflowRun>("GET", `/app-api/runs/${encodeURIComponent(runId)}`);
