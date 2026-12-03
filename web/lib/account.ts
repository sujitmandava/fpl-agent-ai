"use client";

import { ApiError } from "./api";
import type { TeamSettings } from "./settings";

// Accounts are optional: when the API has them off, /api/auth/session is a 404
// and the app behaves exactly as before (settings in this browser only).
//
// The session lives in an HttpOnly cookie the page can't read. Changes carry
// the CSRF token from /api/auth/session in a header; it's kept in memory
// only, never in storage or a URL.

export interface Account {
  email: string;
}

export interface SessionInfo {
  enabled: boolean;
  user: Account | null;
}

export interface LinkedTeam {
  team_id: number;
  settings: TeamSettings;
  updated_at: number;
}

let csrf: string | null = null;

// A hint, not a credential: "this browser signed in last time", so a page can
// wait for the account's settings instead of planning with local ones first.
const HINT = "fpl-agent:signed-in";
export function signedInHint(): boolean {
  try {
    return window.localStorage.getItem(HINT) === "1";
  } catch {
    return false;
  }
}
function setHint(on: boolean) {
  try {
    if (on) window.localStorage.setItem(HINT, "1");
    else window.localStorage.removeItem(HINT);
  } catch {
    /* storage blocked */
  }
}

async function call<T>(method: string, path: string, body?: unknown, retried = false): Promise<T> {
  const headers: Record<string, string> = { accept: "application/json" };
  if (method !== "GET") {
    if (!csrf) await getSession();
    if (csrf) headers["x-csrf-token"] = csrf;
  }
  if (body !== undefined) headers["content-type"] = "application/json";
  let res: Response;
  try {
    res = await fetch(`/api/${path}`, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      credentials: "same-origin",
      cache: "no-store",
    });
  } catch {
    throw new ApiError("Can't reach the planner right now. Check your connection and try again.", 0);
  }
  let data: unknown = null;
  try {
    data = await res.json();
  } catch {
    /* not JSON */
  }
  const d = data as { detail?: unknown; csrf?: unknown } | null;
  if (typeof d?.csrf === "string") csrf = d.csrf;
  if (!res.ok) {
    // A stale CSRF token (another tab signed in or out): fetch a fresh one, try once more.
    if (res.status === 403 && method !== "GET" && !retried) {
      csrf = null;
      await getSession();
      return call<T>(method, path, body, true);
    }
    const detail = typeof d?.detail === "string" ? d.detail : `Something went wrong (${res.status}).`;
    if (res.status === 401) setHint(false);
    throw new ApiError(detail, res.status);
  }
  return data as T;
}

export async function getSession(): Promise<SessionInfo> {
  try {
    const s = await call<{ enabled: boolean; user: Account | null; csrf: string }>("GET", "auth/session");
    setHint(!!s.user);
    return { enabled: true, user: s.user };
  } catch (e) {
    if (e instanceof ApiError && e.status === 404) {
      setHint(false);
      return { enabled: false, user: null };
    }
    throw e;
  }
}

export async function signIn(email: string, password: string): Promise<Account> {
  const r = await call<{ user: Account }>("POST", "auth/login", { email, password });
  setHint(true);
  return r.user;
}

export async function signUp(email: string, password: string): Promise<Account> {
  const r = await call<{ user: Account }>("POST", "auth/signup", { email, password });
  setHint(true);
  return r.user;
}

export async function signOut(everywhere = false): Promise<void> {
  setHint(false);
  await call("POST", everywhere ? "auth/logout-all" : "auth/logout");
}

export async function changePassword(currentPassword: string, newPassword: string): Promise<void> {
  await call("POST", "auth/password", { current_password: currentPassword, new_password: newPassword });
}

export async function deleteAccount(password: string): Promise<void> {
  await call("DELETE", "account", { password });
  setHint(false);
}

export async function listTeams(): Promise<{ teams: LinkedTeam[]; max_teams: number }> {
  return call("GET", "account/teams");
}

/** The account's saved settings for a team, or null if it isn't linked. */
export async function getTeamSettings(teamId: number): Promise<TeamSettings | null> {
  try {
    return (await call<{ settings: TeamSettings }>("GET", `account/teams/${teamId}`)).settings;
  } catch (e) {
    if (e instanceof ApiError && e.status === 404) return null;
    throw e;
  }
}

/** Save (and link, if new) a team's settings to the account. */
export async function saveTeamSettings(teamId: number, settings: TeamSettings): Promise<void> {
  await call("PUT", `account/teams/${teamId}`, { settings });
}

export async function unlinkTeam(teamId: number): Promise<void> {
  await call("DELETE", `account/teams/${teamId}`);
}
