"""Tests for week-by-week tracking: auto-subs, captaincy and transfer value."""

from __future__ import annotations

from fpl_agent.tracking import Lineup, league_before_after, mean_ci, score

# 1 GK, 4 DEF, 4 MID, 2 FWD in the XI; bench: GK 12, DEF 13, MID 14, FWD 15
POS = {1: 1, 2: 2, 3: 2, 4: 2, 5: 2, 6: 3, 7: 3, 8: 3, 9: 3, 10: 4, 11: 4,
       12: 1, 13: 2, 14: 3, 15: 4}
XI, BENCH = list(range(1, 12)), [12, 13, 14, 15]


def pts(**over):
    """Everyone plays and scores 2, unless overridden as id=(points, minutes)."""
    base = {p: (2, 90) for p in POS}
    base.update({int(k[1:]): v for k, v in over.items()})
    return base


def test_everyone_plays_captain_doubles():
    assert score(Lineup(XI, BENCH, 10, 11), pts(p10=(8, 90)), POS) == 2 * 10 + 8 * 2


def test_first_valid_bench_player_comes_on():
    # MID 6 doesn't play: first outfield sub (DEF 13) comes on; formation stays valid.
    assert score(Lineup(XI, BENCH, 10, 11), pts(p6=(0, 0), p13=(5, 90)), POS) == 22 - 2 + 5 + 2


def test_formation_rule_skips_an_invalid_sub():
    # Only 3 DEF in the XI; DEF 2 doesn't play, so MID 14 (sub 1 after DEF 13 is
    # benched out of minutes) can't come on: the side would drop to 2 DEF.
    xi = [1, 2, 3, 4, 6, 7, 8, 9, 5, 10, 11]          # 4 DEF incl. 5
    lineup = Lineup([p for p in xi if p != 5] + [14], [12, 13, 5, 15], 10, 11)  # 3 DEF, 5 MID
    got = score(lineup, pts(p2=(0, 0), p13=(0, 0), p5=(6, 90)), POS)
    assert got == 22 - 2 + 6 + 2                         # DEF 5 (sub 2) comes on, not FWD 15


def test_goalkeeper_only_replaced_by_goalkeeper():
    assert score(Lineup(XI, BENCH, 10, 11), pts(p1=(0, 0), p12=(7, 90)), POS) == 22 - 2 + 7 + 2


def test_vice_takes_over_when_captain_blanks_on_minutes():
    got = score(Lineup(XI, BENCH, 10, 11), pts(p10=(0, 0), p11=(9, 90), p13=(1, 90)), POS)
    assert got == 22 - 2 + 1 - 2 + 9 + 9               # DEF 13 (first valid sub) on; vice doubled


def test_mean_ci_and_league_before_after():
    m, lo, hi = mean_ci([2.0, 4.0, 6.0])
    assert m == 4.0 and lo < 4.0 < hi
    mine = {g: 60 for g in range(1, 11)}
    others = [{g: 50 for g in range(1, 11)}, {g: 54 for g in range(1, 11)}]
    mine.update({g: 70 for g in range(6, 11)})       # 10 points better from GW6
    res = league_before_after(mine, others, 6)
    assert res["n_before"] == 5 and res["n_since"] == 5
    assert abs(res["change"][0] - 10) < 1e-9


def test_skipped_gameweeks_count_on_neither_side():
    mine = {1: 50, 2: 60, 3: 70, 4: 80}
    res = league_before_after(mine, [{1: 50, 2: 50, 3: 50, 4: 50}], model_from=3, skip={3})
    assert [g for g, _ in res["by_gw"]] == [1, 2, 4]
    assert res["n_before"] == 2 and res["n_since"] == 1
    assert res["since"][0] == 30
