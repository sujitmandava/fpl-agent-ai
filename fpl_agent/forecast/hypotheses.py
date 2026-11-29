"""Hypotheses about the model, re-tested every gameweek as data grows.

Each hypothesis is a walk-forward check (only data available at each cutoff is
used) with a bootstrap confidence interval, so a weekly run shows whether the
evidence is building or fading. Results are appended to a JSON log, one entry
per hypothesis per completed gameweek.

H1, "outliers in tight games" (suggested 2026-11-22)
    When a fixture is hard to score in, returns spread to less obvious
    players: lower-xPts attackers beat their predicted chance of a return,
    and high-xPts attackers fall short of theirs. In easy fixtures the stars
    beat theirs instead.

    Measured on MID/FWD player-weeks, split into fixture thirds by how many
    goals the team is expected to score versus its average fixture, and
    within each third into "star" (top half by xPts) and "fringe".
    ``ratio`` = actual returns ÷ predicted returns.

    * ``hard_gap``    = fringe ratio − star ratio in hard fixtures (H1: > 0)
    * ``easy_gap``    = the same in easy fixtures (H1: < 0)
    * ``interaction`` = hard_gap − easy_gap (H1: > 0); the headline number

    Verdict: "supported" when the 95% interval of ``interaction`` is above 0,
    "contradicted" when it's below 0, otherwise "not yet clear".

    If it holds, the model should make stars' attacking returns more
    sensitive to the fixture than "share × team goals" does, and fringe
    players' less.

H2, "attackers' points follow the fixture more than xPts says" (suggested 2026-11-29)
    Each xPts is split into the player's points against an average opponent
    (``neutral``: league-average attack and defence, home and away averaged)
    and the fixture's effect on top (``fixture`` = xPts − neutral). For MID/FWD
    player-weeks, fit ``actual = a + b·neutral + c·fixture``. ``c`` = 1 means
    the model's fixture swing is the right size; above 1, real points move
    more with the fixture than the model says.

    First measured on GW5–11: c = 3.2 (95% interval 1.8 to 4.6), with the
    shortfall in easy fixtures (predicted 2.99, actual 3.66) and hard ones
    right (2.68 vs 2.71). GK/DEF were about right (0.56, −0.3 to 1.4).
    Team xG follows the opponent ratings at about the right size, so the
    gap is in how players' goals, assists and bonus respond, not in the
    team ratings.

    Verdict: "supported" when the whole interval of ``c`` is above 1,
    "contradicted" when it's below 1, otherwise "not yet clear". Intervals
    resample players (a player's weeks stay together).

    If it holds, scale up attackers' fixture response (goals, assists,
    bonus), mainly in easy fixtures, and re-run the backtest.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from .expected_points import ExpectedPointsModel, returned

H1_ID = "H1_outliers_in_tight_games"
H1_TEXT = ("In hard-to-score fixtures, lower-xPts attackers beat their predicted chance of a "
           "return and stars fall short; in easy fixtures stars beat theirs.")
H2_ID = "H2_attackers_fixture_sensitivity"
H2_TEXT = ("Attackers' real points move with the fixture more than xPts says: the slope of "
           "actual points on the model's fixture effect is above 1.")
MIN_CUTOFF = 4        # earlier cutoffs have too little data per player
BOOTSTRAP = 1000


def return_predictions(
    players: pd.DataFrame,
    history: pd.DataFrame,
    fixtures: pd.DataFrame,
    teams: pd.DataFrame,
    scoring: dict,
    cutoffs: list[int],
) -> pd.DataFrame:
    """One row per (cutoff, player) predicting the next gameweek.

    Columns: ``cut``, ``gw``, ``player_id``, ``pos``, ``xpts``, ``p_return``
    (chance of a return), ``att_mult`` (team's expected goals in the fixture ÷
    its average; NaN in blanks and doubles), ``returned`` (actual).
    Only players who had played and were expected to score more than 1 point.
    """
    pos = dict(zip(players["id"], players["element_type"]))
    team_of = dict(zip(players["id"], players["team_id"]))
    h = history.copy()
    h["ret"] = returned(h, pos, scoring)
    actual = h.groupby(["player_id", "gameweek"])["ret"].any()

    rows = []
    for cut in cutoffs:
        fx = _as_of(fixtures, cut)
        model = ExpectedPointsModel(players, history[history["gameweek"] <= cut], fx, teams,
                                    cut, 1, scoring=scoring)
        fc = model.predict()
        r, team_fx, gw = model.ratings, model._team_fixtures(), cut + 1

        def att_mult(pid: int) -> float:
            t = team_of.get(pid)
            games = team_fx.get((t, gw), [])
            if len(games) != 1:
                return float("nan")
            opp, home = games[0]
            return r.expected_goals(t, opp, home)[0] / (r.mu * r.att.get(t, 1.0))

        fc = fc[(fc["apps"] > 0) & (fc["expected_points_next"] > 1)]
        for row in fc.itertuples(index=False):
            pid = int(row.player_id)
            rows.append({"cut": cut, "gw": gw, "player_id": pid, "pos": pos.get(pid),
                         "xpts": row.expected_points_next, "p_return": row.p_return_next,
                         "att_mult": att_mult(pid),
                         "returned": bool(actual.get((pid, gw), False))})
    return pd.DataFrame(rows)


def _as_of(fixtures: pd.DataFrame, cut: int) -> pd.DataFrame:
    """Fixtures as they looked after gameweek *cut*: later results hidden."""
    fx = fixtures.copy()
    later = fx["event"] > cut
    for col in ("finished", "finished_provisional"):
        if col in fx.columns:
            fx.loc[later, col] = 0
    fx.loc[later, ["team_h_score", "team_a_score"]] = None
    return fx


def _gaps(d: pd.DataFrame) -> tuple[float, float]:
    """(hard_gap, easy_gap) for labelled player-weeks."""
    g = d.groupby(["fixture", "profile"], observed=True).agg(a=("returned", "sum"), p=("p_return", "sum"))
    ratio = (g["a"] / g["p"]).to_dict()
    gap = lambda tier: ratio.get((tier, "fringe"), np.nan) - ratio.get((tier, "star"), np.nan)  # noqa: E731
    return gap("hard"), gap("easy")


def check_outliers_in_tight_games(preds: pd.DataFrame, seed: int = 0) -> dict:
    """Run H1 on :func:`return_predictions` output. Returns a JSON-able dict."""
    d = preds[preds["pos"].isin([3, 4]) & preds["att_mult"].notna()].copy()
    if len(d) < 60:
        return {"id": H1_ID, "verdict": "not enough data", "n": int(len(d))}
    d["fixture"] = pd.qcut(d["att_mult"], 3, labels=["hard", "mid", "easy"])
    d["profile"] = d.groupby("fixture", observed=True)["xpts"].transform(
        lambda s: pd.qcut(s.rank(method="first"), 2, labels=["fringe", "star"]))

    table = (d.groupby(["fixture", "profile"], observed=True)
             .agg(predicted=("p_return", "mean"), actual=("returned", "mean"), n=("returned", "size")))
    table["ratio"] = table["actual"] / table["predicted"]

    hard, easy = _gaps(d)
    rng = np.random.default_rng(seed)
    idx = np.arange(len(d))
    boot = []
    for _ in range(BOOTSTRAP):
        h_, e_ = _gaps(d.iloc[rng.choice(idx, len(idx))])
        boot.append((h_, e_, h_ - e_))
    boot = np.array(boot)
    ci = lambda k: [round(float(np.nanpercentile(boot[:, k], 2.5)), 3),  # noqa: E731
                    round(float(np.nanpercentile(boot[:, k], 97.5)), 3)]
    inter_ci = ci(2)
    verdict = ("supported" if inter_ci[0] > 0 else "contradicted" if inter_ci[1] < 0
               else "not yet clear")
    return {
        "id": H1_ID,
        "hypothesis": H1_TEXT,
        "gameweeks": [int(d["gw"].min()), int(d["gw"].max())],
        "n": int(len(d)),
        "hard_gap": round(hard, 3), "hard_gap_ci": ci(0),
        "easy_gap": round(easy, 3), "easy_gap_ci": ci(1),
        "interaction": round(hard - easy, 3), "interaction_ci": inter_ci,
        "verdict": verdict,
        "table": [{"fixture": f, "profile": p, **{k: round(float(v), 3) for k, v in r.items()}}
                  for (f, p), r in table.iterrows()],
    }


def fixture_effect_predictions(
    players: pd.DataFrame,
    history: pd.DataFrame,
    fixtures: pd.DataFrame,
    teams: pd.DataFrame,
    scoring: dict,
    cutoffs: list[int],
) -> pd.DataFrame:
    """One row per (cutoff, player) for the next gameweek, split into player and fixture.

    Columns: ``cut``, ``gw``, ``player_id``, ``pos``, ``xpts`` (one fixture,
    before availability), ``neutral`` (same player against a league-average
    opponent, home and away averaged), ``fixture`` (= xpts − neutral),
    ``actual``. Single-fixture weeks only, players likely to play
    (``p_play`` ≥ 0.5) and expected to score more than 1 point.
    """
    pos = dict(zip(players["id"], players["element_type"]))
    team_of = dict(zip(players["id"], players["team_id"]))
    by_week = history.groupby(["player_id", "gameweek"]).agg(
        pts=("total_points", "sum"), n=("fixture", "count"))

    rows = []
    for cut in cutoffs:
        gw = cut + 1
        model = ExpectedPointsModel(players, history[history["gameweek"] <= cut],
                                    _as_of(fixtures, cut), teams, cut, 1, scoring=scoring)
        profiles, team_fx = model.player_profiles(), model._team_fixtures()
        for pid, prof in profiles.items():
            if prof["p_play"] < 0.5 or (pid, gw) not in by_week.index:
                continue
            games = team_fx.get((team_of.get(pid), gw), [])
            if len(games) != 1 or by_week.at[(pid, gw), "n"] != 1:
                continue
            (opp, home), p, t = games[0], int(pos[pid]), int(team_of[pid])
            xp = model._fixture_points(prof, p, t, opp, home)[0]
            if xp <= 1:
                continue
            # opp=None: the ratings fall back to 1.0, a league-average opponent.
            neutral = float(np.mean([model._fixture_points(prof, p, t, None, h)[0]
                                     for h in (True, False)]))
            rows.append({"cut": cut, "gw": gw, "player_id": pid, "pos": p, "xpts": xp,
                         "neutral": neutral, "fixture": xp - neutral,
                         "actual": float(by_week.at[(pid, gw), "pts"])})
    return pd.DataFrame(rows, columns=["cut", "gw", "player_id", "pos", "xpts", "neutral",
                                       "fixture", "actual"])


def _design(d: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
    X = np.column_stack([np.ones(len(d)), d["neutral"], d["fixture"]]).astype(float)
    return X, d["actual"].to_numpy(float)


def _fixture_slope(d: pd.DataFrame) -> float:
    """``c`` in actual = a + b·neutral + c·fixture."""
    X, y = _design(d)
    return float(np.linalg.lstsq(X, y, rcond=None)[0][2])


def _player_bootstrap(d: pd.DataFrame, rng: np.random.Generator) -> list[float]:
    """Fixture slope on resampled players (each player's weeks kept together)."""
    X, y = _design(d)
    groups = [np.flatnonzero(d["player_id"].to_numpy() == p) for p in d["player_id"].unique()]
    out = []
    for _ in range(BOOTSTRAP):
        idx = np.concatenate([groups[i] for i in rng.integers(0, len(groups), len(groups))])
        out.append(float(np.linalg.lstsq(X[idx], y[idx], rcond=None)[0][2]))
    return out


def check_attacker_fixture_sensitivity(preds: pd.DataFrame, seed: int = 0) -> dict:
    """Run H2 on :func:`fixture_effect_predictions` output. Returns a JSON-able dict."""
    rng = np.random.default_rng(seed)

    def slope_ci(d: pd.DataFrame) -> tuple[float, list[float]]:
        boot = _player_bootstrap(d, rng)
        return (round(_fixture_slope(d), 3),
                [round(float(np.percentile(boot, 2.5)), 3), round(float(np.percentile(boot, 97.5)), 3)])

    att = preds[preds["pos"].isin([3, 4])].reset_index(drop=True)
    if len(att) < 100 or att["fixture"].std() == 0:
        return {"id": H2_ID, "verdict": "not enough data", "n": int(len(att))}
    slope, ci = slope_ci(att)
    verdict = "supported" if ci[0] > 1 else "contradicted" if ci[1] < 1 else "not yet clear"

    att["tier"] = pd.qcut(att["fixture"].rank(method="first"), 3, labels=["hard", "mid", "easy"])
    table = att.groupby("tier", observed=True).agg(
        mean_fixture=("fixture", "mean"), predicted=("xpts", "mean"), actual=("actual", "mean"),
        n=("actual", "size"))

    out = {
        "id": H2_ID,
        "hypothesis": H2_TEXT,
        "gameweeks": [int(att["gw"].min()), int(att["gw"].max())],
        "n": int(len(att)),
        "slope": slope, "slope_ci": ci,
        "verdict": verdict,
        "table": [{"fixture": str(t), **{k: round(float(v), 3) for k, v in r.items()}}
                  for t, r in table.iterrows()],
    }
    dfn = preds[preds["pos"].isin([1, 2])].reset_index(drop=True)
    if len(dfn) >= 100 and dfn["fixture"].std() > 0:
        out["gk_def_slope"], out["gk_def_slope_ci"] = slope_ci(dfn)
    return out


def log_result(path: Path | str, result: dict, through_gw: int) -> list[dict]:
    """Add *result* to the log (replacing an entry for the same hypothesis and
    gameweek) and return that hypothesis's entries, oldest first."""
    path = Path(path)
    log = json.loads(path.read_text()) if path.exists() else []
    entry = {**result, "through_gw": through_gw,
             "run_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    log = [e for e in log if not (e.get("id") == result["id"] and e.get("through_gw") == through_gw)]
    log.append(entry)
    log.sort(key=lambda e: (e.get("id", ""), e.get("through_gw", 0)))
    path.write_text(json.dumps(log, indent=2))
    return [e for e in log if e.get("id") == result["id"]]
