"""Tests for the chip plan: chips expire with their window and share weeks."""

from __future__ import annotations

from fpl_agent.planner.chips import ChipValues, chip_outlook, schedule_chips


def _chip(name, window=(1, 19), status="available"):
    label = {"wildcard": "Wildcard", "freehit": "Free Hit", "bboost": "Bench Boost", "3xc": "Triple Captain"}[name]
    return {"name": name, "label": label, "window": list(window), "status": status}


def test_one_chip_per_week_and_all_played_before_expiry():
    weeks = [17, 18, 19]
    # Both chips peak in GW18; only one can have it.
    values = ChipValues(weeks, {"bboost": {17: 5, 18: 12, 19: 6}, "3xc": {17: 6, 18: 10, 19: 7}})
    picks = schedule_chips(values, [_chip("bboost"), _chip("3xc")])
    by = {p.name: p.gw for p in picks}
    assert len(set(by.values())) == 2
    assert by == {"bboost": 18, "3xc": 19}   # 12 + 7 beats 10 + 6
    assert all(p.gw is not None for p in picks)   # expiring chips are never held


def test_hold_when_window_runs_past_lookahead():
    # Window runs to GW19 but the forecast stops at GW4: an ordinary week is held.
    values = ChipValues([3, 4], {"3xc": {3: 6.0, 4: 6.0}})
    assert schedule_chips(values, [_chip("3xc")])[0].gw is None
    # A standout week beats the average week, so it's played.
    values.by_chip["3xc"][3] = 12.0
    assert schedule_chips(values, [_chip("3xc")])[0].gw == 3


def test_chips_after_wildcard_use_rebuilt_squad():
    weeks = [18, 19]
    values = ChipValues(
        weeks,
        {"wildcard": {18: 10.0, 19: 3.0}, "bboost": {18: 5.0, 19: 5.0}},
        after_wildcard={18: {"bboost": {19: 14.0}}},
    )
    picks = {p.name: p for p in schedule_chips(values, [_chip("wildcard"), _chip("bboost")])}
    assert picks["wildcard"].gw == 18 and picks["bboost"].gw == 19
    assert picks["bboost"].on_wildcard_squad and picks["bboost"].gain == 14.0


def test_fixed_chip_is_pinned_and_expired_ignored():
    values = ChipValues([12, 13], {"freehit": {12: 1.0, 13: 9.0}, "bboost": {12: 3.0, 13: 4.0}})
    chips = [_chip("freehit"), _chip("bboost"), _chip("3xc", status="expired")]
    picks = {p.name: p.gw for p in schedule_chips(values, chips, fixed={"freehit": 12})}
    assert picks == {"freehit": 12, "bboost": 13}


def test_outlook_lines_name_this_week():
    values = ChipValues([19], {"bboost": {19: 8.0}})
    chips = [_chip("bboost"), _chip("bboost", window=(20, 38), status="upcoming")]
    lines = chip_outlook(schedule_chips(values, chips), values, chips, {19: {"doubles": [], "blanks": []}})
    assert any("expire after GW19" in line and "GW20" in line for line in lines)
    assert "This week: play Bench Boost." in lines


def test_wildcard_gain_counts_hits_and_kept_free_transfers():
    import pandas as pd
    from fpl_agent.optimizer.milp import OptimizationResult
    from fpl_agent.planner.chips import wildcard_gain

    fc = pd.DataFrame({"player_id": [1, 2], "expected_points_gw5": [6.0, 2.0], "expected_points_gw6": [6.0, 2.0]})
    def res(xi, cap, ins=(), hits=0):
        return OptimizationResult(selected_ids=[], transfers_in=list(ins), transfers_out=[],
                                  total_expected_points=0, transfer_cost=hits, solver_status="Optimal",
                                  gameweeks=[5, 6], lineups={5: xi, 6: xi}, captains={5: cap, 6: cap},
                                  captain_points={g: float(fc.set_index("player_id").loc[cap, f"expected_points_gw{g}"])
                                                  for g in (5, 6)})
    wc, normal = res([1], 1), res([2], 2, ins=[7, 8, 9], hits=4)
    # (12-4) EP a week over two weeks, +4 hit avoided, +2 free transfers kept at 1.5 each.
    assert wildcard_gain(wc, normal, fc, free_transfers=2, ft_value=1.5) == 16 + 4 + 3


# -- Pins ---------------------------------------------------------------------

def test_pins_validated_against_chip_state():
    from fpl_agent.planner.chips import validate_pins
    chips = [_chip("wildcard"), _chip("freehit", status="played"), _chip("bboost"), _chip("3xc"),
             _chip("bboost", window=(20, 38), status="upcoming"),
             _chip("freehit", window=(20, 38), status="upcoming")]
    valid, ignored = validate_pins(
        {"bboost": 15, "3xc": 15, "freehit": 16, "wildcard": 12}, chips, first_gw=12,
        this_week={"wildcard": 12})
    assert valid == {"bboost": 15}
    why = {p["name"]: p["reason"] for p in ignored}
    assert "one chip can be played per gameweek" in why["3xc"]              # clashes with the Bench Boost pin
    assert "until GW20" in why["freehit"]                         # played; next one later
    assert "switched Wildcard on" in why["wildcard"]
    _, ignored = validate_pins({"bboost": 11}, chips, first_gw=12)
    assert "has passed" in ignored[0]["reason"]
    _, ignored = validate_pins({"bboost": 25}, chips, first_gw=12)
    assert "between GW12 and GW19" in ignored[0]["reason"]
    _, ignored = validate_pins({"3xc": 25}, [_chip("3xc", status="played")], first_gw=12)
    assert "No Triple Captain left" in ignored[0]["reason"]
    # The chip switched on this week owns that week.
    _, ignored = validate_pins({"bboost": 12}, chips, first_gw=12, this_week={"wildcard": 12})
    assert "already has a chip" in ignored[0]["reason"]


def test_pinned_chip_stays_put_and_reports_its_cost():
    from fpl_agent.planner.chips import pin_costs, schedule_with_pins
    values = ChipValues([17, 18, 19], {"bboost": {17: 5, 18: 12, 19: 6}, "3xc": {17: 6, 18: 10, 19: 7}})
    chips = [_chip("bboost"), _chip("3xc")]
    pins = {"3xc": 18}
    picks = {p.name: p for p in schedule_with_pins(values, chips, pins, pins)}
    assert picks["3xc"].gw == 18 and picks["3xc"].pinned
    assert picks["bboost"].gw == 19 and not picks["bboost"].pinned   # moves around the pin
    (cost,) = pin_costs(values, chips, pins, pins)
    # Free plan: BB 18 (12) + TC 19 (7) = 19. Pinned: TC 18 (10) + BB 19 (6) = 16.
    assert cost == {"name": "3xc", "label": "Triple Captain", "pinned_gw": 18, "pinned_gain": 10,
                    "beyond_forecast": False, "best_gw": 19, "best_gain": 7, "cost": 3.0}
    # A pin on the best week costs nothing.
    assert pin_costs(values, chips, {"bboost": 18}, {"bboost": 18})[0]["cost"] == 0


def test_pin_past_the_forecast_is_valued_as_an_average_week():
    from fpl_agent.planner.chips import chip_outlook, pin_costs, schedule_with_pins
    values = ChipValues([3, 4], {"3xc": {3: 12.0, 4: 6.0}})
    chips = [_chip("3xc")]
    (pick,) = schedule_with_pins(values, chips, {"3xc": 10}, {"3xc": 10})
    assert pick.gw == 10 and pick.pinned and pick.gain == 9.0          # mean of 12 and 6
    (cost,) = pin_costs(values, chips, {"3xc": 10}, {"3xc": 10})
    assert cost["beyond_forecast"] and cost["best_gw"] == 3 and cost["cost"] == 3.0
    lines = chip_outlook([pick], values, chips, {3: {"doubles": [], "blanks": []}})
    assert any(line.startswith("GW10 Triple Captain: pinned") for line in lines)
