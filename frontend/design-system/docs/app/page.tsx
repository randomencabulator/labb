import { DocArticle } from "@/lib/DocArticle";
import { docPage } from "@/lib/docs";

// The home page: the repository's README
export default function Home() {
  return <DocArticle page={docPage("/")!} />;
}
