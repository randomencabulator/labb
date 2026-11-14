import { type FormEvent, useEffect, useRef, useState } from "react";
import { type ArtifactAsk, type PagePart, SUGGESTIONS, askMessage, partFrom, partLabel, useArtifactAsk } from "../artifactAsk";
import { CloseIcon, CursorIcon, PencilIcon, RegenerateIcon, SendIcon } from "./Icons";

const PUBLISHED = "Published at ";

/** Where a publish_artifact call put its page, from its result's first line */
export function publishedUrl(firstLine: string | undefined): string | null {
  if (!firstLine?.startsWith(PUBLISHED)) return null;
  const url = firstLine.slice(PUBLISHED.length).trim();
  return /^https?:\/\/[^\s]+\/artifacts\/[a-z0-9-]+\/$/.test(url) ? url : null;
}

/** A page's title from its name: "sales-chart-k3f9qa" is "Sales chart" */
export function titleOf(name: string) {
  const words = name.replace(/-[a-z0-9]{6}$/, "").replace(/-/g, " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

function originOf(url: string) {
  try {
    return new URL(url).origin;
  } catch {
    return null;
  }
}

/**
 * A web page the model published (tools/artifacts.py), with the page itself under it. It's on
 * labb-sites, another port and so another origin: it keeps its own, and can't reach labb's.
 *
 * Over it, a way to ask for a change: in its chat (or, given `ask`, wherever that sends it), about the
 * whole page or a part of it. The page's pointer.js (put in every published page by the spawner) lets
 * someone point at a part, and says what was picked or selected; only this card's own frame is
 * listened to, and what it says is only ever text in the message they send. Without a chat to ask in
 * (a shared chat), the card has no such tools.
 */
export function ArtifactCard({ url, name, ask: given }: { url: string; name: string; ask?: ArtifactAsk }) {
  const fromChat = useArtifactAsk();
  const ask = given ?? fromChat;
  const [reloads, setReloads] = useState(0);
  // The page answered, so pointing works (pages published before it had pointer.js don't)
  const [ready, setReady] = useState(false);
  const [pointing, setPointing] = useState(false);
  const [asking, setAsking] = useState(false);
  const [draft, setDraft] = useState("");
  const [part, setPart] = useState<PagePart | null>(null);
  const frame = useRef<HTMLIFrameElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const origin = originOf(url);
  const title = titleOf(name);

  // labb's picked theme, which the page takes from ?theme= (without one it follows the system, as labb does)
  const theme = document.documentElement.dataset.theme;
  const shown = theme === "dark" || theme === "light" ? `${url}?theme=${theme}` : url;

  const tell = (message: object) => {
    if (origin) frame.current?.contentWindow?.postMessage(message, origin);
  };

  useEffect(() => {
    if (!ask || !origin) return;
    const heard = (event: MessageEvent) => {
      if (event.source !== frame.current?.contentWindow || event.origin !== origin) return;
      const type = (event.data as { type?: unknown } | null)?.type;
      if (type === "labb:ready") setReady(true);
      else if (type === "labb:point-off") setPointing(false);
      else {
        const found = partFrom(event.data);
        // A selection only counts while asking: selecting text to copy it shouldn't open anything
        if (!found || (found.kind === "selection" && !asking)) return;
        setPart(found);
        setPointing(false);
        setAsking(true);
        requestAnimationFrame(() => input.current?.focus());
      }
    };
    window.addEventListener("message", heard);
    return () => window.removeEventListener("message", heard);
  }, [ask, origin, asking]);

  const point = (on: boolean) => {
    setPointing(on);
    tell({ type: "labb:point", on });
  };

  const close = () => {
    if (pointing) point(false);
    setAsking(false);
    setPart(null);
  };

  const send = (event: FormEvent) => {
    event.preventDefault();
    if (!ask || ask.busy || !draft.trim()) return;
    ask.send(askMessage(draft, { title, name }, part));
    setDraft("");
    close();
  };

  return (
    <figure className={pointing ? "artifact-card pointing" : "artifact-card"}>
      <figcaption className="artifact-head">
        <span className="artifact-title">{pointing ? "Click a part of the page · Esc to stop" : title}</span>
        {ask && ready && (
          <button
            type="button"
            className={pointing ? "icon-button on" : "icon-button"}
            aria-label={pointing ? "Stop pointing" : "Point at a part to change"}
            aria-pressed={pointing}
            title={pointing ? "Stop pointing" : "Point at a part to change"}
            onClick={() => point(!pointing)}
          >
            <CursorIcon />
          </button>
        )}
        {ask && (
          <button
            type="button"
            className={asking ? "icon-text artifact-change on" : "icon-text artifact-change"}
            aria-expanded={asking}
            title="Ask for a change to this page"
            onClick={() => (asking ? close() : setAsking(true))}
          >
            <PencilIcon /> Change
          </button>
        )}
        <button type="button" className="icon-button" aria-label="Reload the page" title="Reload" onClick={() => (setReady(false), setPointing(false), setReloads(n => n + 1))}>
          <RegenerateIcon />
        </button>
        <a className="artifact-open" href={url} target="_blank" rel="noopener noreferrer">
          Open ↗
        </a>
      </figcaption>
      {ask && asking && (
        <form className="artifact-ask" onSubmit={send}>
          {part && (
            <div className="artifact-part">
              <span className="muted">{part.kind === "part" ? "This part:" : "Selected:"}</span>
              <span className="artifact-part-label">{partLabel(part)}</span>
              <button type="button" className="icon-button" aria-label="Forget this part" title="The whole page instead" onClick={() => setPart(null)}>
                <CloseIcon />
              </button>
            </div>
          )}
          <div className="artifact-ask-row">
            <input
              ref={input}
              // Focused as it opens, so typing right away isn't lost
              autoFocus
              value={draft}
              maxLength={2000}
              placeholder={part ? "What should change there?" : "What should change on this page?"}
              aria-label="What should change"
              onChange={event => setDraft(event.target.value)}
              onKeyDown={event => event.key === "Escape" && close()}
            />
            <button type="submit" className="round-button send" disabled={!draft.trim() || ask.busy} aria-label="Ask for it" title={ask.busy ? "Once the reply is done" : "Ask for it"}>
              <SendIcon />
            </button>
          </div>
          {!draft && (
            <div className="artifact-suggestions">
              {SUGGESTIONS.map(s => (
                <button key={s} type="button" onClick={() => (setDraft(s), input.current?.focus())}>
                  {s}
                </button>
              ))}
            </div>
          )}
          {ask.busy && <p className="hint">You can ask once the reply is done.</p>}
        </form>
      )}
      <iframe
        ref={frame}
        key={reloads}
        className="artifact-frame"
        src={shown}
        title={title}
        loading="lazy"
        onLoad={() => tell({ type: "labb:hello" })}
        sandbox="allow-scripts allow-same-origin allow-popups allow-popups-to-escape-sandbox allow-forms allow-downloads"
      />
    </figure>
  );
}
