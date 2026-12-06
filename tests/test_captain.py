"""Captaincy: xPts decides, close calls are broken by return chance or the rival."""

from fpl_agent.optimizer.milp import OptimizationResult
from fpl_agent.planner.recommend import _move_armband, captain_call

NAMES = {1: "Gross", 2: "Tavernier", 3: "Evanilson", 4: "Haaland"}


def call(xp, pret, **kw):
    return captain_call(list(xp), NAMES, xp, pret, **kw)


def test_clear_pick_is_highest_xpts_even_if_less_likely_to_return():
    c = call({1: 5.6, 2: 4.9, 3: 4.7}, {1: 0.40, 2: 0.70, 3: 0.75})
    assert (c.captain_id, c.vice_captain_id, c.rule, c.close) == (1, 2, "xpts", False)
    assert "0.7 xPts ahead of Tavernier" in c.reason


def test_close_call_goes_to_likeliest_returner():
    c = call({1: 5.6, 2: 5.45, 3: 4.0}, {1: 0.50, 2: 0.62, 3: 0.9})
    assert (c.captain_id, c.vice_captain_id, c.rule, c.close) == (2, 1, "p_return", True)
    assert "likelier to return (62% vs 50%)" in c.reason


def test_chasing_avoids_rivals_likely_captain():
    c = call({1: 5.6, 2: 5.45, 3: 5.4}, {1: 0.7, 2: 0.5, 3: 0.6},
             rival_name="Rohan", rival_captain=1, chasing=True)
    assert (c.captain_id, c.rule) == (3, "differential")
    assert "Rohan will likely captain Gross" in c.reason


def test_leading_matches_rivals_likely_captain():
    c = call({1: 5.6, 2: 5.45}, {1: 0.7, 2: 0.5}, rival_name="Rohan", rival_captain=2, chasing=False)
    assert (c.captain_id, c.vice_captain_id, c.rule) == (2, 1, "cover")


def test_rival_captain_outside_close_set_falls_back_to_return_chance():
    c = call({1: 5.6, 2: 5.45, 4: 3.0}, {1: 0.5, 2: 0.6}, rival_captain=4, chasing=True)
    assert (c.captain_id, c.rule) == (2, "p_return")


def test_shortlist_lists_top_options_with_gap_to_best():
    c = call({1: 5.6, 2: 4.9, 3: 4.7, 4: 4.4, 5: 1.0}, {1: 0.58, 2: 0.47, 3: 0.55, 4: 0.35})
    assert [o["id"] for o in c.options] == [1, 2, 3, 4]
    assert c.options[1]["delta"] == -0.7 and c.options[2]["p_return"] == 0.55


def test_moving_the_armband_updates_first_week_totals():
    res = OptimizationResult(selected_ids=[], transfers_in=[], transfers_out=[], total_expected_points=0,
                             transfer_cost=0, solver_status="Optimal", captain_id=1, vice_captain_id=2,
                             gameweeks=[13, 14], next_gw_points=60.0, horizon_points=120.0,
                             captains={13: 1, 14: 1}, captain_points={13: 5.6, 14: 5.0})
    _move_armband(res, 2, 1, {1: 5.6, 2: 5.45})
    assert (res.captain_id, res.captains[13], res.captains[14]) == (2, 2, 1)
    assert res.next_gw_points == 59.85 and res.horizon_points == 119.85
    assert res.captain_points[13] == 5.45
