import Link from "next/link";
import { markdownPath } from "./content";
import { docPages, outline, renderPage, type DocPage } from "./docs";
import { PageHead } from "./PageHead";

// One of labb's own pages, from its Markdown: the title, what's on it, the text, and the pages
// either side of it in the guide
export async function DocArticle({ page }: { page: DocPage }) {
  const html = await renderPage(page);
  const sections = outline(page);
  const order = docPages().filter((p) => p.group === page.group);
  const at = order.findIndex((p) => p.path === page.path);
  const prev = order[at - 1];
  const next = order[at + 1];

  return (
    <>
      {page.path === "/" ? (
        <div className="docs-page-top">
          <span />
          <a className="docs-md-link" href={`${process.env.PAGES_BASE_PATH ?? ""}${markdownPath("/")}`}>
            View as Markdown
          </a>
          <link rel="alternate" type="text/markdown" href={`${process.env.PAGES_BASE_PATH ?? ""}${markdownPath("/")}`} />
        </div>
      ) : (
        <PageHead path={page.path} title={page.title} back={page.path.startsWith("/guide/") ? { href: "/guide", label: "Guide" } : undefined} />
      )}
      {sections.length > 3 && page.path !== "/" && (
        <nav className="docs-outline" aria-label="On this page">
          <span className="lb-label">On this page</span>
          {sections.map((s) => (
            <a key={s.id} href={`#${s.id}`}>
              {s.text}
            </a>
          ))}
        </nav>
      )}
      <article className="docs-prose" dangerouslySetInnerHTML={{ __html: html }} />
      {(prev || next) && page.path !== "/" && (
        <nav className="docs-pager">
          {prev ? <Link href={prev.path}>← {prev.title}</Link> : <span />}
          {next && <Link href={next.path}>{next.title} →</Link>}
        </nav>
      )}
      <p className="docs-source">
        <a className="lb-link" href={`https://github.com/randomencabulator/labb/blob/main/${page.file}`}>
          Edit {page.file} on GitHub
        </a>
      </p>
    </>
  );
}
