// The images in docs/images, which the README and the guide show, at /images/<name>
import { imageFile, images } from "@/lib/docs";

export const dynamic = "force-static";
export const dynamicParams = false;

const TYPES: Record<string, string> = { png: "image/png", svg: "image/svg+xml", jpg: "image/jpeg", jpeg: "image/jpeg", gif: "image/gif", webp: "image/webp" };

export function generateStaticParams() {
  return images().map((name) => ({ file: [name] }));
}

export async function GET(_: Request, { params }: { params: Promise<{ file: string[] }> }) {
  const [name] = (await params).file;
  if (!images().includes(name)) return new Response("Not found\n", { status: 404 });
  const type = TYPES[name.split(".").pop()!.toLowerCase()] ?? "application/octet-stream";
  return new Response(new Uint8Array(imageFile(name)), { headers: { "Content-Type": type } });
}
