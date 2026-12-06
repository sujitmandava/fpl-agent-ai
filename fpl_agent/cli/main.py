"""CLI entry-point for the FPL Agent.

All options read from a .env file (or exported environment variables)
so you can simply run:

    python fpl_agent.py recommend -m ID  # plan transfers, lineup, captain, chips
    python fpl_agent.py status -m ID     # what the agent remembers about a team
    python fpl_agent.py memory --help    # overrides, locked/banned players, notes
    python fpl_agent.py backtest         # check forecast accuracy on past gameweeks
    python fpl_agent.py hypotheses       # re-test open hypotheses (run after each gameweek)
    python fpl_agent.py shadow -m ID ... # your own no-model team (start, transfer, lineup, show)
    python fpl_agent.py track -m ID      # model gain: account vs shadow team, and vs the league
    python fpl_agent.py backtest-chase   # test the chase setting on past gameweeks
    python fpl_agent.py api              # JSON API for the web app

ID is your FPL team ID (the number in your Points page link); set FPL_MANAGER_ID
to skip typing it. Command-line flags override memory, which overrides values
read from the public API.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

import click
import pandas as pd
from dotenv import load_dotenv
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from fpl_agent import engine
from fpl_agent.data_ingest import FPLClient, FPLStore
from fpl_agent.engine import POS, EngineError, Plan, PlanOptions
from fpl_agent.forecast import hypotheses as hyp
from fpl_agent.forecast.backtest import backtest as run_backtest
from fpl_agent.memory import AgentMemory
from fpl_agent.shadow import Shadow, ShadowError
from fpl_agent.tracking import league_before_after, lineup_from_picks, mean_ci, week_points

load_dotenv(Path(__file__).resolve().parents[2] / ".env")

console = Console()
logger = logging.getLogger("fpl_agent")


class _Group(click.Group):
    """Turns EngineError into a clean CLI error message."""

    def invoke(self, ctx):
        try:
            return super().invoke(ctx)
        except EngineError as exc:
            raise click.ClickException(str(exc)) from exc


@click.group(cls=_Group)
@click.option("--db", envvar="FPL_DB", default="fpl_agent.db", show_default=True,
              help="Path to SQLite cache.")
@click.option("--memory-dir", envvar="FPL_MEMORY_DIR", default=engine.DEFAULT_MEMORY_DIR,
              show_default=True, help="Folder for per-team memory files (<team id>.json).")
@click.option("-v", "--verbose", is_flag=True, help="Enable debug logging.")
@click.pass_context
def cli(ctx: click.Context, db: str, memory_dir: str, verbose: bool) -> None:
    """FPL Agent AI – agentic Fantasy Premier League assistant."""
    level = logging.DEBUG if verbose else logging.WARNING
    logging.basicConfig(level=level, format="%(levelname)s %(name)s: %(message)s")
    ctx.ensure_object(dict)
    ctx.obj["db"] = db
    ctx.obj["memory_dir"] = memory_dir


_manager_id_option = click.option(
    "-m", "--manager-id", envvar="FPL_MANAGER_ID", type=click.IntRange(min=1), required=True,
    help="Your FPL team ID: the number in your Points page link (or set FPL_MANAGER_ID).")


def _memory(ctx: click.Context, manager_id: int) -> AgentMemory:
    return AgentMemory(engine.memory_path(ctx.obj["memory_dir"], manager_id))


# -- refresh ------------------------------------------------------------------

@cli.command()
@click.option("--top-n", envvar="FPL_TOP_N", type=int, default=0, show_default=True,
              help="Limit history fetch to the top N players (0 = everyone who has played).")
@click.pass_context
def refresh(ctx: click.Context, top_n: int) -> None:
    """Pull latest data from the FPL API and store in SQLite."""
    store = FPLStore(db_path=ctx.obj["db"])
    console.print("[bold cyan]Refreshing bootstrap & fixtures…[/]")
    store.refresh_all()
    console.print("[bold cyan]Fetching player histories…[/]")
    n = store.refresh_all_player_histories(top_n=top_n or None)
    store.close()
    console.print(f"[bold green]Data refresh complete ({n} player histories).[/]")


# -- plan ---------------------------------------------------------------------

_plan_options = [
    _manager_id_option,
    click.option("--horizon", envvar="FPL_HORIZON", type=click.IntRange(1, 8), default=6,
                 show_default=True, help="Forecast horizon in gameweeks."),
    click.option("--free-transfers", envvar="FPL_FREE_TRANSFERS", type=click.IntRange(0, 5),
                 default=None, help="One-off override (to persist one: `memory set-ft`)."),
    click.option("--bank", envvar="FPL_BANK", type=float, default=None,
                 help="One-off bank override in £m (to persist one: `memory set-bank`)."),
    click.option("--wildcard", is_flag=True, help="Plan with your Wildcard active."),
    click.option("--free-hit", is_flag=True, help="Plan a one-week Free Hit squad."),
    click.option("--bench-weight", type=float, default=0.1, show_default=True,
                 help="How much bench players' EP counts (auto-sub value)."),
    click.option("--ft-value", type=float, default=1.0, show_default=True,
                 help="Points a saved free transfer is worth (higher = fewer, surer moves)."),
    click.option("--consistency", type=float, default=0.5, show_default=True,
                 help="Preference for players who return week after week (0 = pure xPts)."),
    click.option("--chase", type=click.FloatRange(-0.1, 0.1), default=0.0, show_default=True,
                 help="Favour picks that score together (>0, when chasing) or hedge each "
                      "other (<0, protecting a lead). `league` suggests a value."),
]


def plan_options(f):
    for opt in reversed(_plan_options):
        f = opt(f)
    return f


def sync_setup(ctx: click.Context, manager_id: int) -> engine.Setup:
    with console.status("Refreshing FPL data…"):
        return engine.sync_setup(ctx.obj["db"], engine.memory_path(ctx.obj["memory_dir"], manager_id),
                                 manager_id)


def build_plan(ctx: click.Context, manager_id: int, **opts) -> Plan:
    setup = sync_setup(ctx, manager_id)
    with console.status("Optimising…"):
        return engine.plan_from_setup(setup, PlanOptions(**opts))

# -- recommend ----------------------------------------------------------------

@cli.command()
@plan_options
@click.pass_context
def recommend(ctx: click.Context, **kwargs) -> None:
    """Generate transfer, lineup, captain and chip recommendations."""
    plan = build_plan(ctx, **kwargs)
    _print_header(plan)
    _print_recommendation(plan)


def _print_header(plan: Plan) -> None:
    s, mem = plan.setup, plan.setup.memory.data
    mgr = mem.get("manager", {})
    title = mgr.get("team_name") or f"Manager {mgr.get('id')}"
    rank = f" · rank {mgr['overall_rank']:,}" if mgr.get("overall_rank") else ""
    console.print(f"[bold]{title}[/]{rank} · planning GW{s.planning_gw}")
    console.print(
        f"[dim]Free transfers {plan.team_state.free_transfers} ({plan.sources['free_transfers']}) · "
        f"bank £{plan.team_state.bank / 10:.1f}m ({plan.sources['bank']}) · "
        f"budget £{plan.team_state.total_budget / 10:.1f}m[/]"
    )
    avail = [f"{c['label']} (≤GW{c['window'][1]})" for c in s.chips if c["status"] == "available"]
    console.print(f"[dim]Chips available: {', '.join(avail) or 'none'}[/]")
    locked = ", ".join(p["name"] for p in mem.get("locked", []))
    banned = ", ".join(p["name"] for p in mem.get("banned", []))
    if locked or banned:
        console.print(f"[dim]Locked: {locked or '—'} · Banned: {banned or '—'}[/]")
    for note in s.notes + s.state.notes:
        console.print(f"[dim]· {note}[/]")
    for n in mem.get("notes", []):
        console.print(f"[dim]· Note: {n['text']}[/]")


def _print_recommendation(plan: Plan) -> None:
    rec, players, fc = plan.rec, plan.setup.players, plan.forecast.set_index("player_id")
    name = dict(zip(players["id"], players["web_name"]))
    pos = dict(zip(players["id"], players["element_type"]))
    team = dict(zip(players["id"], players["team_id"]))
    short = dict(zip(plan.setup.teams["id"], plan.setup.teams["short_name"]))
    opp = engine.next_opponents(plan.setup.fixtures, plan.setup.teams, rec.next_gw or plan.setup.planning_gw)

    if rec.transfers:
        t = Table(title="Recommended Transfers", show_lines=True)
        for col, kw in [("Pos", {}), ("OUT", {"style": "red"}), ("Sell", {"justify": "right"}),
                        ("IN", {"style": "green"}), ("Buy", {"justify": "right"}),
                        ("ΔxPts next", {"justify": "right"}), ("ΔxPts horizon", {"justify": "right"})]:
            t.add_column(col, **kw)
        for tr in rec.transfers:
            t.add_row(tr.position, tr.sell_name, f"£{tr.sell_price:.1f}m", tr.buy_name,
                      f"£{tr.buy_price:.1f}m", f"{tr.ep_gain_next:+.1f}", f"{tr.ep_gain_horizon:+.1f}")
        console.print(t)
    else:
        console.print("[green]No transfers recommended. Save the free transfer.[/]")

    gw = f"GW{rec.next_gw}" if rec.next_gw else "Next GW"
    xi = Table(title=f"Starting XI – {gw}")
    for col, kw in [("Pos", {}), ("Player", {}), ("Opp", {}), ("Mins", {"justify": "right"}),
                    ("xG/90", {"justify": "right"}), ("xA/90", {"justify": "right"}),
                    ("DC%", {"justify": "right"}), ("CS%", {"justify": "right"}),
                    ("Returns", {"justify": "right"}), ("Ret%", {"justify": "right"}),
                    (f"xPts {gw}", {"justify": "right", "style": "bold"}),
                    ("xPts horizon", {"justify": "right"}), ("", {})]:
        xi.add_column(col, **kw)

    def row(pid):
        f = fc.loc[pid] if pid in fc.index else {}
        role = "(C)" if pid == rec.captain_id else ("(V)" if pid == rec.vice_captain_id else "")
        return [POS.get(pos.get(pid, 0), "?"), f"{name.get(pid, pid)} [dim]{short.get(team.get(pid), '')}[/]",
                opp.get(team.get(pid), "—"), f"{f.get('exp_minutes', 0):.0f}",
                f"{f.get('xg90', 0):.2f}", f"{f.get('xa90', 0):.2f}",
                f"{f.get('dc_rate', 0) * 100:.0f}" if pos.get(pid) != 1 else "",
                f"{f.get('cs_next', 0) * 100:.0f}",
                f"{int(f.get('returns', 0))}/{int(f.get('apps', 0))}" if f.get('apps', 0) else "",
                f"{f.get('p_return_next', 0) * 100:.0f}", f"{f.get('expected_points_next', 0):.1f}",
                f"{f.get('total_expected_points', 0):.1f}", role]

    for pid in rec.starting_xi:
        xi.add_row(*row(pid))
    xi.add_section()
    for pid in rec.bench_order:
        xi.add_row(*[f"[dim]{c}[/]" for c in row(pid)])
    console.print(xi)
    console.print("[dim]Bench order as listed (GK slot first). DC% = chance of defensive-contribution "
                  "points in a 60+ min game; CS% = clean-sheet chance; Returns = games with a goal, "
                  "assist, clean sheet (GK/DEF) or DC points / games played; Ret% = chance of a "
                  "return next GW.[/]")

    summary = (
        f"Projected {gw}: [bold]{rec.next_gw_points:.1f}[/] (XI + captain)\n"
        f"vs. no transfers, {gw}: [bold]{rec.expected_points_delta:+.1f}[/]"
    )
    if rec.horizon_delta is not None:
        summary += f"\nvs. no transfers, horizon: [bold]{rec.horizon_delta:+.1f}[/]"
    summary += f"\nTransfer hits: {rec.transfer_cost} pts"
    console.print(Panel(summary, title="Summary"))
    console.print(Panel("\n".join(plan.chip_advice), title="Chip outlook", border_style="magenta"))
    console.print(Panel(rec.rationale, title="Rationale", border_style="blue"))


# -- league -------------------------------------------------------------------

SHORT_CHIP = {"Triple Captain": "TC", "Bench Boost": "BB", "Free Hit": "FH", "Wildcard": "WC"}


@cli.command()
@plan_options
@click.option("--league-id", envvar="FPL_LEAGUE_ID", type=int, default=None,
              help="Classic league id (default: your first private league).")
@click.option("--rival", default=None, help="Rival team name to compare with (default: leader, "
                                             "or the closest chaser if you lead).")
@click.pass_context
def league(ctx: click.Context, league_id: int | None, rival: str | None, **kwargs) -> None:
    """Mini-league standings, rivals' chips and captains, and you vs a rival."""
    from fpl_agent.league import head_to_head, league_ownership

    setup = sync_setup(ctx, kwargs.pop("manager_id"))
    if league_id and (setup.league is None or setup.league.league_id != league_id):
        engine.load_league(setup, league_id)
    lg = setup.league
    if lg is None or lg.mine is None:
        raise click.ClickException("No mini-league loaded. " + " ".join(setup.notes))
    with console.status("Optimising…"):
        plan = engine.plan_from_setup(setup, PlanOptions(**kwargs), record=False)
    name = dict(zip(setup.players["id"], setup.players["web_name"]))
    me = lg.mine

    t = Table(title=f"{lg.name} · after GW{lg.gw}")
    for col in ("#", "Team", "Total", f"GW{lg.gw}", "Gap", "Captain", "Chip", "Chips left now"):
        t.add_column(col, justify="right" if col in ("#", "Total", f"GW{lg.gw}", "Gap") else "left")
    for r in lg.rivals:
        style = "bold" if r.entry == lg.me else ""
        t.add_row(str(r.rank), r.team_name, str(r.total), str(r.gw_points), f"{r.total - me.total:+d}",
                  name.get(r.captain, "—"), r.active_chip or "",
                  " ".join(SHORT_CHIP.get(c, c) for c in r.chips_now) or "none",
                  style=style)
    console.print(t)

    others = [r for r in lg.rivals if r.entry != lg.me]
    target = lg.target
    if rival:
        hits = [r for r in others if rival.lower() in r.team_name.lower()]
        if not hits:
            raise click.ClickException(f"No rival matches '{rival}'.")
        target = hits[0]
    if target is None:
        return
    fc = plan.forecast.set_index("player_id")
    h = head_to_head(lg, target.entry, plan.forecast, setup.players, setup.state.squad, plan.result.gameweeks)
    eo = league_ownership(lg).set_index("player_id")["eo_pct"].to_dict()

    def fmt(ids):
        ids = sorted(ids, key=lambda p: -fc.at[p, "total_expected_points"] if p in fc.index else 0)
        return "\n".join(f"{name.get(p)}  {fc.at[p, 'total_expected_points']:.1f} xPts · "
                         f"league EO {eo.get(p, 0):.0f}%" for p in ids if p in fc.index)

    console.print(Panel(
        f"Gap: [bold]{-h.gap:+d}[/] · your edge {h.edge_per_gw:+.1f} xPts/GW over the next "
        f"{len(h.by_gw)} (both squads held) · weekly swing ±{h.weekly_sd:.0f}\n"
        f"Rough chance to finish above {target.team_name}: [bold]{h.p_ahead:.0%}[/] "
        f"({h.remaining} GWs left) · suggested --chase {h.suggested_chase:g}\n"
        f"Shared players: {len(h.shared)}/15. Captains: "
        + ", ".join(f"GW{r.gw} {name.get(r.your_captain)} vs {name.get(r.their_captain)}"
                    for r in h.by_gw.itertuples()),
        title=f"You vs {target.team_name}", border_style="cyan"))
    d = Table(show_header=True)
    d.add_column("Only you have", style="green")
    d.add_column(f"Only {target.team_name} has", style="red")
    d.add_row(fmt(h.mine_only), fmt(h.theirs_only))
    console.print(d)


# -- status & memory ----------------------------------------------------------

@cli.command()
@click.option("--sync", is_flag=True, help="Refresh from the FPL API before showing.")
@_manager_id_option
@click.pass_context
def status(ctx: click.Context, sync: bool, manager_id: int) -> None:
    """Show what the agent remembers: team, transfers, bank, chips, preferences."""
    if sync:
        sync_setup(ctx, manager_id)
    _print_memory(_memory(ctx, manager_id))


def _print_memory(memory: AgentMemory) -> None:
    d = memory.data
    if not memory.has_snapshot:
        console.print("[yellow]Memory is empty. Run `recommend` or `status --sync` first.[/]")
        return
    mgr = d.get("manager", {})
    console.print(f"[bold]{mgr.get('team_name') or 'Your team'}[/] (manager {mgr.get('id')}) · "
                  f"season {d.get('season')} · planning GW{d.get('planning_gw')}")
    rank = f"{mgr['overall_rank']:,}" if mgr.get("overall_rank") else "—"
    console.print(f"[dim]Synced {d.get('synced_at')} via {d.get('synced_source')} · "
                  f"overall {mgr.get('overall_points', '—')} pts, rank {rank}[/]")

    t = Table(title="Squad")
    for col in ("Pos", "Player", "Team", "Bought", "Sell", "Now"):
        t.add_column(col, justify="right" if col in ("Bought", "Sell", "Now") else "left")
    order = {"GK": 1, "DEF": 2, "MID": 3, "FWD": 4}
    fmt = lambda v: f"£{v / 10:.1f}m" if v else "—"  # noqa: E731
    for p in sorted(d["squad"], key=lambda p: order.get(p["pos"], 9)):
        t.add_row(p["pos"], p["name"], p["team"], fmt(p.get("purchase_price")),
                  fmt(p["selling_price"]), fmt(p["now_cost"]))
    console.print(t)

    overrides = d.get("overrides", {})
    ft = d.get("free_transfers")
    ft_line = f"{ft}" + (f" → override {overrides['free_transfers']['value']}" if "free_transfers" in overrides else "")
    bank = d.get("bank") or 0
    bank_line = f"£{bank / 10:.1f}m" + (f" → override £{overrides['bank']['value'] / 10:.1f}m"
                                         if "bank" in overrides else "")
    console.print(f"Free transfers: [bold]{ft_line}[/] · Bank: [bold]{bank_line}[/]")

    c = Table(title="Chips")
    for col in ("Chip", "Window", "Status"):
        c.add_column(col)
    style = {"available": "green", "played": "dim", "expired": "red", "upcoming": "cyan"}
    for chip in d.get("chips", []):
        st = chip["status"] + (f" (GW{chip['event']})" if chip.get("event") else "")
        c.add_row(chip["label"], f"GW{chip['window'][0]}–{chip['window'][1]}",
                  f"[{style.get(chip['status'], '')}]{st}[/]")
    console.print(c)

    if d.get("locked") or d.get("banned"):
        console.print("Locked: " + (", ".join(p["name"] for p in d["locked"]) or "—"))
        console.print("Banned: " + (", ".join(p["name"] for p in d["banned"]) or "—"))
    for i, n in enumerate(d.get("notes", [])):
        console.print(f"Note {i}: {n['text']} [dim]({n['added_at'][:10]})[/]")
    leagues = [lg for lg in mgr.get("leagues", []) if lg.get("private", True)]
    if leagues:
        console.print("Mini-leagues: " + ", ".join(f"{lg['name']} (#{lg['rank']})" for lg in leagues))
    if d.get("recommendations"):
        last = d["recommendations"][-1]
        moves = ", ".join(f"{t['out']} → {t['in']}" for t in last["transfers"]) or "no transfers"
        console.print(f"[dim]Last recommendation (GW{last['gw']}, {last['created_at'][:16]}): "
                      f"{moves}; captain {last['captain']}.[/]")
    console.print(f"[dim]Memory file: {memory.path.resolve()}[/]")


@cli.group()
@_manager_id_option
@click.pass_context
def memory(ctx: click.Context, manager_id: int) -> None:
    """Edit what the agent remembers about a team (overrides, locked/banned players, notes)."""
    ctx.obj["manager_id"] = manager_id


def _load_players(ctx) -> pd.DataFrame:
    store = FPLStore(db_path=ctx.obj["db"])
    try:
        players = store.players_df()
        teams = store.teams_df()
    finally:
        store.close()
    if players.empty:
        raise click.ClickException("No player data cached. Run `recommend` or `refresh` first.")
    return players.merge(teams[["id", "short_name"]].rename(columns={"id": "team_id"}),
                         on="team_id", how="left")

def find_player(players: pd.DataFrame, query: str) -> tuple[int, str]:
    return engine.find_player(players, query)


def _planning_gw(mem: AgentMemory, ctx) -> int:
    gw = mem.data.get("planning_gw")
    if gw:
        return int(gw)
    store = FPLStore(db_path=ctx.obj["db"])
    try:
        return store.current_gameweek() + 1
    finally:
        store.close()


@memory.command("set-ft")
@click.argument("count", type=click.IntRange(0, 5))
@click.option("--reason", default="", help="Why (e.g. 'made 1 transfer already').")
@click.pass_context
def memory_set_ft(ctx, count: int, reason: str) -> None:
    """Remember free transfers for the next deadline (expires after it)."""
    mem = _memory(ctx, ctx.obj["manager_id"])
    gw = _planning_gw(mem, ctx)
    mem.set_override("free_transfers", count, gw, reason)
    mem.save()
    console.print(f"Free transfers for GW{gw} set to {count}.")


@memory.command("set-bank")
@click.argument("amount", type=float)
@click.option("--reason", default="")
@click.pass_context
def memory_set_bank(ctx, amount: float, reason: str) -> None:
    """Remember the bank (in £m) for the next deadline (expires after it)."""
    mem = _memory(ctx, ctx.obj["manager_id"])
    gw = _planning_gw(mem, ctx)
    mem.set_override("bank", int(round(amount * 10)), gw, reason)
    mem.save()
    console.print(f"Bank for GW{gw} set to £{amount:.1f}m.")


@memory.command("clear-overrides")
@click.pass_context
def memory_clear_overrides(ctx) -> None:
    """Forget free-transfer and bank overrides."""
    mem = _memory(ctx, ctx.obj["manager_id"])
    mem.clear_overrides()
    mem.save()
    console.print("Overrides cleared.")


@memory.command("lock")
@click.argument("players", nargs=-1, required=True)
@click.pass_context
def memory_lock(ctx, players: tuple[str, ...]) -> None:
    """Keep (or force-buy) these players in every plan."""
    _set_pref(ctx, players, "lock")


@memory.command("ban")
@click.argument("players", nargs=-1, required=True)
@click.pass_context
def memory_ban(ctx, players: tuple[str, ...]) -> None:
    """Never buy these players (and sell them if owned)."""
    _set_pref(ctx, players, "ban")


@memory.command("unlock")
@click.argument("players", nargs=-1, required=True)
@click.pass_context
def memory_unlock(ctx, players: tuple[str, ...]) -> None:
    """Remove players from the locked/banned lists."""
    _set_pref(ctx, players, "unlock")


def _set_pref(ctx, queries: tuple[str, ...], action: str) -> None:
    mem = _memory(ctx, ctx.obj["manager_id"])
    players = _load_players(ctx)
    for q in queries:
        pid, name = find_player(players, q)
        if action == "lock":
            mem.lock(pid, name)
            console.print(f"Locked {name}.")
        elif action == "ban":
            mem.ban(pid, name)
            console.print(f"Banned {name}.")
        else:
            console.print(f"{'Removed' if mem.unlock(pid) else 'No preference for'} {name}.")
    mem.save()


@memory.command("note")
@click.argument("text", required=False)
@click.option("--remove", type=int, default=None, help="Delete note by number (see `status`).")
@click.pass_context
def memory_note(ctx, text: str | None, remove: int | None) -> None:
    """Add a free-text note (e.g. 'Saving Free Hit for the GW blank')."""
    mem = _memory(ctx, ctx.obj["manager_id"])
    if remove is not None:
        try:
            gone = mem.remove_note(remove)
        except IndexError:
            raise click.ClickException(f"No note {remove}.")
        console.print(f"Removed: {gone['text']}")
    elif text:
        mem.add_note(text)
        console.print("Noted.")
    else:
        raise click.UsageError("Give note text or --remove N.")
    mem.save()


@memory.command("show")
@click.pass_context
def memory_show(ctx) -> None:
    """Same as `status` (no sync)."""
    _print_memory(_memory(ctx, ctx.obj["manager_id"]))


# -- backtest -----------------------------------------------------------------

@cli.command()
@click.option("--horizon", type=click.IntRange(1, 6), default=3, show_default=True)
@click.option("--windows", type=click.IntRange(1, 20), default=4, show_default=True,
              help="Number of past cutoffs to test.")
@click.pass_context
def backtest(ctx: click.Context, horizon: int, windows: int) -> None:
    """Measure forecast accuracy on gameweeks already played."""
    store = FPLStore(db_path=ctx.obj["db"])
    try:
        players, history = store.players_df(), store.player_history_df()
        fixtures, teams = store.fixtures_df(), store.teams_df()
        scoring, gw = store.scoring_rules(), store.current_gameweek()
    finally:
        store.close()
    if history.empty:
        raise click.ClickException("No history cached. Run `refresh` first.")
    last_done = gw - 1 if not fixtures[fixtures["event"] == gw]["finished"].fillna(0).all() else gw
    cutoffs = [c for c in range(last_done - horizon - windows + 1, last_done - horizon + 1) if c >= 3]
    if not cutoffs:
        raise click.ClickException("Not enough completed gameweeks to backtest yet.")
    with console.status("Backtesting…"):
        res = run_backtest(players, history, fixtures, teams, scoring, cutoffs, horizon)
    t = Table(title=f"Backtest: cutoffs GW{cutoffs[0]}–{cutoffs[-1]}, predicting {horizon} GWs ahead")
    for col in res.columns:
        t.add_column(col)
    for r in res.itertuples(index=False):
        t.add_row(*[str(v) for v in r])
    console.print(t)
    if not res.empty:
        m = res.set_index("model")
        mae_m, mae_b = m.at["xpts", "mae"], m.at["ppg_baseline", "mae"]
        top = [c for c in res.columns if c.startswith("top")][0]
        console.print(
            f"Typical miss: [bold]{mae_m:.1f}[/] pts per player-week vs {mae_b:.1f} for "
            f"'each player scores his average so far'. The model's top picks really scored "
            f"[bold]{m.at['xpts', top]:.1f}[/] pts each vs {m.at['ppg_baseline', top]:.1f}.")
    console.print("[dim]Lower MAE and higher correlation are better. topN_actual_avg is the real "
                  "average score of the model's top picks each gameweek.[/]")

# -- backtest-chase -----------------------------------------------------------

@cli.command("backtest-chase")
@click.option("--levels", default="0,0.02,0.05,0.1", show_default=True,
              help="Comma-separated chase settings to compare.")
@click.pass_context
def backtest_chase(ctx: click.Context, levels: str) -> None:
    """Test the chase setting walk-forward: spread model and what it costs."""
    from fpl_agent.optimizer.chase_backtest import run_chase_backtest
    store = FPLStore(db_path=ctx.obj["db"])
    try:
        players, history = store.players_df(), store.player_history_df()
        fixtures, teams = store.fixtures_df(), store.teams_df()
        scoring, gw = store.scoring_rules(), store.current_gameweek()
    finally:
        store.close()
    last_done = gw - 1 if not fixtures[fixtures["event"] == gw]["finished"].fillna(0).all() else gw
    weeks = list(range(4, last_done + 1))
    if len(weeks) < 3:
        raise click.ClickException("Not enough completed gameweeks to backtest yet.")
    chase_levels = tuple(float(v) for v in levels.split(","))
    with console.status("Backtesting chase…"):
        out = run_chase_backtest(players, history, fixtures, teams, scoring, weeks, chase_levels)
    for key, title in (("summary", "Fresh £100m XI per week, by chase setting"),
                       ("pairs", "Pair correlations of forecast errors, same match")):
        df = out[key]
        t = Table(title=title)
        for col in df.columns:
            t.add_column(str(col))
        for r in df.itertuples(index=False):
            t.add_row(*[str(v) for v in r])
        console.print(t)
    console.print("[dim]predicted_sd vs realised_sd (and z_sd near 1) check the spread model; xpts "
                  "is what chasing costs. 'actual' over a handful of weeks is mostly noise.[/]")

# -- hypotheses ---------------------------------------------------------------

@cli.command()
@click.option("--log", "log_path", type=click.Path(dir_okay=False), default=None,
              help="Results log (default: hypothesis_log.json next to the database).")
@click.pass_context
def hypotheses(ctx: click.Context, log_path: str | None) -> None:
    """Re-test open hypotheses on every completed gameweek and log the result.

    Run after each gameweek (after `recommend` or the web app has synced the data)
    to see whether the evidence is building or fading.
    """
    store = FPLStore(db_path=ctx.obj["db"])
    try:
        players, history = store.players_df(), store.player_history_df()
        fixtures, teams = store.fixtures_df(), store.teams_df()
        scoring, gw = store.scoring_rules(), store.current_gameweek()
    finally:
        store.close()
    if history.empty:
        raise click.ClickException("No history cached. Run `recommend` first to sync.")
    last_done = gw - 1 if not fixtures[fixtures["event"] == gw]["finished"].fillna(0).all() else gw
    cutoffs = list(range(hyp.MIN_CUTOFF, last_done))
    if not cutoffs:
        raise click.ClickException("Not enough completed gameweeks yet.")
    with console.status(f"Testing on GW{cutoffs[0] + 1}–{last_done}…"):
        preds = hyp.return_predictions(players, history, fixtures, teams, scoring, cutoffs)
        res = hyp.check_outliers_in_tight_games(preds)
        res2 = hyp.check_attacker_fixture_sensitivity(
            hyp.fixture_effect_predictions(players, history, fixtures, teams, scoring, cutoffs))
    log_path = log_path or str(Path(ctx.obj["db"]).resolve().parent / "hypothesis_log.json")
    trend = hyp.log_result(log_path, res, last_done)
    trend2 = hyp.log_result(log_path, res2, last_done)
    _print_h1(res, trend)
    console.print()
    _print_h2(res2, trend2)
    console.print(f"[dim]Logged to {log_path}[/]")


_VERDICT_COLOUR = {"supported": "green", "contradicted": "red"}


def _print_h1(res: dict, trend: list[dict]) -> None:

    console.print(f"[bold]H1 · outliers in tight games[/]  [dim]{hyp.H1_TEXT}[/]")
    if "table" not in res:
        console.print(f"[yellow]{res['verdict']}[/] ({res['n']} player-weeks)")
        return
    t = Table(title=f"MID/FWD, GW{res['gameweeks'][0]}–{res['gameweeks'][1]} "
                    f"({res['n']} player-weeks)")
    for col in ("Fixture", "Players", "Predicted", "Actual", "Actual ÷ predicted", "n"):
        t.add_column(col, justify="left" if col in ("Fixture", "Players") else "right")
    for r in res["table"]:
        t.add_row(r["fixture"], r["profile"], f"{r['predicted']:.0%}", f"{r['actual']:.0%}",
                  f"{r['ratio']:.2f}", f"{int(r['n'])}")
    console.print(t)
    ci = lambda k: f"[{res[k + '_ci'][0]:+.2f}, {res[k + '_ci'][1]:+.2f}]"  # noqa: E731
    colour = _VERDICT_COLOUR.get(res["verdict"], "yellow")
    console.print(
        f"Hard fixtures, fringe − star: [bold]{res['hard_gap']:+.2f}[/] {ci('hard_gap')}  (H1 expects > 0)\n"
        f"Easy fixtures, fringe − star: [bold]{res['easy_gap']:+.2f}[/] {ci('easy_gap')}  (H1 expects < 0)\n"
        f"Difference (headline):        [bold]{res['interaction']:+.2f}[/] {ci('interaction')}  "
        f"→ [{colour}]{res['verdict']}[/]")
    console.print("[dim]Brackets are 95% intervals. 'Supported' needs the whole interval above 0.[/]")
    if len(trend) > 1:
        console.print("Trend: " + " · ".join(
            f"GW{e['through_gw']} {e.get('interaction', float('nan')):+.2f} ({e['verdict']})"
            for e in trend[-8:]))


def _print_h2(res: dict, trend: list[dict]) -> None:
    console.print(f"[bold]H2 · attackers follow the fixture[/]  [dim]{hyp.H2_TEXT}[/]")
    if "table" not in res:
        console.print(f"[yellow]{res['verdict']}[/] ({res['n']} player-weeks)")
        return
    t = Table(title=f"MID/FWD by the model's fixture effect, GW{res['gameweeks'][0]}–"
                    f"{res['gameweeks'][1]} ({res['n']} player-weeks)")
    for col in ("Fixture", "Fixture effect", "Predicted", "Actual", "n"):
        t.add_column(col, justify="left" if col == "Fixture" else "right")
    for r in res["table"]:
        t.add_row(r["fixture"], f"{r['mean_fixture']:+.2f}", f"{r['predicted']:.2f}",
                  f"{r['actual']:.2f}", f"{int(r['n'])}")
    console.print(t)
    ci = res["slope_ci"]
    colour = _VERDICT_COLOUR.get(res["verdict"], "yellow")
    console.print(f"Real points move [bold]{res['slope']:.2f}×[/] the model's fixture effect "
                  f"[{ci[0]:.2f}, {ci[1]:.2f}]  (H2 expects > 1) → [{colour}]{res['verdict']}[/]")
    if "gk_def_slope" in res:
        g = res["gk_def_slope_ci"]
        console.print(f"[dim]GK/DEF for comparison: {res['gk_def_slope']:.2f}× [{g[0]:.2f}, {g[1]:.2f}][/]")
    console.print("[dim]1.00 = the model's fixture swing is the right size. "
                  "'Supported' needs the whole interval above 1.[/]")
    if len(trend) > 1:
        console.print("Trend: " + " · ".join(
            f"GW{e['through_gw']} {e.get('slope', float('nan')):.2f}× ({e['verdict']})"
            for e in trend[-8:]))


# -- track & shadow -----------------------------------------------------------

def _next_deadline_gw(ctx) -> tuple[int, str]:
    """The next gameweek whose deadline hasn't passed, and that deadline (UTC ISO)."""
    from datetime import datetime, timezone
    store = FPLStore(db_path=ctx.obj["db"])
    try:
        gws = store.gameweeks_df()
    finally:
        store.close()
    now = datetime.now(timezone.utc).isoformat()
    ahead = gws[gws["deadline_time"].fillna("") > now].sort_values("id")
    if ahead.empty:
        raise click.ClickException("No deadlines left this season.")
    r = ahead.iloc[0]
    return int(r["id"]), str(r["deadline_time"])


def _max_ft(ctx) -> int:
    store = FPLStore(db_path=ctx.obj["db"])
    try:
        return store.max_free_transfers()
    finally:
        store.close()


def _shadow_player(players: pd.DataFrame, query: str, prefer: list[int] | None = None) -> int:
    """A player by name or id; an ambiguous name is settled by *prefer* (e.g. the squad)."""
    try:
        return find_player(players, query)[0]
    except EngineError:
        if prefer:
            pool = players[players["id"].isin(prefer)]
            try:
                return find_player(pool, query)[0]
            except EngineError:
                pass
        raise


def _load_shadow(mem: AgentMemory) -> Shadow:
    if not mem.data.get("shadow"):
        raise click.ClickException("No shadow team yet. Start one with `shadow start`.")
    return Shadow(mem.data["shadow"])


def _saw_model(mem: AgentMemory, gw: int) -> bool:
    return any(r.get("gw") == gw for r in mem.data.get("recommendations", []))


@cli.group()
@_manager_id_option
@click.pass_context
def shadow(ctx: click.Context, manager_id: int) -> None:
    """Your own team without the model, kept locally, to measure what the model gains.

    Enter your own picks before each deadline, before looking at the model's advice.
    """
    ctx.obj["manager_id"] = manager_id


@shadow.command("start")
@click.option("--force", is_flag=True, help="Replace an existing shadow team.")
@click.pass_context
def shadow_start(ctx: click.Context, force: bool) -> None:
    """Copy your account as it stands now; the shadow plays from the next deadline."""
    mid = ctx.obj["manager_id"]
    setup = sync_setup(ctx, mid)
    mem = setup.memory
    if mem.data.get("shadow") and not force:
        raise click.ClickException("A shadow team already exists. Use --force to start over.")
    gw, _ = _next_deadline_gw(ctx)
    last = gw - 1
    lineup = lineup_from_picks(FPLClient().get_manager_picks(mid, last))
    st = setup.state
    bought = {p: int(st.purchase_prices.get(p, st.selling_prices.get(p, 0))) for p in st.squad}
    sh = Shadow.start(gw, lineup, bought, st.bank, st.free_transfers)
    mem.data["shadow"] = sh.data
    mem.save()
    console.print(f"Shadow team started from your GW{last} squad; it plays from GW{gw}. "
                  f"Bank £{st.bank / 10:.1f}m, {st.free_transfers} free transfer(s).")
    console.print("Before each deadline, and before looking at the model: `shadow transfer`, "
                  "`shadow lineup`, then `shadow show` to check.")


@shadow.command("show")
@click.pass_context
def shadow_show(ctx: click.Context) -> None:
    """The shadow team for the next deadline."""
    mem = _memory(ctx, ctx.obj["manager_id"])
    sh, players = _load_shadow(mem), _load_players(ctx)
    gw, deadline = _next_deadline_gw(ctx)
    mft = _max_ft(ctx)
    st = sh.state_before(gw, mft)
    wk = sh.data["weeks"].get(str(gw))
    lu = sh.lineup(gw, mft)
    squad, bank = sh.squad_now(gw, mft)
    info = players.set_index("id")
    name = lambda p: f"{info.at[p, 'web_name']} ({info.at[p, 'short_name']})" if p in info.index else str(p)  # noqa: E731
    t = Table(title=f"Shadow team · GW{gw} (deadline {deadline[:16].replace('T', ' ')} UTC)")
    for col in ("", "Pos", "Player", "Price"):
        t.add_column(col)
    for i, p in enumerate(lu.xi + lu.bench):
        tag = "C" if p == lu.captain else "V" if p == lu.vice else ""
        t.add_row("bench" if i >= 11 else "", POS.get(int(info.at[p, "element_type"]), "?"),
                  name(p) + (f" [bold]({tag})[/]" if tag else ""), f"£{info.at[p, 'now_cost'] / 10:.1f}m")
    console.print(t)
    moves = wk["transfers"] if wk else []
    console.print(f"Transfers this week: {', '.join(f'{name(o)} → {name(i)}' for o, i, *_ in moves) or 'none'}"
                  f" · free transfers {st['ft']} · hits {sh.hits(gw, mft)} · bank £{bank / 10:.1f}m")
    if wk and wk.get("saw_model"):
        console.print("[yellow]Entered after a logged recommendation for this week: "
                      "it may lean toward the model.[/]")
    if not wk:
        console.print("[dim]No entry yet: last week's lineup, no transfers.[/]")


@shadow.command("transfer")
@click.argument("out_player")
@click.argument("in_player")
@click.pass_context
def shadow_transfer(ctx: click.Context, out_player: str, in_player: str) -> None:
    """Sell OUT_PLAYER and buy IN_PLAYER for the next deadline (today's prices)."""
    mem = _memory(ctx, ctx.obj["manager_id"])
    sh, players = _load_shadow(mem), _load_players(ctx)
    gw, _ = _next_deadline_gw(ctx)
    mft = _max_ft(ctx)
    squad, _ = sh.squad_now(gw, mft)
    out = _shadow_player(players, out_player, squad)
    inn = _shadow_player(players, in_player)
    try:
        bank = sh.transfer(gw, out, inn, dict(zip(players["id"], players["element_type"])),
                           dict(zip(players["id"], players["team_id"])),
                           dict(zip(players["id"], players["now_cost"])), mft,
                           saw_model=_saw_model(mem, gw))
    except ShadowError as exc:
        raise click.ClickException(str(exc)) from exc
    mem.save()
    names = dict(zip(players["id"], players["web_name"]))
    console.print(f"GW{gw}: {names[out]} → {names[inn]} · bank £{bank / 10:.1f}m · "
                  f"hits so far {sh.hits(gw, mft)}")


@shadow.command("lineup")
@click.option("--captain", default=None)
@click.option("--vice", default=None)
@click.option("--bench", default=None, help='Four players, GK and then subs in order: "Kinsky,Rogers,Palmer,Calafiori".')
@click.pass_context
def shadow_lineup(ctx: click.Context, captain: str | None, vice: str | None, bench: str | None) -> None:
    """Set the next deadline's captain, vice-captain and bench (the rest start)."""
    mem = _memory(ctx, ctx.obj["manager_id"])
    sh, players = _load_shadow(mem), _load_players(ctx)
    gw, _ = _next_deadline_gw(ctx)
    mft = _max_ft(ctx)
    squad, _ = sh.squad_now(gw, mft)
    pick = lambda q: _shadow_player(players, q.strip(), squad) if q else None  # noqa: E731
    try:
        sh.set_lineup(gw, dict(zip(players["id"], players["element_type"])), mft,
                      captain=pick(captain), vice=pick(vice),
                      bench=[pick(q) for q in bench.split(",")] if bench else None,
                      saw_model=_saw_model(mem, gw))
    except ShadowError as exc:
        raise click.ClickException(str(exc)) from exc
    mem.save()
    ctx.invoke(shadow_show)


@shadow.command("skip")
@click.argument("gameweek", type=int)
@click.option("--reason", default="account didn't follow the model", show_default=True)
@click.option("--undo", "undo_", is_flag=True, help="Count the gameweek again.")
@click.pass_context
def shadow_skip(ctx: click.Context, gameweek: int, reason: str, undo_: bool) -> None:
    """Leave a gameweek out of the comparison, e.g. one where the account didn't follow the model."""
    mem = _memory(ctx, ctx.obj["manager_id"])
    sh = _load_shadow(mem)
    if gameweek < sh.start_gw:
        raise click.ClickException(f"The shadow team plays from GW{sh.start_gw}.")
    if undo_:
        sh.unskip(gameweek)
        console.print(f"GW{gameweek} counts in the comparison again.")
    else:
        sh.skip(gameweek, reason)
        console.print(f"GW{gameweek} left out of the comparison: {reason}.")
    mem.save()


@shadow.command("undo")
@click.pass_context
def shadow_undo(ctx: click.Context) -> None:
    """Clear the next deadline's shadow entry (no transfers, last week's lineup)."""
    mem = _memory(ctx, ctx.obj["manager_id"])
    sh = _load_shadow(mem)
    gw, _ = _next_deadline_gw(ctx)
    sh.undo(gw, _max_ft(ctx))
    mem.save()
    console.print(f"GW{gw} shadow entry cleared.")


@cli.command()
@_manager_id_option
@click.pass_context
def track(ctx: click.Context, manager_id: int) -> None:
    """What the model gained you: your account vs your shadow team, and vs the mini-league."""
    setup = sync_setup(ctx, manager_id)
    mem, fx = setup.memory, setup.fixtures
    if not mem.data.get("shadow"):
        raise click.ClickException("No shadow team yet. Start one with `shadow start`.")
    sh = Shadow(mem.data["shadow"])
    gw = setup.current_gw
    finished = gw if fx[fx["event"] == gw]["finished"].fillna(0).astype(bool).all() else gw - 1
    pos = {int(k): int(v) for k, v in zip(setup.players["id"], setup.players["element_type"])}
    pts = week_points(setup.history)
    mft = setup.max_ft
    lg = setup.league
    mine = lg.mine.weekly if lg and lg.mine else {}

    skip = sh.skipped
    rows = []
    for g in range(sh.start_gw, finished + 1):
        if g not in mine or g not in pts or g in skip:
            continue
        shadow_pts = sh.points(g, pts[g], pos, mft)
        wk = sh.data["weeks"].get(str(g)) or {}
        rows.append((g, mine[g], shadow_pts, bool(wk.get("saw_model")), bool(wk)))
    if not rows:
        console.print(f"Shadow team plays from GW{sh.start_gw}; results appear once it has finished.")
    else:
        t = Table(title=f"Account (model) vs shadow (you) · GW{rows[0][0]}–{rows[-1][0]}")
        for col in ("GW", "Account", "Shadow", "Gain", "Running total", ""):
            t.add_column(col, justify="left" if col == "" else "right")
        run = 0
        for g, a, b, saw, entered in rows:
            run += a - b
            note = ("[yellow]shadow entered after seeing the model[/]" if saw
                    else "" if entered else "[dim]no shadow entry: held last week's team[/]")
            t.add_row(str(g), str(a), str(b), f"{a - b:+d}", f"{run:+d}", note)
        console.print(t)
        m, lo, hi = mean_ci([a - b for _, a, b, *_ in rows])
        ci = f" (95% interval {lo:+.1f} to {hi:+.1f})" if len(rows) > 1 else ""
        verdict = ("" if len(rows) < 2 else " → the model is ahead" if lo > 0
                   else " → you are ahead" if hi < 0 else " → not yet clear")
        console.print(f"Model gain: [bold]{run:+d}[/] over {len(rows)} GW, {m:+.1f} per GW{ci}{verdict}")

    for g in sorted(skip):
        console.print(f"[dim]GW{g} left out: {skip[g]}.[/]")

    if not mine:
        return
    store = FPLStore(db_path=ctx.obj["db"])
    try:
        gws = store.gameweeks_df()
    finally:
        store.close()
    fpl_avg = {int(r.id): int(r.average_score) for r in gws.itertuples()
               if r.finished and pd.notna(r.average_score) and r.average_score}
    baselines = [("FPL overall average", [fpl_avg])] if fpl_avg else []
    if lg and lg.mine:
        baselines.append((f"{lg.name} average", [r.weekly for r in lg.rivals if r.entry != lg.me]))
    if baselines:
        console.print("\n[bold]Before and after the model[/]: your points minus an average, per GW")
    for label, others in baselines:
        res = league_before_after(mine, others, sh.start_gw, set(skip))
        if not res["n_before"]:
            continue
        b, s_ = res["before"], res["since"]
        line = f"  {label}: before (GW{res['by_gw'][0][0]}–{sh.start_gw - 1}) {b[0]:+.1f}"
        if res["n_since"]:
            line += f" · since {s_[0]:+.1f} over {res['n_since']} GW"
        if "change" in res:
            c = res["change"]
            line += f" · change {c[0]:+.1f} (95% interval {c[1]:+.1f} to {c[2]:+.1f})"
        console.print(line)
    if baselines:
        console.print("[dim]  Your own weeks swing a lot, so these can only show a large effect; "
                      "the shadow comparison is the one to trust.[/]")


# -- api ----------------------------------------------------------------------

@cli.command()
@click.option("--host", default="127.0.0.1", show_default=True,
              help="Use 0.0.0.0 to accept connections from other machines.")
@click.option("--port", type=int, default=8000, show_default=True)
@click.option("--reload", is_flag=True, help="Restart on code changes (development).")
@click.pass_context
def api(ctx: click.Context, host: str, port: int, reload: bool) -> None:
    """Serve the JSON API the web app uses (http://localhost:PORT/api/...)."""
    import uvicorn

    os.environ["FPL_DB"] = ctx.obj["db"]
    uvicorn.run("fpl_agent.api:app", host=host, port=port, reload=reload)


# -- Standalone runner --------------------------------------------------------

if __name__ == "__main__":
    cli()
