# GammaGrid — Open-Source Options Gamma Exposure (GEX) & Positioning Dashboard

Track **dealer gamma exposure (GEX)**, **max pain**, **open interest**, and the
**IV surface** for your whole options watchlist — not just SPY. Self-hosted,
open source, built on free market data.

**And it keeps what it collects.** Most free options tools draw the chain as it
is this second and forget it a second later. GammaGrid stores every snapshot it
takes, which is what lets it answer the questions the live chain cannot: how
this contract's price split into delta, gamma, vega and theta, day by day; where
open interest actually moved overnight; what the gamma profile looked like at
10:15 last Tuesday. The live numbers are the part everybody has. The history is
the product.

**US-listed options.** European and Asian listings have no options data through
the free data source — most large non-US companies also trade in the US as ADRs,
which do (`ASML`, `SAP`, `SHEL`, `NVO`, `BUD`). See the [FAQ](#faq).

[![License: AGPL v3](https://img.shields.io/badge/license-AGPL--3.0-B833E0.svg)](LICENSE)
[![Runs on Docker](https://img.shields.io/badge/runs%20on-Docker-22C55E.svg)](#quick-start-five-minutes-no-coding)
[![Hosted version: open, free in beta](https://img.shields.io/badge/hosted-open%2C%20free%20in%20beta-22C55E.svg)](https://app.gammagrid.io/?utm_source=github&utm_medium=readme)

**Don't want to run anything? It is hosted too, and open now** —
**[app.gammagrid.io](https://app.gammagrid.io/?utm_source=github&utm_medium=readme)**. Sign in with Google or GitHub,
add your tickers, and the collecting happens on our side. Free while it is in
beta, no card. Self-hosting stays free and open source either way, and both run
the same code: the file that computes the numbers is byte-identical in the two
products, and CI fails if that ever stops being true.

> **No coding required.** If you can install an app and copy-paste one command
> into a terminal, you can run GammaGrid. No Python, no config files, no
> programming experience needed — see [Quick start](#quick-start-five-minutes-no-coding) below.

![A tour of one collection of SPY: the one-line reading of the chain, the GEX profile switched to DEX, vanna and charm, and the strike × expiry heatmap](docs/img/tour.gif)

*Twenty seconds of one SPY collection on a laptop: the reading of the whole
chain on top, the gamma profile switched to DEX, vanna and charm, and the
strike × expiry heatmap. **[Try it without installing anything →](https://app.gammagrid.io/demo?utm_source=github&utm_medium=readme)***

## Quick start: five minutes, no coding

**Want to look before installing anything?** The hosted demo is the same
dashboard on live data, with no sign-in:
**[app.gammagrid.io/demo](https://app.gammagrid.io/demo?utm_source=github&utm_medium=readme)**.

1. **Install Docker Desktop** — [docker.com/products/docker-desktop](https://www.docker.com/products/docker-desktop/).
   It's free; just click through the installer like any other app. **Then start
   it and wait until it says *Engine running*** (the whale icon turns green).
   The first launch takes a minute or two and may install a Windows component
   (WSL 2) or ask you to reboot — let it finish. Everything below talks to
   Docker, so none of it works until Docker itself is up.
2. **Make an empty folder called `gammagrid` and open a terminal in it** — on
   Mac: right-click the folder → *New Terminal at Folder*. On Windows: open the
   folder in File Explorer, type `cmd` in the address bar, press Enter.
3. **Run these two commands:**
   ```bash
   curl -fsSLO https://raw.githubusercontent.com/gammagrid/gammagrid/main/docker-compose.yml
   docker compose up
   ```
   The first saves the one file GammaGrid needs into the folder. The second
   downloads the ready-made app — a few hundred megabytes, once — and starts
   it. Nothing is built on your machine. (Older Docker installs: use
   `docker-compose up` instead — same effect.)
4. **Open [http://localhost:8501](http://localhost:8501) in your browser** and
   click **Collect SPY now**. The first chain is on screen in well under a
   minute; add your own tickers in the sidebar after that.

Prefer git? `git clone` this repository and run `docker compose up` inside it:
the same image, with the source next to it.

If it worked, **[star the repo](https://github.com/gammagrid/gammagrid)** — it
takes a second, and stars are how anyone else finds this project. There is no
marketing budget behind it.

Your data lives in a Postgres database that `docker compose` starts alongside
the app and keeps in a Docker volume, so it survives restarts. Press `Ctrl+C` to
stop; run the same command again to bring everything back with your data intact.
`docker compose down` also keeps it — only `down -v` deletes it, and that
removes every snapshot you have collected.

**Always start it from the same folder.** Docker names the volume after the
folder `docker-compose.yml` sits in, so the same file run from another folder
starts with an empty database. Nothing is lost when that happens — the old
data is still there under the old folder's name — but it is not what you will
be looking at.

**Updating** to a newer release, from the same folder:

```bash
docker compose pull
docker compose up
```

[UPGRADING.md](UPGRADING.md) says per release what an upgrade does to the data
you already have. To stay on one version until you have read it, copy
[`.env.example`](.env.example) to `.env` next to `docker-compose.yml` and set
`GAMMAGRID_VERSION` in it.

Back it up with:

```bash
docker compose exec postgres pg_dump -U gammagrid gammagrid | gzip > gammagrid-backup.sql.gz
```

**Coming from a version before v0.4.0?** Your history is in `data/options.db`
and the app no longer reads that file. `scripts/import_sqlite.py` copies it
across in one command — see [UPGRADING.md](UPGRADING.md), which says per release
what happens to the database you have already filled.

## If something goes wrong

**`failed to connect to the docker API at npipe:////./pipe/docker_engine`** —
also seen as *"open //./pipe/docker_engine: The system cannot find the file
specified"*, in your own language. Despite how it reads, this is not about a
missing folder or a bad download: that "file" is the channel the `docker`
command uses to reach the Docker engine, and it exists only while Docker
Desktop is running. Start Docker Desktop, wait for *Engine running*, and run
the command again.

**`Cannot connect to the Docker daemon at unix:///var/run/docker.sock`** — the
same thing on Mac or Linux. Start Docker Desktop (Mac) or `sudo systemctl start
docker` (Linux).

To check whether Docker is ready before trying again:

```bash
docker version
```

Two blocks — *Client* and *Server* — means the engine is running. Only *Client*
followed by an error means it is not.

**Docker Desktop itself won't start.** Usually virtualization is turned off in
the BIOS/UEFI, or WSL 2 is missing; Docker Desktop names which one in its own
error window. Those are Docker installation problems rather than GammaGrid
ones, and Docker's own
[Windows install guide](https://docs.docker.com/desktop/install/windows-install/)
covers both.

**`port is already allocated` on 8501 or 5432.** Something else on your machine
is using that port — often an earlier copy of this app. `docker compose down`
first, then start again.

**`Invoke-WebRequest : A parameter cannot be found that matches parameter name
'fsSLO'`** — the terminal is PowerShell, where `curl` means something else. Type
`curl.exe` instead of `curl`, or open `cmd` as step 2 describes.

**An error about a `Dockerfile` or a build context** — the image could not be
downloaded, and Docker fell back to building it from source that is not in the
folder. Check the connection and try again; if a release went out in the last
half hour, its image may still be building.

**The first run seems to hang.** It is downloading a few hundred megabytes of
images. Progress lines that sit still for a while are normal on a slow
connection; it only needs to happen once.

### When a ticker will not collect

**"… has no listed options, so there is nothing to collect for it."** Usually a
typo (`APPL` for `AAPL`) or a name that is not a tradeable symbol — an index
(`NASDAQ`), a company name (`NVIDIA`), a currency pair (`BTCUSD`). The message
names a better symbol to try where there is an honest one, and for most of
these it appears as you type rather than after you press Add. If the source
could not be reached to answer the question, the ticker is added rather than
refused: a valid symbol rejected because Yahoo had a bad minute would be the
worse mistake.

**"… is a listing on a non-US exchange."** `SAP.DE`, `ASML.AS`, `SHEL.L`,
`9988.HK`. This product covers options listed in the US, and those chains do
not exist here at all — but most large non-US companies also trade in the US as
ADRs, which do have options. The message names the US symbol where there is
one: SAP, ASML, SHEL, BABA.

**"… has no US-listed options of its own."** A currency pair, a metal or an
index by its popular name: `BTCUSD`, `XAUUSD`, `NASDAQ`. There is no spelling
of these that will ever collect, so the answer is a different instrument —
IBIT, GLD, QQQ — and it is offered in the search box itself, one line under
what you typed.

**The search box has no company names in it.** The symbol directory has not
been downloaded yet — it arrives on the collector's next pass, and until then
the box still accepts any symbol you type. If it never arrives, check whether
the machine can reach `cboe.com`; nothing else in the product depends on it.

**"… is a real symbol with listed options, but they are priced off VIX
futures."** For VIX, and it is not a typo: VIX options are listed and heavily
traded, and Yahoo even lists a chain, but they are priced off VIX futures
rather than off the index, and this source serves no futures curve to price
them against — every greek would be wrong. It is offered nothing on purpose: an ETF on VIX futures is a
different instrument with its own term structure, not a proxy for the index,
and pointing you at one would be worse than saying nothing. Which symbols are
refused is a property of the source, not of the market.

**"… is a series of SPX options rather than an underlying."** SPXW and NDXP
are the weekly and PM-settled series of SPX and NDX. They are collected inside
the index's own chain, so add SPX or NDX instead.

**A ticker in the watchlist shows ⏸ and stops collecting.** Every collection it
has ever had failed, and none has ever succeeded — six in a row is the point at
which it stops being requested. That is almost always a symbol that does not
exist, quietly failing since the day it was added. Nothing about it is deleted;
correct the spelling and add it again, or remove it. A ticker that has ever
collected once is never suspended, however badly the source is behaving — an
outage fails everything at once, and a watchlist that emptied itself over a bad
afternoon would be worse than one that keeps trying.

**"The data source is limiting requests."** Yahoo has refused this
installation, usually after too many requests in a short time, and collection
pauses until the time shown in the sidebar. This is not the market being
closed — that is a different message. Nothing is lost: the next pass collects
as usual, and the chain in between did not change in a way any snapshot would
have caught.

**A collection log full of the same failure.** Look at the message rather than
the count. `open_interest=0` across a whole chain almost always means the
market was shut when it ran — those runs say "the market is closed" and are
not counted as failures, so they never make a screen say collection is
failing. Anything naming a symbol means that symbol.

Still stuck? [Open an issue](https://github.com/gammagrid/gammagrid/issues) with
the command you ran, everything it printed, and **the version from the bottom
of the sidebar** — every installation runs a different one, and without it the
first reply has to ask. That is enough to work from, and it is how this section
gets longer.

## What you get

- **Dealer gamma exposure (GEX)** — per-expiry profile and a strike × expiry
  heatmap, with Call Wall / Put Wall, Gamma Flip level, and historical Replay
- **DEX, vanna and charm** by strike next to GEX — net delta of open
  interest, and how dealer delta would move with implied volatility and with time
- **Max Pain** for any expiry
- **Open interest**, including day-over-day OI Delta sorted by the size of the move
- **IV surface** (3D volatility surface) plus per-expiry skew and
  volume-weighted average IV over time — with implied volatility **solved from
  the contract's price** rather than taken from the source, which leaves it
  missing on part of a chain and computes it differently on the rest
- **Options screener** with the full set of greeks (delta, gamma, theta, vega,
  rho, vanna, charm) and range filters — not just delta/IV like most free tools
- **Unusual activity** detection — flags contracts whose volume is a
  statistical outlier against that specific contract's own history, not a
  flat threshold
- **Put/Call Ratio** and per-contract price/IV/greeks history with pinning
- **A watchlist you can search rather than spell.** Type `Apple` and get AAPL;
  type `BTCUSDT` and the list itself offers `BTCUSDT → IBIT`. Behind it is the
  directory of every symbol with listed US options, so a symbol that will never
  collect is answered before you commit to it instead of failing quietly for a
  week

- **One line above every view** saying what the whole chain adds up to right
  now: net GEX, the walls, the gamma flip and how far the price is from it, with
  a word for the regime — whether dealer hedging is damping moves or amplifying
  them — and a sentence saying what that word means
- **A screen that admits when it stopped being current.** A collector that was
  refused, a machine that came back from a reboot without its worker, an
  interval that never lands inside a session — all of them used to look exactly
  like a quiet market. Now they are said out loud, and "the market is shut" is
  kept deliberately apart from "nothing arrived"

And, because every snapshot is kept:

- **Changes: two trading days side by side.** Pick two days and read what moved
  between them — the regime, the price, net GEX, the walls, the flip, max pain
  and the expected move of the same expiry, put/call, volatility, open interest
  by side, the expiries that rolled off, and both days' GEX profiles on one
  chart. Levels are reported in strikes, because a strike is the grid a wall
  actually moves on
- **Where the price went** — a per-contract waterfall splitting the day's price
  change into delta, gamma, vega, theta and the residual. No entry price is
  needed and none is asked for: this is a property of the contract, not of your
  trade. The residual is always shown, because a decomposition that hides its
  own error cannot be checked
- **Historical Replay** of the gamma profile — step back through collected
  moments and watch the walls move
- **Expired contracts stay readable.** They drop out of the live chain on expiry
  day and their history does not; both remain reachable from the Contract tab
- Works for any ticker with a listed options chain — build your own watchlist,
  not a single fixed symbol

## Usage

1. In the left sidebar, enter a ticker (e.g. `AAPL`) and click **Add** — it
   appears in the watchlist.
2. Click **Collect data** — the app fetches the current option chain for every
   watchlist ticker via Yahoo Finance and saves a snapshot. To keep collecting
   without you, pick an interval under **Collect automatically** (see below).
3. Pick a ticker in the dropdown above the tabs to open the metrics:
   - **Overview** — Put/Call Ratio over time and the IV surface
   - **Max Pain / GEX** — max pain and the approximate gamma-exposure profile for a selected expiry, switchable to DEX, vanna or charm
   - **GEX Heatmap** — strike × expiry GEX matrix with Call/Put Walls, Gamma Flip, and snapshot Replay
   - **Volatility (IV)** — ticker-average IV over time and a chain skew slice
   - **Contract** — price, IV, and greeks history for a specific contract, with pinning
   - **Screener** — every contract of the latest snapshot with greeks and range filters
   - **Unusual Activity** — contracts with anomalous volume in the latest snapshot
   - **OI Delta** — open interest change between the two latest trading days

Most history-based metrics (other than Put/Call Ratio, average IV, and OI
Delta) need several days of collection — some charts require at least two
snapshots, so history is worth building up before the more interesting screens
say anything.

## Ask Claude about your collection

GammaGrid ships a read-only [MCP](https://modelcontextprotocol.io) server, so
Claude — or any assistant that speaks MCP — can answer questions about what
you have collected: *"Where are SPY's walls, and how have they moved this
month?"*, *"What changed in QQQ since yesterday?"*, *"Any unusual activity in
NVDA today?"* With GammaGrid running, one command connects Claude Code:

```bash
claude mcp add gammagrid -- docker exec -i gammagrid-app-1 python -m app.mcp
```

It runs inside the app's container, opens no port and connects to nothing but
your own Postgres, and it can only read: the database role it uses has `SELECT` and nothing else.
The figures it returns do become part of your conversation with the
assistant. Claude Desktop setup, the nine tools and troubleshooting:
**[docs/mcp.md](docs/mcp.md)**.

## Automatic collection, and what it costs on disk

**Off by default.** A tool that starts hitting a free API the moment it is
installed has made a decision that was not its to make, so you turn it on:
pick **Off / Every 15 minutes / Hourly / Every 4 hours / Once a day** in the
sidebar. It runs in a small worker container that `docker compose up` already
started, which means it keeps collecting while nobody is looking — and stops
when you stop the containers. Fifteen minutes is the floor: Yahoo throttles
under frequent requests, and the floor is enforced in code, not just in the
list.

Collecting continuously fills a disk, so here is the arithmetic rather than a
shrug. One stored row costs about 285 bytes with its indexes, and one pass
stores one row per contract in every watchlist ticker's chain — a few hundred
for a small single name, ~9,000 for SPY, ~18,000 for SPX. The collector runs
during the 6.5-hour session on the 21 trading days in a month, starting at the
opening bell and then once per interval (seven passes a session at hourly),
plus one snapshot on each closed day:

| Interval | Small watchlist (~1,000 contracts) | With an index ETF (~15,000) |
|---|---|---|
| Once a day | ~9 MB/month | ~128 MB/month |
| Every 4 hours | ~15 MB/month | ~218 MB/month |
| Hourly | ~44 MB/month | ~667 MB/month |
| Every 15 minutes | ~158 MB/month | ~2.4 GB/month |

**These numbers used to be about five times larger,** because they assumed
collection ran around the clock — which stopped being true in v0.5.0, when the
collector began sleeping through a closed market. Only the three sub-daily rows
moved: at one collection a day the interval is already longer than a session,
so nothing changes.

The sidebar shows this figure for **your** watchlist at the moment you choose an
interval, computed from what you have already collected rather than from the
table above: each watched ticker's chain, averaged over its last ten
collections, added up over the watchlist. A ticker not collected yet is named
as not counted.

**Nothing is ever deleted.** Contracts that expired more than 30 days ago move
to a separate table so the one every chart reads stays small; their history
stays readable and still appears in every historical view.

## Screenshots

**Changes.** What changed since yesterday, from history collected on your own
machine: the regime, the levels, the flow — before, after, and the difference.
Coloured only where the kind of day changed.

![The Changes view: two trading days side by side, with what moved between them](docs/img/changes.png)

**GEX Heatmap.** Dealer gamma by strike and expiry, with the Call Wall, Put Wall
and Gamma Flip marked, and the band around the money set in strikes rather than
percent. Replay steps the same grid back through every moment you collected.

![GEX Heatmap: strike × expiry gamma exposure matrix, with Call Wall, Put Wall, Gamma Flip, and Replay](docs/img/gex-heatmap.png)

**Contract: where the price went.** One contract's price over time, and the same
move split by greek — how much of it was delta, gamma, vega and theta, in cents
per share, with what the model could not explain left as a residual rather than
hidden.

![A contract's price history and the waterfall splitting its move by greek](docs/img/contract.png)

**Open interest, day over day.** What was opened and closed at each strike since
the previous trading day, largest moves first — the flow that forms tomorrow's
hedging levels.

![Day-over-day open interest change by strike and expiry](docs/img/oi-delta.png)

**Unusual activity.** Today's volume against each contract's own baseline, so a
thousand lots on a contract that normally trades ten is flagged and a thousand
lots on a liquid one is not.

![Contracts whose volume is far above their own history](docs/img/unusual.png)

**IV surface.** The whole chain at once: implied volatility across strikes and
expiries, so a skew that steepened on one expiry is visible without opening it.

![3D implied volatility surface across the option chain](docs/img/iv-surface.png)

**Options screener.** Every greek, not just delta and IV — including vanna and
charm — with range filters on each, and a click on any row opens that contract's
own history.

![Options screener with the full set of greeks and range filters](docs/img/screener.png)

All screenshots here are real GammaGrid output, from a live collection on a
laptop — no mockups.

## FAQ

**What is dealer gamma exposure (GEX)?** It's an estimate of how much options
market makers are net long or short gamma across a ticker's option chain.
Positive GEX suggests dealer hedging tends to dampen price moves; negative GEX
suggests it can amplify them. GammaGrid computes this via Black-Scholes as an
approximation from options open interest — it is **not** a measure of actual
market-maker positions, which aren't public data (see the disclaimer below).

**Can I track European or Asian options — SAP.DE, ASML.AS, 7203.T?** No, and
it is not a setting: the data is not there to fetch. Yahoo Finance returns
**zero option expiries** for `SAP.DE`, `ASML.AS`, `AIR.PA` and `SHEL.L`
(measured 2026-08-17, against 34 for `SPY`), so the chain a provider would have
to return simply does not exist on this source. Eurex and Euronext options are
a separate data product with a separate subscription.

There is usually a way around it that works today: most large non-US companies
also have US-listed ADRs with liquid US options — `ASML` (18 expiries), `NVO`
(17), `SAP` (14), `SHEL` (13), `BUD` (11), all measured the same day. An ADR is
not the same contract as the local one — different hours, different liquidity,
a currency layer — but for positioning it is usually the question you were
asking anyway. Add the plain symbol, without the exchange suffix.

Since the ticker check landed, a symbol with no chain is refused when you add
it rather than accepted and then failing on every collection — so `SAP.DE`
tells you immediately instead of filling the log for a week.

**Is this a real-time options flow scanner?** No — GammaGrid takes periodic
snapshots of the option chain (on demand, or on a schedule you choose), it
does not stream live trade-by-trade tape. If you need tick-by-tick sweep/block
alerts, that's a different category of tool. GammaGrid is for tracking
positioning and structure (GEX, max pain, OI, IV) across a watchlist over time.

## For developers: running from source

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
PYTHONPATH=. streamlit run app/dashboard.py
```

`PYTHONPATH=.` is required: Streamlit adds the script's own directory (`app/`)
to `sys.path`, not the project root, and without it the app fails with
`ModuleNotFoundError: No module named 'app'` — the imports in `dashboard.py`
(`from app import ...`) expect the project root to be visible in `sys.path`.
In Docker the same thing is handled by `ENV PYTHONPATH=/app` in the
`Dockerfile`.

To run your checkout in Docker rather than the published image, build it:

```bash
docker compose up --build
```

The result is tagged with the published image's name, so a later
`docker compose up` without `--build` keeps running your build until the next
`docker compose pull`.

## Data source limitations

`yfinance` is an unofficial wrapper around Yahoo Finance, with no SLA or
official support. Expect possible data delays (15–20 minutes), irregular
intraday open-interest updates, and temporary blocks under frequent requests.
The app logs collection failures (visible on the dashboard in the collection
log) and makes no attempt to circumvent blocks — when the source says it is
being asked too often, collection stops for a while and the sidebar says until
when. Retrying through a block is what keeps a block in place.

**Coverage is US options only.** A non-US listing is not a failure you can fix
by retrying or by waiting: the source returns no expiries for it at all (see
the [FAQ](#faq) for the measurement and for the ADR route).

**Cash-settled index options: SPX, XSP, NDX, RUT and DJX.** Add them under
their own names. Yahoo serves their chains under the index symbol (`^SPX`,
`^XSP`, …), and the spot price comes from that same symbol, so the chain and
the price it is valued against arrive delayed by about the same amount. SPX is
the largest chain this product collects — about 18,000 contracts across some
50 expiries, dailies included, which took 20 seconds to fetch here against 3–12
for the others. VIX is not collected — see [When a ticker will not
collect](#when-a-ticker-will-not-collect).

**On the third Friday of the month the SPXW chain is incomplete.** That day
has two SPX expiries at once — the monthly AM-settled SPX and the PM-settled
SPXW — and Yahoo serves one contract per strike: the monthly one wherever it
is listed, SPXW only at the strikes where it is not. GammaGrid stores what is
served, so on that expiry the 0DTE picture is the monthly series' rather than
the weeklies' wherever the two overlap. Every other day is unaffected.

**The monthly SPX, NDX, RUT and DJX series expire at the open.** They settle
on the opening print of the expiration date, so time to expiry — and with it
the solved volatility, the greeks and GEX — is measured to 09:30 New York on
that date rather than to the 16:00 close. A stored chain does not carry the
contract symbol, so the series is told by the ticker and the date: one of these
four indices on its standard monthly expiration (the third Friday, or the
Thursday before it when the exchange is closed that Friday). From the open of
that day on, its rows are read as the PM series of the same strike, which
trades until the close — otherwise the whole date would read as expired on the
day it matters most. Weeklies, dailies, PM-settled monthlies and XSP keep the
close on every other date. On the monthly date itself the rule cannot tell
the series apart: before the open, the SPXW contracts Yahoo serves at strikes
the monthly series does not list (see above) are measured to 09:30 as well.

**Implied volatility here is ours, not Yahoo's.** The source omits it on part
of a chain and reports figures that do not reproduce the quoted price on
another part, and every greek on every screen is built on that number — so the
application inverts the price itself. Where a price does not determine a
volatility the source's own value still stands, because a hole in a liquid
chain reads as a broken product rather than as an honest silence.

## Want it hosted, with zero setup?

It exists and it is open: **[app.gammagrid.io](https://app.gammagrid.io/?utm_source=github&utm_medium=readme)**. No
Docker, no local install, no card — free while it is in beta. Sign in with
Google or GitHub, add tickers, and a shared collector keeps them up to date
whether or not you have the tab open.

**What you give up by not self-hosting:** your watchlist and your collected
history live on someone else's machine — ours. **What you get:** nothing to
install or keep running, and a collector that does not stop when your laptop
sleeps.

**What is the same either way:** the calculations. `app/metrics_core.py` is
byte-identical in both products and a CI job fails if that ever stops being
true, so a number here and a number there are the same number, computed by the
same code you can read in this repository.

## Get involved

Questions, feedback, or found a bug? Email
[hello@gammagrid.io](mailto:hello@gammagrid.io) or open an issue. If
GammaGrid is useful to you, starring the repo genuinely helps — it's the main
signal used to decide what gets built next.

## License

[AGPL-3.0](LICENSE).

## Disclaimer

This software is for informational and educational purposes only and does not
constitute investment advice. All metrics are approximations built on delayed,
unofficial data.
