// This app's storage: files in a bucket of its own on labb's storage (S3), with every version of
// each file kept, so one that was overwritten or deleted can be read or brought back. Its owner turns
// storage on, on the app's page (Storage); labb gives the app S3_ENDPOINT, S3_BUCKET and the AWS_*
// key then. Only from the server: pages in the browser ask this app's server, which asks storage.
//
//   const storage = require("./storage");
//   await storage.put("photos/cat.jpg", buffer, "image/jpeg");   // { version, etag }
//   await storage.get("photos/cat.jpg");                         // a Buffer; storage.NotFound if there's none
//   await storage.files("photos/");                              // [{ key, size, modified }], every one under photos/
//   await storage.remove("photos/cat.jpg");                      // out of files(); its history stays
//   await storage.history("photos/cat.jpg");                     // [{ version, size, modified, latest, deleted }], newest first
//   await storage.get("photos/cat.jpg", { version });            // an older version
//   await storage.restore("photos/cat.jpg", version);            // that version back as the newest
//
// Keys are paths of your choosing ("users/42/avatar.png"); keep each user's files under a prefix of
// theirs. Any S3 client works too (@aws-sdk/client-s3, with forcePathStyle: true).

const crypto = require("node:crypto");

const ENDPOINT = (process.env.S3_ENDPOINT || "").replace(/\/+$/, "");
const BUCKET = process.env.S3_BUCKET || "";
const KEY_ID = process.env.AWS_ACCESS_KEY_ID || "";
const SECRET = process.env.AWS_SECRET_ACCESS_KEY || "";
const REGION = process.env.AWS_REGION || "us-east-1";
const TIMEOUT_MS = 300_000;

class StorageError extends Error {}
class NotFound extends StorageError {}

const available = () => Boolean(ENDPOINT && BUCKET && KEY_ID && SECRET);

// RFC 3986, as Signature Version 4 wants it
const quote = (text, keepSlash = false) => {
  const encoded = encodeURIComponent(text).replace(/[!'()*]/g, c => "%" + c.charCodeAt(0).toString(16).toUpperCase());
  return keepSlash ? encoded.replace(/%2F/g, "/") : encoded;
};
const sha256 = data => crypto.createHash("sha256").update(data).digest("hex");
const hmac = (key, text) => crypto.createHmac("sha256", key).update(text).digest();

/** One signed request to the bucket (Signature Version 4): { body: Buffer, headers } */
async function call(method, key = "", { query = {}, body = Buffer.alloc(0), headers = {} } = {}) {
  if (!available()) throw new StorageError("This app has no storage yet: its owner turns it on, on its page (Storage)");
  const path = `/${BUCKET}/${quote(key, true)}`;
  const queryText = Object.keys(query).sort().map(k => `${quote(k)}=${quote(query[k])}`).join("&");
  const amzDate = new Date().toISOString().replace(/[-:]/g, "").replace(/\.\d+/, "");
  const day = amzDate.slice(0, 8);
  const payload = sha256(body);
  const signed = { host: new URL(ENDPOINT).host, "x-amz-content-sha256": payload, "x-amz-date": amzDate };
  for (const [name, value] of Object.entries(headers)) if (name.toLowerCase().startsWith("x-amz-")) signed[name.toLowerCase()] = value;
  const names = Object.keys(signed).sort();
  const canonical = [method, path, queryText, names.map(n => `${n}:${signed[n]}\n`).join(""), names.join(";"), payload].join("\n");
  const scope = `${day}/${REGION}/s3/aws4_request`;
  let signingKey = Buffer.from("AWS4" + SECRET);
  for (const part of [day, REGION, "s3", "aws4_request"]) signingKey = hmac(signingKey, part);
  const signature = crypto.createHmac("sha256", signingKey)
    .update(["AWS4-HMAC-SHA256", amzDate, scope, sha256(canonical)].join("\n")).digest("hex");
  let response;
  try {
    response = await fetch(ENDPOINT + path + (queryText ? `?${queryText}` : ""), {
      method,
      headers: {
        ...headers, "x-amz-content-sha256": payload, "x-amz-date": amzDate,
        Authorization: `AWS4-HMAC-SHA256 Credential=${KEY_ID}/${scope}, SignedHeaders=${names.join(";")}, Signature=${signature}`,
      },
      body: method === "PUT" || method === "POST" ? body : undefined,
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
  } catch (error) {
    throw new StorageError(`Couldn't reach storage at ${ENDPOINT}: ${error.message}`);
  }
  const data = Buffer.from(await response.arrayBuffer());
  if (!response.ok) {
    const text = data.toString();
    const code = text.match(/<Code>([^<]*)<\/Code>/)?.[1] ?? "";
    const message = text.match(/<Message>([^<]*)<\/Message>/)?.[1] ?? response.statusText;
    if (response.status === 404 && ["NoSuchKey", "NoSuchVersion", ""].includes(code)) throw new NotFound(`${key} isn't in storage (${message})`);
    throw new StorageError(`Storage said ${response.status} ${code}: ${message}`);
  }
  return { body: data, headers: response.headers };
}

// The XML answers' elements, by name: enough for S3's flat listings
const each = (xml, tag) => [...xml.matchAll(new RegExp(`<${tag}>([\\s\\S]*?)</${tag}>`, "g"))].map(m => m[1]);
const field = (xml, tag) => {
  const found = xml.match(new RegExp(`<${tag}>([\\s\\S]*?)</${tag}>`))?.[1];
  return found === undefined ? undefined : found.replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&quot;/g, '"')
    .replace(/&apos;/g, "'").replace(/&amp;/g, "&");
};

/** A file, as the newest version of `key` */
async function put(key, data, contentType = "application/octet-stream") {
  const { headers } = await call("PUT", key, { body: Buffer.isBuffer(data) ? data : Buffer.from(data), headers: { "Content-Type": contentType } });
  return { version: headers.get("x-amz-version-id"), etag: (headers.get("etag") || "").replace(/"/g, "") };
}

async function get(key, { version } = {}) {
  return (await call("GET", key, { query: version ? { versionId: version } : {} })).body;
}

/** Without a version, the file is deleted and its history kept; with one, that version is gone for good */
async function remove(key, { version } = {}) {
  await call("DELETE", key, { query: version ? { versionId: version } : {} });
}

/** Every file under `prefix` (all of them with ""), as its newest version */
async function files(prefix = "") {
  const found = [];
  let token;
  for (;;) {
    const query = { "list-type": "2", prefix, ...(token ? { "continuation-token": token } : {}) };
    const xml = (await call("GET", "", { query })).body.toString();
    for (const item of each(xml, "Contents")) {
      found.push({ key: field(item, "Key"), size: Number(field(item, "Size")), modified: field(item, "LastModified") });
    }
    if (field(xml, "IsTruncated") !== "true") return found;
    token = field(xml, "NextContinuationToken");
  }
}

/** A file's versions, newest first; a deletion is one with `deleted` */
async function history(key) {
  const found = [];
  let markers = {};
  for (;;) {
    const xml = (await call("GET", "", { query: { versions: "", prefix: key, ...markers } })).body.toString();
    for (const [, tag, item] of xml.matchAll(/<(Version|DeleteMarker)>([\s\S]*?)<\/\1>/g)) {
      if (field(item, "Key") !== key) continue;
      found.push({ version: field(item, "VersionId"), size: Number(field(item, "Size") ?? 0), modified: field(item, "LastModified"),
                   latest: field(item, "IsLatest") === "true", deleted: tag === "DeleteMarker" });
    }
    if (field(xml, "IsTruncated") !== "true") return found;
    markers = { "key-marker": field(xml, "NextKeyMarker") ?? "", "version-id-marker": field(xml, "NextVersionIdMarker") ?? "" };
  }
}

/** An older version back as the newest; the ones after it stay in the history */
async function restore(key, version) {
  const { headers } = await call("PUT", key, { headers: { "x-amz-copy-source": `/${BUCKET}/${quote(key, true)}?versionId=${quote(version)}` } });
  return { version: headers.get("x-amz-version-id") };
}

module.exports = { StorageError, NotFound, available, call, put, get, remove, files, history, restore };
