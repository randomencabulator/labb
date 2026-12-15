import type { Metadata } from "next";
import { DocArticle } from "@/lib/DocArticle";
import { docPage } from "@/lib/docs";

const page = docPage("/app-tester")!;

export const metadata: Metadata = { title: page.title, description: page.lede };

// docs/app-tester-design.md: how an app's chat uses its app in a browser, and why it's safe
export default function AppTester() {
  return <DocArticle page={page} />;
}
