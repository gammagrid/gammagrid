"""Checks for the read-only MCP server (app/mcp.py), against the checks' database.

What is checked here is what would break without anybody noticing:

- the server cannot write — the database refuses it, not just the code;
- a fresh installation gets a sentence, not an error;
- a ticker that is not on the watchlist is not read, even when its rows exist;
- every number is the dashboard's own, from the same functions;
- the data source's name never reaches the answers or the published schemas;
- stdout carries the protocol and nothing else.

The suite owns its data: tickers TSTMCP and TSTMCPB, sources `tstsrc` and
`tstsrc2`, removed at the start from every table that has a ticker column. The
days are trading days strictly before today, so the fixture means the same on
any day of the week.

Usage: python tests/mcp_test.py
"""

import asyncio
import datetime as dt
import json
import os
import re
import subprocess
import sys
from datetime import datetime
from datetime import time as dt_time

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import testdb  # noqa: E402

testdb.configure()

import jsonschema  # noqa: E402
import psycopg  # noqa: E402

from app import config, day_summary, db, metrics, metrics_core, migrate  # noqa: E402
from app import mcp as server_module  # noqa: E402

REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
TICKER, OTHER = "TSTMCP", "TSTMCPB"
SOURCE, SOURCE_2 = "tstsrc", "tstsrc2"
SPOT = 101.0
STRIKES = [80.0, 85.0, 90.0, 95.0, 100.0, 105.0, 110.0, 115.0, 120.0]
SIGMA = 0.25
TOOLS = (
    "watchlist", "gamma_levels", "day_changes", "gex_profile", "max_pain",
    "gamma_history", "oi_delta", "unusual_activity", "volatility",
)
PER_TICKER = TOOLS[1:]


# --- fixture -------------------------------------------------------------------


def fixture_days() -> list[dt.date]:
    """Three completed trading days, oldest first — never today."""
    return testdb.rollup_fixture_days(closed=3)[:3]


def moment_of(day: dt.date) -> datetime:
    """19:00 UTC: mid-session in New York in both winter and summer time."""
    return datetime.combine(day, dt_time(19, 0))


def expiries_after(day: dt.date) -> list[dt.date]:
    """Two Fridays after the newest fixture day: both inside the 30-day horizon."""
    friday = day + dt.timedelta(days=(4 - day.weekday()) % 7 or 7)
    return [friday, friday + dt.timedelta(days=14)]


def make_chain(moment: datetime, expiries: list[dt.date], last_day: bool, spot: float = SPOT) -> pd.DataFrame:
    """A priced chain whose max pain is known by construction.

    Open interest is 5 000 on each side at 100 and 500 elsewhere, symmetric
    about 100, so the strike sellers pay least at is 100 for both expiries
    (the payout is minimised at the open-interest median). On the last day the
    105 call gains 700 contracts — the largest open-interest change — and the
    95 put trades 900 contracts against 500 open, which the volume > 2 x OI
    rule flags (the contract has no daily history yet). Prices are
    Black-Scholes at SIGMA, so the volatility the solver recovers is sane."""
    rows = []
    for expiry in expiries:
        years = metrics.years_to_expiry(pd.Timestamp(expiry), moment)
        rate = metrics.DEFAULT_PRICING.rate_for(years)
        for strike in STRIKES:
            for option_type in ("call", "put"):
                if years > 0:
                    price = float(metrics_core._bs_price(spot, strike, years, SIGMA, rate, option_type == "call", 0.0))
                else:  # an expiry already past: what is left is the intrinsic value
                    price = max(spot - strike, 0.0) if option_type == "call" else max(strike - spot, 0.0)
                oi = 5000 if strike == 100.0 else 500
                volume = 40
                if last_day and expiry == expiries[0]:
                    if strike == 105.0 and option_type == "call":
                        oi += 700
                    if strike == 95.0 and option_type == "put":
                        volume = 2000
                rows.append({
                    "expiry": expiry.isoformat(), "strike": strike, "option_type": option_type,
                    "last_price": round(price, 2), "bid": round(price * 0.98, 2), "ask": round(price * 1.02, 2),
                    "volume": volume, "open_interest": oi, "implied_volatility": SIGMA,
                    "in_the_money": strike < spot if option_type == "call" else strike > spot,
                })
    return pd.DataFrame(rows)


def collect(conn, ticker: str, source: str, day: dt.date, expiries, last_day: bool, spot: float = SPOT) -> datetime:
    """One collection the way the collector stores it: chain, run log, day row."""
    moment = moment_of(day)
    db.insert_snapshot(conn, ticker, moment, spot, make_chain(moment, expiries, last_day, spot), source=source)
    db.log_run(conn, moment, moment + dt.timedelta(seconds=1), ticker, "success", rows_fetched=72, source=source)
    row = day_summary.build_row(conn, ticker, source, moment, metrics.DEFAULT_PRICING)
    assert row is not None, f"the fixture's {day} collection should make a day row"
    db.upsert_day_summary(conn, ticker, source, row, day_summary.CODE_SHA)
    return moment


def forget_own_rows(conn, tickers=(TICKER, OTHER)) -> None:
    """Remove this suite's tickers from every table that has a ticker column."""
    tables = [r[0] for r in conn.execute(
        """SELECT table_name FROM information_schema.columns
            WHERE table_schema = 'public' AND column_name = 'ticker'"""
    ).fetchall()]
    for table in tables:
        conn.execute(f"DELETE FROM {table} WHERE ticker = ANY(%s)", (list(tickers),))  # noqa: S608 — catalogue names


def ask(name: str, arguments: dict | None = None):
    """One call through the SDK server, as a client's tools/call would make it."""
    return asyncio.run(SERVER.call_tool(name, arguments or {}))


def text_of(result) -> str:
    return result.content[0].text


SERVER = None


# --- T1-T4: the database side --------------------------------------------------


def check_the_role_refuses_every_write(conn):
    """T1: even with the read-only session switch turned back off, the role alone refuses."""
    reader = server_module.connect()
    try:
        reader.execute("SET default_transaction_read_only = off")
        before = {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]  # noqa: S608
                  for t in ("watchlist", "option_snapshots", "ticker_day_summary")}
        attempts = {
            "watchlist": "INSERT INTO watchlist (ticker) VALUES ('TSTMCPX')",
            "option_snapshots": "UPDATE option_snapshots SET volume = 0",
            "ticker_day_summary": "DELETE FROM ticker_day_summary",
        }
        refused = 0
        for table, statement in attempts.items():
            for sql in (statement, f"TRUNCATE {table}", f"CREATE TABLE tstmcp_{table} (x int)"):
                try:
                    reader.execute(sql)
                except psycopg.errors.InsufficientPrivilege:
                    refused += 1
        assert refused == 9, f"the reader role must refuse every write, refused {refused} of 9"
        reader.execute("SET default_transaction_read_only = on")
        try:
            reader.execute("SELECT 1 FROM watchlist FOR UPDATE")
            raise AssertionError("a read-only session must refuse a locking read")
        except (psycopg.errors.ReadOnlySqlTransaction, psycopg.errors.InsufficientPrivilege):
            pass
    finally:
        reader.close()
    after = {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in before}  # noqa: S608
    assert before == after, f"nothing may change: {before} -> {after}"


def check_the_session_is_read_only(conn):
    """Q1: the second line of defence, on its own. `connect()` must leave the
    session read-only, so that a write is refused for THAT reason — before the
    role's privileges are even consulted."""
    reader = server_module.connect()
    try:
        assert reader.execute("SHOW transaction_read_only").fetchone()[0] == "on"
        assert reader.execute("SELECT current_user").fetchone()[0] == server_module.READER_ROLE
        try:
            reader.execute("INSERT INTO watchlist (ticker) VALUES ('TSTMCPX')")
            raise AssertionError("a write must be refused")
        except psycopg.errors.ReadOnlySqlTransaction:
            pass
    finally:
        reader.close()


def check_a_future_table_is_readable(conn):
    """T2: default privileges cover a table a later migration creates."""
    conn.execute("DROP TABLE IF EXISTS tstmcp_future")
    conn.execute("CREATE TABLE tstmcp_future (x int)")
    conn.execute("INSERT INTO tstmcp_future VALUES (1)")
    reader = server_module.connect()
    try:
        assert reader.execute("SELECT x FROM tstmcp_future").fetchone() == (1,)
        reader.execute("SET default_transaction_read_only = off")
        try:
            reader.execute("INSERT INTO tstmcp_future VALUES (2)")
            raise AssertionError("a future table must be readable, not writable")
        except psycopg.errors.InsufficientPrivilege:
            pass
    finally:
        reader.close()
        conn.execute("DROP TABLE tstmcp_future")


def check_the_migration_never_stops_the_app(conn):
    """T3: a user without CREATEROLE applies 0010 without an error, in both
    shapes — the role already there (created by an administrator) and absent.
    Run inside a transaction that is rolled back, as that user via SET ROLE."""
    sql = (migrate.MIGRATIONS_DIR / "0010_read_only_role.sql").read_text()
    conn.execute("DROP ROLE IF EXISTS tstmcp_plain")
    conn.execute("CREATE ROLE tstmcp_plain NOLOGIN NOCREATEROLE")
    notices = []

    def heard(diag):
        notices.append(diag.message_primary or "")

    conn.add_notice_handler(heard)
    try:
        for drop_the_role, already_member in ((False, False), (True, False), (False, True)):
            notices.clear()
            with conn.transaction(force_rollback=True):
                if already_member:
                    conn.execute("GRANT gammagrid_reader TO tstmcp_plain")
                if drop_the_role:
                    conn.execute("DROP OWNED BY gammagrid_reader")
                    conn.execute("DROP ROLE gammagrid_reader")
                conn.execute("GRANT USAGE, CREATE ON SCHEMA public TO tstmcp_plain")
                # As in a real installation, the user applying migrations owns
                # every table it created (rolled back with the rest).
                for (table,) in conn.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                ).fetchall():
                    conn.execute(f'ALTER TABLE "{table}" OWNER TO tstmcp_plain')
                conn.execute("SET ROLE tstmcp_plain")
                # A table the reader has never been granted: only this run of
                # the migration can make it readable.
                conn.execute("CREATE TABLE tstmcp_owned (x int)")
                conn.execute(sql)  # must not raise
                conn.execute("RESET ROLE")
                if already_member:
                    # Nothing was refused, so nothing may be reported as refused.
                    assert not any("not granted" in n for n in notices), notices
                else:
                    expected = "not created" if drop_the_role else "not granted to tstmcp_plain"
                    assert any(expected in n for n in notices), f"a skipped step must say so ({expected!r}): {notices}"
                if not drop_the_role:
                    # The refused self-grant must not take the table grants down with it:
                    # the user owns its tables and can always grant SELECT on them.
                    readable = conn.execute(
                        "SELECT has_table_privilege('gammagrid_reader', 'tstmcp_owned', 'SELECT')"
                    ).fetchone()[0]
                    assert readable, "a refused role grant rolled back the table grants"
    finally:
        conn.remove_notice_handler(heard)
        conn.execute("DROP ROLE tstmcp_plain")
    # The rollback put everything back: the server still connects.
    server_module.connect().close()


def check_the_server_says_why_it_cannot_read(conn, monkey):
    """T4 and the other refusals of `connect`: each is a sentence a person can act on."""
    # Database older than the code: the server does not migrate, it says what to do.
    real_discover = migrate.discover
    monkey(migrate, "discover", lambda: [*real_discover(), ("9999", "future", None)])
    try:
        ledger = conn.execute("SELECT count(*) FROM schema_migrations").fetchone()[0]
        result = ask("watchlist")
        assert result.is_error and "start GammaGrid" in text_of(result).replace("Start", "start"), text_of(result)
        assert conn.execute("SELECT count(*) FROM schema_migrations").fetchone()[0] == ledger
    finally:
        monkey(migrate, "discover", real_discover)

    # The role missing on an up-to-date database: an administrator's job, named.
    monkey(server_module, "READER_ROLE", "tstmcp_no_such_role")
    try:
        result = ask("watchlist")
        assert result.is_error and "does not exist" in text_of(result), text_of(result)
        assert "UPGRADING.md" in text_of(result)
    finally:
        monkey(server_module, "READER_ROLE", "gammagrid_reader")

    # The role exists and we can switch to it, but it was never granted the
    # tables: a sentence pointing at the setup, not an internal error.
    conn.execute("DROP ROLE IF EXISTS tstmcp_bare")
    conn.execute("CREATE ROLE tstmcp_bare NOLOGIN")
    monkey(server_module, "READER_ROLE", "tstmcp_bare")
    try:
        result = ask("watchlist")
        assert result.is_error and "has not been allowed to read" in text_of(result), text_of(result)
        assert "UPGRADING.md" in text_of(result)
    finally:
        monkey(server_module, "READER_ROLE", "gammagrid_reader")
        conn.execute("DROP ROLE tstmcp_bare")

    # A database user that is not a member of the role.
    conn.execute("DROP ROLE IF EXISTS tstmcp_login")
    conn.execute("CREATE ROLE tstmcp_login LOGIN PASSWORD 'tstmcp'")
    try:
        parts = psycopg.conninfo.conninfo_to_dict(config.DATABASE_URL)
        parts.update(user="tstmcp_login", password="tstmcp")
        url = psycopg.conninfo.make_conninfo(**parts)
        try:
            server_module.connect(url)
            raise AssertionError("a user outside the role must be refused")
        except server_module.Refused as refusal:
            assert "not a member" in str(refusal) and "UPGRADING.md" in str(refusal), str(refusal)
    finally:
        conn.execute("DROP ROLE tstmcp_login")

    # No database at all.
    result = server_module.call(server_module.watchlist, url="postgresql://x:y@127.0.0.1:1/none_test")
    assert result.is_error and "Is GammaGrid running?" in text_of(result)

    # An unexpected failure is one plain sentence, not a traceback.
    def broken(_conn):
        raise ValueError("boom")
    result = server_module.call(broken)
    assert result.is_error and "failed inside GammaGrid" in text_of(result) and "boom" not in text_of(result)


# --- T5-T6: empty and refused --------------------------------------------------


def check_a_fresh_installation_gets_a_sentence(conn):
    """T5: an empty watchlist, then a watched ticker that was never collected."""
    saved = db.get_watchlist(conn)
    for symbol in saved:
        db.remove_ticker(conn, symbol)
    try:
        result = ask("watchlist")
        assert not result.is_error and "has not run yet" in text_of(result), text_of(result)
        assert result.structured_content["status"] == "not_collected"
        assert result.structured_content.get("summary"), "the sentence must ride in the object"
        assert "Collect SPY now" in result.structured_content["summary"], result.structured_content

        db.add_ticker(conn, TICKER)
        result = ask("watchlist")
        assert not result.is_error and f"Collection has not run yet for {TICKER}" in text_of(result)
        for name in PER_TICKER:
            result = ask(name, {"ticker": TICKER})
            assert not result.is_error, f"{name}: an uncollected ticker is an answer, got {text_of(result)}"
            assert "has not run yet" in text_of(result), f"{name}: {text_of(result)}"
            assert result.structured_content["status"] == "not_collected", name
            assert "Traceback" not in text_of(result)
    finally:
        db.remove_ticker(conn, TICKER)
        for symbol in saved:
            db.add_ticker(conn, symbol)


def check_an_unwatched_ticker_is_not_read(conn, days):
    """T6: rows exist, the ticker is not on the watchlist — refused by every tool."""
    collect(conn, OTHER, SOURCE, days[-1], expiries_after(days[-1]), last_day=True)
    for name in PER_TICKER:
        result = ask(name, {"ticker": OTHER.lower()})
        assert result.is_error, f"{name} read a ticker that is not on the watchlist"
        assert "not on this installation's watchlist" in text_of(result), text_of(result)
    forget_own_rows(conn, [OTHER])


# --- T7-T10: the numbers, the schema, the source --------------------------------


def check_the_numbers_are_the_dashboards(conn, days):
    """T7: every tool answers with the dashboard's own functions' numbers."""
    expiries = expiries_after(days[-1])
    for day in days:
        moment = collect(conn, TICKER, SOURCE, day, expiries, last_day=day == days[-1])
    db.store_realized_volatility(conn, TICKER, days[-1], {10: 0.2, 20: 0.21, 30: 0.22}, SOURCE)
    db.add_ticker(conn, TICKER)
    chain = metrics.with_solved_iv(db.get_latest_snapshot(conn, TICKER, source=SOURCE), metrics.DEFAULT_PRICING, ticker=TICKER)
    stamp = server_module._utc(moment)
    answers = {}

    # watchlist
    result = ask("watchlist")
    entry = next(t for t in result.structured_content["tickers"] if t["ticker"] == TICKER)
    assert entry["collected_at"] == stamp and entry["days_of_history"] == 3, entry
    assert entry["history_since"] == days[0].isoformat(), entry
    answers["watchlist"] = result

    # gamma_levels = metrics.gamma_weather on the solved newest chain
    reading = metrics.gamma_weather(chain)
    result = ask("gamma_levels", {"ticker": TICKER})
    got = result.structured_content
    assert got["collected_at"] == stamp and got["state"] == reading["state"], got
    for key in ("net_gex", "underlying_price", "call_wall", "put_wall", "gamma_flip"):
        want = reading[key]
        assert (got[key] is None and want is None) or abs(got[key] - float(want)) < 1e-9, (key, got[key], want)
    answers["gamma_levels"] = result

    # max_pain: 100 by construction, and the core's own number
    result = ask("max_pain", {"ticker": TICKER})
    rows = result.structured_content["expiries"]
    assert [r["expiry"] for r in rows] == [e.isoformat() for e in expiries], rows
    for row, expiry in zip(rows, expiries):
        core = metrics_core.max_pain(chain.assign(expiry=pd.to_datetime(chain["expiry"])), pd.Timestamp(expiry))
        assert row["max_pain"] == 100.0 == core, (row, core)
    assert rows[0]["call_oi"] == 500 * 8 + 5000 + 700 and rows[0]["put_oi"] == 500 * 8 + 5000, rows[0]
    one = ask("max_pain", {"ticker": TICKER, "expiry": expiries[1].isoformat()}).structured_content["expiries"]
    assert len(one) == 1 and one[0]["expiry"] == expiries[1].isoformat()
    answers["max_pain"] = result

    # gex_profile: one expiry = gamma_exposure_profile; default = the near-term profile
    result = ask("gex_profile", {"ticker": TICKER, "expiry": expiries[0].isoformat(), "strikes": 5})
    profile = metrics.gamma_exposure_profile(chain, pd.Timestamp(expiries[0]), ticker=TICKER)
    got = result.structured_content
    assert abs(got["net_gex"] - float(profile["gex"].sum())) < 1e-6, got["net_gex"]
    assert [s["strike"] for s in got["strikes"]] == [90.0, 95.0, 100.0, 105.0, 110.0], got["strikes"]
    by_strike = dict(zip(profile["strike"], profile["gex"]))
    assert all(abs(s["gex"] - by_strike[s["strike"]]) < 1e-6 for s in got["strikes"])
    near = ask("gex_profile", {"ticker": TICKER}).structured_content
    assert near["expiry"] is None and abs(near["net_gex"] - reading["net_gex"]) < 1e-6, near["net_gex"]
    answers["gex_profile"] = result

    # gamma_history = the stored day rows, newest first
    result = ask("gamma_history", {"ticker": TICKER, "days": 2})
    got = result.structured_content["days"]
    assert [d["day"] for d in got] == [days[2].isoformat(), days[1].isoformat()], got
    stored = db.get_day_summary(conn, TICKER, SOURCE, days[2])
    assert got[0]["call_wall"] == stored["call_wall"] and got[0]["nearest_max_pain"] == stored["nearest_max_pain"]
    answers["gamma_history"] = result

    # day_changes = day_summary.compare over the two newest days
    result = ask("day_changes", {"ticker": TICKER})
    compared = day_summary.compare(conn, TICKER, SOURCE, days[1], days[2])
    got = result.structured_content
    assert got["day_before"] == days[1].isoformat() and got["day_after"] == days[2].isoformat()
    assert got["headline"] == day_summary.headline(compared["ladder"])
    assert [c["key"] for c in got["changes"]] == [line["key"] for line in compared["ladder"]]
    answers["day_changes"] = result

    # oi_delta = metrics.oi_delta of the two newest trading days: the 105 call, +700
    result = ask("oi_delta", {"ticker": TICKER, "limit": 3})
    got = result.structured_content
    lead = got["contracts"][0]
    assert (lead["strike"], lead["option_type"], lead["oi_delta"]) == (105.0, "call", 700), lead
    assert lead["expiry"] == expiries[0].isoformat() and len(got["contracts"]) <= 3
    assert got["day_before"] == days[1].isoformat() and got["day_after"] == days[2].isoformat()
    other = ask("oi_delta", {"ticker": TICKER, "expiry": expiries[1].isoformat()}).structured_content
    assert all(c["expiry"] == expiries[1].isoformat() for c in other["contracts"])
    for name in ("gex_profile", "max_pain", "oi_delta"):
        unlisted = ask(name, {"ticker": TICKER, "expiry": "2001-01-05"})
        assert unlisted.is_error and "not listed" in text_of(unlisted), (name, text_of(unlisted))
        impossible = ask(name, {"ticker": TICKER, "expiry": "2026-02-30"})
        assert impossible.is_error and "not a calendar date" in text_of(impossible), (name, text_of(impossible))
    answers["oi_delta"] = result

    # unusual_activity = metrics.unusual_activity with the stored baseline: the 95 put
    result = ask("unusual_activity", {"ticker": TICKER})
    want = metrics.unusual_activity(db.get_latest_snapshot(conn, TICKER, source=SOURCE),
                                    stats=db.get_volume_stats(conn, TICKER, source=SOURCE))
    got = result.structured_content["contracts"]
    assert len(got) == len(want) == 1 and (got[0]["strike"], got[0]["option_type"]) == (95.0, "put"), got
    answers["unusual_activity"] = result

    # volatility = atm_implied_volatility / expected_move per expiry, the stored RV
    result = ask("volatility", {"ticker": TICKER})
    got = result.structured_content
    key = chain[pd.to_datetime(chain["expiry"]) == pd.Timestamp(expiries[0])]["expiry"].iloc[0]
    assert abs(got["term"][0]["atm_iv"] - metrics.atm_implied_volatility(chain, key)) < 1e-9
    assert abs(got["term"][0]["expected_move"] - metrics.expected_move(chain, key)["move"]) < 1e-9
    assert abs(got["term"][0]["atm_iv"] - SIGMA) < 0.01, f"the solver should recover σ={SIGMA}: {got['term'][0]}"
    assert got["realized"] == {"10d": 0.2, "20d": 0.21, "30d": 0.22} and got["realized_as_of"] == days[-1].isoformat()
    assert [p["day"] for p in got["iv_history"]] == [d.isoformat() for d in days], got["iv_history"]
    answers["volatility"] = result
    return answers


def check_answers_keep_their_promises(answers, tools):
    """T8, T10, T14, T15: schema, source, annotations, descriptions."""
    listing = json.dumps([t.model_dump(mode="json") for t in tools])
    assert sorted(t.name for t in tools) == sorted(TOOLS), [t.name for t in tools]
    schemas = {t.name: t.output_schema for t in tools}
    for name, result in answers.items():
        jsonschema.validate(result.structured_content, schemas[name])
        sentence, serialized = text_of(result).split("\n\n", 1)
        assert json.loads(serialized) == result.structured_content, f"{name}: the text block must carry the same object"
        # A client may show the model the object alone (Claude Code does): the
        # sentence has to be in it.
        assert result.structured_content.get("summary"), f"{name}: the object must carry the sentence"
        assert result.structured_content["summary"] == sentence, f"{name}: the object must carry the sentence"
    everything = listing + "".join(text_of(r) for r in answers.values())
    for word in (SOURCE, "yahoo", '"source"'):
        assert word not in everything.lower(), f"{word!r} reached a schema or an answer"
    for tool in tools:
        hints = tool.annotations
        assert hints.read_only_hint is True and hints.open_world_hint is False, tool.name
        assert all(part in tool.description for part in ("Use for:", "Not for:", "Example:")), tool.name
    assert not re.search(r"[\u0400-\u04FF]|hosted|app\.gammagrid", listing), "descriptions must be neutral English"


def check_two_sources_are_not_mixed(conn, days):
    """T9: the newest source wins; the other one's rows are not read."""
    expiries = expiries_after(days[-1])
    collect(conn, OTHER, SOURCE, days[1], expiries, last_day=False, spot=90.0)
    newer = collect(conn, OTHER, SOURCE_2, days[2], expiries, last_day=False, spot=110.0)
    db.add_ticker(conn, OTHER)
    got = ask("gamma_levels", {"ticker": OTHER}).structured_content
    assert got["underlying_price"] == 110.0 and got["collected_at"] == server_module._utc(newer), got
    history = ask("gamma_history", {"ticker": OTHER}).structured_content["days"]
    assert [d["day"] for d in history] == [days[2].isoformat()], history
    assert ask("oi_delta", {"ticker": OTHER}).structured_content["status"] == "needs_more_days"
    assert ask("day_changes", {"ticker": OTHER}).structured_content["status"] == "needs_more_days"
    db.remove_ticker(conn, OTHER)
    forget_own_rows(conn, [OTHER])


def check_arguments_stay_in_bounds(days):
    """T11: out-of-range and malformed arguments never reach a query."""
    expiry = expiries_after(days[-1])[0].isoformat()
    for name, arguments in (
        ("gamma_history", {"ticker": TICKER, "days": 0}),
        ("gamma_history", {"ticker": TICKER, "days": 181}),
        ("oi_delta", {"ticker": TICKER, "limit": 51}),
        ("unusual_activity", {"ticker": TICKER, "limit": 0}),
        ("gex_profile", {"ticker": TICKER, "strikes": 81}),
        ("gamma_levels", {"ticker": "SPY'; DROP TABLE watchlist; --"}),
        ("gamma_levels", {"ticker": "A" * 17}),
        ("max_pain", {"ticker": TICKER, "expiry": "next friday"}),
    ):
        try:
            result = ask(name, arguments)
            refused = result.is_error
        except Exception:  # noqa: BLE001 — the SDK may raise its validation error
            refused = True
        assert refused, f"{name} accepted {arguments}"
    result = ask("max_pain", {"ticker": TICKER, "expiry": "2001-01-05"})
    assert result.is_error and expiry in text_of(result), text_of(result)
    result = ask("gex_profile", {"ticker": TICKER, "expiry": "2001-01-05"})
    assert result.is_error
    source = open(os.path.join(REPO, "app", "mcp.py")).read()
    assert not re.search(r'execute\(\s*f"[^"]*\{(ticker|symbol|expiry)', source), "arguments must be parameters, not SQL text"


def check_no_client_value_becomes_sql(days):
    """The invariant the reader role's limits rest on: a value the client sends
    travels only as a query parameter, never inside the SQL text. A session can
    leave a role it switched to, so SQL text built from a client's value would
    be the one way past it. Every statement any tool sends is recorded, with
    distinctive values in every string argument."""
    expiry = expiries_after(days[-1])[0].isoformat()
    marker_ticker = TICKER.lower()  # upper-cased on the way in; both spellings checked
    statements = []
    originals = {}
    for cls in (psycopg.Connection, psycopg.Cursor):
        originals[cls] = cls.execute

        def recording(self, query, *args, _real=cls.execute, **kwargs):
            statements.append(query if isinstance(query, str) else repr(query))
            return _real(self, query, *args, **kwargs)
        cls.execute = recording
    try:
        for name in TOOLS:
            arguments = {} if name == "watchlist" else {"ticker": marker_ticker}
            if name in ("gex_profile", "max_pain", "oi_delta"):
                arguments["expiry"] = expiry
            ask(name, arguments)
            if arguments:  # a ticker that is not watched: the refusal path's queries too
                ask(name, {**arguments, "ticker": "TSTMCP9"})
    finally:
        for cls, real in originals.items():
            cls.execute = real
    assert statements, "nothing was recorded — the check would pass vacuously"
    for text in statements:
        for value in (TICKER, marker_ticker, expiry, "TSTMCP9"):
            assert value not in text, f"a client value reached SQL text: {value!r} in {text[:200]!r}"


def check_an_expired_expiry_has_no_gamma(conn, days):
    """gex_profile on an expiry listed in the newest collection but already past."""
    past = days[-1] - dt.timedelta(days=1)
    moment = moment_of(days[-1]) + dt.timedelta(minutes=5)
    chain = make_chain(moment, [past, *expiries_after(days[-1])], last_day=True)
    db.insert_snapshot(conn, TICKER, moment, SPOT, chain, source=SOURCE)
    result = ask("gex_profile", {"ticker": TICKER, "expiry": past.isoformat()})
    assert result.is_error and "no time left" in text_of(result), text_of(result)
    assert ask("max_pain", {"ticker": TICKER}).structured_content["expiries"][0]["expiry"] != past.isoformat()


def check_a_chain_without_a_reading(conn):
    """A collection with no usable price and no open interest — what a source
    hands back on a bad day: an answer, not a crash."""
    symbol = OTHER
    moment = moment_of(fixture_days()[-1])
    expiry = expiries_after(fixture_days()[-1])[0]
    chain = make_chain(moment, [expiry], last_day=False).assign(open_interest=0)
    db.insert_snapshot(conn, symbol, moment, 0.0, chain, source=SOURCE)
    db.log_run(conn, moment, moment + dt.timedelta(seconds=1), symbol, "success", rows_fetched=18, source=SOURCE)
    db.add_ticker(conn, symbol)
    try:
        for name in ("gamma_levels", "gex_profile", "unusual_activity", "volatility"):
            result = ask(name, {"ticker": symbol})
            assert not result.is_error, f"{name}: {text_of(result)}"
        assert ask("gamma_levels", {"ticker": symbol}).structured_content["status"] == "no_reading"
        assert ask("gex_profile", {"ticker": symbol}).structured_content["status"] == "no_reading"
        assert "no contract with unusual volume" in text_of(ask("unusual_activity", {"ticker": symbol}))
        late = moment + dt.timedelta(days=60)
        db.insert_snapshot(conn, symbol, late, 0.0, chain, source=SOURCE)
        assert ask("max_pain", {"ticker": symbol}).structured_content["status"] == "no_reading"
    finally:
        db.remove_ticker(conn, symbol)
        forget_own_rows(conn, [symbol])


def check_small_helpers():
    """The formatting helpers' edge cases: gaps print as gaps, never as zero."""
    assert server_module._money(None) == "n/a" and server_module._level(None) == "none"
    assert server_module._level(float("nan")) == "none"
    assert server_module._number("x") is None and server_module._number(np.float64(2.5)) == 2.5
    assert server_module._number(float("inf")) is None and server_module._number(None) is None
    assert server_module._utc(None) is None and server_module._utc(pd.NaT) is None
    assert server_module._utc(pd.Timestamp("2026-12-01 20:00", tz="America/New_York")).startswith("2026-12-02T01:00")
    assert server_module._jsonable({"a": [np.int64(3), float("nan"), dt.date(2026, 1, 2)]}) == {"a": [3, None, "2026-01-02"]}


# --- T12-T13: the process ------------------------------------------------------


def check_stdout_is_the_protocol():
    """T12 and T13: a real stdio exchange with `python -m app.mcp`, and the
    modules the server must not pull in."""
    from mcp.types import LATEST_PROTOCOL_VERSION

    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": LATEST_PROTOCOL_VERSION, "capabilities": {},
            "clientInfo": {"name": "gammagrid-checks", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "watchlist", "arguments": {}}},
    ]
    env = {**os.environ, "PYTHONPATH": REPO}
    # Stdin stays open until the last reply is in: a client keeps the pipe open
    # for the whole session, and closing it early ends the session mid-call.
    process = subprocess.Popen(
        [sys.executable, "-m", "app.mcp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, cwd=REPO, env=env,
    )
    try:
        process.stdin.write("".join(json.dumps(m) + "\n" for m in messages))
        process.stdin.flush()
        by_id, lines = {}, []
        while 3 not in by_id:
            line = process.stdout.readline()
            if not line:
                break
            lines.append(line)
            reply = json.loads(line)  # any non-JSON line on stdout fails here
            by_id[reply.get("id")] = reply
        process.stdin.close()
        process.wait(timeout=60)
    finally:
        if process.poll() is None:
            process.kill()
    assert set(by_id) >= {1, 2, 3}, f"expected three replies, got {len(lines)}: {process.stderr.read()[-2000:]}"
    assert len(by_id[2]["result"]["tools"]) == len(TOOLS)
    assert by_id[3]["result"]["isError"] is False, by_id[3]

    probe = subprocess.run(
        [sys.executable, "-c", "import sys, app.mcp; print(sorted(m for m in ('yfinance', 'streamlit', 'requests') "
         "if m in sys.modules))"],
        capture_output=True, text=True, timeout=120, cwd=REPO, env=env,
    )
    assert probe.stdout.strip() == "[]", f"the server must not import these: {probe.stdout} {probe.stderr[-500:]}"


def main():
    global SERVER
    conn = db.get_connection()  # migrations, as the app would run them
    forget_own_rows(conn)
    SERVER = server_module.build_server()
    tools = asyncio.run(SERVER.list_tools())
    patched = {}

    def monkey(target, name, value):
        patched.setdefault((target, name), getattr(target, name))
        setattr(target, name, value)

    try:
        days = fixture_days()
        check_small_helpers()
        check_the_role_refuses_every_write(conn)
        check_the_session_is_read_only(conn)
        check_a_future_table_is_readable(conn)
        check_the_migration_never_stops_the_app(conn)
        check_the_server_says_why_it_cannot_read(conn, monkey)
        check_a_fresh_installation_gets_a_sentence(conn)
        check_an_unwatched_ticker_is_not_read(conn, days)
        answers = check_the_numbers_are_the_dashboards(conn, days)
        check_answers_keep_their_promises(answers, tools)
        check_arguments_stay_in_bounds(days)
        check_no_client_value_becomes_sql(days)
        check_two_sources_are_not_mixed(conn, days)
        check_an_expired_expiry_has_no_gamma(conn, days)
        check_a_chain_without_a_reading(conn)
        check_stdout_is_the_protocol()
    finally:
        for (target, name), value in patched.items():
            setattr(target, name, value)
        db.remove_ticker(conn, TICKER)
        db.remove_ticker(conn, OTHER)
        forget_own_rows(conn)
        conn.close()
    print("mcp_test: all checks passed")


if __name__ == "__main__":
    main()
