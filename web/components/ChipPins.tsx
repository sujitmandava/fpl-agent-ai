"use client";

import { Pin } from "lucide-react";
import type { Plan } from "@/lib/types";
import { fixed } from "@/lib/format";
import styles from "./ChipPins.module.css";

/** Commit each available chip to a week, or leave it to the planner. Shows what a pin costs. */
export default function ChipPins({ plan, pins, onChange }: {
  plan: Plan;
  pins: Record<string, number>;
  onChange: (pins: Record<string, number>) => void;
}) {
  const first = plan.gameweek.planning;
  const seen = new Set<string>();
  const chips = plan.chips.filter((c) => c.status === "available" && c.window && !seen.has(c.name) && seen.add(c.name));
  const ignored = plan.chip_pins?.ignored ?? [];
  if (!chips.length && !ignored.length) return null;

  const set = (name: string, gw: number | null) => {
    const next = { ...pins };
    if (gw === null) delete next[name];
    else next[name] = gw;
    onChange(next);
  };

  return (
    <div className={styles.wrap}>
      <h3 className={styles.head}>Commit a chip to a week</h3>
      <p className={styles.caption}>
        Pinned chips stay in their week when the plan is redone; the others are planned around them.
      </p>
      {chips.length > 0 && (
        <ul className={styles.rows}>
          {chips.map((c) => {
            const [lo, hi] = c.window as [number, number];
            const weeks = Array.from({ length: hi - Math.max(lo, first) + 1 }, (_, i) => Math.max(lo, first) + i);
            const pick = plan.chip_plan.find((p) => p.name === c.name);
            const cost = plan.chip_pins?.costs.find((x) => x.name === c.name);
            const pinned = pins[c.name] ?? null;
            const selectId = `pin-${c.name}`;
            return (
              <li key={c.name} className={styles.row}>
                <label htmlFor={selectId} className={styles.what}>
                  {pinned !== null && <Pin size={14} aria-hidden className={styles.pin} />}
                  {c.label}
                </label>
                <select
                  id={selectId}
                  className={styles.select}
                  value={pinned ?? ""}
                  onChange={(e) => set(c.name, e.target.value === "" ? null : Number(e.target.value))}
                >
                  <option value="">Planner decides</option>
                  {weeks.map((g) => <option key={g} value={g}>Pin to GW{g}</option>)}
                  {pinned !== null && !weeks.includes(pinned) && <option value={pinned}>GW{pinned} (not used)</option>}
                </select>
                <span className={styles.proof}>{describe(pick, cost, pinned, hi)}</span>
              </li>
            );
          })}
        </ul>
      )}
      {ignored.length > 0 && (
        <ul className={styles.ignored}>
          {ignored.map((p) => (
            <li key={p.name}>
              <span>Pin on {p.label} in GW{p.gw} isn&apos;t used: {p.reason}</span>
              <button type="button" className={styles.clear} onClick={() => set(p.name, null)}>
                Clear<span className="sr-only"> the {p.label} pin</span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function describe(
  pick: Plan["chip_plan"][number] | undefined,
  cost: NonNullable<Plan["chip_pins"]>["costs"][number] | undefined,
  pinned: number | null,
  expires: number,
): string {
  if (pinned !== null && cost) {
    const here = cost.beyond_forecast
      ? `Pinned to GW${pinned}, past the forecast (about ${fixed(cost.pinned_gain)} EP in an average week).`
      : `Pinned to GW${pinned}: ${fixed(cost.pinned_gain)} EP.`;
    if (!cost.cost) return `${here} That's the planner's pick too.`;
    const best = cost.best_gw === null ? "holding it for later" : `GW${cost.best_gw} (${fixed(cost.best_gain)} EP)`;
    return `${here} Left free it would go to ${best}; the pin costs ${fixed(cost.cost)} EP across your chips.`;
  }
  if (pinned !== null) return `Pinned to GW${pinned}.`;
  if (!pick) return `Use it by GW${expires}.`;
  if (pick.gw === null) return `Planner holds it past the forecast; use it by GW${expires}.`;
  return `Planner's pick: GW${pick.gw}, ${fixed(pick.gain)} EP.`;
}
