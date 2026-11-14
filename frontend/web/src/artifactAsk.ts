import { createContext, useContext } from "react";

/**
 * Asking for a change to a web page the model made (an artifact), from its card: the chat it's shown
 * in sends the message there (Conversation provides it); elsewhere a card is given its own way to ask.
 * `busy` while that chat can't take a message yet (a reply is still coming).
 */
export type ArtifactAsk = { send: (message: string) => void; busy: boolean };

export const ArtifactAskContext = createContext<ArtifactAsk | null>(null);

export const useArtifactAsk = () => useContext(ArtifactAskContext);

/** What the change is about: a part of the page someone pointed at, or text they selected on it */
export type PagePart = { kind: "part"; tag: string; text: string; path: string } | { kind: "selection"; text: string };

const line = (text: unknown, length: number) =>
  String(text ?? "").replace(/\s+/g, " ").trim().slice(0, length);

/**
 * A part, as the page's pointer.js (spawner/artifacts/) said it, made safe to show and send: the page
 * is the model's, so what it says is only ever text, cut short. Null if it isn't one.
 */
export function partFrom(message: unknown): PagePart | null {
  if (!message || typeof message !== "object") return null;
  const data = message as { type?: unknown; part?: { tag?: unknown; text?: unknown; path?: unknown }; text?: unknown };
  if (data.type === "labb:pointed" && data.part && typeof data.part === "object") {
    const tag = line(data.part.tag, 20).toLowerCase();
    if (!/^[a-z][a-z0-9-]*$/.test(tag)) return null;
    return { kind: "part", tag, text: line(data.part.text, 200), path: line(data.part.path, 200) };
  }
  if (data.type === "labb:selected") {
    const text = line(data.text, 500);
    return text ? { kind: "selection", text } : null;
  }
  return null;
}

/** How a part reads, short, on the card */
export function partLabel(part: PagePart) {
  if (part.kind === "selection") return `“${part.text}”`;
  return part.text ? `<${part.tag}> “${part.text}”` : `<${part.tag}>`;
}

/**
 * The message that asks for it: what to change, then which page (its title and name, so the model
 * finds it from any chat) and where on it. tools/artifacts.py tells the model how to read the end.
 */
export function askMessage(request: string, page: { title: string; name: string }, part: PagePart | null) {
  let about = `About the page “${page.title}” (${page.name})`;
  if (part?.kind === "part") about += `, this part of it: <${part.tag}>${part.text ? ` “${part.text}”` : ""}${part.path ? ` at \`${part.path}\`` : ""}`;
  if (part?.kind === "selection") about += `, where I selected: “${part.text}”`;
  return `${request.trim()}\n\n${about}.`;
}

/** Changes to ask for in a word, when nothing's typed yet */
export const SUGGESTIONS = ["Make it look more polished", "Make it work well on a phone", "Fix anything that looks broken"];
