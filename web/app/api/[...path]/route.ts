import type { NextRequest } from "next/server";
import { apiBase } from "@/lib/api";

// The browser stays on this origin; this route forwards /api/* to the Python
// planning API. Reading FPL_API_URL at request time (not build time) means the
// deployed URL lives in one place: the Worker's vars (wrangler.jsonc), or the
// shell locally.
//
// Plans and the model check are GET only. Account routes (auth/*, account/*)
// also accept POST, PUT and DELETE, and are the only ones that see cookies.
// Nothing else is forwarded, so /api/refresh stays scheduler-only.
//
// For account routes the proxy adds two headers the API trusts only together:
// X-Proxy-Secret (FPL_PROXY_SECRET, a Worker secret) proves the request came
// through here, and X-Client-IP carries the visitor's IP for rate limits.
// Origin, Referer and X-CSRF-Token pass through untouched so the API can
// check them; Set-Cookie comes back so sessions live on this origin.

const ACCOUNT = /^(auth|account)(\/|$)/;
const MAX_BODY = 16 * 1024;
const PASS_THROUGH = ["origin", "referer", "x-csrf-token", "content-type", "user-agent"];

type Ctx = { params: Promise<{ path: string[] }> };

async function forward(req: NextRequest, { params }: Ctx): Promise<Response> {
  const { path } = await params;
  // No dot segments: fetch would resolve them, so "auth/../x" could reach
  // another endpoint carrying the proxy secret and cookies.
  if (path.some((s) => s === "" || s === "." || s === ".." || s.includes("/") || s.includes("\\"))) {
    return Response.json({ detail: "Not found" }, { status: 404 });
  }
  const joined = path.join("/");
  const account = ACCOUNT.test(joined);
  if (req.method !== "GET" && !account) {
    return Response.json({ detail: "Not found" }, { status: 404 });
  }

  const headers = new Headers({ accept: "application/json" });
  let body: string | undefined;
  if (account) {
    for (const h of PASS_THROUGH) {
      const v = req.headers.get(h);
      if (v) headers.set(h, v);
    }
    const cookie = req.headers.get("cookie");
    if (cookie) headers.set("cookie", cookie);
    const secret = process.env.FPL_PROXY_SECRET;
    if (secret) headers.set("x-proxy-secret", secret);
    const ip = req.headers.get("cf-connecting-ip") ?? req.headers.get("x-forwarded-for")?.split(",")[0]?.trim();
    if (ip) headers.set("x-client-ip", ip);
    if (req.method !== "GET") {
      body = await req.text();
      if (body.length > MAX_BODY) return Response.json({ detail: "Request too large." }, { status: 413 });
    }
  }

  const target = `${apiBase()}/api/${path.map(encodeURIComponent).join("/")}${req.nextUrl.search}`;
  let upstream: Response;
  try {
    upstream = await fetch(target, { method: req.method, headers, body, signal: req.signal, cache: "no-store", redirect: "manual" });
  } catch {
    return Response.json({ detail: "Can't reach the planner right now. Try again in a minute." }, { status: 502 });
  }
  const out = new Headers({ "content-type": upstream.headers.get("content-type") ?? "application/json" });
  for (const h of ["retry-after", "cache-control"]) {
    const v = upstream.headers.get(h);
    if (v) out.set(h, v);
  }
  if (account) {
    for (const c of upstream.headers.getSetCookie()) out.append("set-cookie", c);
    out.set("cache-control", "no-store");
  }
  return new Response(upstream.body, { status: upstream.status, headers: out });
}

export const GET = forward;
export const POST = forward;
export const PUT = forward;
export const DELETE = forward;
