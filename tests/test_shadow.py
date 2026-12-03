"""Tests for the shadow team: transfers, money, free transfers, hits, lineups."""

from __future__ import annotations

import pytest

from fpl_agent.shadow import Shadow, ShadowError
from fpl_agent.tracking import Lineup

# Squad: GK 1, 12 · DEF 2-5, 13 · MID 6-9, 14 · FWD 10, 11, 15. Spare players 20 (MID), 21 (FWD), 22 (MID).
POS = {**{1: 1, 12: 1}, **{p: 2 for p in (2, 3, 4, 5, 13)}, **{p: 3 for p in (6, 7, 8, 9, 14, 20, 22)},
       **{p: 4 for p in (10, 11, 15, 21)}}
CLUB = {p: p for p in POS}                    # every player at his own club
CLUB.update({20: 6, 6: 6, 7: 6})              # 6 and 7 share a club with spare 20
COST = {p: 50 for p in POS}
COST.update({20: 80, 21: 120, 22: 55})
MAX_FT = 5


def fresh(bank: int = 10, ft: int = 1) -> Shadow:
    lineup = Lineup(list(range(1, 12)), [12, 13, 14, 15], 10, 11)
    return Shadow.start(13, lineup, {p: 50 for p in range(1, 16)}, bank, ft)


def test_transfer_moves_money_and_replaces_in_lineup():
    sh = fresh()
    bank = sh.transfer(13, 8, 22, POS, CLUB, COST, MAX_FT)
    assert bank == 10 + 50 - 55
    assert 22 in sh.lineup(13, MAX_FT).xi and 8 not in sh.squad_now(13, MAX_FT)[0]
    assert sh.hits(13, MAX_FT) == 0
    # Next week starts from the new squad and carries the lineup.
    st = sh.state_before(14, MAX_FT)
    assert 22 in st["squad"] and st["bank"] == 5 and st["ft"] == 1


def test_rules_are_enforced():
    sh = fresh()
    with pytest.raises(ShadowError, match="same position"):
        sh.transfer(13, 8, 21, POS, CLUB, COST, MAX_FT)
    with pytest.raises(ShadowError, match="Not enough money"):
        sh.transfer(13, 10, 21, POS, CLUB, COST, MAX_FT)
    sh2 = fresh(bank=100)
    # 6 and 7 are already at club 6; buying 20 makes three, which is allowed.
    sh2.transfer(13, 8, 20, POS, CLUB, COST, MAX_FT)
    CLUB[22] = 6
    try:
        with pytest.raises(ShadowError, match="fourth player"):
            sh2.transfer(13, 9, 22, POS, CLUB, COST, MAX_FT)
    finally:
        CLUB[22] = 22


def test_free_transfers_roll_and_hits_charge():
    sh = fresh(bank=200, ft=1)
    assert sh.state_before(14, MAX_FT)["ft"] == 2           # week 13 unused: rolls over
    sh.transfer(14, 8, 22, POS, CLUB, COST, MAX_FT)
    sh.transfer(14, 9, 20, POS, CLUB, COST, MAX_FT)
    sh.transfer(14, 10, 21, POS, CLUB, COST, MAX_FT)
    assert sh.hits(14, MAX_FT) == 4                         # 3 transfers, 2 free
    assert sh.state_before(15, MAX_FT)["ft"] == 1


def test_lineup_changes_and_scoring_with_hits():
    sh = fresh(bank=100)
    sh.set_lineup(13, POS, MAX_FT, captain=6, vice=10, bench=[12, 2, 14, 15])
    lu = sh.lineup(13, MAX_FT)
    assert lu.captain == 6 and 13 in lu.xi and 2 in lu.bench and lu.bench[0] == 12
    with pytest.raises(ShadowError, match="invalid XI"):
        sh.set_lineup(13, POS, MAX_FT, bench=[12, 3, 4, 5])  # only 2 DEF left in the XI
    with pytest.raises(ShadowError, match="starting XI"):
        sh.set_lineup(13, POS, MAX_FT, captain=14)
    pts = {p: (2, 90) for p in POS}
    pts[6] = (10, 90)
    assert sh.points(13, pts, POS, MAX_FT) == 2 * 10 + 10 + 10
    sh.transfer(14, 8, 22, POS, CLUB, COST, MAX_FT)
    sh.transfer(14, 9, 20, POS, CLUB, COST, MAX_FT)        # 2 free transfers in GW14: no hit
    assert sh.hits(14, MAX_FT) == 0
    assert sh.points(14, pts, POS, MAX_FT) == sh.points(13, pts, POS, MAX_FT)


def test_undo_restores_last_week():
    sh = fresh()
    sh.transfer(13, 8, 22, POS, CLUB, COST, MAX_FT)
    sh.undo(13, MAX_FT)
    assert 8 in sh.squad_now(13, MAX_FT)[0] and sh.hits(13, MAX_FT) == 0


def test_skip_and_unskip_a_gameweek():
    from fpl_agent.shadow import Shadow
    from fpl_agent.tracking import Lineup
    squad = list(range(1, 16))
    sh = Shadow.start(13, Lineup(squad[:11], squad[11:], 1, 2), {p: 50 for p in squad}, 0, 1)
    sh.skip(13, "account didn't follow the model")
    assert sh.skipped == {13: "account didn't follow the model"}
    sh.unskip(13)
    assert sh.skipped == {}
