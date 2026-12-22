import type { Metadata } from "next";
import Link from "next/link";
import { DocArticle } from "@/lib/DocArticle";
import { docPage, guidePages } from "@/lib/docs";

export const metadata: Metadata = { title: "Guide" };

// The guide's opening, then its sections, each a page of its own
export default async function Guide() {
  return (
    <>
      <DocArticle page={docPage("/guide")!} />
      <section className="docs-section">
        <div className="docs-grid">
          {guidePages().map((p) => (
            <Link key={p.path} href={p.path} className="lb-card interactive docs-card-link">
              <b className="lb-card-title">{p.title}</b>
              <span className="lb-card-body">{p.lede}</span>
            </Link>
          ))}
        </div>
      </section>
    </>
  );
}
