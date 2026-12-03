"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useAccount } from "@/components/AccountProvider";
import { getTeamSettings, saveTeamSettings, signedInHint, unlinkTeam } from "./account";

// Per-team settings. Signed out, they live in this browser (localStorage).
// Signed in with the team linked, they load from and save to the account, so
// they follow you between devices; a copy stays in this browser either way.
// The API checks the same shape (fpl_agent/accounts/models.py: TeamSettings).
export interface TeamSettings {
  horizon: number;
  chip: "none" | "wildcard" | "freehit";
  freeTransfers: number | null; // one-off override; null = from public data
  bank: number | null;          // £m; null = from public data
  ftValue: number;
  benchWeight: number;
  consistency: number;
  chase: number;
  locked: number[];
  banned: number[];
  league: number | null;
  rival: number | null;
  /** Chips committed to a gameweek: { bboost: 24 }. The plan keeps them there. */
  chipPins: Record<string, number>;
}

export const DEFAULT_SETTINGS: TeamSettings = {
  horizon: 6,
  chip: "none",
  freeTransfers: null,
  bank: null,
  ftValue: 1,
  benchWeight: 0.1,
  consistency: 0.5,
  chase: 0,
  locked: [],
  banned: [],
  league: null,
  rival: null,
  chipPins: {},
};

const key = (teamId: number) => `fpl-agent:team:${teamId}`;

function read(teamId: number): TeamSettings {
  try {
    const raw = window.localStorage.getItem(key(teamId));
    return raw ? { ...DEFAULT_SETTINGS, ...JSON.parse(raw) } : DEFAULT_SETTINGS;
  } catch {
    return DEFAULT_SETTINGS;
  }
}

function write(teamId: number, s: TeamSettings) {
  try {
    window.localStorage.setItem(key(teamId), JSON.stringify(s));
  } catch {
    /* private mode or storage blocked: keep it for this visit only */
  }
}

/** "saving" and "saved" refer to the account copy; "error" means the last save failed. */
export type SyncState = "idle" | "saving" | "saved" | "error";

export interface SettingsAccount {
  /** Whether accounts exist and who's signed in (see AccountProvider). */
  status: ReturnType<typeof useAccount>["status"];
  /** This team's settings are saved to the signed-in account. */
  linked: boolean;
  sync: SyncState;
  /** Save this team's settings to the account and keep them in step. */
  link: () => Promise<void>;
  /** Stop saving this team to the account (this browser keeps its copy). */
  unlink: () => Promise<void>;
}

/** Settings for one team: from the account when signed in and linked, else this browser. */
export function useTeamSettings(teamId: number) {
  const { status } = useAccount();
  const [settings, setSettings] = useState<TeamSettings>(DEFAULT_SETTINGS);
  const [ready, setReady] = useState(false);
  const [linked, setLinked] = useState(false);
  const [sync, setSync] = useState<SyncState>("idle");
  const loaded = useRef<string | null>(null);   // "<team>:local" or "<team>:account"
  const dirty = useRef(false);

  useEffect(() => {
    // Signed out, accounts off, or (probably) signed out while the session
    // loads: this browser's settings, straight away, exactly as before accounts.
    const local = status === "off" || status === "anon" || (status === "loading" && !signedInHint());
    if (status === "loading" && !local) return;   // signed in last time: wait for the account
    const source = `${teamId}:${local ? "local" : "account"}`;
    if (loaded.current === source) return;
    loaded.current = source;
    dirty.current = false;
    setSync("idle");

    if (local) {
      setSettings(read(teamId));
      setLinked(false);
      setReady(true);
      return;
    }
    let cancelled = false;
    setReady(false);
    getTeamSettings(teamId)
      .then((remote) => {
        if (cancelled) return;
        if (remote) {
          const s = { ...DEFAULT_SETTINGS, ...remote };
          setSettings(s);
          write(teamId, s);
          setLinked(true);
        } else {
          setSettings(read(teamId));
          setLinked(false);
        }
      })
      .catch(() => {
        if (cancelled) return;
        setSettings(read(teamId));
        setLinked(false);
        setSync("error");
      })
      .finally(() => {
        if (!cancelled) setReady(true);
      });
    return () => {
      cancelled = true;
      loaded.current = null;
    };
  }, [teamId, status]);

  const update = useCallback(
    (patch: Partial<TeamSettings>) => {
      dirty.current = true;
      setSettings((prev) => {
        const next = { ...prev, ...patch };
        write(teamId, next);
        return next;
      });
    },
    [teamId],
  );

  // Linked: save changes to the account, batched while sliders move.
  useEffect(() => {
    if (!linked || !dirty.current) return;
    const t = window.setTimeout(() => {
      dirty.current = false;
      setSync("saving");
      saveTeamSettings(teamId, settings).then(() => setSync("saved"), () => setSync("error"));
    }, 500);
    return () => window.clearTimeout(t);
  }, [settings, linked, teamId]);

  const link = useCallback(async () => {
    setSync("saving");
    try {
      await saveTeamSettings(teamId, settings);
      setLinked(true);
      setSync("saved");
    } catch (e) {
      setSync("error");
      throw e;
    }
  }, [teamId, settings]);

  const unlink = useCallback(async () => {
    await unlinkTeam(teamId);
    setLinked(false);
    setSync("idle");
  }, [teamId]);

  const account: SettingsAccount = { status, linked, sync, link, unlink };
  return { settings, update, ready, account };
}

/** Remember the last team opened, so the landing page can offer it again. */
export function rememberTeam(teamId: number, name: string | null) {
  try {
    window.localStorage.setItem("fpl-agent:last-team", JSON.stringify({ id: teamId, name }));
  } catch {
    /* ignore */
  }
}

export function lastTeam(): { id: number; name: string | null } | null {
  try {
    const raw = window.localStorage.getItem("fpl-agent:last-team");
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}
