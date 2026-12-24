// What the Worker does in front of the container, kept apart from the Cloudflare runtime so
// test.mjs can run it under node with a fake container.
//
// The path is forwarded as it came. Behind coconutlabs.org's rewrite it starts with
// /projects/ironwright/app, at the root of workers.dev it does not, and the app answers both
// (IRONWRIGHT_BASE_PATH). So nothing is stripped here.

export const STARTING_RETRY_SECONDS = 5;

// The container's command. The API and the job worker run in one instance, because they share
// the data root (C1 keeps it on R2). If either exits, the container exits and the next request
// starts both again.
//
// The demo packs are built from code on a fresh disk, before anything is served. The visitor
// who woke the container is waiting for exactly those, and a read while a pack is being built
// takes its store away from the build. A build that fails or hangs does not keep customers out.
//
// On sleep and on a rollout the container gets SIGTERM. Both processes have work to finish: a
// request being answered, a job, a persist. "kill 0" reaches this shell as well, so it stops
// listening first, and then it waits for them.
export const START = [
  `trap 'trap "" TERM; kill 0; wait; exit 0' TERM`,
  "(test -e \"$IRONWRIGHT_DATA/.demo-packs-built\" || (timeout 240 ironwright run --pack all && touch \"$IRONWRIGHT_DATA/.demo-packs-built\")) >/tmp/demo-packs.log 2>&1 &",
  "wait $!",
  "ironwright worker & worker=$!",
  "ironwright serve-platform & api=$!",
  'wait -n "$worker" "$api"',
  // One of the two is gone. The other may be in the middle of a job or a persist.
  'trap "" TERM; kill 0; wait',
  "exit 1",
].join("\n");

// Set only when the app did not. The app sends its own CSP; a second one would intersect.
const EDGE_HEADERS = {
  "strict-transport-security": "max-age=31536000",  // this app only: never policy for the whole zone
  "x-content-type-options": "nosniff",
  "x-frame-options": "DENY",
  "referrer-policy": "no-referrer",
  "permissions-policy": "camera=(), microphone=(), geolocation=(), payment=()",
};

function secured(response) {
  const out = new Response(response.body, response);
  for (const [k, v] of Object.entries(EDGE_HEADERS)) {
    if (!out.headers.has(k)) out.headers.set(k, v);
  }
  return out;
}

const STARTING_PAGE = `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="${STARTING_RETRY_SECONDS}">
<title>Ironwright is starting</title>
<style>
  :root { --bg: #F7F7F5; --ink: #0B0B0C; --ink-1: #55555A; --rule: #E2E2DE; --accent: #2F5BEA; }
  @media (prefers-color-scheme: dark) { :root { --bg: #0E0E10; --ink: #F2F2F0; --ink-1: #A0A0A6; --rule: #2A2A2E; } }
  body { background: var(--bg); color: var(--ink); font: 15px/1.6 Geist, ui-sans-serif, system-ui, sans-serif;
         margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 0 16px; }
  .panel { border: 1px solid var(--rule); border-radius: 6px; max-width: 420px; padding: 20px 22px; }
  .mark { font: 12px ui-monospace, monospace; letter-spacing: .08em; text-transform: uppercase; color: var(--ink-1); }
  .bar { height: 2px; background: var(--rule); border-radius: 2px; overflow: hidden; margin-top: 16px; }
  .bar span { display: block; height: 100%; width: 30%; background: var(--accent);
              animation: slide 2.4s cubic-bezier(.4, 0, .2, 1) infinite; }
  @keyframes slide { from { transform: translateX(-100%); } to { transform: translateX(340%); } }
  @media (prefers-reduced-motion: reduce) { .bar span { animation: none; width: 100%; } }
</style>
</head>
<body>
<div class="panel" role="status">
  <div class="mark">ironwright</div>
  <h1 style="font-size: 20px; margin: 8px 0 6px">Starting up</h1>
  <p style="color: var(--ink-1); margin: 0">The server was asleep and is waking now. This takes
  about a minute. The page checks again every ${STARTING_RETRY_SECONDS} seconds, so you can leave it open.</p>
  <div class="bar"><span></span></div>
</div>
</body>
</html>
`;

function starting(request) {
  const headers = { "retry-after": String(STARTING_RETRY_SECONDS), "cache-control": "no-store" };
  const wantsPage = (request.headers.get("accept") || "").includes("text/html");
  if (wantsPage) {
    return new Response(STARTING_PAGE, { status: 503, headers: { ...headers, "content-type": "text/html; charset=utf-8" } });
  }
  return new Response(JSON.stringify({ status: "starting", retry_after: STARTING_RETRY_SECONDS }),
                      { status: 503, headers: { ...headers, "content-type": "application/json" } });
}

// A container on its way down still counts as healthy, and @cloudflare/containers answers for it
// with a plain 500 of its own instead of throwing. The app's own 500s are JSON and go through.
async function isRuntimeError(answer) {
  if (answer.status !== 500 || (answer.headers.get("content-type") || "").includes("json")) return false;
  return (await answer.clone().text()).startsWith("Error proxying request to container");
}

// The app limits sign-in tries per client address, and it only ever sees this Worker. So the
// Worker writes the address into a header of its own, over anything the client sent there.
//
// On workers.dev the client is cf-connecting-ip, which Cloudflare sets. Through coconutlabs.org
// that is Vercel, and the visitor's address is in a header anyone could send to workers.dev
// directly. It counts only with the key the site and this Worker share.
export const CLIENT_IP_HEADER = "x-ironwright-client-ip";
export const SITE_KEY_HEADER = "x-ironwright-site-key";

async function sameKey(sent, want) {
  if (!sent || !want) return false;
  const hash = async (s) => new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(s)));
  const [a, b] = await Promise.all([hash(sent), hash(want)]);
  return a.reduce((diff, byte, i) => diff | (byte ^ b[i]), 0) === 0;
}

async function withClient(request, siteKey) {
  const headers = new Headers(request.headers);
  const fromSite = await sameKey(headers.get(SITE_KEY_HEADER), siteKey);
  const client = (fromSite && headers.get("x-vercel-forwarded-for")) || headers.get("cf-connecting-ip");
  headers.delete(SITE_KEY_HEADER);
  headers.delete(CLIENT_IP_HEADER);
  if (client) headers.set(CLIENT_IP_HEADER, client);
  return new Request(request, { headers });
}

// stub is the one container instance: getState(), wake(), fetch(request).
export async function handle(request, stub, ctx, siteKey) {
  let state = "stopped";
  try { state = (await stub.getState()).status; } catch { /* treat as asleep */ }
  if (state !== "healthy") {
    // Wake it in the background and answer now, so nobody stares at a hung request.
    ctx.waitUntil(Promise.resolve().then(() => stub.wake()).catch(() => {}));
    return secured(starting(request));
  }
  try {
    const answer = await stub.fetch(await withClient(request, siteKey));
    return secured((await isRuntimeError(answer)) ? starting(request) : answer);
  } catch {
    return secured(starting(request));
  }
}
