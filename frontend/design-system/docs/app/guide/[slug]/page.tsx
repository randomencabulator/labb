import type { Metadata } from "next";
import { notFound } from "next/navigation";
import { DocArticle } from "@/lib/DocArticle";
import { docPage, guidePages } from "@/lib/docs";

export const dynamicParams = false;

// A page per ## section of docs/guide.md, named by its heading's id there
export function generateStaticParams() {
  return guidePages().map((p) => ({ slug: p.path.slice("/guide/".length) }));
}

export async function generateMetadata({ params }: { params: Promise<{ slug: string }> }): Promise<Metadata> {
  const page = docPage(`/guide/${(await params).slug}`);
  return { title: page?.title, description: page?.lede };
}

export default async function GuideSection({ params }: { params: Promise<{ slug: string }> }) {
  const page = docPage(`/guide/${(await params).slug}`);
  if (!page) notFound();
  return <DocArticle page={page} />;
}
