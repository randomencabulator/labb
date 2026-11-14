import { useSyncExternalStore } from "react";

// "detailed" shows everything a reply did (tool calls, thinking, stats); "simple" only what a person reads
export type ChatView = "simple" | "detailed";
export const CHAT_VIEWS: ChatView[] = ["simple", "detailed"];

const KEY = "chatView";

function load(): ChatView {
  try {
    return localStorage.getItem(KEY) === "simple" ? "simple" : "detailed";
  } catch {
    return "detailed";
  }
}

let view = load();
const listeners = new Set<() => void>();

export function setChatView(next: ChatView) {
  view = next;
  try {
    if (next === "detailed") localStorage.removeItem(KEY);
    else localStorage.setItem(KEY, next);
  } catch {
    // Storage can be unavailable, e.g. in a private window: it lasts until the page is reloaded
  }
  listeners.forEach(listener => listener());
}

/** How chats are shown, picked in the account menu and kept in this browser */
export function useChatView(): ChatView {
  return useSyncExternalStore(
    listener => {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    () => view,
  );
}
