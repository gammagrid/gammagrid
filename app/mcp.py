"""A read-only MCP server over this installation's own database.

    python -m app.mcp

Lets an assistant such as Claude answer questions about YOUR collection —
"where are SPY's walls today", "how did they move this week", "which contracts
traded unusually" — by calling a handful of tools that read what the collector
has already stored. docs/mcp.md says how to connect a client.

WHAT IT IS NOT. It does not collect, add tickers, change settings or reach the
network: it speaks MCP over stdin/stdout to the client that started it, and
reads Postgres. Nothing is sent anywhere else, and there is no account, token
or port. It runs inside the app's own container (`docker exec -i ...`), where
the database is already reachable and nothing new is published.

WHY IT CANNOT WRITE. Every connection drops to the `gammagrid_reader` role
(migration 0010) and switches the session to read-only before its first
query. The role has SELECT and nothing else, so a write that a later edit of
this file sends by mistake is refused by the database. That is a guard against
mistakes in this code, not a sandbox: a session can leave a role it switched
to (RESET ROLE), which is why NO VALUE FROM THE CLIENT EVER BECOMES SQL TEXT
here — arguments travel only as query parameters, and tests/mcp_test.py
checks that. The server also never runs migrations — `db.get_connection`
does, which is why this module opens its own connection instead.

THE NUMBERS ARE THE DASHBOARD'S. Every figure comes from the same functions the
views draw with (`metrics`, `day_summary`, `db`), on the same source the views
would pick (`db.active_source`). Nothing is recomputed differently here, so an
answer and the screen cannot disagree.

STDOUT IS THE PROTOCOL. Anything else printed there corrupts the stream the
client is parsing, so logging goes to stderr and nothing here prints.
"""

from __future__ import annotations

import datetime as dt
import functools
import json
import logging
import math
import sys
from typing import Annotated, Literal

import pandas as pd
import psycopg
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field

from app import config, day_summary, db, freshness, market_calendar, metrics, migrate, weather

log = logging.getLogger("gammagrid.mcp")

READER_ROLE = "gammagrid_reader"
DASHBOARD = "the GammaGrid dashboard (http://localhost:8501 by default)"
GEX_NOTE = "GEX is approximate: the dealer sign is a heuristic (dealers long calls, short puts)"

# Limits on what one answer may carry. An answer is read by a model, and every
# row costs the person tokens; these are the sizes a question needs, not the
# sizes the database could return.
DEFAULT_STRIKES = 20
MAX_STRIKES = 80
DEFAULT_ROWS = 20
MAX_ROWS = 50
DEFAULT_HISTORY_DAYS = 30
MAX_HISTORY_DAYS = 180
MAX_EXPIRIES = 12
TERM_EXPIRIES = 8
IV_HISTORY_DAYS = 14

TICKER_PATTERN = r"^[A-Za-z0-9.^/=\-]{1,16}$"
EXPIRY_PATTERN = r"^\d{4}-\d{2}-\d{2}$"

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)

INSTRUCTIONS = (
    "GammaGrid, self-hosted: these tools read this installation's own stored option-chain "
    "collections — dealer gamma exposure (GEX) and its walls and flip, max pain, the "
    "strike-by-strike GEX profile, day-over-day changes, open-interest change, unusual volume and "
    "implied volatility — for the tickers on this installation's watchlist. Every answer says when "
    "the figures were collected; nothing is fetched live. "
    f"{GEX_NOTE}. The tools only read: adding a ticker or collecting happens in {DASHBOARD}. "
    "Call watchlist first when unsure what is collected."
)


class Refused(Exception):
    """The answer is a sentence the person can act on, not data.

    Raised for the two things that are genuinely not an answer — a ticker this
    installation does not collect, and a database the server cannot read — and
    turned into an `isError` result carrying the sentence, never a traceback."""


# --- the connection ----------------------------------------------------------

NOT_READY = (
    "The GammaGrid database is not ready for the assistant yet. Start GammaGrid (`docker compose up`) "
    "and open the dashboard once, so it can bring the database up to date, then ask again."
)
_FINISH = (
    "An administrator can finish the setup with the statements in UPGRADING.md "
    "(\"A read-only role for the MCP server\")."
)
NO_ROLE = (
    "The read-only database role this server runs as (gammagrid_reader) does not exist: the database "
    "user GammaGrid connects with was not allowed to create it, which is common on a managed Postgres. "
    + _FINISH
)
NOT_MEMBER = (
    "The read-only database role gammagrid_reader exists, but the database user GammaGrid connects with "
    "is not a member of it, so this server cannot switch to it. " + _FINISH
)
NO_GRANTS = (
    "The read-only database role gammagrid_reader exists but has not been allowed to read GammaGrid's "
    "tables. " + _FINISH
)
UNREACHABLE = (
    "Cannot reach the GammaGrid database. Is GammaGrid running? Start it with `docker compose up` in "
    "its folder, then ask again."
)


def connect(url: str | None = None) -> psycopg.Connection:
    """A connection that can only read, or `Refused` saying why there is none.

    The order matters. The role is checked and taken BEFORE anything else is
    read, so not even the version check runs with the app's own privileges;
    then the schema is compared with the code, because a server newer than its
    database would answer from tables that are not there yet — and the fix,
    starting the app once, is something the person can do.
    """
    try:
        conn = psycopg.connect(url or config.DATABASE_URL, autocommit=True, connect_timeout=5)
    except psycopg.Error as error:  # unreachable, refused, or a DATABASE_URL that does not parse
        log.error("database unreachable: %s", error)
        raise Refused(UNREACHABLE) from error
    try:
        if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (READER_ROLE,)).fetchone() is None:
            raise Refused(NOT_READY if _behind(conn) else NO_ROLE)
        try:
            conn.execute(f"SET ROLE {READER_ROLE}")
        except psycopg.errors.InsufficientPrivilege as error:
            raise Refused(NOT_MEMBER) from error
        conn.execute("SET default_transaction_read_only = on")
        try:
            behind = _behind(conn)
        except psycopg.errors.InsufficientPrivilege as error:
            # The role exists and we are in it, but it was never granted the
            # tables — an administrator ran half of the setup, or the grants
            # were lost. Said as such, not as an internal error.
            raise Refused(NO_GRANTS) from error
        if behind:
            raise Refused(NOT_READY)
    except BaseException:
        conn.close()
        raise
    return conn


def _behind(conn: psycopg.Connection) -> bool:
    """Whether the database has not yet applied every migration this code ships.

    Read-only by construction: `migrate.discover` lists files, and the ledger
    is read with a plain SELECT. A database with no ledger at all has never
    been started by the app."""
    newest = migrate.discover()[-1][0]
    try:
        applied = conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0]
    except psycopg.errors.UndefinedTable:
        return True
    return applied is None or applied < newest


# --- shared pieces of every answer -------------------------------------------


def _jsonable(value):
    """The answer as plain JSON types: gaps as null, moments as ISO strings.

    Numbers from pandas arrive as numpy scalars and gaps as NaN/NaT — neither
    is JSON. One walk converts both."""
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, (dt.datetime, pd.Timestamp)):
        return _utc(value)
    if isinstance(value, dt.date):
        return value.isoformat()
    if hasattr(value, "item"):  # numpy scalar → the Python number behind it
        value = value.item()
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return value


def _utc(moment) -> str | None:
    """A stored moment (naive UTC in the database) as ISO 8601 with its zone."""
    if moment is None or (not isinstance(moment, str) and pd.isna(moment)):
        return None
    stamp = pd.Timestamp(moment)
    stamp = stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")
    return stamp.isoformat()


def _when(moment) -> str:
    """'collected 2026-12-01 20:00 UTC' — the signature every sentence carries."""
    stamp = pd.Timestamp(_utc(moment))
    return f"collected {stamp:%Y-%m-%d %H:%M} UTC"


def _answer(text: str, data: BaseModel) -> CallToolResult:
    """The sentence and the object, both.

    The object goes out as `structuredContent` and, serialized, under the
    sentence in the text block: some clients read only one of the two, and
    both must see the numbers. The sentence also rides in the object as
    `summary`, for the clients that read only the object."""
    payload = _jsonable(data.model_copy(update={"summary": text}).model_dump())
    body = json.dumps(payload, separators=(",", ":"), allow_nan=False)
    return CallToolResult(content=[TextContent(type="text", text=f"{text}\n\n{body}")], structured_content=payload)


def _money(value) -> str:
    return "n/a" if value is None else f"{weather.format_gex(value)}"


def _level(value) -> str:
    return "none" if value is None or pd.isna(value) else f"{float(value):,.2f}"


def _number(value) -> float | None:
    """A finite float or None — what every numeric field of an answer holds."""
    if value is None:
        return None
    number = pd.to_numeric(value, errors="coerce")
    return float(number) if pd.notna(number) and math.isfinite(float(number)) else None


def _watched(conn: psycopg.Connection, ticker: str) -> str:
    """The ticker as stored, or `Refused` when this installation does not collect it.

    Rows of a symbol that was removed from the watchlist stay in the database —
    deleting history is the person's decision — but they are not offered here:
    the watchlist is what this person has said they are watching."""
    symbol = ticker.strip().upper()
    if symbol not in db.get_watchlist(conn):
        raise Refused(
            f"{symbol} is not on this installation's watchlist, so there is nothing collected to read. "
            f"Add it in {DASHBOARD}; the assistant cannot add tickers."
        )
    return symbol


def _not_yet(symbol: str) -> str:
    return (
        f"Collection has not run yet for {symbol}: it is on the watchlist, but no option chain has been "
        f"stored. Collect it in {DASHBOARD} (or wait for scheduled collection), then ask again."
    )


def _latest_chain(conn: psycopg.Connection, symbol: str, source: str, solved: bool = True) -> pd.DataFrame:
    """The newest collection, exactly as the dashboard prepares it.

    `solved`: implied volatility solved from each contract's price
    (`metrics.with_solved_iv`), which every greek and every GEX figure on the
    screens is built on. Max pain, open interest and volume do not need it."""
    raw = db.get_latest_snapshot(conn, symbol, source=source)
    if raw.empty or not solved:
        return raw
    return metrics.with_solved_iv(raw, metrics.DEFAULT_PRICING, ticker=symbol)


def _expiry_or_none(chain: pd.DataFrame, expiry: str | None) -> pd.Timestamp | None:
    """An expiry the newest collection lists, or `Refused` naming the ones it does.

    The same answer from every tool that takes an expiry: a date that does not
    exist (2026-02-30) and a date the chain does not list are both the
    person's input to correct, not an internal failure."""
    if expiry is None:
        return None
    try:
        wanted = pd.Timestamp(dt.date.fromisoformat(expiry))
    except ValueError as error:
        raise Refused(f"{expiry} is not a calendar date; expiries are written YYYY-MM-DD.") from error
    listed = sorted(pd.Timestamp(e) for e in pd.to_datetime(chain["expiry"]).unique())
    if wanted not in listed:
        upcoming = ", ".join(f"{e:%Y-%m-%d}" for e in listed[:MAX_EXPIRIES])
        raise Refused(f"{expiry} is not listed in the newest collection. Expiries listed: {upcoming}.")
    return wanted


def _live_expiries(chain: pd.DataFrame, moment, symbol: str) -> list[pd.Timestamp]:
    """Expiries with time left at the moment of the collection, nearest first."""
    listed = sorted(pd.Timestamp(e) for e in pd.to_datetime(chain["expiry"]).unique())
    return [e for e in listed if metrics.years_to_expiry(e, moment, ticker=symbol) > 0]


# --- the answers' published shapes -------------------------------------------
#
# Each tool declares the object it returns, so a client can count on the
# fields (the SDK validates every answer against it before it leaves). Extra
# fields are allowed: the schema names what is promised, not everything that
# may arrive. Every answer, the empty ones included, has the same shape —
# `status` says which kind it is.

Status = Literal["ok", "not_collected", "needs_more_days", "no_reading"]


class _Out(BaseModel):
    model_config = ConfigDict(extra="allow")
    # The sentence, inside the object as well. Found walking through the setup
    # with Claude Code: a client that has a declared schema may hand the model
    # the structured object alone and drop the text block — and with it "has
    # not run yet, click Collect SPY now", the one thing a fresh installation
    # needed to hear.
    summary: str | None = Field(None, description="The answer in words, with when the figures were collected")
    status: Status = Field(description="ok, or why there is nothing to show yet")
    ticker: str | None = None
    collected_at: str | None = Field(default=None, description="The collection the figures come from, UTC")


class WatchedTicker(BaseModel):
    model_config = ConfigDict(extra="allow")
    ticker: str
    collected_at: str | None = Field(description="Newest successful collection, UTC; null if never")
    consecutive_failures: int
    history_since: str | None = Field(description="Date of the first collection")
    days_of_history: int = Field(description="Trading days with a stored daily summary")
    freshness: str | None = Field(description="resting, stale or failing; null when nothing to report")
    note: str | None = None


class WatchlistOut(_Out):
    tickers: list[WatchedTicker] = []
    scheduled_every_minutes: int = Field(0, description="Scheduled collection interval; 0 means off")


class LevelsOut(_Out):
    underlying_price: float | None = None
    net_gex: float | None = Field(None, description="Net GEX over the near-term horizon, dollars per 1% move")
    call_wall: float | None = None
    put_wall: float | None = None
    gamma_flip: float | None = None
    flip_distance_pct: float | None = None
    state: str | None = Field(None, description="clear, fair, unsettled, rain or storm")
    state_label: str | None = None
    horizon_dte: int | None = None
    expiries: list[str] = []


class Change(BaseModel):
    model_config = ConfigDict(extra="allow")
    key: str
    label: str
    kind: str
    before: str
    after: str
    change: str


class ChangesOut(_Out):
    day_before: str | None = None
    day_after: str | None = None
    headline: str | None = None
    changes: list[Change] = []


class StrikeGex(BaseModel):
    strike: float
    gex: float


class ProfileOut(_Out):
    underlying_price: float | None = None
    expiry: str | None = Field(None, description="The expiry profiled; null means the near-term horizon")
    net_gex: float | None = Field(None, description="Sum over every strike, not only the ones listed")
    strikes: list[StrikeGex] = []


class PainRow(BaseModel):
    model_config = ConfigDict(extra="allow")
    expiry: str
    max_pain: float | None
    distance_pct: float | None = Field(description="Max pain relative to the price, percent")
    call_oi: int
    put_oi: int
    thin: bool = Field(description="Too few open contracts for the level to mean much")


class MaxPainOut(_Out):
    underlying_price: float | None = None
    expiries: list[PainRow] = []


class LevelsDay(BaseModel):
    model_config = ConfigDict(extra="allow")
    day: str
    underlying_price: float | None
    net_gex: float | None
    call_wall: float | None
    put_wall: float | None
    gamma_flip: float | None
    state: str | None
    nearest_expiry: str | None
    nearest_max_pain: float | None


class HistoryOut(_Out):
    days: list[LevelsDay] = []


class OiRow(BaseModel):
    expiry: str
    strike: float
    option_type: str
    open_interest: int
    oi_delta: int
    oi_delta_pct: float | None


class OiOut(_Out):
    day_before: str | None = None
    day_after: str | None = None
    contracts: list[OiRow] = []


class UnusualRow(BaseModel):
    expiry: str
    strike: float
    option_type: str
    volume: int
    open_interest: int
    avg_volume: float | None = Field(description="This contract's own average daily volume; null if too new")
    volume_zscore: float | None = Field(description="null when flagged by the volume > 2 x open interest rule")


class UnusualOut(_Out):
    contracts: list[UnusualRow] = []


class TermRow(BaseModel):
    expiry: str
    atm_iv: float | None
    expected_move: float | None = Field(description="One standard deviation, in price")
    move_lower: float | None
    move_upper: float | None


class IvPoint(BaseModel):
    day: str
    iv_weighted_avg: float | None


class VolatilityOut(_Out):
    underlying_price: float | None = None
    term: list[TermRow] = []
    iv_history: list[IvPoint] = []
    realized_as_of: str | None = None
    realized: dict[str, float] = Field(default_factory=dict, description="Annualized close-to-close, by window")


# --- the tools, as plain functions of a connection ----------------------------
#
# Module-level so the checks can call each one directly against a database,
# and so the coverage report counts them: the functions registered with the SDK
# below are one-line wrappers.


def watchlist(conn: psycopg.Connection) -> tuple[str, WatchlistOut]:
    tickers = db.get_watchlist(conn)
    interval = db.get_collector_interval(conn)
    if not tickers:
        return (
            "Collection has not run yet: this installation's watchlist is empty, so nothing has been "
            f"collected. Open {DASHBOARD} and click Collect SPY now, or add a ticker in the sidebar.",
            WatchlistOut(status="not_collected", scheduled_every_minutes=interval),
        )
    depth = db.collection_depth(conn)
    rows = []
    for symbol in tickers:
        source = db.active_source(conn, symbol)
        last_success, failures = db.collection_state(conn, symbol, source=source)
        assessed = freshness.assess(last_success, failures, max(interval, 15))
        rows.append(WatchedTicker(
            ticker=symbol,
            collected_at=_utc(last_success),
            consecutive_failures=failures,
            history_since=None if symbol not in depth else depth[symbol].isoformat(),
            days_of_history=len(db.list_day_summaries(conn, symbol, source, limit=None)) if source else 0,
            freshness=None if assessed is None else assessed[0],
            note=None if assessed is None else assessed[1].replace("**", ""),
        ))
    collected = [r for r in rows if r.collected_at]
    text = f"{len(rows)} ticker{'s' if len(rows) != 1 else ''} on the watchlist: {', '.join(tickers)}."
    if collected:
        text += f" Newest collection {_when(max(r.collected_at for r in collected))}."
    waiting = [r.ticker for r in rows if not r.collected_at]
    if waiting:
        text += f" Collection has not run yet for {', '.join(waiting)}."
    text += f" Scheduled collection: {'every %d minutes' % interval if interval else 'off'}."
    status = "ok" if collected else "not_collected"
    return text, WatchlistOut(status=status, tickers=rows, scheduled_every_minutes=interval)


def gamma_levels(conn: psycopg.Connection, ticker: str) -> tuple[str, LevelsOut]:
    symbol = _watched(conn, ticker)
    source = db.active_source(conn, symbol)
    chain = _latest_chain(conn, symbol, source) if source else pd.DataFrame()
    if chain.empty:
        return _not_yet(symbol), LevelsOut(status="not_collected", ticker=symbol)
    moment = chain["collected_at"].max()
    reading = metrics.gamma_weather(chain)
    if reading is None:
        return (
            f"{symbol}'s newest collection ({_when(moment)}) cannot support a gamma reading: it needs a price "
            "and at least two expiries with time left.",
            LevelsOut(status="no_reading", ticker=symbol, collected_at=_utc(moment)),
        )
    words = weather.describe(reading)
    out = LevelsOut(
        status="ok", ticker=symbol, collected_at=_utc(moment),
        underlying_price=reading["underlying_price"], net_gex=reading["net_gex"],
        call_wall=_number(reading["call_wall"]), put_wall=_number(reading["put_wall"]),
        gamma_flip=_number(reading["gamma_flip"]), flip_distance_pct=_number(reading["flip_distance_pct"]),
        state=reading["state"], state_label=words["label"], horizon_dte=reading["horizon_dte"],
        expiries=reading["expiries"],
    )
    text = (
        f"{symbol} at {_level(out.underlying_price)}: net GEX {_money(out.net_gex)} over {words['scope']}; "
        f"call wall {_level(out.call_wall)}, put wall {_level(out.put_wall)}, gamma flip {_level(out.gamma_flip)}. "
        f"{words['label']}: {words['sentence']} ({_when(moment)}; {GEX_NOTE}.)"
    )
    return text, out


def day_changes(conn: psycopg.Connection, ticker: str) -> tuple[str, ChangesOut]:
    symbol = _watched(conn, ticker)
    source = db.active_source(conn, symbol)
    days = db.list_day_summaries(conn, symbol, source, limit=2) if source else []
    if not days:
        return _not_yet(symbol) + " (A daily summary is written once a session has opened.)", ChangesOut(
            status="not_collected", ticker=symbol
        )
    if len(days) < 2:
        return (
            f"Comparing days needs two trading days of collection for {symbol}; there is one so far "
            f"({days[0]:%Y-%m-%d}). Ask again after the next session's collection.",
            ChangesOut(status="needs_more_days", ticker=symbol, day_after=days[0].isoformat()),
        )
    after, before = days
    compared = day_summary.compare(conn, symbol, source, before, after)
    ladder = compared["ladder"]
    rows = [
        Change(
            key=line["key"], label=line["label"], kind=line["kind"],
            before=day_summary.format_value(line, "before"), after=day_summary.format_value(line, "after"),
            change=day_summary.format_delta(line),
        )
        for line in ladder
    ]
    headline = day_summary.headline(ladder)
    moved = "; ".join(f"{r.label} {r.before} → {r.after}" for r in rows if r.kind not in (day_summary.SAME,))
    text = (
        f"{symbol}, {before:%Y-%m-%d} → {after:%Y-%m-%d}: {headline}"
        + (f" {moved}." if moved else "")
        + f" ({_when(compared['after']['collected_at'])}; {GEX_NOTE}.)"
    )
    return text, ChangesOut(
        status="ok", ticker=symbol, collected_at=_utc(compared["after"]["collected_at"]),
        day_before=before.isoformat(), day_after=after.isoformat(), headline=headline, changes=rows,
    )


def gex_profile(
    conn: psycopg.Connection, ticker: str, expiry: str | None = None, strikes: int = DEFAULT_STRIKES
) -> tuple[str, ProfileOut]:
    symbol = _watched(conn, ticker)
    source = db.active_source(conn, symbol)
    chain = _latest_chain(conn, symbol, source) if source else pd.DataFrame()
    if chain.empty:
        return _not_yet(symbol), ProfileOut(status="not_collected", ticker=symbol)
    moment = chain["collected_at"].max()
    spot = float(chain["underlying_price"].iloc[0])
    wanted = _expiry_or_none(chain, expiry)
    if wanted is None:
        # The near-term horizon the levels are read over: the same profile the
        # gamma reading and the Changes chart draw.
        reading = metrics.gamma_weather(chain)
        profile = pd.DataFrame(reading["gex_by_strike"] if reading else [], columns=["strike", "gex"])
        scope = "the near-term horizon"
    else:
        if metrics.years_to_expiry(wanted, moment, ticker=symbol) <= 0:
            raise Refused(
                f"{expiry} has no time left as of the newest collection ({_when(moment)}), so its gamma is "
                "zero by definition. Ask for a later expiry."
            )
        profile = metrics.gamma_exposure_profile(chain, wanted, ticker=symbol)
        scope = f"the {expiry} expiry"
    if profile.empty:
        return (
            f"{symbol}'s newest collection ({_when(moment)}) has no GEX profile for {scope}.",
            ProfileOut(status="no_reading", ticker=symbol, collected_at=_utc(moment), underlying_price=spot),
        )
    net = float(profile["gex"].sum())
    nearest = profile.iloc[(profile["strike"] - spot).abs().argsort()[:strikes]].sort_values("strike")
    largest = profile.loc[profile["gex"].abs().idxmax()]
    text = (
        f"{symbol} GEX by strike over {scope}, {len(nearest)} strikes around {_level(spot)}: net {_money(net)}; "
        f"largest at {_level(largest['strike'])} ({_money(largest['gex'])}). ({_when(moment)}; {GEX_NOTE}.)"
    )
    return text, ProfileOut(
        status="ok", ticker=symbol, collected_at=_utc(moment), underlying_price=spot,
        expiry=None if wanted is None else expiry, net_gex=net,
        strikes=[StrikeGex(strike=float(s), gex=float(g)) for s, g in zip(nearest["strike"], nearest["gex"])],
    )


def max_pain(conn: psycopg.Connection, ticker: str, expiry: str | None = None) -> tuple[str, MaxPainOut]:
    symbol = _watched(conn, ticker)
    source = db.active_source(conn, symbol)
    chain = _latest_chain(conn, symbol, source, solved=False) if source else pd.DataFrame()
    if chain.empty:
        return _not_yet(symbol), MaxPainOut(status="not_collected", ticker=symbol)
    moment = chain["collected_at"].max()
    spot = float(chain["underlying_price"].iloc[0])
    chain = chain.assign(expiry=pd.to_datetime(chain["expiry"]))
    wanted = _expiry_or_none(chain, expiry)
    chosen = [wanted] if wanted is not None else _live_expiries(chain, moment, symbol)[:MAX_EXPIRIES]
    pains = metrics.max_pain_series(chain[chain["expiry"].isin(chosen)])
    by_expiry = {pd.Timestamp(e): p for e, p in zip(pains["expiry"], pains["max_pain"])}
    rows = []
    for item in chosen:
        subset = chain[chain["expiry"] == item]
        pain = _number(by_expiry.get(item))
        oi = pd.to_numeric(subset["open_interest"], errors="coerce").fillna(0)
        rows.append(PainRow(
            expiry=f"{item:%Y-%m-%d}", max_pain=pain,
            distance_pct=None if pain is None else (pain - spot) / spot * 100,
            call_oi=int(oi[subset["option_type"] == "call"].sum()),
            put_oi=int(oi[subset["option_type"] == "put"].sum()),
            thin=metrics.contracts_backing_expiry(subset, item) < config.MIN_CONTRACTS_FOR_EXPIRY_METRICS,
        ))
    if not rows:
        return (
            f"{symbol}'s newest collection ({_when(moment)}) lists no expiry with time left.",
            MaxPainOut(status="no_reading", ticker=symbol, collected_at=_utc(moment), underlying_price=spot),
        )
    first = rows[0]
    text = (
        f"{symbol} at {_level(spot)}: max pain {_level(first.max_pain)} for {first.expiry}"
        + (" (few open contracts — weak level)" if first.thin else "")
        + (f"; {len(rows)} expiries listed" if len(rows) > 1 else "")
        + f". ({_when(moment)}.)"
    )
    return text, MaxPainOut(
        status="ok", ticker=symbol, collected_at=_utc(moment), underlying_price=spot, expiries=rows
    )


def gamma_history(conn: psycopg.Connection, ticker: str, days: int = DEFAULT_HISTORY_DAYS) -> tuple[str, HistoryOut]:
    symbol = _watched(conn, ticker)
    source = db.active_source(conn, symbol)
    stored = db.day_summary_history(conn, symbol, source, days) if source else []
    if not stored:
        return _not_yet(symbol) + " (A daily summary is written once a session has opened.)", HistoryOut(
            status="not_collected", ticker=symbol
        )
    rows = [
        LevelsDay(
            day=row["day"].isoformat(), underlying_price=_number(row["underlying_price"]),
            net_gex=_number(row["net_gex"]), call_wall=_number(row["call_wall"]),
            put_wall=_number(row["put_wall"]), gamma_flip=_number(row["gamma_flip"]), state=row["state"],
            nearest_expiry=None if row["nearest_expiry"] is None else row["nearest_expiry"].isoformat(),
            nearest_max_pain=_number(row["nearest_max_pain"]),
        )
        for row in stored
    ]
    newest, oldest = rows[0], rows[-1]
    text = (
        f"{symbol} levels for {len(rows)} trading day{'s' if len(rows) != 1 else ''}, {oldest.day} → {newest.day}, "
        f"newest first. Newest: call wall {_level(newest.call_wall)}, put wall {_level(newest.put_wall)}, "
        f"flip {_level(newest.gamma_flip)}, net GEX {_money(newest.net_gex)}. Each day is that day's last "
        f"collection ({_when(stored[0]['collected_at'])} for the newest; {GEX_NOTE})."
    )
    return text, HistoryOut(status="ok", ticker=symbol, collected_at=_utc(stored[0]["collected_at"]), days=rows)


def oi_delta(
    conn: psycopg.Connection, ticker: str, expiry: str | None = None, limit: int = DEFAULT_ROWS
) -> tuple[str, OiOut]:
    symbol = _watched(conn, ticker)
    source = db.active_source(conn, symbol)
    if source is None:
        return _not_yet(symbol), OiOut(status="not_collected", ticker=symbol)
    # The dashboard's own input: the last collection of each of the two newest
    # trading days, named by the run log.
    moments = db.get_collection_moments(conn, symbol, per_day=True, source=source)[:2]
    if len(moments) < 2:
        return (
            f"Open-interest change needs collections from two trading days for {symbol}; there "
            f"{'is one' if moments else 'is none'} so far. Open interest is published once a day, so ask again "
            "after the next session's collection.",
            OiOut(status="needs_more_days", ticker=symbol, collected_at=_utc(moments[0]) if moments else None),
        )
    snapshots = db.get_snapshots_at(conn, symbol, moments, source=source)
    wanted = _expiry_or_none(snapshots[snapshots["collected_at"] == moments[0]], expiry)
    delta = metrics.oi_delta(snapshots)
    after_day, before_day = (market_calendar.market_day(m) for m in moments)
    if wanted is not None:
        delta = delta[pd.to_datetime(delta["expiry"]) == wanted]
    top = delta.head(limit)
    rows = [
        OiRow(
            expiry=f"{pd.Timestamp(r.expiry):%Y-%m-%d}", strike=float(r.strike), option_type=r.option_type,
            open_interest=int(r.open_interest), oi_delta=int(r.oi_delta), oi_delta_pct=_number(r.oi_delta_pct),
        )
        for r in top.itertuples()
    ]
    if rows:
        lead = rows[0]
        detail = (
            f" Largest: {lead.expiry} {lead.strike:g} {lead.option_type} {lead.oi_delta:+,} "
            f"(now {lead.open_interest:,})."
        )
    else:
        detail = " No contract changed." if expiry is None else f" No contract of {expiry} changed."
    text = (
        f"{symbol} open-interest change, {before_day:%Y-%m-%d} → {after_day:%Y-%m-%d}, {len(rows)} largest by size "
        f"(either sign).{detail} ({_when(moments[0])}.)"
    )
    return text, OiOut(
        status="ok", ticker=symbol, collected_at=_utc(moments[0]),
        day_before=before_day.isoformat(), day_after=after_day.isoformat(), contracts=rows,
    )


def unusual_activity(conn: psycopg.Connection, ticker: str, limit: int = DEFAULT_ROWS) -> tuple[str, UnusualOut]:
    symbol = _watched(conn, ticker)
    source = db.active_source(conn, symbol)
    chain = _latest_chain(conn, symbol, source, solved=False) if source else pd.DataFrame()
    if chain.empty:
        return _not_yet(symbol), UnusualOut(status="not_collected", ticker=symbol)
    moment = chain["collected_at"].max()
    flagged = metrics.unusual_activity(chain, stats=db.get_volume_stats(conn, symbol, source=source))
    rows = [
        UnusualRow(
            expiry=f"{pd.Timestamp(r.expiry):%Y-%m-%d}", strike=float(r.strike), option_type=r.option_type,
            volume=int(r.volume), open_interest=int(_number(r.open_interest) or 0),
            avg_volume=_number(r.avg_volume), volume_zscore=_number(r.volume_zscore),
        )
        for r in flagged.head(limit).itertuples()
    ]
    rule = (
        f"volume more than {config.UNUSUAL_Z_THRESHOLD} standard deviations above the contract's own daily "
        f"history, or above 2 x open interest where the history is shorter than "
        f"{config.UNUSUAL_MIN_HISTORY_POINTS} days; at least {config.UNUSUAL_MIN_VOLUME} contracts"
    )
    if rows:
        lead = rows[0]
        text = (
            f"{symbol}: {len(flagged)} contract{'s' if len(flagged) != 1 else ''} with unusual volume ({rule}). "
            f"Top: {lead.expiry} {lead.strike:g} {lead.option_type}, volume {lead.volume:,}. ({_when(moment)}.)"
        )
    else:
        text = f"{symbol}: no contract with unusual volume ({rule}). ({_when(moment)}.)"
    return text, UnusualOut(status="ok", ticker=symbol, collected_at=_utc(moment), contracts=rows)


def volatility(conn: psycopg.Connection, ticker: str) -> tuple[str, VolatilityOut]:
    symbol = _watched(conn, ticker)
    source = db.active_source(conn, symbol)
    chain = _latest_chain(conn, symbol, source) if source else pd.DataFrame()
    if chain.empty:
        return _not_yet(symbol), VolatilityOut(status="not_collected", ticker=symbol)
    moment = chain["collected_at"].max()
    spot = float(chain["underlying_price"].iloc[0])
    term = []
    for expiry in _live_expiries(chain, moment, symbol)[:TERM_EXPIRIES]:
        same = chain[pd.to_datetime(chain["expiry"]) == expiry]
        key = same["expiry"].iloc[0]
        move = metrics.expected_move(chain, key, moment)
        term.append(TermRow(
            expiry=f"{expiry:%Y-%m-%d}", atm_iv=_number(metrics.atm_implied_volatility(chain, key, moment)),
            expected_move=None if move is None else move["move"],
            move_lower=None if move is None else move["lower"],
            move_upper=None if move is None else move["upper"],
        ))
    # One point a day — the day's last collection — rather than every
    # collection: a fortnight of 15-minute collections is hundreds of rows
    # saying the same thing.
    averages = db.get_iv_weighted_average(conn, symbol, days=IV_HISTORY_DAYS, source=source)
    history = []
    if not averages.empty:
        frame = averages.assign(day=[market_calendar.market_day(m) for m in averages["collected_at"]])
        for day, group in frame.sort_values("collected_at").groupby("day"):
            history.append(IvPoint(day=day.isoformat(), iv_weighted_avg=_number(group["iv_weighted_avg"].iloc[-1])))
    realized = db.get_realized_volatility(conn, symbol)
    out = VolatilityOut(
        status="ok", ticker=symbol, collected_at=_utc(moment), underlying_price=spot, term=term,
        iv_history=history,
        realized_as_of=None if realized is None else realized[0].isoformat(),
        realized={} if realized is None else {f"{w}d": float(v) for w, v in sorted(realized[1].items())},
    )
    parts = [f"{symbol} at {_level(spot)}"]
    if term and term[0].atm_iv is not None:
        lead = term[0]
        parts.append(f"at-the-money IV {lead.atm_iv:.1%} for {lead.expiry}")
        if lead.expected_move is not None:
            parts.append(
                f"one-sigma move ±{lead.expected_move:,.2f} ({_level(lead.move_lower)}–{_level(lead.move_upper)}, "
                "about a two-in-three chance of finishing inside)"
            )
    if out.realized:
        parts.append("realized " + ", ".join(f"{k} {v:.1%}" for k, v in out.realized.items()))
    return "; ".join(parts) + f". ({_when(moment)}.)", out


# --- the server ----------------------------------------------------------------


def _describe(use_for: str, not_for: str, example: str, body: str) -> str:
    """Every description opens the same way: when to call, when to call a
    neighbour instead, one example question. A model picks a tool by this text."""
    return (
        f'Use for: {use_for}. Not for: {not_for}. Example: "{example}" '
        f"Only tickers on this installation's watchlist. {body}"
    )


def call(fn, *args, url: str | None = None, **kwargs) -> CallToolResult:
    """Run one tool on its own read-only connection and shape the result.

    A connection per call: a client session can stay open for days, and a
    connection held that long would outlive a database restart. Opening one
    inside the app's network costs a few milliseconds.

    `Refused` becomes an `isError` result carrying its sentence. Anything else
    is logged with its traceback to stderr and reported as one plain line: the
    person cannot act on a stack trace, and the client must not be handed one
    as if it were data."""
    try:
        conn = connect(url)
    except Refused as refusal:
        return CallToolResult(content=[TextContent(type="text", text=str(refusal))], is_error=True)
    try:
        text, data = fn(conn, *args, **kwargs)
        return _answer(text, data)
    except Refused as refusal:
        return CallToolResult(content=[TextContent(type="text", text=str(refusal))], is_error=True)
    except Exception:  # noqa: BLE001 — reported as a sentence, logged in full
        log.exception("tool %s failed", fn.__name__)
        return CallToolResult(
            content=[TextContent(type="text", text=f"{fn.__name__} failed inside GammaGrid; the details are in its log.")],
            is_error=True,
        )
    finally:
        conn.close()


Ticker = Annotated[str, Field(pattern=TICKER_PATTERN, description="A ticker on the watchlist, e.g. SPY")]
Expiry = Annotated[
    str | None, Field(pattern=EXPIRY_PATTERN, description="YYYY-MM-DD; omit for the default described above")
]


def build_server(url: str | None = None) -> MCPServer:
    """The server with its nine tools. `url` overrides DATABASE_URL (the checks)."""
    server = MCPServer(name="gammagrid", title="GammaGrid (self-hosted)", instructions=INSTRUCTIONS,
                       version=config.APP_VERSION)

    def tool(title: str, description: str):
        def decorate(fn):
            # Registered under the name the assistant sees; the Python name
            # carries `_tool` only so it does not shadow the module-level function.
            name = fn.__name__.removesuffix("_tool")
            return server.tool(name=name, title=title, description=description, annotations=READ_ONLY)(fn)
        return decorate

    run = functools.partial(call, url=url)

    @tool("Watchlist", _describe(
        "which tickers this installation collects, how fresh each is and how much history it has — call it first",
        "any figure of a ticker (the other tools)", "What's on my watchlist, and how fresh is it?",
        "Also says whether scheduled collection is on. An empty watchlist is a normal answer on a fresh "
        "installation: nothing has been collected yet."))
    def watchlist_tool() -> Annotated[CallToolResult, WatchlistOut]:
        return run(watchlist)

    @tool("Dealer gamma levels", _describe(
        "the newest call wall, put wall, gamma flip and net GEX of one ticker, and whether gamma is positive",
        "the strike-by-strike shape (gex_profile), how the levels moved over days (gamma_history), what "
        "changed since the previous session (day_changes)", "Where are SPY's walls right now?",
        "From the newest stored collection, over the near-term expiries (about 30 days), with the regime in "
        "words. Net GEX is in dollars per 1% move of the underlying."))
    def gamma_levels_tool(ticker: Ticker) -> Annotated[CallToolResult, LevelsOut]:
        return run(gamma_levels, ticker)

    @tool("What changed since the previous session", _describe(
        "how the two newest trading days of one ticker differ: regime, net GEX, walls, flip, max pain, "
        "volume and open interest", "a longer stretch of days (gamma_history), the current levels alone "
        "(gamma_levels)", "What changed in QQQ since yesterday?",
        "Each day is that day's last collection, and a day counts once its session has opened. Levels move "
        "in strikes; max pain is compared for the same expiry."))
    def day_changes_tool(ticker: Ticker) -> Annotated[CallToolResult, ChangesOut]:
        return run(day_changes, ticker)

    @tool("GEX profile by strike", _describe(
        "where gamma sits strike by strike around the price, for the near-term horizon or one expiry",
        "the summary levels (gamma_levels), max pain (max_pain)", "Show me SPY's GEX profile for the next expiry.",
        "Positive GEX is call-heavy, negative put-heavy. `strikes` is how many strikes nearest the price to "
        f"return (default {DEFAULT_STRIKES}, at most {MAX_STRIKES}); net GEX is summed over all of them."))
    def gex_profile_tool(
        ticker: Ticker, expiry: Expiry = None,
        strikes: Annotated[int, Field(ge=1, le=MAX_STRIKES, description="Strikes nearest the price")] = DEFAULT_STRIKES,
    ) -> Annotated[CallToolResult, ProfileOut]:
        return run(gex_profile, ticker, expiry, strikes)

    @tool("Max pain by expiry", _describe(
        "the max-pain strike of the upcoming expiries of one ticker, or of one expiry",
        "gamma levels (gamma_levels), how max pain moved over days (gamma_history)",
        "What's max pain for NVDA this Friday?",
        f"From open interest in the newest collection; up to {MAX_EXPIRIES} expiries with time left, nearest "
        "first, each with call and put open interest and a flag where too few contracts back the level."))
    def max_pain_tool(ticker: Ticker, expiry: Expiry = None) -> Annotated[CallToolResult, MaxPainOut]:
        return run(max_pain, ticker, expiry)

    @tool("Levels over time", _describe(
        "how walls, flip, net GEX, regime and nearest max pain moved day by day",
        "the newest levels only (gamma_levels), the two newest days compared line by line (day_changes)",
        "How have SPY's walls moved over the last month?",
        f"One row per trading day — that day's last collection — newest first; `days` up to {MAX_HISTORY_DAYS}. "
        "History starts when this installation started collecting the ticker."))
    def gamma_history_tool(
        ticker: Ticker,
        days: Annotated[int, Field(ge=1, le=MAX_HISTORY_DAYS, description="Trading days, newest first")] = DEFAULT_HISTORY_DAYS,
    ) -> Annotated[CallToolResult, HistoryOut]:
        return run(gamma_history, ticker, days)

    @tool("Open interest change", _describe(
        "which contracts gained or lost the most open interest between the two newest trading days",
        "today's volume (unusual_activity)", "Where did open interest build in TSLA overnight?",
        "Sorted by the size of the change, either sign; optionally one expiry. Open interest is published once a "
        f"day, so this needs two trading days of collection. `limit` up to {MAX_ROWS}."))
    def oi_delta_tool(
        ticker: Ticker, expiry: Expiry = None,
        limit: Annotated[int, Field(ge=1, le=MAX_ROWS, description="Most contracts to return")] = DEFAULT_ROWS,
    ) -> Annotated[CallToolResult, OiOut]:
        return run(oi_delta, ticker, expiry, limit)

    @tool("Unusual volume", _describe(
        "contracts trading far above their own usual volume in the newest collection",
        "open-interest change (oi_delta)", "Any unusual options activity in AMD today?",
        "Judged against each contract's own daily history (z-score), or volume above 2 x open interest where "
        f"the history is too short; thin contracts are ignored. `limit` up to {MAX_ROWS}. Unusual is not "
        "informed: a large trade can be one leg of a hedge."))
    def unusual_activity_tool(
        ticker: Ticker,
        limit: Annotated[int, Field(ge=1, le=MAX_ROWS, description="Most contracts to return")] = DEFAULT_ROWS,
    ) -> Annotated[CallToolResult, UnusualOut]:
        return run(unusual_activity, ticker, limit)

    @tool("Implied and realized volatility", _describe(
        "at-the-money implied volatility by expiry with the one-sigma expected move, the volume-weighted IV "
        "of recent days and realized volatility", "gamma or open interest (the other tools)",
        "How big a move is priced into SPY this week?",
        f"Up to {TERM_EXPIRIES} expiries with time left. Implied volatility is solved from each contract's "
        "price. The expected move is one standard deviation: about a two-in-three chance of finishing inside."))
    def volatility_tool(ticker: Ticker) -> Annotated[CallToolResult, VolatilityOut]:
        return run(volatility, ticker)

    return server


def main() -> None:  # pragma: no cover — the stdio loop; tests/mcp_test.py drives it as a subprocess
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    build_server().run("stdio")


if __name__ == "__main__":  # pragma: no cover
    main()
