// Talks to the Musify helper on the user's PC (reached over Tailscale HTTPS).

function url(base, path) {
  return base.replace(/\/+$/, "") + path;
}

async function call(base, path, { method = "GET", body, timeout = 6000, as = "json" } = {}) {
  const res = await fetch(url(base, path), {
    method,
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
    signal: AbortSignal.timeout(timeout),
    cache: "no-store",
  });
  if (!res.ok) throw new Error(`PC answered ${res.status}`);
  return as === "blob" ? res.blob() : res.json();
}

export const health = (base) => call(base, "/api/health", { timeout: 4000 });
export const jobs = (base) => call(base, "/api/jobs");
/** mode: "clip" saves the TikTok sound; "full" runs Shazam + YouTube; "rebuild" remakes a cleared full song. */
export const submit = (base, id, tiktokUrl, mode = "clip") =>
  call(base, "/api/jobs", { method: "POST", body: { id, tiktokUrl, mode } });
export const file = (base, id, kind) => call(base, `/api/jobs/${id}/${kind}`, { as: "blob", timeout: 120000 });
export const freeFiles = (base, id) => call(base, `/api/jobs/${id}/files`, { method: "DELETE" });
export const forget = (base, id) => call(base, `/api/library/${id}`, { method: "DELETE" });

/** Accepts "https://name.tailnet.ts.net" style addresses; returns a clean origin or null. */
export function cleanAddress(text) {
  try {
    const u = new URL(text.trim().includes("://") ? text.trim() : `https://${text.trim()}`);
    return u.protocol === "https:" || u.hostname === "localhost" || u.hostname === "127.0.0.1" ? u.origin : null;
  } catch {
    return null;
  }
}
