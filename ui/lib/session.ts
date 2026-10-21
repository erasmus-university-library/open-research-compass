export const SESSION_COOKIE = "orc-session";
export const MAX_AGE = 60 * 60 * 24 * 7; // 7 days

function toBase64url(data: Uint8Array | ArrayBuffer): string {
  const bytes = data instanceof Uint8Array ? data : new Uint8Array(data);
  return btoa(String.fromCharCode(...bytes))
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=/g, "");
}

function fromBase64url(str: string): Uint8Array<ArrayBuffer> {
  return Uint8Array.from(atob(str.replace(/-/g, "+").replace(/_/g, "/")), (c) =>
    c.charCodeAt(0)
  ) as Uint8Array<ArrayBuffer>;
}

async function hmacKey(secret: string): Promise<CryptoKey> {
  return crypto.subtle.importKey(
    "raw",
    new TextEncoder().encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign", "verify"]
  );
}

export async function signSession(username: string): Promise<string> {
  const secret = process.env.AUTH_SECRET ?? "changeme-set-AUTH_SECRET";
  const payload = toBase64url(new TextEncoder().encode(JSON.stringify({ sub: username })));
  const key = await hmacKey(secret);
  const sig = await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(payload));
  return `${payload}.${toBase64url(sig)}`;
}

export async function verifySession(token: string): Promise<string | null> {
  try {
    const secret = process.env.AUTH_SECRET ?? "changeme-set-AUTH_SECRET";
    const dot = token.lastIndexOf(".");
    if (dot === -1) return null;
    const payload = token.slice(0, dot);
    const sig = token.slice(dot + 1);
    const key = await hmacKey(secret);
    const valid = await crypto.subtle.verify(
      "HMAC",
      key,
      fromBase64url(sig),
      new TextEncoder().encode(payload)
    );
    if (!valid) return null;
    const data = JSON.parse(new TextDecoder().decode(fromBase64url(payload)));
    return typeof data.sub === "string" ? data.sub : null;
  } catch {
    return null;
  }
}
