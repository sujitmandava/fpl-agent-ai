"""A shadow team: the team you would run without the model.

Your real FPL account follows the model. The shadow team starts as an exact
copy of it and from then on gets only your own picks, entered locally before
each deadline: transfers, XI, bench order and captain. After every gameweek
both are scored with real points under the same rules (auto-subs, the vice
taking over, free transfers and hits), so ``account − shadow`` is what the
model gained you.

Because the two teams share most of their players, the weekly difference
is far less noisy than comparing with rivals: a few points a week shows up
within a season, where a mini-league comparison needs much bigger effects.

Honesty rule: enter the shadow picks *before* looking at the model's advice
for that week. Weeks entered after a logged `recommend` for the same
gameweek are flagged, because seeing the advice pulls the shadow toward it
and hides the model's gain.

Stored in the team's memory file under ``"shadow"``::

    {"start_gw": 13, "squad": [ids], "bought": {id: price}, "bank": 12, "ft": 1,
     "lineup": {xi, bench, captain, vice},       # as copied from the account
     "weeks": {"13": {"transfers": [[out, in, buy_price, sell_price]], "xi": [...], "bench": [...],
                      "captain": id, "vice": id, "entered_at": iso, "saw_model": false}}}

A week with no entry keeps the previous week's lineup and makes no transfers.

``"skip": {"13": "reason"}`` lists gameweeks left out of the comparison, such
as a week the account didn't follow the model. The shadow still plays them
(its state carries on), they just don't count toward the gain.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone

from fpl_agent.data_ingest.manager import selling_price
from fpl_agent.tracking import MIN_IN_XI, Lineup, score

HIT = 4
MAX_PER_CLUB = 3


class ShadowError(ValueError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Shadow:
    def __init__(self, data: dict) -> None:
        self.data = data

    @classmethod
    def start(cls, gw: int, lineup: Lineup, bought: dict[int, int], bank: int, ft: int) -> "Shadow":
        squad = lineup.xi + lineup.bench
        return cls({"start_gw": gw, "squad": squad, "bought": {str(p): int(bought[p]) for p in squad},
                    "bank": int(bank), "ft": int(ft), "started_at": _now(),
                    "lineup": {"xi": lineup.xi, "bench": lineup.bench,
                               "captain": lineup.captain, "vice": lineup.vice},
                    "weeks": {}})

    @property
    def start_gw(self) -> int:
        return int(self.data["start_gw"])

    # -- State ------------------------------------------------------------------

    def state_before(self, gw: int, max_ft: int) -> dict:
        """Squad, purchase prices, bank, free transfers and lineup going into *gw*."""
        squad = list(self.data["squad"])
        bought = {int(k): v for k, v in self.data["bought"].items()}
        bank, ft = int(self.data["bank"]), int(self.data["ft"])
        lu = dict(self.data["lineup"])
        for g in range(self.start_gw, gw):
            wk = self.data["weeks"].get(str(g))
            n = 0
            if wk:
                for out, inn, price, sell in wk["transfers"]:
                    squad[squad.index(out)] = inn
                    del bought[out]
                    bought[inn] = price
                    bank += sell - price
                n = len(wk["transfers"])
                lu = {k: wk[k] for k in ("xi", "bench", "captain", "vice")}
            ft = min(max_ft, max(ft - n, 0) + 1)
        return {"squad": squad, "bought": bought, "bank": bank, "ft": ft, "lineup": lu}

    def week(self, gw: int, max_ft: int) -> dict:
        """This week's entry, created from last week's lineup if there isn't one."""
        key = str(gw)
        if key not in self.data["weeks"]:
            lu = self.state_before(gw, max_ft)["lineup"]
            self.data["weeks"][key] = {"transfers": [], **lu, "entered_at": None, "saw_model": False}
        return self.data["weeks"][key]

    def squad_now(self, gw: int, max_ft: int) -> tuple[list[int], int]:
        """Squad and bank after this week's transfers so far."""
        st = self.state_before(gw, max_ft)
        squad, bank = st["squad"], st["bank"]
        for out, inn, price, sell in self.week(gw, max_ft)["transfers"]:
            squad[squad.index(out)] = inn
            bank += sell - price
        return squad, bank

    def hits(self, gw: int, max_ft: int) -> int:
        n = len(self.data["weeks"].get(str(gw), {}).get("transfers", []))
        return HIT * max(0, n - self.state_before(gw, max_ft)["ft"])

    @property
    def skipped(self) -> dict[int, str]:
        """Gameweeks left out of the comparison → why."""
        return {int(k): v for k, v in self.data.get("skip", {}).items()}

    def skip(self, gw: int, reason: str) -> None:
        self.data.setdefault("skip", {})[str(gw)] = reason

    def unskip(self, gw: int) -> None:
        self.data.get("skip", {}).pop(str(gw), None)

    # -- Edits --------------------------------------------------------------------

    def _touch(self, wk: dict, saw_model: bool) -> None:
        wk["entered_at"] = _now()
        wk["saw_model"] = bool(wk.get("saw_model")) or saw_model

    def transfer(self, gw: int, out: int, inn: int, pos: dict[int, int], club: dict[int, int],
                 now_cost: dict[int, int], max_ft: int, saw_model: bool = False) -> int:
        """Sell *out*, buy *inn* at today's prices. Returns the bank after it."""
        squad, bank = self.squad_now(gw, max_ft)
        if out not in squad:
            raise ShadowError("That player isn't in the shadow squad.")
        if inn in squad:
            raise ShadowError("That player is already in the shadow squad.")
        if pos.get(out) != pos.get(inn):
            raise ShadowError("A transfer has to swap players in the same position.")
        st = self.state_before(gw, max_ft)
        bought = dict(st["bought"])
        for _, i, price, _ in self.week(gw, max_ft)["transfers"]:
            bought[i] = price
        sell = selling_price(bought.get(out, now_cost.get(out, 0)), now_cost.get(out, 0))
        price = int(now_cost[inn])
        if bank + sell - price < 0:
            raise ShadowError(f"Not enough money: £{(bank + sell) / 10:.1f}m available, "
                              f"£{price / 10:.1f}m needed.")
        clubs = Counter(club.get(p) for p in squad if p != out)
        if clubs[club.get(inn)] >= MAX_PER_CLUB:
            raise ShadowError("That would be a fourth player from one club.")
        wk = self.week(gw, max_ft)
        wk["transfers"].append([out, inn, price, sell])
        for k in ("xi", "bench"):
            wk[k] = [inn if p == out else p for p in wk[k]]
        for k in ("captain", "vice"):
            if wk[k] == out:
                wk[k] = inn
        self._touch(wk, saw_model)
        return bank + sell - price

    def undo(self, gw: int, max_ft: int) -> None:
        """Drop this week's entry: no transfers, last week's lineup."""
        self.data["weeks"].pop(str(gw), None)

    def set_lineup(self, gw: int, pos: dict[int, int], max_ft: int, captain: int | None = None,
                   vice: int | None = None, bench: list[int] | None = None,
                   saw_model: bool = False) -> None:
        wk = self.week(gw, max_ft)
        squad, _ = self.squad_now(gw, max_ft)
        if bench is not None:
            if len(bench) != 4 or len(set(bench)) != 4 or any(p not in squad for p in bench):
                raise ShadowError("The bench needs 4 different players from the shadow squad.")
            gks = [p for p in bench if pos.get(p) == 1]
            if len(gks) != 1:
                raise ShadowError("The bench needs exactly one goalkeeper.")
            xi = [p for p in squad if p not in bench]
            counts = Counter(pos.get(p) for p in xi)
            if any(counts[k] < v for k, v in MIN_IN_XI.items()) or counts[1] != 1:
                raise ShadowError("That leaves an invalid XI (1 GK, at least 3 DEF, 2 MID, 1 FWD).")
            wk["bench"] = gks + [p for p in bench if p not in gks]
            wk["xi"] = xi
        for name, pid in (("captain", captain), ("vice", vice)):
            if pid is not None:
                if pid not in wk["xi"]:
                    raise ShadowError(f"The {name} has to be in the starting XI.")
                wk[name] = pid
        if wk["captain"] == wk["vice"]:
            raise ShadowError("Captain and vice-captain must be different players.")
        self._touch(wk, saw_model)

    # -- Scoring ------------------------------------------------------------------

    def lineup(self, gw: int, max_ft: int) -> Lineup:
        wk = self.data["weeks"].get(str(gw)) or self.state_before(gw, max_ft)["lineup"]
        return Lineup(list(wk["xi"]), list(wk["bench"]), wk["captain"], wk["vice"])

    def points(self, gw: int, pts: dict[int, tuple[int, int]], pos: dict[int, int], max_ft: int) -> int:
        """Shadow score for a played gameweek, after hits."""
        return score(self.lineup(gw, max_ft), pts, pos) - self.hits(gw, max_ft)
