# How the model works

This is the reference for what every number in the agent means, which stat
feeds which kind of points, and where in the code each piece lives. It is
written so you can change one part without having to reverse-engineer the
rest.

The pipeline has four stages:

```
FPL API ──► data_ingest ──► forecast ──────────────► optimizer ──► planner ──► CLI / API → web
            (SQLite)        team ratings              (MILP)       (rationale,       ▲
                            player profiles                         close calls)     │
                            points per fixture                                       │
                                                              league (rivals) ───────┘
```

1. **Team ratings**: how good each team is at scoring and at not conceding.
2. **Player profiles**: each player's habits (minutes, role, defending, bonus…).
3. **Points per fixture**: habits × fixture, one scoring rule at a time.
4. **Optimiser and league layer**: turn xPts into a squad, then show how that
   squad compares with your rivals'.

---

## 1. Inputs

Everything comes from the official FPL API and is cached in `fpl_agent.db`.

| Table | From | Used for |
|---|---|---|
| `players` | `/bootstrap-static/` | position, team, price, injury flag (`chance_of_playing_next_round`), overall ownership |
| `teams` | `/bootstrap-static/` | FPL's own team strength numbers (early-season prior only) |
| `fixtures` | `/fixtures/` | results, home/away, upcoming opponents, blanks and doubles |
| `player_history` | `/element-summary/{id}/` | **one row per player per match**: minutes, goals, assists, xG, xA, saves, bonus, cards, goals conceded, total points |
| `meta.scoring` | `game_config.scoring` | points per action for this season (e.g. a GK goal = 10) |

Only the **current season** is used. Nothing from past seasons enters the
forecast.

---

## 2. Team ratings (`forecast/team_ratings.py`)

Each team gets two numbers, both scaled so 1.00 is league average:

* **Attack** (`att`): higher means it scores more.
* **Defence** (`dfn`): lower means it concedes less.

Expected goals in a fixture:

```
goals for     λ_for     = μ · att[team] · dfn[opponent] · home factor
goals against λ_against = μ · att[opponent] · dfn[team] / home factor
```

| Stat | Role |
|---|---|
| Team xG per match (sum of players' xG) | 70% of each match's "goals" observation (`XG_WEIGHT`) |
| Actual goals | the other 30% |
| Match date | recent matches count more: ×0.92 per gameweek of age (`DECAY`) |
| Opponent | ratings are solved together, so scoring 3 against a bad defence counts for less |
| FPL team strength | prior worth 4 matches (`PRIOR_MATCHES`); matters only early in the season |
| μ, home factor | league average goals per team-match and home advantage, from this season |

**Feeds:** every goal, assist, clean sheet, goals-conceded and save number below.

*Checked:* using 100% xG was very slightly better than 70% in the walk-forward
test (log-loss 0.6049 vs 0.6067), and changing the recency weight made almost
no difference. Both are within noise after 10 gameweeks, so the defaults stay
until there is more data.

---

## 3. Player profiles (`ExpectedPointsModel.player_profiles`)

Each player's habits, from his own match rows this season.

### Common tools

* **Recency weight.** Rates weight each match by 0.92 per gameweek of age
  (`RATE_DECAY`, half-life about 8 GWs).
* **Shrinkage.** Rates are pulled toward the position average among regulars
  (900+ minutes). The pull is worth 270 minutes of play (`SHRINK_MINUTES`), so a
  player with 90 minutes is mostly "average", and one with 900 is mostly
  himself. The prior is discounted 15% (`PRIOR_DISCOUNT`) because fringe players
  are usually worse than regulars.

### What is measured, and what it is for

| Profile value | Built from | Feeds |
|---|---|---|
| `p_play`, `p60`, `exp_minutes` | minutes in the team's last 6 matches, weighted 0.8 per match back (`MINUTES_WINDOW`, `MINUTES_DECAY`) | appearance points; scales everything else; clean sheets need 60+ |
| **`xg_share`** | Σ his xG ÷ Σ (team xG × his minutes/90): his share of the team's chances while he's on the pitch | **goals** |
| **`xa_share`** | the same with xA | **assists** |
| **`finish90`** | recent (goals − xG) per 90, shrunk toward 0 | small adjustment to **goals** |
| `dc_rate` | share of his 60+ minute matches where he earned defensive-contribution points (shrinkage: 4 matches, `SHRINK_MATCHES`) | **DC points** |
| `saves90` | saves per 90 | **save points** (GK) |
| `bonus90` | bonus points per 90 | **bonus** |
| `yc90` | yellow cards per 90 | **card deductions** |
| `xg90`, `xa90` | plain xG/xA per 90 | display only |
| `variance` | variance of his last 8 scores | display only |
| **`return_rate`** | share of his appearances with a return, recency-weighted, shrunk toward the position average by 4 appearances (`RETURN_SHRINK`) | **chance of a return**, consistency preference |
| `returns`, `apps`, `return_streak`, `blanks_last4` | raw counts: "returned 9/11", "6 in a row", "2 blanks in last 4" | display, rationale |

**Why role share instead of xG/90.** A player's xG/90 mixes two things: his
role (how much of the team's attack goes through him) and how good the team's
recent opponents were. Share separates them: the role comes from his own
history, and the fixture comes from team ratings. It also notices role changes
sooner (Evanilson went from about 5% to about 38% of Bournemouth's chances
during GW1–8). On accuracy alone it tested about the same as xG/90.

**Finishing.** Over this season's data, about 60% of a player's extra xG
carried into the next three gameweeks, but only 10–15% of his finishing above
xG did. The model carries 15% (`FINISH_WEIGHT`). Raising it to 30% made the
backtest worse.

**Returns and consistency.** A *return* is a match where he did more than
turn up: a goal, an assist, a clean sheet (GK/DEF with 60+ minutes) or
defensive-contribution points. Anything else he played in is a *blank*.
A MID's 1-point clean sheet, bonus on its own and GK save points don't count.
xPts is an average, so it can't tell a player who returns most weeks from one
who has a few big weeks between blank spells. Return rate measures that.

In the walk-forward test, return rate did **not** predict extra points once
xPts was known (correlation with the forecast's error: 0.01). It **did**
predict *whether* a player returns: among the highest-xPts fifth, players
with high return rates returned next week 63% of the time, and those with low
rates 35%. So it is kept as a separate number, not folded into xPts.

**Defensive contribution detection.** FPL's history doesn't say directly when
DC points were awarded. The model rebuilds each match's points from every other
rule; the leftover +2 is the DC bonus (`defensive_points_earned`). This works
whatever the thresholds are.

---

## 4. Points per fixture (`ExpectedPointsModel._fixture_points`)

For one player in one fixture, with `frac = exp_minutes / 90`,
`λ_for`/`λ_against` from team ratings, and points per action from the season's
scoring rules:

| Points | Formula | Uses |
|---|---|---|
| Appearance | `p_play × 1 + p60 × (2 − 1)` | minutes |
| Goals | `max(0, xg_share × λ_for × frac + 0.15 × finish90 × frac × att_mult) × pts per goal` | role, finishing form, team attack, opponent defence |
| Assists | `xa_share × λ_for × frac × 3` | role, team attack, opponent defence |
| Clean sheet | `p60 × P(0 conceded) × CS pts` | team defence, opponent attack |
| Goals conceded | `−1 × E[⌊GA/2⌋]` with GA scaled by `frac` (GK/DEF) | team defence, opponent attack |
| Saves (GK) | `E[⌊saves/3⌋]`, saves = `saves90 × frac × (λ_against ÷ team's usual λ_against)` | saves rate, opponent attack |
| Defensive contribution | `dc_rate × p60 × 2` | DC rate, minutes |
| Bonus | `bonus90 × frac × fixture factor`; attackers: √(attack multiplier), GK/DEF: √(CS chance ÷ usual CS chance) | bonus rate, fixture |
| Cards | `yc90 × frac × −1` | card rate |

`att_mult` = how much easier this fixture is to score in than the team's
average fixture.

**Clean sheets use a negative binomial, not Poisson.** `P(0 conceded) =
(k / (k + λ))^k` with `k = 4` (`CS_DISPERSION`). Poisson assumes the team's
true concession rate is known exactly. It isn't, and that uncertainty makes
clean sheets (and heavy defeats) more common than Poisson says. In the
walk-forward test Poisson predicted a 23.8% clean-sheet rate when the real rate
was 28.3%, with weak defences worst (16% predicted, 30% actual). With k = 4 the
average is right, and GK/DEF under-prediction fell from −0.47 to −0.33 points
per player-week. Goals conceded uses the same distribution.

**Chance of a return** (`p_return_gw{N}`, `_return_chance`). Both parts
depend on the opponent:

* **Fixture model** (25%, `RETURN_MODEL_WEIGHT`): P(no return) =
  exp(−(attacking + defensive)), where attacking = his share × his team's
  expected goals in this fixture, and defensive = clean sheet (GK/DEF) + DC.
* **His own return rate** (75%), adjusted for the opponent: his rate is
  turned into a hazard (−ln(1 − rate)) and scaled by this fixture's hazard
  ÷ his hazard in an average fixture. A striker away at the best defence
  gets less; a defender facing a weak attack gets more, through the
  clean-sheet odds. The same team-rating λ drives both sides of a match, so
  one team's clean-sheet odds and the other team's attackers move together.

Then × chance he plays, combined over a double, × availability. E.g. at
GW11: Evanilson 68% at home to Coventry, 47% away at Arsenal; Haaland 36%
away at Arsenal, 58% at home to Chelsea.

Tested walk-forward (MID/FWD, fixture tiers by team expected goals):

| Fixture | Actual | Before (only the 25% part saw the opponent) | Now |
|---|---|---|---|
| Hard | 24.0% | 23.8% | 21.7% |
| Average | 24.8% | 25.0% | 25.0% |
| Easy | 28.3% | 23.9% | 26.0% |

Overall log-loss is the same (0.590 vs 0.589); the adjusted version is kept
because it follows the fixture, which the unadjusted one didn't. The fixture
part alone under-predicts (22% vs 32% actual), mostly because FPL awards more
assists than xA implies, so it gets only 25%.

**Per gameweek:** blank = 0, double = sum of both fixtures. Then × availability:
`chance_of_playing_next_round` for the next GW, recovering linearly to 100% over
4 GWs (`RECOVERY_GWS`); players who left the club = 0.

**Players with no minutes this season** fall back to FPL's own `ep_next`.

### Where to change what

| To change… | Edit |
|---|---|
| how much recent form counts | `RATE_DECAY`, `MINUTES_DECAY`, `MINUTES_WINDOW` (`expected_points.py`), `DECAY` (`team_ratings.py`) |
| how fast small samples are trusted | `SHRINK_MINUTES`, `SHRINK_MATCHES`, `PRIOR_DISCOUNT` |
| how much hot finishing is trusted | `FINISH_WEIGHT` |
| clean-sheet odds | `CS_DISPERSION` (lower = more spread; very large = Poisson) |
| xG vs goals for team strength | `XG_WEIGHT` |
| early-season reliance on FPL's strengths | `PRIOR_MATCHES` |
| what counts as a return | `returned()` |
| fixture vs own record in the chance of a return | `RETURN_MODEL_WEIGHT` |
| how much the optimiser prefers steady returners | `consistency` (`--consistency`, web app Options slider; `CONSISTENCY` in `milp.py`) |
| how players in one match move together | `PAIR_CORR`, `VAR_BASE`, `VAR_SLOPE` (`correlation.py`) |
| chasing / protecting a lead | `chase` (`--chase`, web app Options "Chase or protect"; suggested on the League page) |
| a new scoring rule | add a line in `_fixture_points` and a profile rate in `player_profiles` |

Always re-run the backtest after a change (`python fpl_agent.py backtest`).

---

## 5. Optimiser (`optimizer/milp.py`)

A mixed-integer program chooses the 15-man squad, XI and captain for every
gameweek in the horizon:

```
maximise  Σ_gw 0.85^k · Σ_player xPts · (in XI + is captain + 0.1 × on bench)
          + consistency · Σ_gw 0.85^k · Σ_starter (P(return) − position average)
          + chase · Σ_{pairs in one match, next GW} 2 · cov(i, j) · s_i · s_j
          − 4 × hits − ft_value × free transfers used
```

* **0.85 per week** (`DISCOUNT`): later gameweeks are less certain.
* **Bench weight 0.1**: bench points matter a little (auto-subs).
* **ft_value** (default 1): a transfer must be worth more than keeping it in
  the bank; a hit must beat 4 + ft_value.
* **consistency** (default 0.5): prefers starters who return more often than
  their position's average. At 0.5, being 20 points more likely to return is
  worth 0.1 xPts a week, so it settles close calls but doesn't override a clear
  xPts gap. It is relative to position, so it never changes the formation,
  and it doesn't affect the captain, where upside matters more. In the
  backtest, leaning harder on it cost points (top-20 average 4.98 at 0,
  4.88 at 0.5, 4.74 at 2) without making the picks return more often, so
  keep it modest.
* **chase** (default 0): see §5a. Positive favours starters who score
  together, negative favours starters who cover each other. Only the next
  gameweek's XI, and not chip timing.
* **Rules**: budget (selling prices for players you own), 2/5/5/3, ≤3 per club,
  a valid formation every week, locked and banned players from memory.

---

## 5a. Players in the same match (`forecast/correlation.py`)

xPts add up whatever the players have to do with each other: two Arsenal
defenders plus Haaland against Arsenal is worth the sum of their xPts. The
*spread* of that trio is another matter. It rarely busts, but it can't haul,
because Haaland's goal is the defenders' lost clean sheet. When you trail a
rival, a capped ceiling costs you; when you lead, it protects you.

**Measured.** Correlation of forecast errors (actual − xPts, one gameweek
ahead, players with 2+ xPts) for pairs in the same match, GW4–11:

| Pair | ρ |
|---|---|
| defenders/GK, same team | +0.55 |
| attacker + defender, same team | +0.16 |
| attackers, same team | +0.09 |
| attacker vs opposing defender | −0.29 |
| defenders, opposite sides | −0.18 |
| attackers, opposite sides | −0.12 |

The spread of a player's score grows with his xPts: variance ≈ 2 + 2.6 ×
xPts. A pair's covariance is ρ × sd_i × sd_j; players in different matches
are treated as independent.

**In the optimiser.** `chase` is in points per point² of the next XI's
variance, captain counted twice. At 0.05, Haaland against two of your own
Arsenal defenders (about −10 pt²) costs 0.5 xPts, enough to bench him for
Rogers in GW12. Pairs use continuous variables (exact, since lineups are
binary), only for players with 1.5+ xPts and the 10 likeliest captains; the
solve stays at a second or two.

**What value to use.** With the chance of finishing above a rival ≈
Φ((edge − gap) / (weekly swing · √weeks left)), one extra point² of variance
in a week is worth (gap − edge) / (2 · swing² · weeks left) points. That is
`suggested_chase` in `league.py`, shown on the League page and in
`league`. At GW11, 42 behind with 27 left and a ±11.8 swing, it's 0.003: too
small to change anything. Typical values: 8 left and 30 behind ≈ 0.013;
last week and 15 behind ≈ 0.05. Leading gives a negative value (hedge).

**Checked** (`python fpl_agent.py backtest-chase`): a fresh £100m XI each
week, GW5–11, correlations refit each week from earlier weeks only.

| chase | xPts/week | predicted sd | realised sd of (actual − xPts) | best week | worst week |
|---|---|---|---|---|---|
| 0 | 56.7 | 15.3 | 15.6 | 75 | 37 |
| 0.02 | 56.4 | 16.4 | 16.8 | 82 | 37 |
| 0.05 | 55.4 | 17.2 | 18.5 | 89 | 35 |
| 0.1 | 54.6 | 17.4 | 17.9 | 89 | 35 |

* The spread model is calibrated: predicted and realised sd agree, and the
  standardised misses have sd ≈ 1.0 at every setting.
* The correlations hold out of sample: fitted before GW8 vs measured on
  GW8+, every pair type kept its sign and size (e.g. opposite AD −0.27 vs
  −0.31, same-team DD +0.52 vs +0.57).
* Cost: 0.3 xPts a week at 0.02, 1.3 at 0.05, 2.1 at 0.1, for +1.1, +1.9
  and +2.1 points of sd. Real points per week didn't drop (55.6, 56.1,
  55.7, 57.0), but seven weeks can't tell differences that small apart.

**Not modelled:** players you share with the rival (they move both scores,
so they add nothing to the spread of the gap); individual players' own
variance (chase only looks at how picks move together, so it never prefers
a boom-or-bust player by himself); captaincy pairs beyond the top 10.

---

## 6. Planner (`planner/recommend.py`)

Turns the solution into transfers, lineup, captain and a rationale.

**Close calls.** For each player bought, other players at the same position
within **1 xPt over the horizon** (or 5% of his total, whichever is larger) and
affordable with the money left after the plan's transfers. Each buy and
alternative shows his return record ("returned 9/11, 9 in a row") so you can
take the steadier one. These are listed
because the model can't tell them apart with confidence. The choice between
them is yours, and is where league ownership matters. The 3-per-club rule is not
checked for alternatives.

**Captaincy** (`captain_call`). The armband goes to the starter with the most
xPts. If others are within **0.3 xPts** it's a close call, and the tie is
broken in this order:

1. If you trail your mini-league rival and one of the close options is their
   likely captain (the best xPts in their XI; real picks are hidden until the
   deadline), take the best of the others: a **differential**.
2. If you lead and their likely captain is among the close options, take him:
   **cover**.
3. Otherwise take the option **likeliest to return** (`p_return_next`).

The plan shows a shortlist (top 4 starters, more if more are close) with xPts,
gap to the best, chance of return and return record. Why chance of return
only breaks ties: a walk-forward test over GW4–11 (2026/27, 314 candidates
with 3.5+ xPts) found that once xPts is known, nothing added significantly:
chance of return t = +0.8, form over the last 4 t = +0.3, influence t = −0.2,
ICT t = −1.0. Chance of return predicts *whether* a player returns (33% →
54% from lowest to highest third), not how many points beyond xPts. The armband
doubles points, so it needs goals and assists, not a 2-point DC return.

---

## 7. League layer (`league.py`)

Fetched on every sync, from your first private classic league (or
`FPL_LEAGUE_ID`). It loads the top 10 managers plus you.

| Number | Meaning |
|---|---|
| Gap | your total − theirs |
| League own % | share of rivals (excluding you) who own the player |
| **League EO %** | effective ownership: captain counts ×2 (×3 for Triple Captain), bench ×0. Owning a player at league EO e gains you roughly (1 − e) × his points on the average rival |
| Shared players | in both squads; they cancel out between you |
| Edge per GW | your held squad's best XI + captain minus theirs, from the same xPts |
| Weekly swing | standard deviation of your weekly score difference this season |
| Rough chance to finish above | normal approximation: (edge × horizon − gap) ÷ (weekly swing × √GWs left). Ignores future transfers and chips |
| Chips left now / later | per window (GW1–19, GW20–38), from each rival's history |

Rivals' picks become public only after a deadline, so the comparison uses their
squads from the gameweek just locked, held unchanged.

The league layer does **not** change the optimiser yet, apart from breaking
close captaincy calls (section 6). It informs your choice among close calls.
Planned next step: a win-probability mode for the last ~10 gameweeks.

---

## 8. How the model is checked (`forecast/backtest.py`)

Walk-forward: pretend it's an earlier gameweek, hide everything after it, fit
the model, predict the next 1–3 gameweeks, compare with what happened. The
yardstick is "each player scores his average so far".

| Metric | Meaning |
|---|---|
| MAE | average miss per player-week. About 2 points is normal, because FPL scores are lumpy. It rewards under-predicting, so don't use it alone |
| Correlation | how well predictions rank players; about 0.3 per gameweek is normal |
| Top-20 average | real points of the model's top 20 picks each week; the one that matters most for picking a team |
| Bias | predicted − actual on average. The model currently runs about 0.3–0.4 points low |
| Calibration | predicted vs actual by band; matching bars mean forecasts can be taken at face value |

Results at the time of writing (GW1–10 of 2026/27):

| Variant | 1-GW top-20 | 3-GW top-20 | GK/DEF bias (1 GW) |
|---|---|---|---|
| Previous model | 4.89 | 4.28 | −0.47 |
| + role share | 4.94 | 4.25 | −0.47 |
| + finishing 15% | 4.92 | 4.34 | −0.47 |
| + negative-binomial clean sheets | 4.86 | 4.32 | −0.33 |
| **All three (current)** | **4.96** | **4.30** | **−0.34** |

Ten gameweeks is a small sample, and differences of a few hundredths are
noise. The clean-sheet fix is the only change with a clear measured effect;
the other two are kept for their structure and because the research supports
them.

---

## 9. What the model does not know yet

* **Penalty takers.** FPL's xG includes penalties (about 0.76 each), so a
  penalty taker's xG partly reflects a role, not open play. Penalty order isn't
  stored yet.
* **Teammate absences.** When a striker is out, his share should pass to his
  replacement. The share structure allows this, but it isn't done yet.
* **Goalkeeper shot-stopping.** FPL gives xG conceded before the shot, not
  post-shot xG, so a keeper's saving skill can't be separated from luck.
* **Set-piece roles, price changes, bookmaker odds.** Not used.
* **Who returns in hard fixtures.** In the walk-forward test, high-xPts
  attackers did worse than predicted in hard fixtures (actual ÷ predicted
  0.91) and better in easy ones (1.26); lower-xPts players did the opposite in
  hard fixtures (1.19). That suggests stars are more fixture-sensitive than a
  plain "share × team goals" model says, and returns in tight games spread to
  unexpected players. Only ~140 player-weeks per group and the middle tier
  doesn't fit, so it isn't modelled yet. It is re-tested every week as
  hypothesis **H1** (see below).
* **DC vs opponent.** Defensive-contribution rates don't depend on the
  opponent, though facing a strong attack probably means more defending.
* **Early-season position priors.** "Regulars" need 900+ minutes, which
  nobody has until about GW10, so priors for shares and per-90 rates are 0
  before then. The return-rate prior uses all 60+ minute appearances to avoid
  this; the others still need the same fix.
* **Overall under-prediction** of about 0.3–0.4 points per player-week; worth
  investigating, probably bonus and the prior discount.

---

## 10. Open hypotheses (`forecast/hypotheses.py`)

Ideas that aren't in the model yet because the evidence is thin. They are
re-tested after every gameweek:

```
python fpl_agent.py hypotheses
```

Each run uses only data available before each predicted week, prints the
result with 95% bootstrap intervals, and logs it to `hypothesis_log.json`
(next to the database) so the trend across weeks is visible.

| ID | Hypothesis | Headline number | Status at GW11 |
|---|---|---|---|
| H1 | In hard-to-score fixtures, lower-xPts attackers beat their predicted chance of a return and stars fall short; in easy fixtures stars beat theirs | (fringe − star) in hard fixtures minus the same in easy fixtures; actual ÷ predicted returns | +0.55, interval −0.10 to +1.17: **not yet clear** |
| H2 | Attackers' real points move with the fixture more than xPts says | slope of actual points on the model's fixture effect (xPts − same player against an average opponent), MID/FWD; 1 = right size | 3.19, interval 1.67 to 4.63: **supported** (first week) |

**H2 in more detail** (GW5–11). The model's xPts is only about 4% fixture:
a typical fixture moves a player by ±0.13. For GK/DEF that is about right
(slope 0.56, interval −0.24 to 1.44). For MID/FWD the miss is in easy
fixtures (predicted 2.77, actual 3.38); hard ones are right (2.56 vs 2.63),
and it's the same for high- and low-xPts attackers. Team xG follows the
opponent ratings at about the right size (slope 1.12), so the gap is in
how attackers' goals, assists and bonus respond, not in the team ratings.
If it stays supported, scale up attackers' fixture response and re-run the
backtest.

When a hypothesis is "supported" for several weeks in a row, build it into
the model and check the backtest. If it's "contradicted", drop it.

---

## 11. Did the model help? (`shadow.py`, `tracking.py`)

Your real account follows the model. To say what that gained, it is
compared with what you would have done anyway:

```
python fpl_agent.py shadow -m ID start                # once: copy the account as it stands
python fpl_agent.py shadow -m ID transfer Hall Gabriel  # before each deadline, before
python fpl_agent.py shadow -m ID lineup --captain Haaland --bench "Kinsky,Rogers,Palmer,Calafiori"
python fpl_agent.py shadow -m ID show                 #   looking at the model's advice
python fpl_agent.py track -m ID                       # after each gameweek
```

**Shadow team (the main measure).** A local copy of your squad on the day the
model took over, run from then on with only your own picks. Both teams are
scored with real points under the same rules: auto-subs, vice-captain,
free transfers rolling over (up to the season's cap), 4-point hits, selling
prices, 3 per club. A week you don't enter keeps last week's team.
`account − shadow` per gameweek is the model's gain, with a 95% interval
for the weekly average.

Enter shadow picks *before* looking at the model's advice. A week entered
after a logged `recommend` for that gameweek is flagged, because seeing
the advice pulls the shadow toward it and hides the gain. Advice seen in
the web app can't be detected.

A week where the account didn't follow the model (a missed deadline, say)
says nothing about the model: leave it out with
`shadow -m ID skip 13 --reason "missed the deadline"` (`--undo` to count it
again). The shadow still plays it; it just doesn't count, here or below.

**Before and after, against an average (context only).** Your points minus
an average per gameweek, before the shadow started vs since, against two
averages: FPL's overall average (every manager, the standard public
benchmark) and your mini-league's (excluding you). Over
GW1–11 that difference swung by ±10 points a week, so even 26 weeks after
the switch it can only detect a change of more than about 7 points a week.
The shadow difference is much less noisy because the two teams share most
of their players.

Not handled yet: chips in the shadow team.
