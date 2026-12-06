"""Assemble a human-readable recommendation from optimizer output."""

from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd

from fpl_agent.optimizer.milp import OptimizationResult

POSITION_MAP = {1: "GK", 2: "DEF", 3: "MID", 4: "FWD"}
# A buy is a "close call" when another player at the same position is within
# this many horizon xPts (or 5% of the buy's total, whichever is larger).
CLOSE_MARGIN = 1.0
CLOSE_MAX_EXTRA_COST = 10       # without a known bank, alternatives may cost up to £1.0m more
CAPTAIN_CLOSE = 0.3             # next-GW xPts gap for a close captaincy call
CAPTAIN_SHORTLIST = 4           # captain options shown (more if more are close)


@dataclass
class Transfer:
    """A single sell/buy pair."""
    sell_id: int
    sell_name: str
    sell_price: float
    buy_id: int
    buy_name: str
    buy_price: float
    position: str = ""
    ep_gain_next: float = 0.0
    ep_gain_horizon: float = 0.0
    # Near-equal options: [{"id", "name", "price", "xpts", "delta", "returns"}],
    # delta = their horizon xPts − the buy's; returns = "9/11" (matches with a
    # return / matches played). Empty when the pick is clear.
    alternatives: list[dict] = field(default_factory=list)


@dataclass
class CaptainCall:
    """The armband decision for the next gameweek.

    The captain is the starter with the most xPts. When others are within
    ``CAPTAIN_CLOSE`` of him the gap is noise, so the tie is broken instead:

    * against a rival you trail, avoid their likely captain (``differential``);
    * against a rival you lead, match their likely captain (``cover``);
    * otherwise take the likeliest to return (``p_return``).

    A walk-forward test (GW4–11, 2026/27) found chance of return, form and
    influence add nothing to xPts for captaincy on average, so they only
    settle ties; they never override a clear xPts gap.
    """
    captain_id: int
    vice_captain_id: int
    rule: str                           # "xpts" | "p_return" | "differential" | "cover"
    close: bool                         # another starter within CAPTAIN_CLOSE xPts
    reason: str
    # [{"id", "xpts", "delta" (vs the top xPts), "p_return", "returns"}], by xPts
    options: list[dict] = field(default_factory=list)
    rival_name: str | None = None
    rival_captain: int | None = None    # their likeliest captain next GW (best in their XI)
    chasing: bool | None = None         # True if you trail the rival, None without one


@dataclass
class Recommendation:
    """Full recommendation payload."""
    transfers: list[Transfer]
    starting_xi: list[int]
    bench: list[int]
    bench_order: list[int]              # [bench GK, outfield sub 1, 2, 3]
    captain_id: int
    vice_captain_id: int
    expected_points_delta: float        # next GW, vs. current squad, after hits
    transfer_cost: int
    rationale: str
    details: pd.DataFrame = field(default_factory=pd.DataFrame)
    next_gw: int | None = None
    next_gw_points: float = 0.0
    horizon_points: float = 0.0
    horizon_delta: float | None = None  # vs. current squad over the horizon, after hits
    captain_call: CaptainCall | None = None


def build_recommendation(
    opt_result: OptimizationResult,
    players: pd.DataFrame,
    forecast: pd.DataFrame,
    current_squad: list[int],
    selling_prices: dict[int, int],
    baseline: OptimizationResult | None = None,
    fixtures: pd.DataFrame | None = None,
    teams: pd.DataFrame | None = None,
    bank: int | None = None,
    rival_name: str | None = None,
    rival_captain: int | None = None,
    chasing: bool | None = None,
) -> Recommendation:
    """Transform raw optimizer output into a structured recommendation.

    Parameters
    ----------
    opt_result : OptimizationResult
        The plan to recommend.
    baseline : OptimizationResult, optional
        The current squad optimised with zero transfers; used for the
        expected-points delta. Without it the delta is reported as 0.
    fixtures, teams : DataFrame, optional
        Used to list upcoming opponents in the rationale.
    bank : int, optional
        Bank before transfers (×10). Close-call alternatives are limited to
        what the money left after the plan's transfers could buy.
    rival_name, rival_captain, chasing : optional
        The mini-league rival, the player they'll likely captain next
        gameweek, and whether you trail them. Used to break close captaincy
        calls (see ``CaptainCall``).
    """
    pid_to_name = dict(zip(players["id"], players["web_name"]))
    pid_to_pos = dict(zip(players["id"], players["element_type"]))
    pid_to_cost = dict(zip(players["id"], players["now_cost"]))
    pid_to_team = dict(zip(players["id"], players["team_id"]))
    pid_to_ep = dict(zip(forecast["player_id"], forecast["total_expected_points"]))
    next_col = "expected_points_next" if "expected_points_next" in forecast.columns else "total_expected_points"
    pid_to_next = dict(zip(forecast["player_id"], forecast[next_col]))
    pid_to_ret = return_labels(forecast)

    transfers = _pair_transfers_by_position(
        opt_result.transfers_out, opt_result.transfers_in,
        pid_to_name, pid_to_pos, pid_to_cost, pid_to_ep, pid_to_next, selling_prices,
    )
    if bank is not None:
        left = bank + sum(selling_prices.get(p, pid_to_cost.get(p, 0)) for p in opt_result.transfers_out) \
            - sum(pid_to_cost.get(p, 0) for p in opt_result.transfers_in)
        extra = max(int(left), 0)
    else:
        extra = CLOSE_MAX_EXTRA_COST
    for t in transfers:
        if t.buy_id:
            t.alternatives = close_alternatives(t.buy_id, set(opt_result.selected_ids),
                                                pid_to_name, pid_to_pos, pid_to_cost, pid_to_ep,
                                                max_extra_cost=extra)
            for a in t.alternatives:
                a["returns"] = pid_to_ret.get(a["id"], "")

    # -- Lineup ---------------------------------------------------------------
    squad = opt_result.selected_ids
    starting_xi = opt_result.starting_xi or best_xi(squad, pid_to_pos, pid_to_next)
    starting_xi = sorted(starting_xi, key=lambda p: (pid_to_pos.get(p, 0), -pid_to_next.get(p, 0)))
    bench = [p for p in squad if p not in set(starting_xi)]
    bench_gk = [p for p in bench if pid_to_pos.get(p) == 1]
    bench_out = sorted((p for p in bench if pid_to_pos.get(p) != 1),
                       key=lambda p: pid_to_next.get(p, 0), reverse=True)
    bench_order = bench_gk + bench_out

    pret_col = "p_return_next" if "p_return_next" in forecast.columns else None
    pid_to_pret = dict(zip(forecast["player_id"], forecast[pret_col])) if pret_col else {}
    call = captain_call(starting_xi, pid_to_name, pid_to_next, pid_to_pret, forecast,
                        rival_name=rival_name, rival_captain=rival_captain, chasing=chasing)
    captain_id, vice_captain_id = call.captain_id, call.vice_captain_id
    if opt_result.captain_id is not None and captain_id != opt_result.captain_id:
        _move_armband(opt_result, captain_id, vice_captain_id, pid_to_next)

    # -- Deltas ---------------------------------------------------------------
    if baseline is not None:
        delta = opt_result.next_gw_points - baseline.next_gw_points - opt_result.transfer_cost
        # A Free Hit plan covers one GW; comparing it with a multi-GW baseline is meaningless.
        same_span = opt_result.gameweeks == baseline.gameweeks
        horizon_delta = round(
            opt_result.horizon_points - baseline.horizon_points - opt_result.transfer_cost, 2
        ) if same_span else None
    else:
        delta, horizon_delta = 0.0, None

    next_gw = opt_result.gameweeks[0] if opt_result.gameweeks else None
    upcoming = _upcoming_opponents(fixtures, teams, opt_result.gameweeks[:3]) if fixtures is not None else {}

    rationale = _generate_rationale(
        transfers=transfers,
        captain_id=captain_id,
        vice_captain_id=vice_captain_id,
        call=call,
        pid_to_name=pid_to_name,
        pid_to_next=pid_to_next,
        pid_to_team=pid_to_team,
        pid_to_ret=pid_to_ret,
        upcoming=upcoming,
        opt_result=opt_result,
        delta=delta,
        horizon_delta=horizon_delta,
        next_gw=next_gw,
    )

    return Recommendation(
        transfers=transfers,
        starting_xi=starting_xi,
        bench=bench,
        bench_order=bench_order,
        captain_id=captain_id,
        vice_captain_id=vice_captain_id,
        expected_points_delta=round(delta, 2),
        transfer_cost=opt_result.transfer_cost,
        rationale=rationale,
        details=opt_result.details,
        next_gw=next_gw,
        next_gw_points=opt_result.next_gw_points,
        horizon_points=opt_result.horizon_points,
        horizon_delta=horizon_delta,
        captain_call=call,
    )


# -- Captaincy ----------------------------------------------------------------

def captain_call(
    xi: list[int], pid_to_name: dict, pid_to_next: dict, pid_to_pret: dict,
    forecast: pd.DataFrame | None = None, *, rival_name: str | None = None,
    rival_captain: int | None = None, chasing: bool | None = None,
) -> CaptainCall:
    """Pick the captain and vice from *xi* and explain the call (see ``CaptainCall``)."""
    xp = lambda p: float(pid_to_next.get(p, 0.0) or 0.0)  # noqa: E731
    pr = lambda p: float(pid_to_pret.get(p, 0.0) or 0.0)  # noqa: E731
    name = lambda p: pid_to_name.get(p, str(p))  # noqa: E731
    ranked = sorted(xi, key=lambda p: (-xp(p), -pr(p)))
    top = ranked[0]
    close = [p for p in ranked if xp(top) - xp(p) < CAPTAIN_CLOSE]
    rival = rival_name or "your rival"

    pick, rule = top, "xpts"
    if len(close) > 1:
        if chasing is not None and rival_captain in close:
            if chasing:
                pool, rule = [p for p in close if p != rival_captain], "differential"
                pick = max(pool, key=lambda p: (pr(p), xp(p)))
            else:
                pick, rule = rival_captain, "cover"
        else:
            pick, rule = max(close, key=lambda p: (pr(p), xp(p))), "p_return"
    vice = next(p for p in ranked if p != pick) if len(ranked) > 1 else pick

    if rule == "xpts":
        runner = ranked[1] if len(ranked) > 1 else top
        reason = (f"Clear pick: {xp(top) - xp(runner):.1f} xPts ahead of {name(runner)}. "
                  f"Under {CAPTAIN_CLOSE:.1f} apart would count as a close call.")
    elif rule == "p_return":
        others = [p for p in close if p != pick]
        if pick == top:
            reason = (f"Close call with {_names(others, name)}. "
                      f"{name(pick)} has the most xPts and the best chance of returning ({pr(pick):.0%}).")
        else:
            reason = (f"Close call: {name(pick)} is {xp(top) - xp(pick):.1f} xPts behind {name(top)} "
                      f"but likelier to return ({pr(pick):.0%} vs {pr(top):.0%}).")
    elif rule == "differential":
        reason = (f"Close call: {rival} will likely captain {name(rival_captain)}. "
                  + (f"{name(pick)} has the most xPts and is the differential while you chase."
                     if pick == top else f"{name(pick)} is the differential while you chase."))
    else:
        reason = (f"Close call: {rival} will likely captain {name(pick)}. "
                  "Matching their captain protects your lead.")

    labels = {}
    if forecast is not None and "returns" in forecast.columns:
        labels = {int(r.player_id): f"{int(r.returns)}/{int(r.apps)}"
                  for r in forecast.itertuples(index=False) if getattr(r, "apps", 0)}
    shown = ranked[:max(CAPTAIN_SHORTLIST, len(close))]
    options = [{"id": int(p), "xpts": round(xp(p), 2), "delta": round(xp(p) - xp(top), 2),
                "p_return": round(pr(p), 3) if p in pid_to_pret else None,
                "returns": labels.get(int(p))} for p in shown]
    return CaptainCall(captain_id=int(pick), vice_captain_id=int(vice), rule=rule,
                       close=len(close) > 1, reason=reason, options=options,
                       rival_name=rival_name, rival_captain=rival_captain, chasing=chasing)


def _names(ids: list[int], name) -> str:
    parts = [name(p) for p in ids]
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def _move_armband(res: OptimizationResult, captain: int, vice: int, pid_to_next: dict) -> None:
    """Give the first gameweek's armband to *captain* and update the totals that count it."""
    first = res.gameweeks[0] if res.gameweeks else None
    old = res.captain_id
    diff = float(pid_to_next.get(captain, 0.0)) - float(pid_to_next.get(old, 0.0))
    res.captain_id, res.vice_captain_id = captain, vice
    res.next_gw_points = round(res.next_gw_points + diff, 2)
    res.horizon_points = round(res.horizon_points + diff, 2)
    if first is not None:
        res.captains[first] = captain
        res.captain_points[first] = round(float(pid_to_next.get(captain, 0.0)), 2)


# -- Helpers ------------------------------------------------------------------

def return_labels(forecast: pd.DataFrame) -> dict[int, str]:
    """player_id → "returned 9/11, streak 6" (empty when no appearances)."""
    if "returns" not in forecast.columns:
        return {}
    out = {}
    for r in forecast.itertuples(index=False):
        if not getattr(r, "apps", 0):
            continue
        label = f"returned {r.returns}/{r.apps}"
        if getattr(r, "return_streak", 0) >= 3:
            label += f", {r.return_streak} in a row"
        elif getattr(r, "blanks_last4", 0) >= 2:
            label += f", {r.blanks_last4} blanks in last 4"
        out[int(r.player_id)] = label
    return out


def close_alternatives(
    buy_id: int, squad: set[int], pid_to_name: dict, pid_to_pos: dict,
    pid_to_cost: dict, pid_to_ep: dict, limit: int = 3, max_extra_cost: int = CLOSE_MAX_EXTRA_COST,
) -> list[dict]:
    """Affordable players at the buy's position whose horizon xPts are within the close margin.

    *max_extra_cost* (×10) is how much more than the buy they may cost.
    Ignores the 3-per-club rule, so an alternative may need other changes.
    """
    buy_ep, pos = pid_to_ep.get(buy_id, 0.0), pid_to_pos.get(buy_id)
    margin = max(CLOSE_MARGIN, 0.05 * buy_ep)
    max_cost = pid_to_cost.get(buy_id, 0) + max_extra_cost
    alts = [
        {"id": int(pid), "name": pid_to_name.get(pid, str(pid)), "price": pid_to_cost.get(pid, 0) / 10,
         "xpts": round(ep, 2), "delta": round(ep - buy_ep, 2)}
        for pid, ep in pid_to_ep.items()
        if pid != buy_id and pid not in squad and pid_to_pos.get(pid) == pos
        and abs(ep - buy_ep) <= margin and pid_to_cost.get(pid, 0) <= max_cost
    ]
    return sorted(alts, key=lambda a: -a["xpts"])[:limit]


def best_xi(squad: list[int], pid_to_pos: dict, pid_to_next: dict) -> list[int]:
    """Best valid XI by xPts (1 GK, at least 3 DEF / 2 MID / 1 FWD).

    Used when the optimizer gave no lineup, and for rivals' held squads.
    """
    by_pos: dict[int, list[int]] = {}
    for p in sorted(squad, key=lambda p: pid_to_next.get(p, 0), reverse=True):
        by_pos.setdefault(pid_to_pos.get(p, 0), []).append(p)
    xi = by_pos.get(1, [])[:1] + by_pos.get(2, [])[:3] + by_pos.get(3, [])[:2] + by_pos.get(4, [])[:1]
    rest = sorted((p for p in squad if p not in xi and pid_to_pos.get(p) != 1),
                  key=lambda p: pid_to_next.get(p, 0), reverse=True)
    for p in rest:
        if len(xi) == 11:
            break
        pos = pid_to_pos.get(p)
        cap = {2: 5, 3: 5, 4: 3}[pos]
        if sum(1 for q in xi if pid_to_pos.get(q) == pos) < cap:
            xi.append(p)
    return xi


def _pair_transfers_by_position(
    transfers_out: list[int],
    transfers_in: list[int],
    pid_to_name: dict[int, str],
    pid_to_pos: dict[int, int],
    pid_to_cost: dict[int, int],
    pid_to_ep: dict[int, float],
    pid_to_next: dict[int, float],
    selling_prices: dict[int, int],
) -> list[Transfer]:
    """Pair each sell with a buy of the **same position** (DEF→DEF, etc.)."""
    sells_by_pos: dict[int, list[int]] = {}
    for pid in transfers_out:
        sells_by_pos.setdefault(pid_to_pos.get(pid, 0), []).append(pid)
    buys_by_pos: dict[int, list[int]] = {}
    for pid in transfers_in:
        buys_by_pos.setdefault(pid_to_pos.get(pid, 0), []).append(pid)

    for pos in sells_by_pos:
        sells_by_pos[pos].sort(key=lambda p: pid_to_ep.get(p, 0))
    for pos in buys_by_pos:
        buys_by_pos[pos].sort(key=lambda p: pid_to_ep.get(p, 0), reverse=True)

    transfers: list[Transfer] = []
    for pos in sorted(set(sells_by_pos) | set(buys_by_pos)):
        sells = sells_by_pos.get(pos, [])
        buys = buys_by_pos.get(pos, [])
        label = POSITION_MAP.get(pos, "?")
        for i in range(max(len(sells), len(buys))):
            s = sells[i] if i < len(sells) else 0
            b = buys[i] if i < len(buys) else 0
            transfers.append(Transfer(
                sell_id=s,
                sell_name=pid_to_name.get(s, "(none)") if s else "(none)",
                sell_price=selling_prices.get(s, pid_to_cost.get(s, 0)) / 10 if s else 0.0,
                buy_id=b,
                buy_name=pid_to_name.get(b, "(none)") if b else "(none)",
                buy_price=pid_to_cost.get(b, 0) / 10 if b else 0.0,
                position=label,
                ep_gain_next=round(pid_to_next.get(b, 0) - pid_to_next.get(s, 0), 2),
                ep_gain_horizon=round(pid_to_ep.get(b, 0) - pid_to_ep.get(s, 0), 2),
            ))
    return transfers


def _upcoming_opponents(
    fixtures: pd.DataFrame, teams: pd.DataFrame | None, gws: list[int],
) -> dict[int, list[str]]:
    """team_id → ['ARS (H) 4', ...] for the given gameweeks; blanks shown as '—'."""
    short = dict(zip(teams["id"], teams["short_name"])) if teams is not None else {}
    out: dict[int, list[str]] = {}
    fx = fixtures[fixtures["event"].isin(gws)].sort_values(["event", "kickoff_time"]) \
        if "kickoff_time" in fixtures.columns else fixtures[fixtures["event"].isin(gws)]
    team_ids = set(fixtures["team_h"]) | set(fixtures["team_a"])
    for tid in team_ids:
        labels = []
        for gw in gws:
            gw_fx = fx[fx["event"] == gw]
            items = []
            for f in gw_fx.itertuples(index=False):
                if f.team_h == tid:
                    items.append(f"{short.get(f.team_a, f.team_a)} (H) {f.team_h_difficulty}")
                elif f.team_a == tid:
                    items.append(f"{short.get(f.team_h, f.team_h)} (A) {f.team_a_difficulty}")
            labels.append(" + ".join(items) if items else "—")
        out[int(tid)] = labels
    return out


def _generate_rationale(
    *,
    transfers: list[Transfer],
    captain_id: int,
    vice_captain_id: int,
    call: CaptainCall | None = None,
    pid_to_name: dict[int, str],
    pid_to_next: dict[int, float],
    pid_to_team: dict[int, int],
    upcoming: dict[int, list[str]],
    pid_to_ret: dict[int, str] | None = None,
    opt_result: OptimizationResult,
    delta: float,
    horizon_delta: float | None,
    next_gw: int | None,
) -> str:
    """Explain the recommendation using the numbers behind it."""
    gw_label = f"GW{next_gw}" if next_gw else "next GW"
    fx = lambda pid: ", ".join(upcoming.get(pid_to_team.get(pid, -1), [])) or "n/a"  # noqa: E731
    pid_to_ret = pid_to_ret or {}
    ret = lambda pid: f"; {pid_to_ret[pid]}" if pid in pid_to_ret else ""  # noqa: E731

    lines: list[str] = []
    if transfers:
        lines.append("Transfers (xPts gain next GW / over horizon; next fixtures with FPL FDR):")
        for t in transfers:
            lines.append(
                f"  [{t.position}] {t.sell_name} → {t.buy_name}: "
                f"{t.ep_gain_next:+.1f} / {t.ep_gain_horizon:+.1f}  "
                f"({fx(t.buy_id) if t.buy_id else ''}{ret(t.buy_id)})"
            )
            for a in t.alternatives:
                cost = a["price"] - t.buy_price
                lines.append(f"      close call: {a['name']} {a['delta']:+.1f} xPts, "
                             f"{'+' if cost >= 0 else '-'}£{abs(cost):.1f}m"
                             + (f" ({a['returns']})" if a.get("returns") else ""))
        if opt_result.transfer_cost:
            lines.append(f"  Hits: -{opt_result.transfer_cost} pts")
    else:
        lines.append("No transfer clears the bar this week. Bank the free transfer.")

    lines.append("")
    lines.append(
        f"Captain: {pid_to_name.get(captain_id, captain_id)} "
        f"({pid_to_next.get(captain_id, 0):.1f} EP in {gw_label}; {fx(captain_id)})"
    )
    lines.append(
        f"Vice:    {pid_to_name.get(vice_captain_id, vice_captain_id)} "
        f"({pid_to_next.get(vice_captain_id, 0):.1f} EP)"
    )
    if call is not None:
        lines.append(f"  {call.reason}")
        for o in call.options:
            mark = "C" if o["id"] == captain_id else "V" if o["id"] == vice_captain_id else " "
            ret = f"{o['p_return']:.0%}" if o["p_return"] is not None else "n/a"
            them = f"  ({call.rival_name or 'rival'}'s likely captain)" if o["id"] == call.rival_captain else ""
            lines.append(f"    {mark} {pid_to_name.get(o['id'], o['id']):<14} {o['xpts']:4.1f} xPts "
                         f"{o['delta']:+.1f}  return {ret}  {fx(o['id'])}{them}")
    lines.append("")
    lines.append(f"Projected {gw_label} (XI + captain): {opt_result.next_gw_points:.1f}")
    lines.append(f"Change vs. no transfers, {gw_label}: {delta:+.1f} (after hits)")
    if horizon_delta is not None:
        n = len(opt_result.gameweeks)
        lines.append(f"Change vs. no transfers, next {n} GWs: {horizon_delta:+.1f} (after hits)")
    lines.append("")
    lines.append(
        "xPts model: minutes, share of team chances, a little finishing form, defensive "
        "contributions, saves, bonus and opponent-adjusted team strength. "
        "Check team news before the deadline."
    )
    return "\n".join(lines)
