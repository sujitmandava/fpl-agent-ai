"use client";

import { createContext, useCallback, useContext, useEffect, useMemo, useState } from "react";
import { getSession, type Account } from "@/lib/account";

/** "off": the API has no accounts; "anon": signed out; "in": signed in. */
export type AccountStatus = "loading" | "off" | "anon" | "in";

interface AccountState {
  status: AccountStatus;
  user: Account | null;
  /** Re-read the session (after signing in or out). */
  refresh: () => Promise<void>;
}

const Ctx = createContext<AccountState>({ status: "loading", user: null, refresh: async () => {} });
export const useAccount = () => useContext(Ctx);

export default function AccountProvider({ children }: { children: React.ReactNode }) {
  const [status, setStatus] = useState<AccountStatus>("loading");
  const [user, setUser] = useState<Account | null>(null);

  const refresh = useCallback(async () => {
    try {
      const s = await getSession();
      setUser(s.user);
      setStatus(!s.enabled ? "off" : s.user ? "in" : "anon");
    } catch {
      // Planner unreachable: behave as signed out; plans fail with their own message.
      setUser(null);
      setStatus("anon");
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const value = useMemo(() => ({ status, user, refresh }), [status, user, refresh]);
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}
