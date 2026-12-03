"""Measuring what the model gained you.

Your real account follows the model; two baselines say what would have
happened otherwise:

1. **Shadow team** (`shadow.py`, the main measure): the same squad on the
   day the model took over, run from then on with only your own picks.
   ``account − shadow`` per gameweek, after hits, with a 95% interval for
   the average. The two teams share most players, so the difference is much
   less noisy than any comparison with rivals.
2. **Before and after, against an average**: your points minus an average
   per gameweek, before the model vs since. Two averages: FPL's overall
   average (every manager; the standard public benchmark, and steadier than
   a handful of rivals) and your mini-league's. Free and automatic, but your
   own weeks swing a lot (about ±10 a week here), so even a season of it
   can only spot a large gain. Treat it as context.

This module also holds the scoring rules both use (auto-subs, captaincy).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import pandas as pd

# Fewest players per position in a valid XI (GK exactly 1).
MIN_IN_XI = {1: 1, 2: 3, 3: 2, 4: 1}


@dataclass
class Lineup:
    xi: list[int]
    bench: list[int]          # bench order: GK first, then outfield subs 1–3
    captain: int | None
    vice: int | None


def week_points(history: pd.DataFrame) -> dict[int, dict[int, tuple[int, int]]]:
    """gw → player → (points, minutes), summed over a double."""
    g = history.groupby(["gameweek", "player_id"])[["total_points", "minutes"]].sum()
    out: dict[int, dict[int, tuple[int, int]]] = {}
    for (gw, pid), r in g.iterrows():
        out.setdefault(int(gw), {})[int(pid)] = (int(r.total_points), int(r.minutes))
    return out


def score(lineup: Lineup, pts: dict[int, tuple[int, int]], pos: dict[int, int]) -> int:
    """Points with FPL auto-subs, captain ×2, the vice taking over a captain who didn't play."""
    played = lambda p: pts.get(p, (0, 0))[1] > 0  # noqa: E731
    xi, bench = list(lineup.xi), list(lineup.bench)
    for p in [p for p in lineup.xi if not played(p)]:
        for b in bench:
            if not played(b) or (pos.get(b) == 1) != (pos.get(p) == 1):
                continue
            trial = [b if q == p else q for q in xi]
            if all(sum(1 for q in trial if pos.get(q) == k) >= v for k, v in MIN_IN_XI.items()):
                xi = trial
                bench.remove(b)
                break
    total = sum(pts.get(p, (0, 0))[0] for p in xi)
    cap = next((c for c in (lineup.captain, lineup.vice) if c in xi and played(c)), None)
    return total + (pts.get(cap, (0, 0))[0] if cap is not None else 0)


def lineup_from_picks(picks: dict) -> Lineup:
    """XI, bench order and captaincy from FPL picks."""
    ordered = sorted(picks["picks"], key=lambda p: p["position"])
    ids = [int(p["element"]) for p in ordered]
    cap = next((int(p["element"]) for p in ordered if p["is_captain"]), None)
    vice = next((int(p["element"]) for p in ordered if p["is_vice_captain"]), None)
    return Lineup(xi=ids[:11], bench=ids[11:], captain=cap, vice=vice)


def mean_ci(values: list[float]) -> tuple[float, float, float]:
    """(mean, low, high): 95% interval for the average (normal approximation)."""
    n = len(values)
    if n == 0:
        return float("nan"), float("nan"), float("nan")
    m = sum(values) / n
    if n < 2:
        return m, float("nan"), float("nan")
    sd = math.sqrt(sum((v - m) ** 2 for v in values) / (n - 1))
    h = 1.96 * sd / math.sqrt(n)
    return m, m - h, m + h


def league_before_after(mine: dict[int, int], others: list[dict[int, int]], model_from: int,
                        skip: set[int] | frozenset[int] = frozenset()) -> dict:
    """Your points minus the others' average per gameweek, before the model and since.

    *mine* and each of *others* map gameweek → points after hits. For FPL's
    overall average pass a single dict of gameweek averages. Gameweeks in
    *skip* count on neither side.
    """
    rows = []
    for gw in sorted(mine):
        if gw in skip:
            continue
        theirs = [o[gw] for o in others if gw in o]
        if theirs:
            rows.append((gw, mine[gw] - sum(theirs) / len(theirs)))
    before = [d for g, d in rows if g < model_from]
    since = [d for g, d in rows if g >= model_from]
    b, s = mean_ci(before), mean_ci(since)
    out = {"by_gw": rows, "before": b, "since": s, "n_before": len(before), "n_since": len(since)}
    if len(before) >= 2 and len(since) >= 2:
        sd_b = (b[2] - b[0]) / 1.96 * math.sqrt(len(before))
        sd_s = (s[2] - s[0]) / 1.96 * math.sqrt(len(since))
        diff = s[0] - b[0]
        h = 1.96 * math.sqrt(sd_b ** 2 / len(before) + sd_s ** 2 / len(since))
        out["change"] = (diff, diff - h, diff + h)
    return out
