import type { Metadata } from "next";
import type { ReactNode } from "react";
import { tokensCss } from "@labb/tokens/css";
import { ToastProvider } from "@labb/ui";
import "@labb/ui/styles.css";
import "./docs.css";
import { docPages } from "@/lib/docs";
import { Nav } from "@/lib/Nav";

export const metadata: Metadata = {
  title: { default: "labb", template: "%s · labb" },
  description: "labb's documentation: a self-hosted AI assistant with a web chat, a terminal agent and apps it builds, on your own models. And its design system.",
};

// Sets the saved theme before the page paints, so it doesn't flash
const themeScript = `try{var t=localStorage.getItem("lb-theme");if(t==="light"||t==="dark")document.documentElement.dataset.theme=t}catch(e){}`;

export default function RootLayout({ children }: { children: ReactNode }) {
  const pages = docPages();
  const link = (p: { path: string; title: string }) => ({ href: p.path, label: p.path === "/" ? "Home" : p.title });
  return (
    <html lang="en" suppressHydrationWarning>
      <head>
        <script dangerouslySetInnerHTML={{ __html: themeScript }} />
        <style dangerouslySetInnerHTML={{ __html: tokensCss() }} />
      </head>
      <body className="lb-root">
        <ToastProvider>
          <div className="docs">
            <Nav docs={pages.filter((p) => p.group === "docs").map(link)} notes={pages.filter((p) => p.group === "notes").map(link)} />
            <main className="docs-main">{children}</main>
          </div>
        </ToastProvider>
      </body>
    </html>
  );
}
