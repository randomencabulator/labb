// A unified diff, as the app page shows a version's changes and what a push takes

/** A unified diff, each line coloured by what it is */
export function Diff({ text }: { text: string }) {
  if (!text.trim()) return <p className="hint app-message">No changes.</p>;
  return (
    <pre className="app-output app-diff" aria-label="What changed">
      {text.split("\n").map((line, i) => {
        const kind = line.startsWith("diff --git") || line.startsWith("+++") || line.startsWith("---") || line.startsWith("index ")
          ? "head"
          : line.startsWith("@@")
            ? "hunk"
            : line.startsWith("+")
              ? "add"
              : line.startsWith("-")
                ? "del"
                : "";
        return (
          <span key={i} className={kind ? `diff-${kind}` : undefined}>
            {line}
            {"\n"}
          </span>
        );
      })}
    </pre>
  );
}
