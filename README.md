# FPL Agent AI

A Fantasy Premier League planner: it pulls FPL data, forecasts expected points from underlying stats, optimises transfers, lineup, captain and chips, and shows the results in a web app or the terminal. Anyone can use it: enter an FPL team ID and it plans from FPL's public data. No login, and it never touches your FPL account; you make the moves yourself.

## Architecture

```
fpl_agent/
├── data_ingest/      # FPL API client, JSON→DataFrame normalisation, SQLite storage
├── forecast/         # xPts model (minutes, xG/xA, DC, team ratings) + backtest
├── optimizer/        # Mixed-Integer Linear Program (MILP) via PuLP
├── planner/          # Recommendation assembly: transfers, lineup, captain, rationale
├── engine.py         # sync → forecast → optimise; shared by CLI and API
├── league.py         # mini-league standings, rivals' squads/chips, effective ownership, head-to-head
├── memory.py         # persistent memory of your team, transfers, chips, preferences
├── api.py            # JSON API for the web app (FastAPI)
├── accounts/         # optional sign-in and per-team settings on the server
└── cli/              # Click-based command-line interface with Rich output
```

## Quick start

### 1. Install dependencies

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
```

You need an FPL team ID. It's the number in your Points page link:
`fantasy.premierleague.com/entry/<ID>/event/…`. Everything comes from FPL's
public API, so no login is needed. Public data can't see transfers you've
already made for the next deadline; if you've made some, set your free
transfers and bank in the Memory tab (or `memory set-ft` / `memory set-bank`).

### 2. Run the web app (new)

The web app in `web/` is the product being built for others to use: a landing
page where anyone enters their team ID, and a phone-first Plan screen that
draws your moves on a tactics board against your mini-league rival. It talks
to the planning engine through a small JSON API.

```bash
python fpl_agent.py api              # JSON API on http://127.0.0.1:8000
cd web && pnpm install && pnpm dev   # web app on http://localhost:3000
```

The web app proxies `/api/*` to `FPL_API_URL` (default `http://127.0.0.1:8000`).
Settings such as locked and banned players stay in the visitor's browser and
are sent with each request. Plan is built in full; League, Squad, Players and
More aren't built yet; the terminal covers most of them meanwhile.

| Endpoint | Returns |
|---|---|
| `GET /api/team/{id}/plan` | The full plan as JSON. Query: `horizon`, `chip` (`none`/`wildcard`/`freehit`), `free_transfers`, `bank`, `ft_value`, `bench_weight`, `consistency`, `league`, `rival`, `locked`, `banned` (comma-separated ids), `pins` (chips committed to a week, e.g. `bboost:24,3xc:30`), `fresh` |
| `GET /api/model-check` | Backtest summary against the points-per-game baseline |
| `/api/auth/*`, `/api/account/*` | Optional accounts (see [Accounts](#accounts)) |

**Chip pins.** `pins` fixes a chip to a gameweek so a committed chip plan stays
put when the plan is redone; the other chips are scheduled around it. A pin is
used only if the chip is available now, the week hasn't passed, it's inside the
chip's window and no other chip has that week (the chip switched on this week
wins). Pins that fail are listed in `chip_pins.ignored` with the reason instead
of breaking the plan. For each pin that stands, `chip_pins.costs` gives the
week the planner would pick without it (`best_gw`, `null` = hold), that week's
value, and `cost`: the EP the whole chip plan gives up by keeping the pin.

### Accounts

Optional. With accounts off (the default) nothing changes: settings stay in the
visitor's browser. With them on, people can sign up with an email and password,
save each team's settings (everything in Options, locked and banned players,
league and rival, chip pins) to their account, and get them on any device.
Anonymous use keeps working exactly as before.

Try it locally:

```bash
FPL_ACCOUNT_STORE=sqlite python fpl_agent.py api   # accounts in ./accounts.db
cd web && pnpm dev                                 # then "Sign in" on the landing page
```

**How it's built** (`fpl_agent/accounts/`):

- *Passwords*, hashed with argon2id (argon2-cffi, RFC 9106 parameters), never
  logged or returned. No email is sent, so there's no reset link yet: users
  should keep the password in a password manager. Unknown emails and wrong
  passwords get the same message and take the same time.
- *Sessions*: a random 256-bit token in an `HttpOnly`, `SameSite=Lax` cookie
  scoped to `/api` (`Secure` and `__Secure-` prefixed in production). Only its
  SHA-256 is stored, with a 30-day absolute expiry. Sign-out deletes it on the
  server; "Sign out on every device" and a password change revoke the others.
- *CSRF*: every change must come from an allowed origin (`Origin`, else
  `Referer`) and send the double-submit token from `GET /api/auth/session` in
  `X-CSRF-Token`. The web app keeps the token in memory, never in storage.
- *Proxy only*: the browser only ever talks to the web app's origin. Its `/api`
  route forwards account requests with `X-Proxy-Secret`; the API refuses
  account requests without it, and trusts the forwarded client IP only with it.
- *Rate limits*: sign-in 20 per 10 minutes per IP, 5 wrong passwords lock that
  email for 15 minutes, sign-up 5 per hour per IP, password change and account
  deletion 5 per 15 minutes per account.
- *Access control*: settings are keyed by (account, FPL team id). Two accounts
  can both save the same FPL team; each gets its own copy, so linking a team
  can't overwrite anyone else's settings. Up to 10 teams per account. Every
  field is validated and bounded (`accounts/models.py`).

**Storage.** `FPL_ACCOUNT_STORE=firestore` in production, `sqlite` for
development and tests. Cloud Run's disk is wiped on every restart, so SQLite
there would lose every account; the config refuses it in production. Firestore
fits the deploy: serverless like the API (nothing to keep warm when it scales
to zero), a free daily quota far above a small league's use, and Cloud Run
reaches it with its own service account, so there's no database password.

**Production setup** (once; nothing here is provisioned automatically):

1. Create a Firestore database in Native mode in the API's project:
   `gcloud firestore databases create --location=<region>`.
2. Let the Cloud Run service account use it:
   `gcloud projects add-iam-policy-binding <project> --member=serviceAccount:<run-sa> --role=roles/datastore.user`.
3. Optional: a TTL policy so expired sessions are deleted:
   `gcloud firestore fields ttls update expires --collection-group=fpl_sessions --enable-ttl`.
4. Generate a proxy secret (`openssl rand -hex 32`) and set it on both sides:
   - web: `cd web && pnpm exec wrangler secret put FPL_PROXY_SECRET`
   - API: `FPL_ACCOUNTS=1 FPL_WEB_ORIGIN=https://<your web origin> FPL_PROXY_SECRET=<secret> deploy/cloudrun.sh`
     (re-runs keep the secret already on the service).

| Variable | Where | Description |
|---|---|---|
| `FPL_ACCOUNT_STORE` | API | `firestore`, `sqlite`, or unset/`off` (accounts off) |
| `FPL_ACCOUNT_DB` | API | SQLite file for the `sqlite` store (default `accounts.db`) |
| `FPL_FIRESTORE_PROJECT`, `FPL_FIRESTORE_DATABASE`, `FPL_FIRESTORE_PREFIX` | API | Optional: project (default: the service's), database (default `(default)`), collection prefix (default `fpl_`) |
| `FPL_WEB_ORIGIN` | API | Comma-separated `https://` origins allowed to make account changes. Required in production |
| `FPL_PROXY_SECRET` | API and web (Worker secret) | Shared secret, 32+ characters. Required in production |
| `FPL_SESSION_DAYS` | API | Session lifetime, 1–90 days (default 30) |
| `FPL_ENV` | API | `production` or `development`. Unset, any Cloud Run service counts as production |

In production the API won't start if accounts are on and a required setting is
missing or unsafe (no origin, a short secret, SQLite).

**Remaining risks**, accepted for a small-league app: rate-limit counters live
in memory, so a restart resets them (the API is one instance, so they're
otherwise global); the email lockout can be used to lock someone out for 15
minutes; sign-up can reveal that an email is registered (no email
verification); there's no password reset or breached-password check; a team id
proves nothing about who owns that FPL team (settings are private to the
account, so this only matters to the account holder).

### Deploying the API

The `Dockerfile` builds the API alone (the web app deploys separately, e.g. to
Vercel with `FPL_API_URL` pointing at the API). It listens on `$PORT`
(default 8000) and keeps shared FPL data in `/data`.

```bash
docker build -t fpl-api . && docker run -p 8000:8000 fpl-api
```

A background thread keeps players, fixtures and match history fresh, so no
request waits on FPL. A fresh server answers `503` with `Retry-After` for the
first refresh (about 15 seconds), then serves plans. Without a volume on
`/data`, every restart repeats that warm-up.

### 3. Or use the terminal

```bash
python fpl_agent.py recommend --manager-id 1234567   # or -m; or set FPL_MANAGER_ID
```

Every run refreshes players and fixtures, re-fetches per-match history when the
cache is older than 6 hours, syncs your setup into memory, and prints:

- transfers with xPts gain for next GW and over the horizon
- the next-GW XI and bench with the stats behind each pick (opponent, expected
  minutes, xG/90, xA/90, defensive-contribution %, clean-sheet %)
- captain, vice, projected points, and the gain compared with making no transfers
- a **chip plan**: every chip left in the current window (GW1–19, then
  GW20–38) gets its own week before it expires, since unused chips are lost
  and only one can be played per gameweek. It looks ahead to the window's end
  (up to 8 GWs), not just your horizon. A Free Hit is pure one-week points
  (no locks, bans or preferences). A Wildcard squad is built for a 5-week haul
  and credited with the hits it avoids and the free transfers it keeps. A Bench
  Boost, Triple Captain or Free Hit later in that haul is valued on the
  rebuilt squad

Useful options:

| Option | Meaning |
|--------|---------|
| `--horizon 6` | Gameweeks to plan over |
| `--wildcard` / `--free-hit` | Plan with that chip active (checked against your available chips) |
| `--free-transfers N` / `--bank 1.5` | One-off overrides (use `memory set-ft` to persist) |
| `--ft-value 1.0` | Points a saved free transfer is worth (raise it to make fewer, surer moves) |
| `--bench-weight 0.1` | How much bench players' EP counts |

### 4. Agent memory

The agent keeps a persistent memory of each team in `memory/<team id>.json`
(readable JSON, gitignored; set `FPL_MEMORY_DIR` to move the folder). It
survives cache rebuilds and is updated on every `recommend`, or with
`status --sync`. There's no login, so on a shared server anyone who opens a
team ID can see and change that team's memory.

The examples below assume `FPL_MANAGER_ID` is set; otherwise add `-m <ID>`
(for `memory`, before the subcommand: `memory -m 1234567 lock Haaland`).

```bash
python fpl_agent.py status                 # team, free transfers, bank, chips, notes, leagues
python fpl_agent.py status --sync          # refresh from the API first

python fpl_agent.py memory set-ft 4 --reason "made 1 transfer already"   # until the deadline passes
python fpl_agent.py memory set-bank 0.5
python fpl_agent.py memory lock Haaland    # always keep / must buy
python fpl_agent.py memory ban "Le Fee"    # never buy (sell if owned); accents optional
python fpl_agent.py memory unlock Haaland
python fpl_agent.py memory note "Saving Free Hit for the GW blank"
python fpl_agent.py memory clear-overrides
```

Precedence: command-line flag → memory override → value from the API.
Overrides are tied to the next deadline and expire after it. If the FPL API
is unreachable, the agent plans from the last snapshot in memory. Chips are
tracked per window (GW1–19 / GW20–38) with played / available / expired status.

### 5. Your mini-league

```bash
python fpl_agent.py league                 # standings, rivals' captains and chips, you vs the leader
python fpl_agent.py league --rival "isak"  # compare with someone else
```

The web app's **League** screen shows the same, plus who owns what in your league
(effective ownership counts captains double) and the differentials on each side.
League effective ownership also appears next to close-call transfer options.

### 6. Check the model

```bash
python fpl_agent.py backtest               # walk-forward accuracy on played gameweeks
python fpl_agent.py hypotheses             # re-test open hypotheses; run after each gameweek
```

## Modules

### `data_ingest`

| Component | Purpose |
|-----------|---------|
| `api_client.py` | HTTP wrapper for the public FPL endpoints (`/bootstrap-static/`, `/fixtures/`, `/element-summary/{id}/`, `/entry/{id}/…`). |
| `models.py` | SQLite schema (tables: `players`, `teams`, `fixtures`, `player_history`, `gameweeks`, `your_team`). |
| `store.py` | Fetch → normalise → upsert orchestration with pandas. |

### `forecast`

`ExpectedPointsModel` predicts expected points (xPts) per player per fixture, scored with the season's rules from the API (`game_config.scoring`):

| Component | Source |
|-----------|--------|
| Appearance | P(play), P(60+ mins), expected minutes from recent team matches |
| Goals, assists | Role: share of the team's xG/xA while on the pitch (recency-weighted, shrunk toward position average) × team's expected goals in the fixture; plus 15% of recent finishing above/below xG |
| Clean sheet, goals conceded | Negative binomial on goals expected against, from team ratings (calibrated; Poisson under-predicted clean sheets) |
| Defensive contribution | Rate of hitting the DC threshold in 60+ min games, detected by rebuilding each match's points from the scoring rules |
| Saves (GK), bonus, yellow cards | Per-90 rates, adjusted for fixture |
| Availability | `chance_of_playing_next_round`, fading over 4 GWs; departed players 0 |

`team_ratings.py` fits attack/defence ratings per team from a 70/30 blend of xG and goals, weighting recent matches more ("team form"), adjusting for opponent strength, and using FPL's team strength numbers as the early-season prior. Blank gameweeks score 0; double gameweeks sum both fixtures.

`backtest.py` runs a walk-forward check against a points-per-game baseline.

**[docs/MODEL.md](docs/MODEL.md)** explains every stat, which points it feeds, where it lives in the code, and the latest backtest results.

### `optimizer`

Solves a MILP with PuLP that picks the squad, a starting XI and a captain for every gameweek in the horizon:
- **Objective:** discounted Σ (XI points + captain points + 0.1 × bench points) − 4 × hits − value of free transfers used.
- **Constraints:** 15 players, 2/5/5/3, ≤3 per club, budget (selling prices for kept players), and a valid formation every gameweek.
- Raises `OptimizationError` if the solver doesn't reach an optimal solution.

### `planner`

`build_recommendation()` converts raw optimizer output into:
- Transfer list (sell/buy with prices), with **close calls**: near-equal alternatives within ~1 xPt over the horizon that you could afford instead
- Starting XI / bench / bench order
- Captain & vice-captain
- Expected-points delta and text rationale

## Running tests

```bash
pytest -v
```

Tests cover:
- API client responses (mocked HTTP)
- SQLite schema creation and idempotent upserts
- Forecast output shape, injury penalties, fixture boosts
- Optimizer constraint satisfaction (squad size, positions, budget, club limits)

## Environment variables

| Variable | Description |
|----------|-------------|
| `FPL_MANAGER_ID` | Optional team ID so the CLI doesn't need `--manager-id` |
| `FPL_DB` | SQLite cache path (rebuilt automatically on a new season or schema change) |
| `FPL_MEMORY_DIR` | Folder for per-team memory files (default `memory/`) |
| `FPL_LEAGUE_ID` | Mini-league to track (default: your first private classic league) |
| `FPL_FREE_TRANSFERS`, `FPL_BANK` | Optional overrides; normally read from the API |
| `FPL_ACCOUNT_STORE` and friends | Optional accounts; see [Accounts](#accounts) |

## License

MIT
