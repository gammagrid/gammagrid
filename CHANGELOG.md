# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- **Ask Claude about your collection.** A read-only [MCP](https://modelcontextprotocol.io)
  server, `python -m app.mcp`, lets an AI assistant such as Claude answer
  questions about the chains you have collected: the walls and the gamma flip,
  what changed since yesterday, levels over time, max pain, the GEX profile,
  open-interest change, unusual volume and implied volatility — nine tools,
  every answer stamped with the time its figures were collected and computed
  by the same functions as the dashboard. It runs inside the app's container
  (`claude mcp add gammagrid -- docker exec -i gammagrid-app-1 python -m app.mcp`),
  opens no port, needs no account and connects only to your own Postgres; it can only
  read, as a database role that has nothing but `SELECT`. Setup for Claude
  Code and Claude Desktop: [docs/mcp.md](docs/mcp.md).
- Migration `0010`: the read-only role `gammagrid_reader` the server runs as.

## [0.13.0] - 2026-12-01

### Added
- **The first screen collects SPY with one click.** A fresh install used to
  open on "Add a ticker to the watchlist on the left", with every view empty
  until a ticker was added and a second button pressed. It now offers
  **Collect SPY now**, which adds SPY and collects its chain in one go — about
  15 seconds on a home connection — and opens the dashboard on it. Nothing is
  collected on a schedule until you turn that on, as before.
- A ticker in the watchlist with nothing collected yet has its own **Collect
  … now** button where the empty view used to point at the sidebar, and the
  outcome of the collection — including the market being shut — is said on
  the page after it.

## [0.12.0] - 2026-11-30

### Added
- **A published image: GammaGrid in two commands.** Every release is now
  built and published to `ghcr.io/gammagrid/gammagrid`, for both Intel/AMD
  and ARM machines (Apple silicon included). Getting started is one file and
  one command — save `docker-compose.yml` into an empty folder and run
  `docker compose up` — with no ZIP to download and no image to build on your
  machine. The image is built by a public GitHub Actions workflow from the
  release tag, after the same checks every pull request runs, and only for a
  tag whose version matches this changelog.
- `.env.example`: copy it to `.env` to pin the version you run
  (`GAMMAGRID_VERSION`). `.env` is ignored by git and never copied into the
  image.

### Changed
- `docker-compose.yml` runs the published image (`latest`, or the version in
  `GAMMAGRID_VERSION`) instead of building one. From a checkout of the source,
  `docker compose up --build` still builds from your code.
- The quick start in the README is the two-command version above, with a
  short tour at the top and a link to the hosted demo for looking before
  installing anything. Updating is `docker compose pull`.

### Fixed
- **The volatility surface no longer fails on a chain it cannot draw.** Two
  points, or points that all lie on one diagonal line, have distinct strikes
  and expiries but cannot be triangulated, and building the surface from them
  raised an error. The view now says there is not enough data for a surface,
  as it does for an empty chain, rather than filling in a surface the chain
  does not have.

## [0.11.0] - 2026-11-18

### Added
- **DEX, vanna and charm next to GEX.** The Max Pain / GEX view has a switch
  above the by-strike chart — GEX · DEX · Vanna · Charm — for the selected
  expiry, with the net figure as a sentence, its unit, and a "How to read
  this" for each. GEX is the default and the view looks as before until you
  switch.
  - **DEX** is the net delta of open interest in dollars of stock (shares on
    hover): calls count positive, puts negative, with no dealer assumption.
    Under the dealer model GEX uses (long calls, short puts) dealer delta is
    never negative, so it would say nothing about direction.
  - **Vanna** is how much dealer delta changes, in dollars, if implied
    volatility rises one point; **charm** is how much it changes over one
    calendar day with price and volatility held. Both use the same dealer sign
    heuristic as GEX and do not reflect actual market-maker positioning.
  - For an expiry that settles within a day, charm is counted to the close
    rather than over a day, which keeps it bounded on expiration day.
  - Computed on the page from the snapshot already loaded, like the GEX chart
    beside it: nothing new is stored and there is no migration.

### Fixed
- Charm's "to the close" now follows the 09:30 settlement of SPX, NDX, RUT and
  DJX monthlies, as the numbers are computed: on the Thursday before such an
  expiry, from 09:30 to 16:00 ET, the view said "per day" for a charm already
  counted to the next morning's open.

### Changed
- Streamlit 1.40 or later is required (was 1.35): the views already use
  `st.segmented_control`, which first shipped in 1.40, and the new switch
  aligns its row with `st.columns(vertical_alignment=...)` from 1.36.
- The shared formulas (`app/metrics_core.py`, sha256 `723fddff…`) take an
  optional charm horizon in `dealer_exposures`; without it the result is
  unchanged to the bit. Day rows written by the previous formulas are rebuilt
  by the worker on its next daily pass, as far back as
  `DAY_SUMMARY_BACKFILL_DAYS` reaches (45 days by default).

## [0.10.0] - 2026-11-13

### Changed
- **The gamma flip is now found where other GEX tools look for it.** It is the
  price nearest the current one at which total dealer GEX would change sign if
  the underlying moved there: every contract's gamma is recomputed at prices up
  to 25% either side of the current one, each contract keeping its own implied
  volatility, time to expiry and open interest, and the flip is where that
  total crosses zero (searched in steps of 0.05% of the price, interpolated
  between them). It used to be where GEX summed strike by strike from the
  bottom of the chain crossed zero, at the current price only — a different
  quantity. **What you will see:** with net GEX negative that running sum
  could not cross zero at all, so SPY, QQQ, SPX and other index-like chains
  often showed no flip; they now show one, usually above the price. With net
  GEX positive the old level sat above the price and the new one sits below
  it — the flip can change sides of the price, not just move. A chain whose
  re-priced total keeps one sign across the whole range still shows no flip,
  and the rules that drop a crossing grazing zero or one more than 25% away
  are unchanged. Contracts the source files with a placeholder volatility
  (deep in the money, about 1e-5) are left out of the re-pricing: re-priced at
  their own strike they would be needle spikes thousands of times taller than
  a real contract. The level is shown on the heatmap, in the summary above
  the views and in Changes; the heatmap's "How to read this" describes the
  new definition. Re-pricing costs more than the old walk: about 50 ms more
  per summary on an SPX-sized chain, and on the heatmap 20-80 ms more per
  slider move depending on how many expiries are shown.

### Fixed
- **In-the-money contracts no longer drop out of GEX.** The data source files
  many in-the-money contracts with an implied volatility of 0.00001 — a
  placeholder meaning "no number", not a volatility — and the solver could not
  replace it: the last trade of such a contract usually sits at or below its
  intrinsic value, where no volatility reproduces the price. With the
  placeholder in place the contract had practically no gamma while its open
  interest was real, so net GEX, the gamma flip and the largest-GEX strike
  quietly lost the in-the-money side of the chain. On a live sample of 24
  tickers that was a few percent of open interest on a typical ticker, far
  more on some (15% on MO) and more around the open, and net GEX moved by up
  to 9% of gross GEX once those contracts were priced. Such a contract now
  takes the volatility of the expiry's out-of-the-money smile at its strike:
  the other side of the same strike where it is listed, interpolated between
  neighbouring strikes where it is not, flat beyond the last one. An expiry
  with no out-of-the-money volatility to borrow keeps the placeholder.
  **What you will see:** net GEX, the gamma flip and the heatmap shift on
  chains heavy in in-the-money open interest, most at the open; on SPY, QQQ and SPX during the day the change is small. The screener,
  the contract view and the volatility average show the filled volatility for
  those contracts; the source's own number is kept alongside it, and filled
  rows are flagged as filled rather than counted as solved.
- **The expected move is no longer narrowed by that placeholder.** The
  at-the-money volatility behind it averaged the call and the put at the
  strike nearest the price, and one of the two is always slightly in the
  money — at the placeholder, it halved the move. Only volatilities above the
  solver's floor are counted now, as the walls' reach already did.

Both changes are in the shared formulas (`app/metrics_core.py`, sha256
`0b85ba9a…`): `gamma_flip_from_matrix` is removed, `gamma_flip_by_depth`
takes a chain and a list of expiries instead of a matrix, `gamma_flip_grid`,
`repriced_gex_by_group` and `placeholder_iv_fill` are new, and
`with_solved_iv` adds an `iv_is_filled` column. Day rows written by the
previous formulas are rebuilt by the worker on its next daily pass, as far
back as `DAY_SUMMARY_BACKFILL_DAYS` reaches (45 days by default).

## [0.9.0] - 2026-11-10

### Changed
- **The call wall now stands at or above the price and the put wall at or
  below it, within reach of the price.** A wall used to be the strike with the
  most open interest anywhere in the chain, so it could land on the wrong side
  of the price or far out of the money: a SPY 0DTE chain before the open, with
  the price at 755, showed a put wall at 775 above a call wall at 774. Now the
  call wall is the strike with the most call open interest at or above the
  price, the put wall the strike with the most put open interest at or below
  it, and neither may lie further from the price than twice the largest
  expected move (at-the-money volatility × √time) among the expiries it is
  taken over, or 5%, whichever is wider. A tie goes to the strike nearer the
  price. A side with no open interest in that range has no wall, and the
  screens say "no wall above price" or "no wall below price" instead of a
  number or "n/a". **The levels you are used to may move** — on the heatmap,
  the summary panel and in Changes — and the heatmap's "How to read this"
  describes the new rule.

### Fixed
- **The monthly SPX, NDX, RUT and DJX options expire at the open, and are
  now priced that way.** Their standard monthly series settle on the opening
  print of the expiration date, but time to expiry was measured to the 16:00
  New York close like everything else — six and a half hours too long on the
  last day, a quarter to a third of all the time left on the Thursday before,
  which skews the solved volatility, the greeks and GEX of the series that
  holds most of the monthly open interest. Time to expiry is now measured to
  09:30 New York for these four indices on their standard monthly expiration
  date (the third Friday, or the Thursday before it when the exchange is
  closed that Friday). Weeklies, dailies, XSP and every other ticker keep the
  close. A stored chain has no contract symbols, so the series is told by
  ticker and date: before the open of the monthly date, the few PM-settled
  contracts served at strikes the monthly series does not list are measured
  to 09:30 too. From the open of expiration day the rows are read as the PM
  series of the same strike, which trades until the close, so the date does
  not drop to zero on its own expiration morning.

Both changes are in the shared formulas (`app/metrics_core.py`, sha256
`367b901e…`). Day rows written by the previous formulas are rebuilt by the worker on its next daily pass, as far
back as `DAY_SUMMARY_BACKFILL_DAYS` reaches (45 days by default).

## [0.8.0] - 2026-10-12

### Added
- **Index options: SPX, XSP, NDX, RUT and DJX now collect.** Add them under
  their own names. Since 0.6.0 they were refused with an ETF offered instead,
  on the finding that Yahoo has no chain for a cash-settled index — which was
  true of the symbol that was checked, `^GSPC`, and false of the index's own
  Cboe symbol: under `^SPX`, `^XSP`, `^NDX`, `^RUT` and `^DJX` Yahoo serves 53,
  42, 40, 28 and 12 expiries, dailies included. The chain and the spot price
  now come from that one symbol, so they arrive delayed alike. SPX is the
  largest chain the product collects: 17,774 contracts fetched in 20 seconds
  here, and its heatmap and day row build in 28 and 38 ms. Fixed on the way:
  DJX's price lookup used the Dow itself, a hundred times DJX's level.
  Typing the series roots SPXW or NDXP now points to SPX or NDX, whose chains
  carry them. VIX is still not collected — its options are priced off VIX
  futures, which this source does not serve. One limit of the source, written
  down in the README: on the third Friday of the month Yahoo serves one
  contract per strike, the monthly AM-settled SPX where it is listed, so that
  day's SPXW chain is incomplete.
- **Every view's "How to read this" links its lesson in the Guide.** The
  right end of the block's label reads "Guide · lesson N →" and opens the
  lesson of the public Guide at gammagrid.io that explains that view — the
  put/call ratio for Overview, the GEX heatmap for GEX Heatmap, and so on,
  the same lesson the hosted version links. The sidebar links the Guide's
  contents page. They are plain links: no tracking parameters, nothing
  counted, nothing sent anywhere until you follow one.

### Changed
- **The interface now reads the same as the hosted version.** Same palette,
  same three corner radii, same type scale — and, the change you notice first,
  two typefaces instead of one: labels, headings and the sentences the app
  writes are set in a humanist grotesk, while everything genuinely tabular —
  prices, tickers, dates, greeks — stays monospace with figures that line up
  in a column. The product writes a lot of prose, and prose in a monospace
  face is slower to read for no benefit.
- **The summary above the views became a panel.** The regime's glyph, its
  name, one sentence of reasoning, and the levels as tiles where the number is
  the content and its label sits above it as an eyebrow — the shape the hosted
  product uses, for the same reason: this line is read in the half second
  before the eye moves on.
- **The price chart moved into Overview.** It used to sit above the view
  switcher, which meant all nine views paid for an embedded third-party widget
  — 450 pixels and an outside request — to show the underlying's price on
  screens that are about the option chain. It now sits at the foot of
  Overview, under "Underlying price", where the hosted version keeps it.
- **The GEX heatmap and the day rows behind Changes are built about three
  times faster**, with the same numbers to the last bit. On a stored SPY chain
  of 8,762 contracts the heatmap went from 68 ms to 19 ms and a day row from
  60 ms to 26 ms. Two things were repeated for answers already known: the
  16:00 New York close of each expiry was worked out once per contract rather
  than once per expiry, and the normal distribution was evaluated through a
  wrapper whose argument checks cost more than the arithmetic. The shared
  calculation core is back in step with the hosted version's, including two
  edge cases in the time to expiry that nothing this application stores can
  reach, fixed anyway because the core is a library: an expiry with no date
  now gives no time to expiry instead of one two thousand years in the past,
  and two time-zone-aware expiries naming one instant on different dates are
  no longer given the same close.
- **`yfinance` is pinned to 1.7.0** instead of "0.2.40 or anything newer".
  It is an unofficial wrapper around a website, and a new release can change
  what a chain comes back as; with an open range the same commit collected
  differently depending on the day its image was built.

### Fixed
- **"About X GB per month" now prices a whole collection pass.** Every
  ticker in a pass is stored under its own moment, and the estimate divided
  all stored rows by all moments — the size of one average chain, not of a
  pass over the watchlist — so it came out low by about the number of
  tickers: 0.1 GB a month at hourly for five tickers including SPX, which
  cost about 1.6. It now adds up each watched ticker's chain, averaged over
  its last ten successful collections in the collection log; a ticker not
  collected yet is named under the figure as not counted. Two inputs were
  corrected on the way. A row costs 285 bytes with its indexes, measured on
  this product's own tables (the figure was 214, taken from the hosted
  product). And a session gets a whole number of passes, since the collector
  always takes the first one at the opening bell: seven at hourly, not 6.5,
  and two at four hours, not 1.6. On the install this was measured on, one
  pass of the five tickers wrote 35,879 rows, 10.2 MB; the new figure is
  1.7 GB a month at hourly, against 0.1 before.
- **A curve that only grazes zero is no longer reported as the gamma flip,
  and neither is a crossing more than 25% from the price.** Far from the
  money the cumulative GEX profile can wander a few thousand dollars either
  side of zero while the profile near the price is a billion or more of one
  sign, and when nothing else crossed, "the crossing nearest the price" was
  that graze: SPY with the price at 766 showed a flip of 348.81. A crossing
  now counts only when the profile reaches a meaningful size on both sides of
  it (more than one ten-thousandth of its largest value), and the nearest one
  that counts is still dropped when it lies more than 25% from the price —
  with a graze below no longer counting, the next real crossing can be on the
  far side of the money, and a level that far away says no more about the
  regime than the graze did. A flip that passes both rules keeps exactly the
  level it had. The weather card without a flip now says "no gamma flip
  within 25% of the price" instead of "inside its strike range", which was
  no longer what it meant, and the heatmap's "How to read this" explains
  both rules. The formulas are the hosted product's, byte for byte
  (`app/metrics_core.py`, sha256 `de8bc89c…`); day rows written by the
  previous formulas are rebuilt by the worker on its next daily pass, as
  far back as `DAY_SUMMARY_BACKFILL_DAYS` reaches (45 days by default).
- **The gamma-weather glyphs are the hosted version's again.** Unsettled was
  drawn as a green dot beside a cloud and a bolt, where the hosted product
  draws a sun with rays behind the cloud — both regimes visibly in play — and
  Fair had lost one of its rays. All five states now use the same art, on the
  same grid, as the hosted product's summary strip and share card.
- **Changes no longer reads like graph paper.** Its table had a box drawn
  around every cell, on top of the page's background grid, so every number
  sat in a cage of lines from two sources. The table now has rules between
  rows only, and the background grid is drawn at the strength the hosted
  version uses — the grid colour mixed with the page background — which
  quiets it under every view, not just this one.
- **Changes, OI Delta and the Unusual Activity baseline no longer count a day
  the market did not trade.** With the market closed the collector takes one
  snapshot a day as a safety net — on weekends, on exchange holidays, and just
  after midnight New York on any day — and each of those became a day of its
  own: Changes could compare Saturday with Sunday and present the source's
  weekend re-pricing as a day's change, Labor Day sat in the history as a
  trading day, and before the opening bell OI Delta compared last night's
  snapshot with yesterday's and read zero on every row, because open interest
  is not refreshed overnight. There is now one rule for all of them: a day
  counts once its session has opened, by the exchange calendar — so on a
  Monday the day before is Friday, and before 09:30 New York "today" is still
  the last session. Rows an older version already wrote for such days are
  ignored everywhere; `python -m app.day_summary --drop-non-session-days`
  removes them from the database if you want the table to say the same (see
  UPGRADING.md).
- **"Collection for this symbol is failing" no longer appears after a
  weekend or a holiday.** Outside regular hours Yahoo serves chains with open
  interest zeroed on most contracts, and the quality check rightly refuses to
  store them — but each refusal counted as a failure, and the one snapshot the
  collector takes on each closed day made three in a row by Monday morning:
  the banner, on every symbol at once, about a market that was shut. Such a
  refusal is now reported as the market being closed: it is still in the
  collection log with its reason, but it neither counts towards the banner nor
  towards suspending a symbol. The same refusal during a session, and any
  other error on any day, still counts. Runs already in your log are read the
  same way — on the log collected while writing this, 44 of 57 recorded
  failures were this.

## [0.7.0] - 2026-09-19

### Added
- **A new view, "Changes": two trading days of your own collection, side by
  side.** The one thing this tool has that a web page of today's numbers does
  not is the history it kept on your machine, and it used to show that history
  in four places that never said so. This view says it: pick two days, and read
  what moved between them — the regime, the price, net GEX, the walls, the
  flip, max pain and the expected move of the same expiry, put/call by volume
  and open interest, the weighted volatility, the open interest by side, the
  expiries that rolled off or were newly listed, and the size of the chain.
  Levels are reported in strikes rather than percent, because a strike is the
  grid a wall actually moves on. Colour is reserved for the regime — green
  towards dealer hedging damping moves, purple towards amplifying them — so a
  coloured line means the kind of day changed, not merely a number. Both days'
  GEX profiles are drawn on one chart. The rows behind it are written after
  every collection, and the days a switched-off machine missed are filled in on
  the next start.
- **One line above every view says what the whole chain adds up to.** Eight
  views answered eight questions and none of them answered the first one: is
  dealer hedging damping this or amplifying it today. Net GEX, the walls, the
  gamma flip and the distance to it, with a word for the regime and a sentence
  saying what that word means.
- **Every screen now says when its data stopped being current.** A chart that
  has quietly frozen is worse than an empty one: the empty screen is read
  correctly and the frozen one is not, and until now the only clue that
  collection had stopped was a timestamp in a caption on one tab out of eight.
  A ticker whose collector was refused, or whose worker never came back after a
  reboot, or whose interval never lands inside a session, is now said so above
  the charts. Four states, kept deliberately apart so that the ordinary one
  does not teach you to ignore the others: nothing at all while collection is
  healthy, a calm note when the market has simply been shut since the last
  collection, a warning when the market was open and nothing arrived, and a
  warning naming the refusals when the source keeps saying no. The line between
  "resting" and "stale" is drawn on how much of the gap the market was actually
  open for, so weekends, holidays and half-days all come out right without any
  of them being a special case.
- A symbol the source keeps refusing no longer gets "click Collect data"
  printed underneath the sentence explaining that collecting is what is
  failing.

### Changed
- **Realized volatility is no longer downloaded while a page is being drawn.**
  The RV(10d)/RV(20d)/RV(30d) figures beside a contract's implied volatility
  came from six months of daily closes fetched from the data source in the
  middle of rendering the Contract tab, with a thirty-minute cache as the only
  thing making that bearable — in a file that says, about the market status
  twenty lines higher, that a page render has no business making a network
  call. They are now written once a day per ticker by the collection pass and
  read from the database, which also means the caption can say which source
  they came from and which day they are for. Collecting by hand with the
  worker switched off gets them on exactly the same terms as collecting on a
  timer, and a price source that is unreachable costs the caption rather than
  the collection.

## [0.6.1] - 2026-09-08

### Fixed
- **Gamma Flip could point far outside the traded range.** The level is meant
  to be the zero crossing of the cumulative GEX profile nearest the underlying
  price; taking the first crossing instead reported the deepest one, because
  the walk runs over the whole strike range on purpose (so the flip does not
  move when the display band moves) and that range reaches well below the
  money, where the running sum is still near zero and flips sign on rounding.
  Measured on the sibling product: AAPL showed a flip of 137.24 against an
  underlying of 319.70, and 161 of 200 snapshots had more than one crossing.
  The flip is now the crossing nearest the current price, and a strike
  carrying no exposure at all no longer counts as a crossing on its own — the
  same bug separately put SPX thousands of points below the money.
- **Charm's description said "per day" for a number that is per year.** "How
  much delta 'ages' over one day" used the annual formula underneath it; the
  text now says per year and quotes the daily figure alongside it.
- **The GEX Heatmap's strike-range slider stopped doing anything past a
  point.** It asked for a percentage band and then quietly trimmed the result
  to a 45-row window around the money — so on any chain with more strikes
  inside the narrowest band than that (SPY has 77 within ±5% of the money,
  SPX has 154), the slider produced the identical table everywhere from 5% to
  50%. Replaced with a count of strikes each side of the money, which asks for
  the same thing on every chain; asking for more now visibly draws more, up to
  a 45-row viewport before the table scrolls.

### Changed
- **Contract greeks history is computed in one batch instead of one snapshot
  at a time.** Measured on the sibling product, which runs the same function:
  roughly 400 ms saved on a contract collected every 15 minutes over half a
  year, with the numbers on screen unchanged (checked against the row-by-row
  path to 1e-12). Self-hosted installs feel this more than a server does —
  this runs on somebody's own machine, and rarely a dedicated one.

## [0.6.0] - 2026-08-30

### Added
- **The Add-ticker box is a search box.** Type `Apple` and get AAPL, type
  `tesla` and get TSLA — by company name as well as by symbol, filtering as
  you type. A symbol the directory does not list can still be typed in the same
  box, so there is one door rather than two, and the list is ordered so that
  what you already watch comes first and a primary listing beats the funds
  named after it. Behind it is the public Cboe directory of symbols with listed
  US options, downloaded on first use and refreshed weekly. Nothing about your
  watchlist is sent anywhere to obtain it, nothing else in the product depends
  on it, and without it the box behaves exactly as it did before — a field you
  type a symbol into.
- **One answer to "that symbol will not work", given as you type.** Four kinds
  of wrong used to be answered by three mechanisms in three voices, with holes
  between them: `SAP.DE`, `BTCUSDT` and `9988.HK` got nothing at all while the
  help text under the very same box named ADRs as the answer. Now a symbol the
  source refuses, an instrument with no US-listed options, a non-US listing of
  something that does trade here, and a near-miss typo are one question with
  one answer — before you press Add, without a network request, and naming the
  substitute where there is an honest one (`SAP.DE` → SAP, `9988.HK` → BABA,
  `BTCUSDT` → IBIT). Only the source's own refusal takes the Add button away;
  everything else is this product's reading of what you meant, and being wrong
  about that costs you a sentence rather than the ability to try.
- **Holidays and half-days are known to the collector.** Until now the
  question "is the market open" was answered by a clock that knew about
  weekends and nothing else, and it said "open" on Thanksgiving: a full
  collection pass against a source that limits requests, and one more
  "trading day" in the history that OI Delta and the Unusual Activity
  baseline stand on. The trading calendar now comes from the
  `exchange_calendars` package — a version bump rather than a list of dates
  somebody has to remember to update — including unscheduled closures and the
  real 13:00 close of a half-day. The import is optional: without the package
  the behaviour is exactly what it was, weekends and session hours.
- **Symbols this data source will not serve now say so, and say what to use
  instead.** SPX, XSP, NDX, RUT and DJX are real, listed, heavily traded index
  options; Yahoo has no chain endpoint for any of them. Adding one used to be
  accepted and then failed on every cycle with "the symbol does not exist or
  the source is limiting requests" — a claim the person who typed SPX knows to
  be false, which costs every other message this product prints its
  credibility. The provider now declares what it refuses and what tracks the
  same underlying (SPX → SPY, NDX → QQQ, RUT → IWM, DJX → DIA; VIX maps to
  nothing on purpose, because an ETF on VIX futures is a different
  instrument). Used in three places: the refusal when adding, a banner on the
  ticker's page, and a filter in the collector, which no longer spends a
  request per cycle on a symbol the source has already refused.

### Changed
- **Implied volatility is solved from the contract's price rather than taken
  from the data source.** Yahoo leaves it missing on part of a chain and
  reports numbers that do not reproduce the quoted price on another part, and
  every greek, the GEX profile, the screener's filters and the surface are
  built on that column. Every screen now inverts the price itself as it draws;
  where a price does not determine a volatility the source's number still
  stands, so nothing disappears off a chart. The source's own value is kept
  alongside ours rather than replaced.
- **The collection log names the exchange calendar when it is the calendar
  that answered.** It said "clock, New York" either way, which on a holiday
  described exactly the behaviour that was removed — and somebody reading the
  log to find out why nothing was collected would have concluded the calendar
  was not installed.
- **The stored volatility average catches up to the new model on its own.**
  One number in this product is stored rather than computed as it is drawn:
  the volume-weighted average per collection, which is what the Volatility
  chart reads. Every row of it written before this release holds the data
  source's number. There is nothing to run — the collector rewrites them in
  the background, newest first, a bounded batch per pass, and the chart says
  how many are left until there are none. Nothing collected is touched: the
  averages are recomputed from chain rows that are only read.
- **The GEX Heatmap prices the chain once per render instead of three
  times.** The matrix, the gamma flip and the per-expiry net GEX each used to
  build their own copy of the same greeks, on a screen whose two sliders rerun
  the whole script on every nudge. The flip and the per-expiry figures are now
  read off the matrix that was already built. Measured on the sibling product,
  which runs the same function: 854.6 ms to 66.7 ms on a 13,160-contract SPY
  chain, with the numbers on screen unchanged (max |Δ| = 0 over 357 × 10 cells
  of a live chain). Self-hosted installs feel this more than a server does —
  this runs on somebody's own machine, and rarely a dedicated one.

### Fixed
- **The checks no longer pass or fail depending on the day of the week.** The
  volume-baseline check built its data out of trading days while the code
  under it excludes the current calendar day, so at a weekend it counted four
  days of history against a reference of three — 115 against 20 — and CI on
  `main` was red from a Sunday until a Monday fixed it without anybody
  touching the code. A red mark that heals by itself teaches people not to
  read the checks. The fixture and the rule it verifies now read the same
  clock, and the builder is verified over a year of anchors so that every
  weekday, both daylight-saving changes and the year boundary are covered.

### Internal
- `app/metrics_core.py` is byte-identical to the hosted product's copy again.
  It had drifted by 563 lines and eleven functions — the implied-volatility
  solver, the batched GEX path and max pain over time — while both products
  went on describing it as shared, which is the worst of the three possible
  states: a false guarantee exactly where the numbers are computed.
- New migration `0007_symbol_catalogue.sql`: one table for the downloaded
  symbol directory. Additive and disposable — it holds no collected data, only
  a copy of a public file that the next refresh rebuilds.
- New migration `0006_own_implied_volatility.sql`: one nullable column on
  `snapshot_iv_summary` and a partial index over the rows still to be
  recomputed. Additive, so a rollback to an older version survives it.

## [0.5.2] - 2026-08-25

### Fixed
- **A ticker with adjusted contracts collected nothing at all.** After a split
  or a special dividend an adjusted option series trades beside the standard
  one at the same strike, expiry and type — which is exactly the identity the
  contract registry is keyed on. The registry upsert then tried to touch one
  row twice in a single statement, Postgres refused the whole statement, and
  because the chain and the registry are written in one transaction the
  snapshot died with it. Not a partial collection: none at all, on every cycle,
  for as long as the adjusted series existed, with nothing on screen to say so.
  The chain is now reduced to one contract per identity before it is stored,
  and the standard series is the one kept — it is where the volume and open
  interest are. Nothing already collected is touched.
- **The spot price failing produced an error nobody could act on.** A mistyped
  symbol showed `float() argument must be a string or a real number, not
  'NoneType'` in the collection log, and sometimes `'currentTradingPeriod'`
  instead — the same missing symbol raises different types depending on the
  yfinance version. The check is now on the value rather than on the type of
  the explosion, and the message names the two causes you can actually be in:
  the symbol does not exist, or the source is limiting requests.
- **Being rate-limited made it worse, and blamed the wrong ticker.** The retry
  helper treated "you are asking too often" like a network blip and tried
  again, three times per call, for every expiry of every ticker — which is
  precisely what extends a rate limit. One mistyped symbol could burn a dozen
  requests before the first valid ticker was reached, after which the source
  refused that one too and the log recorded the failure against a ticker that
  was perfectly fine. Rate limiting is now recognised, never retried, and stops
  the whole pass; the sidebar says so and names the time collection resumes.
- **The monthly disk estimate was about five times too high.** It multiplied by
  24 hours and 30 days, which stopped being true in v0.5.0 when the collector
  began sleeping through a closed market. It now counts trading sessions and
  the one snapshot taken per closed day. The figure is shown at the moment you
  decide whether to switch collection on, and a fivefold exaggeration is enough
  to make that decision for you.
- **Archiving read the entire snapshot table twice on every pass**, including
  passes with nothing to archive, because filtering on `expiry` cannot use any
  index this schema has. Expired contracts are now found through the contract
  registry, which indexes exactly that. On a large database the difference was
  measured at 333,025 blocks against 7. Nothing about what gets archived
  changes.

### Added
- **A ticker is checked before it is added.** `APPL`, `NASDAQ` and `BTCUSD`
  used to be accepted in silence and then fail on every collection forever.
  They are now refused with the answer instead of just the refusal — the
  correct spelling, or the fund that tracks what you asked for. If the source
  cannot answer the question, the ticker is accepted: a valid symbol rejected
  because Yahoo had a bad minute is a worse failure than the typo this catches.
- **A symbol that has never once collected stops being asked for** after six
  consecutive failures, and says so in the watchlist rather than only in the
  log. Only ever a symbol with no history at all — an outage fails everything
  at once, and a ticker that has been collecting for months must survive one.
  Nothing is deleted, and one success lifts it permanently.
- **The app says which version it is**, in the footer of the sidebar. Every
  self-hosted installation runs a different one and nobody remembers which, so
  a screenshot of a problem used to start with a round of correspondence. Read
  from `CHANGELOG.md`, so it cannot drift out of step with the release.
- **How much history a ticker has, before you add it.** A new install starts
  empty, so the first chart is a single point by construction — which reads as
  a broken tool rather than as the beginning of a history.

### Changed
- **The hosted version is open**, and the README says so where it can be seen
  rather than at the bottom: [app.gammagrid.io](https://app.gammagrid.io/), free
  while it is in beta. Nothing about self-hosting changes — this repository is
  still the whole product, and the file that computes every number is
  byte-identical in both, with a CI job that fails if it ever stops being.

## [0.5.1] - 2026-08-18

### Fixed
- **"Where the price went" now says which reason refused the split.** The panel
  has two: a contract whose implied volatility did not pass the data-quality
  guard, and a contract too cheap for the arithmetic to mean anything — under
  five cents, every greek is a statement about rounding. Only the first was ever
  reported, so a cheap contract was told it had a data problem it did not have.
  Measured on the sixty most-collected SPY contracts in a real database: 47
  decompose, 13 are refused, and all 13 are refused for being cheap. The message
  now names the price, says how many days it applies to, and points at the
  contracts that will show a decomposition.

### Changed
- **The README says what the history is for.** The first screen promised dealer
  GEX, max pain, open interest and an IV surface — which is what every option
  chain viewer promises. What none of them do is keep the chain: the price
  decomposition, the overnight open-interest move and the gamma profile as it
  stood last Tuesday all exist because every snapshot is stored. That is now the
  second paragraph rather than something you find by reading to the end.
- **Asking for a star, where a star might be earned**: a button at the bottom of
  the sidebar, and a line at the end of the quick start. Deliberately not a
  dialog that waits for a successful collection and then interrupts it.

## [0.5.0] - 2026-08-18

### Added
- **Expired contracts are reachable again.** Their history was always stored, but
  the Contract tab builds its lists from the latest chain — which has no row for
  something that no longer trades — so a contract vanished from the dropdowns on
  expiry day. A "Show expired contracts" toggle brings them back, marked `⏳`,
  with the real range of collected history spelled out. On the database this was
  built against that is 7,098 contracts that could not be opened before.
- **Where the price went**: a per-contract waterfall splitting the price change
  into delta, gamma, vega, theta and the residual, plus a running total by day.
  No entry price is needed and none is asked for — this is a property of the
  contract. The residual is always shown: a decomposition that hides its own
  error cannot be checked.
- **Times are shown in your own timezone**, labelled with it, everywhere an
  instant appears. Aggregation is unaffected — daily metrics stay anchored to the
  New York trading day, so the same data gives every reader the same numbers.

### Changed
- **The collector sleeps through a closed market**, taking one snapshot per
  closed day instead of one per interval. Measured on a year of data: between two
  adjacent weekend snapshots not one contract of 14,230 changed its price, volume
  or open interest, while implied volatility moved on 13,727 — the provider
  recomputing from a frozen price as the clock ticks. Those snapshots also broke
  three views, so this is a correctness fix as much as a saving.
- **Daily metrics count trading days**, in New York rather than UTC. A Saturday
  is a copy of Friday, and counted as a day it made OI Delta compare Friday with
  Friday, and filled two sevenths of the Unusual Activity baseline with
  repetitions.

### Database
- New table `contract_registry`, one row per contract, backfilled from history on
  first start. It replaces a `SELECT DISTINCT` whose cost grows with the number
  of SNAPSHOTS rather than contracts — measured at 152,409 index entries read to
  return 13,449 contracts.

## [0.4.2] - 2026-08-15

### Fixed

- **Two data sources are never shown together.** Every row has recorded which
  provider produced it since the provider interface landed, but nothing on the
  read side looked at it. With the one provider that ships, that was invisible;
  with a second one it was wrong. Implied volatility is *calculated* by a
  provider rather than observed, so two of them legitimately differ on the same
  contract on the same day, and a chart drawn from both shows a move nobody
  traded.

  The sharper failure was in the views that show the latest collection: they
  took the newest timestamp regardless of source and then every row at it, so
  two providers collecting the same minute fed dealer GEX and Max Pain each
  contract twice, and Unusual Activity listed every contract as two rows.

  Every screen now works from one source — the one that collected most
  recently — and says so when a ticker has history from more than one. Nothing
  is deleted: the other provider's rows stay where they are and reappear when
  it is the freshest source again. Choosing between sources by hand is a
  separate feature and waits until somebody actually runs two.

### Added

- `collection_runs.source`, so the list of collection moments every history
  screen stands on can be scoped to one provider. Existing rows read as
  `yahoo`.

## [0.4.1] - 2026-08-15

### Fixed

- **The Volatility chart stops changing under you.** The volume-weighted
  average IV was computed on read, so a point from three months ago was
  re-averaged over a shrinking set of contracts as they expired and moved to
  the archive — the same July point showed one value in August and another in
  October. It is now computed when the chain is collected and stored with it,
  which is what it was.

### Changed

- **No view loads a ticker's whole history any more.** Every screen used to
  work from one frame of every row collected for the selected ticker, loaded on
  each interaction and filtered in pandas by whichever view was showing. That
  was fine while collection was a button — history only grew when you pressed
  it — and stopped being fine the moment v0.4.0 let it run on a schedule.
  Measured in a running container on 102,124 rows: **301 ms** for the old
  whole-history read against **36 ms** for the latest snapshot, 26 ms for a
  chosen moment in Replay, 59 ms for the two days OI Delta compares, and 1 ms
  for the Replay list. The gap widens with every day you collect.

  Each view now asks for what it shows: one snapshot for the screener, max
  pain, the GEX profile and the selectors; the chosen moment for the heatmap;
  two calendar days for OI Delta; one contract for the Contract view.

- **The Replay list comes from the collection log** rather than `SELECT
  DISTINCT` over the snapshots. The collector writes one timestamp per pass
  into both, and the log holds one row per pass against one row per contract
  per pass — Postgres has no loose index scan, so the old query's cost grew
  with how long you had been collecting rather than with the size of the answer.

- **The Unusual Activity baseline is rebuilt once a day by the worker** instead
  of aggregated on every view: it is a mean and deviation over one snapshot per
  day per contract, and the answer does not grow with time even though the
  input does. What is **not** stored is the verdict — the rules deciding what
  counts as unusual stay in the shared calculation core, and the checks assert
  the stored numbers equal what those functions compute over the same rows.

  Nothing here changes what gets flagged.

## [0.4.0] - 2026-08-15

### Added

- **Scheduled collection.** Pick an interval in the sidebar — off, every 15
  minutes, hourly, every 4 hours, once a day — and a small worker container
  keeps collecting while nobody is looking. Off by default, because a tool that
  starts hitting a free API the moment it is installed has made a decision that
  was not its to make. Fifteen minutes is the floor, enforced in code rather
  than only in the list, since the limit belongs to the data source. The
  interval is a setting the worker re-reads every cycle, so changing it takes
  effect without restarting anything.
- **The interval selector states what it costs.** GB per month for *your*
  watchlist, computed from what you have already collected, shown at the moment
  you choose. A background process filling a stranger's disk without ever
  naming a number is how a tool gets uninstalled angrily; the README carries
  the same arithmetic for both a small watchlist and one with an index ETF.
- **Archiving.** Contracts expired more than 30 days ago move to a separate
  table, so the one every chart reads stops carrying contracts that can never
  trade again. Moved, never deleted — collected data is time, and time cannot
  be re-fetched — and every historical view reads both tables.
- `scripts/import_sqlite.py`, to bring a pre-v0.4.0 database across. Databases
  from before v0.3.0 work too: the greeks and `source` columns they lack are
  filled the way that upgrade filled them. The old file is opened read-only.

### Changed

- **Storage is Postgres, not SQLite.** This is what made scheduled collection
  possible at all: a background writer working every few minutes while the
  dashboard reads is the workload a single-writer lock is worst at. `docker
  compose up` is still one command and now starts a database beside the app.
  The costs, stated plainly: a backup is `pg_dump` rather than copying one file,
  running from source means having a Postgres to point `DATABASE_URL` at, and
  existing data needs the import above. See UPGRADING.md.
- **Schema changes go through a migration runner** rather than `CREATE TABLE IF
  NOT EXISTS` on every connection. Two processes now start together, and
  "create everything if missing" run twice at once is a race; an `ALTER` guarded
  by catching the error re-runs forever and reports nothing. The runner keeps a
  ledger, takes an advisory lock so concurrent starts are safe, and refuses to
  start if a migration that was already applied has since been edited.
- **Both snapshot indexes now lead with `(ticker, source)`.** The column has
  existed since v0.3.0 and the indexes had not caught up, so every query
  filtering by source — which is all of them — left that filter to be applied
  after the scan.
- **Expired contracts no longer count toward the ticker's average IV.** A
  contract past its expiry date has no implied volatility — it diverges as time
  to expiry goes to zero — and a source that reports one anyway reports a
  sentinel. Those contracts still carry the whole session's volume, which on an
  index ETF's zero-day expiries is the largest in the chain, so the weighted
  average followed the sentinel rather than the market: measured on the hosted
  sibling at 13.53 against 0.163 once they are excluded, one such spike per day
  with the real series flattened underneath it. The comparison is by date and
  inclusive — a contract expiring today is real trading during today's session.
  `iv_weighted_average` therefore needs `expiry` and `collected_at` columns now;
  every snapshot frame has both.
- **Unusual Activity compares today against completed days only.** The baseline
  used to include an earlier collection of the current day, and volume
  accumulates through a session — so a contract was partly being compared
  against a fraction of itself, which is the same mixing of moments within a
  trading day that the daily collapse already existed to prevent. Fewer
  contracts will be flagged on a day you have collected several times.
- `volume_stats` is now a function of its own, and `unusual_activity` accepts
  its result as an argument. Nothing changes if you do not pass one. It exists
  so that a deployment large enough to care can compute that baseline outside
  pandas, while the rules deciding what counts as unusual stay here, in one
  place, for every deployment.

### Fixed

- **A contract whose data source quotes no implied volatility no longer breaks
  the greeks.** `_black_scholes_greeks` compared `iv <= 0` without first asking
  whether there was an `iv` at all, and a missing one arrives as `None` — which
  raises rather than comparing false. It now returns NaN for every greek when
  an input is missing, which is a different statement from the zeros an expired
  contract returns: expired means no optionality is left, missing means there
  is nothing to compute from, and drawing the second as a flat zero would make
  an absence of data look like a measurement. Yahoo quotes an IV on nearly
  everything, so this was invisible here — but the provider interface added in
  v0.3.0 exists so that other sources can be plugged in, and a source that
  declines to price a far out-of-the-money strike is ordinary. Found in the
  hosted sibling that shares this file, on a strike 36% out of the money whose
  every snapshot carried a price and no volatility.

## [0.3.0] - 2026-08-12

### Added

- **A shared calculation core.** `app/metrics_core.py` now holds every metric
  calculation and is byte-identical to the copy in the hosted version, with the
  rules written at the top of the file. `app/metrics.py` re-exports it, so
  nothing that calls a metric had to change. The reason is a real defect rather
  than tidiness: the two versions had drifted, and this one was computing greeks
  with no dividend yield — measured on the other side at 11% off on a high-yield
  name's forward and 0.05 of delta on long-dated contracts. Carrying fixes
  across by hand is what failed; a shared file with a checked hash is the
  replacement.
- **Greeks now take a dividend yield.** `_black_scholes_greeks` uses the
  generalized Black-Scholes formulas, and charm is computed per option type
  rather than shared between calls and puts — sharing it is only correct when
  the yield is zero. **No number in this release changed**: with no yield
  supplied the formulas reduce exactly to the previous ones, and a check
  asserts that over 432 combinations of spot, strike, maturity, volatility and
  rate, against the previous implementation itself rather than pasted
  constants.
- **A provider interface, so a data source is a plug-in.** `app/providers/`
  defines what a source has to do; `collector.py` no longer imports `yfinance`
  and works over whatever it is handed. Adding your own source is a new file
  there and two lines in the registry — the module docstring walks through it.
  Yahoo remains the default and still needs no account, no token and no card.
- Four provider-greek columns and a `source` column in `option_snapshots`.
  Existing databases upgrade in place on first open, with no manual step;
  existing rows are labelled `yahoo`, which is what they are. The label has to
  exist before a second source does — two providers derive implied volatility
  differently, and a chart mixing them draws a move that never happened, which
  cannot be untangled afterwards if the rows were never labelled.

- `UPGRADING.md`, new: what each release does to a database you have already
  filled, and whether it can be undone. The changelog says what changed; that
  file says what it costs, which is the question that decides whether to
  upgrade today. This release's entry is **one-way** — safe, but keep a copy of
  `data/options.db` until you have seen a chart.

### Fixed

- One contract with no implied volatility no longer empties the whole day's
  volume-weighted average IV. `np.average` computes `sum(a·w)/sum(w)` and
  `NaN·0` is still `NaN`, so a single zero-weighted row with a missing IV
  poisoned the result. Invisible while Yahoo was the only source, because it
  quotes an IV on everything; a provider that legitimately reports none for
  part of a chain empties the chart completely. Fixed now rather than later
  because the provider interface in this release is exactly what makes that
  possible here.

## [0.2.0] - 2026-08-08

### Added

- Two more check scripts, and CI runs both. `tests/unit_tests.py` covers the
  pure functions — is the number right — without needing a database;
  `tests/render_views.py` draws every dashboard view on a throwaway database and
  also reads the source to catch a name defined in one view and used in another,
  which is a failure only that view would show. `tests/coverage_report.py` runs
  the unit and smoke scripts together and fails if any function in `db.py`,
  `metrics.py` or `collector.py` has no check calling it at all — network calls
  are exempt by name, with the reason written next to them. All of it is offline:
  nothing in CI depends on Yahoo being reachable.

### Changed

- The eight sections are now a view selector rather than tabs, and only the one
  you are looking at is computed. Streamlit has no lazy tabs: the body of every
  tab ran on every interaction and the browser simply hid the other seven, so
  each click paid for eight views to show one. Measured on a realistically-shaped
  chain (3,520 contracts per collection, 211,200 stored rows), a page render went
  from 1.68s to 0.63s — and tripling the stored rows had barely moved the old
  number, which is what says the cost was the tabs rather than the data. The
  trade, stated plainly: switching between sections used to be instant because
  everything was already in the browser, and now costs one render of that one
  section.
- A page load now reads the last 365 days of a ticker's history instead of all of
  it, with a "Load full history" toggle that fetches everything on request. The
  bound is a default, never a cap: collected data is the most valuable thing in the
  app and a rolling window must not silently hide a long-lived contract's early
  history. Collection is a manual button today, so history only grows when you press
  it — but an unbounded read is what would turn scheduled collection, when it
  arrives, into a complaint about the app being slow.
- The Put/Call Ratio chart is aggregated in SQL rather than by loading every raw row
  and grouping in pandas — the same numbers (asserted against the previous
  implementation to 1e-9) for a fraction of the work.

### Fixed

- Clicking a pinned contract now actually selects it. The handler wrote to the
  selectors' old, unsuffixed session keys after those selectors were keyed by
  ticker, so the click silently did nothing.
- The Contract tab no longer offers a call/put side that was never collected.
  Far-OTM strikes are routinely quoted on one side only, and the type selector
  offered both regardless — picking the missing one gave "No history for the
  selected contract", which was true and useless. It now lists only the sides
  present for the chosen expiry and strike, and a remembered selection that
  disappears from a narrowed list is forgotten rather than raising.
- The screener hides contracts that have expired since the snapshot was
  collected, with a checkbox to include them and a count of how many there are.
  Their greeks and DTE are correct as of the collection — that is the only
  honest way to price them — but with collection on a manual button the latest
  snapshot can be days old, and listing a dead contract with a positive DTE in a
  "what can I trade" view is misleading. On an 11-day-old snapshot this is 826 of
  5,546 contracts for GLD and 2,205 of 10,526 for SPY.
- Switching tickers no longer leaves charts blank. Expiry, strike and option-type
  selectors kept their value across a ticker change, so a date the previous ticker
  traded carried over to one that doesn't — Max Pain, the GEX profile and the IV
  chain slice then filtered to nothing and looked broken while the data was fine.
  Touching the selector "fixed" it, which is what made this look like a rendering
  glitch rather than a wrong value.
- The Max Pain / GEX tab now defaults to the nearest expiry that still has time
  left. Most tickers list an expiry for the current day and it sorts first, so the
  default landed on the one expiry whose gamma is zero by definition: an empty
  chart under a "Net GEX: 0" banner, with Max Pain right above it showing a normal
  number because it needs only open interest. Expiries with no time left stay
  selectable, labelled "no gamma left", and explain themselves instead of drawing a
  flat zero. The GEX Heatmap drops them from the matrix — a heatmap has nowhere to
  explain a blank column.
- The GEX Heatmap no longer crashes for a ticker with a single tradeable expiry
  (`st.slider` requires min < max). Found by rendering the page for a thin ticker.

- Time to expiry is now measured to the 16:00 ET close instead of to midnight of
  the expiration date, and keeps its fractional part. Two errors compounded in the
  old `(expiry - collected_at).days / 365`: a contract still trading through its
  final session already counted as expired, so every greek collapsed to zero from
  midnight onward; and truncating to whole days understated the remaining life by
  up to 24 hours. Both are negligible on long-dated contracts and dominant on the
  near-dated ones where gamma is largest — measured on a real snapshot two days
  before expiry, 2.00 days by the old formula against 2.93 actual, which overstated
  net GEX by roughly 15% (6% at four days). Affects the screener's greeks, the GEX
  profile and heatmap, the Contract tab's greek history, and the IV surface's
  maturity axis. Daylight saving is handled properly: the same expiry date closes at
  20:00 UTC in summer and 21:00 UTC in winter.

## [0.1.3] - 2026-07-29

### Added

- Data-quality guard on the Contract tab: `implied_volatility` that's a strong outlier
  vs. a contract's own history and isn't corroborated by a matching move in
  `last_price` is treated as unreliable for that one snapshot — the chart shows a gap
  instead of a spike or dip. Deliberately provider- and magnitude-agnostic: a genuine
  large real move always shows a matching price move too, so this never fires on real
  volatility. (An earlier version compared to an absolute Black-Scholes price instead;
  reverted the same day after it broke on real long-dated, high-dividend-yield names —
  see commit history.) Also fails open when suppression would cover more than 30% of a
  contract's history: found live on this repo's own shorter local dataset, where a
  near-even split between an old glitch value and the current one made the median
  itself unreliable and blanked an entire contract's greeks instead of just the glitch.

## [0.1.2] - 2026-07-24

### Fixed

- `StreamlitColorLengthError` on the Volatility (IV) tab's chain-slice chart: it
  crashed whenever the latest snapshot for a given expiry had only calls or only
  puts (a fixed 2-color list no longer matched the actual column count). Colors
  are now built from the chart's real columns, and an empty slice shows an info
  message instead of reaching the chart at all.

## [0.1.1] - 2026-07-23

### Changed

- Dashboard visuals aligned with the GammaGrid brand: grid background, mono display
  font on headings/tabs, purple/green chart palette, and a sign-colored GEX-by-strike
  bar chart (Altair). The IV surface deliberately keeps Viridis — a perceptually-uniform
  scale reads better on a continuous 3-D surface.

## [0.1.0] - 2026-07-20

Initial public release — see the [Roadmap](ROADMAP.md) for what's next.

### Added

- Multi-ticker options watchlist with on-demand snapshot collection via Yahoo Finance (`yfinance`)
- Put/Call Ratio over time
- Max Pain per expiry
- Approximate dealer Gamma Exposure (GEX): per-expiry profile and a strike × expiry
  heatmap with Call Wall / Put Wall, Gamma Flip level, and historical Replay
- Implied volatility surface, per-expiry skew slice, and volume-weighted average IV over time
- Options screener with the full set of greeks (delta, gamma, theta, vega, rho, vanna, charm) and range filters
- Unusual activity detection based on a per-contract volume z-score, with a fallback for thin history
- Day-over-day open interest delta, sorted by move size
- Per-contract price/IV/greeks history with pinning
- Collection log with data-quality diagnostics (`oi_zero_fraction`) surfaced in the UI
- Docker / Docker Compose quick start; GammaGrid brand theme (`.streamlit/config.toml`)
- AGPL-3.0 license

[Unreleased]: https://github.com/gammagrid/gammagrid/compare/v0.13.0...main
[0.13.0]: https://github.com/gammagrid/gammagrid/compare/v0.12.0...v0.13.0
[0.12.0]: https://github.com/gammagrid/gammagrid/compare/v0.11.0...v0.12.0
[0.11.0]: https://github.com/gammagrid/gammagrid/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/gammagrid/gammagrid/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/gammagrid/gammagrid/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/gammagrid/gammagrid/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/gammagrid/gammagrid/compare/v0.6.1...v0.7.0
[0.6.1]: https://github.com/gammagrid/gammagrid/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/gammagrid/gammagrid/compare/v0.5.2...v0.6.0
[0.5.2]: https://github.com/gammagrid/gammagrid/compare/v0.5.1...v0.5.2
[0.5.1]: https://github.com/gammagrid/gammagrid/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/gammagrid/gammagrid/compare/v0.4.2...v0.5.0
[0.4.2]: https://github.com/gammagrid/gammagrid/compare/v0.4.1...v0.4.2
[0.4.1]: https://github.com/gammagrid/gammagrid/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/gammagrid/gammagrid/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/gammagrid/gammagrid/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/gammagrid/gammagrid/compare/v0.1.3...v0.2.0
[0.1.3]: https://github.com/gammagrid/gammagrid/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/gammagrid/gammagrid/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/gammagrid/gammagrid/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/gammagrid/gammagrid/releases/tag/v0.1.0
