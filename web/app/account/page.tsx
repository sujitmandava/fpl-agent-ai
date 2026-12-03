"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useCallback, useEffect, useId, useState } from "react";
import { ArrowRight } from "lucide-react";
import { useAccount } from "@/components/AccountProvider";
import { ApiError } from "@/lib/api";
import {
  changePassword, deleteAccount, listTeams, signIn, signOut, signUp, unlinkTeam, type LinkedTeam,
} from "@/lib/account";
import styles from "./page.module.css";

// Only ever send people back to a team page on this site.
function safeNext(next: string | null): string | null {
  return next && /^\/team\/\d{1,10}(\/(league|squad|players|more))?$/.test(next) ? next : null;
}

const pinCount = (t: LinkedTeam) => Object.keys(t.settings.chipPins ?? {}).length;

const message = (e: unknown) => (e instanceof ApiError ? e.message : "Something went wrong. Try again.");

export default function AccountPage() {
  return (
    <div className={styles.page}>
      <header className={styles.bar}>
        <Link href="/" className={styles.brand}>FPL Agent</Link>
      </header>
      <Suspense fallback={<p className={styles.muted}>Loading…</p>}>
        <Account />
      </Suspense>
    </div>
  );
}

function Account() {
  const { status, user } = useAccount();
  const next = safeNext(useSearchParams().get("next"));

  if (status === "loading") return <p className={styles.muted} aria-live="polite">Checking your session…</p>;
  if (status === "off") {
    return (
      <section className={styles.panel}>
        <h1>Accounts are off</h1>
        <p className={styles.muted}>This planner keeps your settings in this browser only.</p>
        <Link href="/">Back to the planner</Link>
      </section>
    );
  }
  if (status === "anon" || !user) return <SignInForm next={next} />;
  return <SignedIn email={user.email} next={next} />;
}

function SignInForm({ next }: { next: string | null }) {
  const router = useRouter();
  const { refresh } = useAccount();
  const id = useId();
  const [mode, setMode] = useState<"in" | "up">("in");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  return (
    <section className={styles.panel} aria-labelledby={`${id}-title`}>
      <h1 id={`${id}-title`}>{mode === "in" ? "Sign in" : "Create an account"}</h1>
      <p className={styles.muted}>
        Keep each team&apos;s settings, locks, bans and chip pins on every device. Optional: the planner works
        without it.
      </p>

      <div className={styles.segment} role="radiogroup" aria-label="Sign in or create an account">
        {([["in", "Sign in"], ["up", "Create account"]] as const).map(([value, label]) => (
          <label key={value} className={styles.seg}>
            <input type="radio" name={`${id}-mode`} checked={mode === value}
                   onChange={() => { setMode(value); setError(null); }} />
            <span>{label}</span>
          </label>
        ))}
      </div>

      <form
        className={styles.form}
        onSubmit={async (e) => {
          e.preventDefault();
          setBusy(true);
          setError(null);
          try {
            if (mode === "in") await signIn(email, password);
            else await signUp(email, password);
            setPassword("");
            await refresh();
            if (next) router.push(next);
          } catch (err) {
            setError(message(err));
          } finally {
            setBusy(false);
          }
        }}
      >
        <label className={styles.field}>
          <span>Email</span>
          <input type="email" autoComplete="username" required maxLength={254} value={email}
                 aria-invalid={!!error} onChange={(e) => setEmail(e.target.value)} />
        </label>
        <label className={styles.field}>
          <span>Password</span>
          <input type="password" required minLength={mode === "up" ? 10 : undefined} maxLength={128}
                 autoComplete={mode === "in" ? "current-password" : "new-password"} value={password}
                 aria-invalid={!!error} aria-describedby={mode === "up" ? `${id}-pw` : undefined}
                 onChange={(e) => setPassword(e.target.value)} />
          {mode === "up" && (
            <span id={`${id}-pw`} className={styles.help}>
              At least 10 characters. There&apos;s no email reset, so keep it in a password manager.
            </span>
          )}
        </label>
        {error && <p className={styles.error} role="alert">{error}</p>}
        <button type="submit" className={styles.primary} disabled={busy}>
          {busy ? "One moment…" : mode === "in" ? "Sign in" : "Create account"} <ArrowRight size={18} aria-hidden />
        </button>
      </form>
    </section>
  );
}

function SignedIn({ email, next }: { email: string; next: string | null }) {
  const { refresh } = useAccount();
  const [teams, setTeams] = useState<LinkedTeam[] | null>(null);
  const [max, setMax] = useState(10);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => {
    listTeams().then((r) => { setTeams(r.teams); setMax(r.max_teams); }, (e) => setError(message(e)));
  }, []);
  useEffect(load, [load]);

  const out = async (everywhere: boolean) => {
    try {
      await signOut(everywhere);
    } catch (e) {
      setError(message(e));
    }
    await refresh();
  };

  return (
    <>
      <section className={styles.panel} aria-labelledby="acct-title">
        <h1 id="acct-title">Your account</h1>
        <p className={styles.muted}>Signed in as <b className={styles.email}>{email}</b></p>
        {next && <Link href={next} className={styles.primaryLink}>Back to your plan <ArrowRight size={18} aria-hidden /></Link>}
        <div className={styles.actions}>
          <button type="button" className={styles.secondary} onClick={() => out(false)}>Sign out</button>
          <button type="button" className={styles.link} onClick={() => out(true)}>Sign out on every device</button>
        </div>
      </section>

      <section className={styles.panel} aria-labelledby="teams-title">
        <h2 id="teams-title">Saved teams</h2>
        {error && <p className={styles.error} role="alert">{error}</p>}
        {teams === null ? (
          <p className={styles.muted}>Loading…</p>
        ) : teams.length === 0 ? (
          <p className={styles.muted}>
            None yet. Open a team&apos;s plan, then choose Options → Save to my account.
          </p>
        ) : (
          <ul className={styles.teams}>
            {teams.map((t) => (
              <li key={t.team_id}>
                <Link href={`/team/${t.team_id}`} className={styles.teamLink}>Team {t.team_id}</Link>
                <span className={styles.help}>
                  {t.settings.horizon}-GW plan
                  {pinCount(t) ? ` · ${pinCount(t)} chip${pinCount(t) > 1 ? "s" : ""} pinned` : ""}
                </span>
                <button
                  type="button"
                  className={styles.link}
                  onClick={async () => {
                    try {
                      await unlinkTeam(t.team_id);
                      load();
                    } catch (e) {
                      setError(message(e));
                    }
                  }}
                >
                  Remove<span className="sr-only"> team {t.team_id}</span>
                </button>
              </li>
            ))}
          </ul>
        )}
        <p className={styles.help}>Up to {max} teams. Removing one keeps its settings in this browser.</p>
      </section>

      <PasswordForm />
      <DeleteForm />
    </>
  );
}

function PasswordForm() {
  const [current, setCurrent] = useState("");
  const [fresh, setFresh] = useState("");
  const [note, setNote] = useState<{ ok: boolean; text: string } | null>(null);
  const [busy, setBusy] = useState(false);
  return (
    <details className={styles.panel}>
      <summary>Change password</summary>
      <form
        className={styles.form}
        onSubmit={async (e) => {
          e.preventDefault();
          setBusy(true);
          try {
            await changePassword(current, fresh);
            setCurrent("");
            setFresh("");
            setNote({ ok: true, text: "Password changed. Other devices are signed out." });
          } catch (err) {
            setNote({ ok: false, text: message(err) });
          } finally {
            setBusy(false);
          }
        }}
      >
        <label className={styles.field}>
          <span>Current password</span>
          <input type="password" autoComplete="current-password" required maxLength={128} value={current}
                 onChange={(e) => setCurrent(e.target.value)} />
        </label>
        <label className={styles.field}>
          <span>New password</span>
          <input type="password" autoComplete="new-password" required minLength={10} maxLength={128} value={fresh}
                 onChange={(e) => setFresh(e.target.value)} />
        </label>
        {note && <p className={note.ok ? styles.ok : styles.error} role={note.ok ? "status" : "alert"}>{note.text}</p>}
        <button type="submit" className={styles.secondary} disabled={busy}>Change password</button>
      </form>
    </details>
  );
}

function DeleteForm() {
  const { refresh } = useAccount();
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  return (
    <details className={styles.panel}>
      <summary>Delete account</summary>
      <form
        className={styles.form}
        onSubmit={async (e) => {
          e.preventDefault();
          try {
            await deleteAccount(password);
            await refresh();
          } catch (err) {
            setError(message(err));
          }
        }}
      >
        <p className={styles.help}>
          Deletes your account and every team&apos;s saved settings on the server. This browser keeps its own copy.
        </p>
        <label className={styles.field}>
          <span>Password</span>
          <input type="password" autoComplete="current-password" required maxLength={128} value={password}
                 onChange={(e) => setPassword(e.target.value)} />
        </label>
        {error && <p className={styles.error} role="alert">{error}</p>}
        <button type="submit" className={styles.danger}>Delete my account</button>
      </form>
    </details>
  );
}
