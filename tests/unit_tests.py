"""Unit checks for the pure functions in metrics.py — no database, no network.

Separate from smoke_test.py on purpose. That one exercises the db.py +
metrics.py plumbing on synthetic data: it answers "does this work against a
real SQLite file". These answer "is the number right", which needs no database
at all and so should not pay for one.

Not a pytest suite — plain asserts and a main(), matching smoke_test.py and the
project's preference for small and readable over frameworks.

Usage: python tests/unit_tests.py
"""

import datetime as dt
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from scipy.stats import norm

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import testdb  # noqa: E402

testdb.configure()

from app import db, metrics  # noqa: E402


def check_years_to_expiry():
    """Time to expiry is measured to the 16:00 ET close, not to midnight.

    This is the arithmetic behind every greek on the screener, the GEX tab and
    the Contract tab, and it was wrong in two ways at once for a long time:
    `(expiry - as_of).days / 365` measured to midnight of the expiration date,
    and truncated the fraction. Both are invisible on LEAPS and dominant on the
    near-dated contracts gamma cares about most."""
    expiry = "2026-08-21"

    # A contract expiring TODAY still trades until the close. The old formula
    # gave exactly zero from midnight onward, which zeroed every greek for the
    # whole session — the single most visible symptom of the bug.
    morning = datetime(2026, 8, 21, 13, 0)  # 09:00 ET, market open
    remaining = metrics.years_to_expiry(expiry, morning)
    assert remaining > 0, f"a contract trading until 16:00 ET is not expired at 09:00 ET ({remaining})"
    hours_left = remaining * 365 * 24
    assert abs(hours_left - 7) < 0.01, f"expected ~7 hours to the close, got {hours_left:.2f}"

    # Past the close it must go negative, not clamp: callers tell a finished
    # contract from a live one by the sign.
    after = datetime(2026, 8, 21, 21, 0)  # 17:00 ET
    assert metrics.years_to_expiry(expiry, after) < 0

    # The fraction is kept. The exact pair from the live measurement: a
    # snapshot at 21:44 UTC against an expiry two calendar days later. The old
    # `(expiry - as_of).days / 365` scored this as exactly 2.00 days — the
    # midnight target and the truncation cancelling into a round number that
    # looked entirely plausible.
    as_of = datetime(2026, 8, 19, 21, 44)
    later = "2026-08-22"
    old_formula_days = (pd.Timestamp(later) - pd.Timestamp(as_of)).days
    assert old_formula_days == 2, "the pair being reproduced is the one that scored 2.00"
    days = metrics.years_to_expiry(later, as_of) * 365
    assert 2.9 < days < 2.95, f"expected ~2.93 days, got {days:.3f}"
    assert days > old_formula_days, "truncating to whole days understates the remaining life"
    two_days = metrics.years_to_expiry(expiry, as_of)

    # Daylight saving: the same clock time on the expiry date is a different
    # UTC instant in August (EDT, UTC-4) and December (EST, UTC-5). A fixed
    # offset would pass in summer and be an hour wrong all winter.
    summer = metrics._expiry_moment("2026-08-21")
    winter = metrics._expiry_moment("2026-12-18")
    assert summer.hour == 20, f"16:00 EDT is 20:00 UTC, got {summer}"
    assert winter.hour == 21, f"16:00 EST is 21:00 UTC, got {winter}"

    # tz-aware input must not raise: stored timestamps are naive UTC, but
    # callers reach for pd.Timestamp.utcnow(), which is aware.
    aware = pd.Timestamp("2026-08-19 21:44", tz="UTC")
    assert abs(metrics.years_to_expiry(expiry, aware) - two_days) < 1e-12

    # The vectorized form must agree with the scalar one, element for element —
    # the screener uses one and the GEX tab the other, and a divergence between
    # them would show up as two tabs disagreeing about the same contract.
    expiries = pd.Series(["2026-08-21", "2026-09-18", "2027-01-15"])
    as_of = datetime(2026, 8, 19, 21, 44)
    vector = metrics.years_to_expiry_series(expiries, as_of).to_numpy()
    scalar = np.array([metrics.years_to_expiry(e, as_of) for e in expiries])
    assert np.allclose(vector, scalar, rtol=1e-12), (vector, scalar)
    print("years_to_expiry checks passed")

def check_greeks_respond_to_time():
    """Gamma scales with 1/sqrt(T), which is why the time-to-expiry error
    mattered: understating T overstates gamma, and GEX is gamma × open
    interest. Asserted as a property rather than a fixed number so the check
    survives a change of units."""
    at_the_money = dict(spot=100.0, strike=100.0, iv=0.30, risk_free_rate=0.05, option_type="call")
    near = metrics._black_scholes_greeks(years_to_expiry=2 / 365, **at_the_money)
    far = metrics._black_scholes_greeks(years_to_expiry=2.92 / 365, **at_the_money)
    assert near["gamma"] > far["gamma"], "less time left must mean more gamma at the money"
    overstatement = near["gamma"] / far["gamma"] - 1
    assert 0.1 < overstatement < 0.3, (
        f"a 2.00 vs 2.92 day error should overstate gamma by roughly 15%, got {overstatement:.1%}"
    )

    # A contract past its close has no greeks rather than nonsense ones.
    expired = metrics._black_scholes_greeks(years_to_expiry=-0.5 / 365, **at_the_money)
    assert all(value == 0.0 for value in expired.values()), expired
    print("greeks/time checks passed")

def check_put_call_ratio_matches_sql():
    """db.get_put_call_ratio must return exactly what grouping the raw rows
    returned. metrics.put_call_ratio stays the definition of the ratio and the
    oracle here: moving an aggregation into SQL is only worth anything if the
    numbers are identical, and "identical" is precisely the sort of claim that
    rots quietly — change the date filter, or how a side with no rows is
    handled, and the chart shifts without anything failing.

    This one needs a database — the throwaway one this module points at from
    its very first line."""
    conn = db.get_connection()
    db.add_ticker(conn, "UNIT")
    base = datetime(2026, 7, 1, 21, 0)
    for step in range(3):
        chain = pd.DataFrame([
            # Deliberately lopsided: puts outweigh calls, so a ratio
            # computed the wrong way round could not coincidentally match.
            {"expiry": "2026-09-18", "strike": 100.0, "option_type": "call",
             "last_price": 1.0, "bid": 0.9, "ask": 1.1, "volume": 10 + step,
             "open_interest": 100 + step, "implied_volatility": 0.3,
             "in_the_money": False},
            {"expiry": "2026-09-18", "strike": 100.0, "option_type": "put",
             "last_price": 1.0, "bid": 0.9, "ask": 1.1, "volume": 30 + step * 2,
             "open_interest": 250 + step * 5, "implied_volatility": 0.35,
             "in_the_money": False},
        ])
        db.insert_snapshot(conn, "UNIT", base + pd.Timedelta(hours=step), 100.0, chain)

    expected = metrics.put_call_ratio(db.get_snapshots(conn, "UNIT", days=None))
    actual = db.get_put_call_ratio(conn, "UNIT", days=None)
    assert len(actual) == len(expected) == 3, (len(actual), len(expected))
    merged = expected.merge(actual, on="collected_at", suffixes=("_expected", "_actual"))
    assert len(merged) == 3, "timestamps did not line up between the two implementations"
    for column in ("pcr_volume", "pcr_oi"):
        left = merged[f"{column}_expected"].to_numpy(dtype=float)
        right = merged[f"{column}_actual"].to_numpy(dtype=float)
        assert np.allclose(left, right, rtol=1e-9, equal_nan=True), (column, left, right)
    assert (merged["pcr_volume_actual"] > 1).all(), "puts outweigh calls here; a ratio below 1 is inverted"

    # A ticker with no rows must give the columns the chart expects, not a
    # KeyError on an absent column.
    empty = db.get_put_call_ratio(conn, "NOSUCH", days=None)
    assert empty.empty and list(empty.columns) == ["collected_at", "pcr_volume", "pcr_oi"], empty

    # The default bound must exclude old rows while days=None keeps them.
    old_moment = datetime.utcnow() - pd.Timedelta(days=400)
    db.insert_snapshot(conn, "UNIT", old_moment, 100.0, chain)
    assert len(db.get_snapshots(conn, "UNIT", days=None)) > len(db.get_snapshots(conn, "UNIT"))
    conn.close()
    print("put/call ratio and history bound checks passed")

def check_collector_isolation():
    """One ticker failing must not stop the others (spec FR12), and a chain
    that arrives corrupted must not reach the database (spec FR23).

    `fetch_ticker_snapshot` is replaced rather than called: these are the two
    rules the collector exists to enforce, and neither should need Yahoo to be
    up — or to be reproduced by waiting for a bad day on the real feed."""
    from app import collector

    conn = db.get_connection()
    expiry = (datetime.utcnow() + pd.Timedelta(days=30)).date().isoformat()

    def chain(zero_oi: bool) -> pd.DataFrame:
        return pd.DataFrame([
            {"expiry": expiry, "strike": 100.0, "option_type": option_type,
             "last_price": 1.0, "bid": 0.9, "ask": 1.1, "volume": 5,
             "open_interest": 0 if zero_oi else 50,
             "implied_volatility": 0.25, "in_the_money": False}
            for option_type in ("call", "put")
        ])

    # A fake PROVIDER, not a patched module function. Before providers existed
    # this test replaced collector.fetch_ticker_snapshot, and when collection
    # moved behind the provider interface that patch silently stopped applying:
    # the suite kept passing names like "BOOM" to the real Yahoo API and took
    # 17 seconds to decide the network disagreed with it. Injection is the
    # supported way in, and it is what keeps these checks offline.
    class Fake:
        name = "yahoo"
        price_history_source = "yahoo"
        requires_token = False

        def fetch_ticker_snapshot(self, ticker):
            if ticker == "BOOM":
                raise RuntimeError("provider exploded")
            return 100.0, chain(zero_oi=(ticker == "ZEROOI"))

    # On a Wednesday at 11:00 New York, so that the zero-OI refusal is the
    # in-session kind whatever the clock says when the suite runs.
    real_now = collector._now_utc
    collector._now_utc = lambda: datetime(2026, 9, 16, 15, 0)
    try:
        results = collector.collect_watchlist(conn, ["GOOD", "BOOM", "ZEROOI"], provider=Fake())
        # The same chain on a Saturday: refused just the same, and said to be the
        # market being shut rather than a failure.
        collector._now_utc = lambda: datetime(2026, 9, 19, 16, 0)
        closed = collector.collect_watchlist(conn, ["ZEROOI"], provider=Fake())
    finally:
        collector._now_utc = real_now

    assert results["GOOD"] == "success", results
    assert results["BOOM"].startswith("failed"), results
    assert "exploded" in results["BOOM"], results["BOOM"]
    # A chain where open interest came back empty is refused, not stored: it
    # looks ordinary but silently breaks the GEX heatmap and OI delta.
    assert results["ZEROOI"].startswith("failed"), results
    assert "open_interest=0" in results["ZEROOI"], results["ZEROOI"]
    assert closed["ZEROOI"].startswith("closed: "), closed
    assert db.ZERO_OI_REFUSAL in closed["ZEROOI"], closed
    assert len(db.get_snapshots(conn, "GOOD", days=None)) == 2
    assert db.get_snapshots(conn, "ZEROOI", days=None).empty, "a refused snapshot must not be stored"
    # Every attempt is logged, successful or not — the collection log is the
    # only place a user can see that a ticker is silently failing.
    logged = db.get_recent_runs(conn, limit=10)["ticker"].tolist()
    assert {"GOOD", "BOOM", "ZEROOI"} <= set(logged), logged

    # Naive UTC by convention: a tz-aware stamp here would raise on every
    # comparison against an expiry date later on.
    assert collector._now_utc().tzinfo is None
    conn.close()
    print("collector isolation checks passed")

def check_watchlist_and_snapshot_dates():
    """Removing a ticker takes it off the list without touching what was
    already collected — the one rule this project will not break — and
    get_snapshot_dates backs the Replay selector."""
    conn = db.get_connection()
    db.add_ticker(conn, "WATCH")
    assert "WATCH" in db.get_watchlist(conn)

    chain = pd.DataFrame([{
        "expiry": "2026-09-18", "strike": 100.0, "option_type": "call",
        "last_price": 1.0, "bid": 0.9, "ask": 1.1, "volume": 5,
        "open_interest": 50, "implied_volatility": 0.25, "in_the_money": False,
    }])
    base = datetime(2026, 7, 1, 21, 0)
    for step in range(2):
        db.insert_snapshot(conn, "WATCH", base + pd.Timedelta(hours=step), 100.0, chain)

    dates = db.get_snapshot_dates(conn, "WATCH")
    assert len(dates) == 2 and dates == sorted(dates), dates

    db.remove_ticker(conn, "WATCH")
    assert "WATCH" not in db.get_watchlist(conn)
    assert len(db.get_snapshots(conn, "WATCH", days=None)) == 2, (
        "removing a ticker from the watchlist must never delete its collected history"
    )
    conn.close()
    print("watchlist and snapshot-date checks passed")

def check_screener_expiry_awareness():
    """A snapshot ages. Its greeks stay correct as of the collection — that is
    the only honest way to price them — but contracts that were live then may
    have expired since, and a screener that lists them with a cheerful positive
    DTE is misleading.

    The dashboard hides those by default, and this pins the arithmetic it uses
    to decide: measured against NOW, not against the snapshot."""
    snapshot_date = pd.Timestamp("2026-07-28 21:40")
    now = pd.Timestamp("2026-08-08 20:00")

    # Alive when collected, gone by now.
    assert metrics.years_to_expiry("2026-08-05", snapshot_date) > 0
    assert metrics.years_to_expiry("2026-08-05", now) <= 0

    # Still alive on both counts.
    assert metrics.years_to_expiry("2026-08-14", snapshot_date) > 0
    assert metrics.years_to_expiry("2026-08-14", now) > 0

    # The screener's own DTE stays relative to the snapshot: recomputing it
    # against today would misprice every greek in the table.
    chain = pd.DataFrame([
        {"collected_at": snapshot_date, "underlying_price": 100.0,
         "expiry": pd.Timestamp("2026-08-05"), "strike": 100.0, "option_type": option_type,
         "last_price": 1.0, "volume": 10, "open_interest": 50, "implied_volatility": 0.3}
        for option_type in ("call", "put")
    ])
    table = metrics.screener_table(chain)
    # Whole days to midnight of the expiry date: 2026-07-28 21:40 -> 2026-08-05
    # is 7 days and change. `dte` is the column users read and filter on, where
    # whole days are what they expect — the fractional, close-aware figure is
    # what prices the greeks beside it, and the two are deliberately different.
    assert (table["dte"] == 7).all(), table["dte"].tolist()
    print("screener expiry-awareness checks passed")

def check_metrics_core_is_pristine():
    """app/metrics_core.py is byte-identical to the copy in the hosted product's
    repository. This check is what makes that claim enforceable here.

    It cannot compare the two repositories — this one is public and has no
    business reaching into a private one. What it catches is the likelier
    accident, and the one that matters most in an open-source repo: a
    contributor edits the shared core without noticing the header saying it is
    shared. The failure prints the new hash, so a DELIBERATE change costs one
    paste while an accidental one stops the suite.

    Also asserts the config contract: the core may import `app.config` and
    nothing else from the application, and every constant it reads has to exist
    here. A name that exists in one product and not the other turns a shared
    file into an AttributeError on someone's first page load."""
    import hashlib
    import re

    root = os.path.join(os.path.dirname(__file__), "..")
    with open(os.path.join(root, "app", "metrics_core.py"), "rb") as handle:
        body = handle.read()
    actual = hashlib.sha256(body).hexdigest()
    with open(os.path.join(root, "app", "metrics_core.sha256")) as handle:
        recorded = handle.read().split()[0]
    assert actual == recorded, (
        "app/metrics_core.py changed but app/metrics_core.sha256 did not.\n"
        "  This file is shared with the hosted product. If the change is\n"
        "  deliberate, it has to land there too — then write this line into\n"
        "  app/metrics_core.sha256:\n"
        f"    {actual}  app/metrics_core.py"
    )

    source = body.decode()
    app_imports = set(re.findall(r"^from app(?:\.([a-z_]+))? import", source, re.M))
    assert app_imports <= {""}, (
        f"metrics_core.py imports {sorted(app_imports)} from the application. Only "
        "`from app import config` may be shared — anything else does not exist in "
        "the same shape in both products."
    )
    from app import config
    used = set(re.findall(r"\bconfig\.([A-Z_][A-Z0-9_]*)", source))
    assert used, "no config constants found — the extraction regex is probably wrong"
    for name in sorted(used):
        assert hasattr(config, name), f"metrics_core.py reads config.{name}, which does not exist here"
    print(f"shared-core checks passed ({len(used)} config constants, hash matches)")

def check_env_file_stays_local():
    """`.env` is where an installation keeps its own settings, and is where a
    data source key will live. It must never reach git or the published image:
    a key in a public image is a key published to everyone who pulls it. Both
    ignore files are checked, because missing from either one is enough."""
    root = os.path.join(os.path.dirname(__file__), "..")
    for name in (".gitignore", ".dockerignore"):
        with open(os.path.join(root, name)) as handle:
            patterns = {line.strip() for line in handle if line.strip() and not line.startswith("#")}
        assert ".env" in patterns, f"{name} must list .env"
    assert os.path.exists(os.path.join(root, ".env.example")), ".env.example is the tracked template"
    print(".env is ignored by git and by the image build")


def check_dividend_yield_defaults_to_the_old_model():
    """Greeks gained a dividend yield when the core became shared. At q=0 the
    generalized formulas must reduce EXACTLY to the ones this project used
    before — otherwise the port silently changed every number on every chart.

    Checked against the previous implementation itself, reproduced below from
    the pre-shared-core source, rather than against pasted golden numbers: a
    literal only records what the code did on the day someone ran it, and gets
    "corrected" to whatever it prints next time it fails. The reduction is
    exact algebra — every carry term is e^0 = 1 and every q-term is multiplied
    by zero — so the assertion is exact equality, with no tolerance to tune.

    Charm is the one worth naming: it used to be computed once and shared
    between calls and puts, which is correct only at q=0, and is now computed
    per option type."""
    def previous_implementation(spot, strike, t, iv, r, option_type):
        sqrt_t = np.sqrt(t)
        d1 = (np.log(spot / strike) + (r + iv ** 2 / 2) * t) / (iv * sqrt_t)
        d2 = d1 - iv * sqrt_t
        pdf_d1 = norm.pdf(d1)
        discount = np.exp(-r * t)
        greeks = {
            "gamma": pdf_d1 / (spot * iv * sqrt_t),
            "vega": spot * pdf_d1 * sqrt_t / 100,
            "vanna": -pdf_d1 * d2 / iv,
            "charm": -pdf_d1 * (2 * r * t - d2 * iv * sqrt_t) / (2 * t * iv * sqrt_t),
        }
        if option_type == "call":
            greeks["delta"] = norm.cdf(d1)
            greeks["theta"] = (-(spot * pdf_d1 * iv) / (2 * sqrt_t)
                               - r * strike * discount * norm.cdf(d2)) / 365
            greeks["rho"] = strike * t * discount * norm.cdf(d2) / 100
        else:
            greeks["delta"] = norm.cdf(d1) - 1
            greeks["theta"] = (-(spot * pdf_d1 * iv) / (2 * sqrt_t)
                               + r * strike * discount * norm.cdf(-d2)) / 365
            greeks["rho"] = -strike * t * discount * norm.cdf(-d2) / 100
        return greeks

    checked = 0
    for spot in (50.0, 100.0, 431.7):
        for strike in (45.0, 100.0, 460.0):
            for t in (0.002, 0.08, 1.0, 3.0):      # from one day out to a LEAP
                for iv in (0.09, 0.35, 1.2):
                    for r in (0.0, 0.05):
                        for option_type in ("call", "put"):
                            now = metrics._black_scholes_greeks(spot, strike, t, iv, r, option_type)
                            then = previous_implementation(spot, strike, t, iv, r, option_type)
                            for greek, expected in then.items():
                                assert now[greek] == expected, (
                                    f"{greek} changed at q=0: spot={spot} strike={strike} "
                                    f"t={t} iv={iv} r={r} {option_type}: {now[greek]} != {expected}"
                                )
                            checked += 1

    # And the parameter is not decorative: a real yield has to move delta.
    flat = metrics._black_scholes_greeks(100.0, 100.0, 1.0, 0.30, 0.05, "call")
    with_q = metrics._black_scholes_greeks(100.0, 100.0, 1.0, 0.30, 0.05, "call",
                                           dividend_yield=0.03)
    assert with_q["delta"] < flat["delta"] - 0.01, (with_q["delta"], flat["delta"])

    # Put charm is no longer a copy of call charm once q != 0.
    put_q = metrics._black_scholes_greeks(100.0, 100.0, 1.0, 0.30, 0.05, "put",
                                          dividend_yield=0.03)
    assert abs(put_q["charm"] - with_q["charm"]) > 1e-9, "charm must differ by side when q != 0"
    print(f"dividend-yield reduction checks passed ({checked} contracts, exact equality)")

def check_iv_average_survives_a_contract_without_iv():
    """One contract with no implied volatility must not empty the whole day's
    volume-weighted average.

    `np.average` computes sum(a*w)/sum(w), and NaN*0 is still NaN — so a
    zero-weighted row with a missing IV poisons the result. This was invisible
    while the only data source filled IV on every contract; the hosted product
    hit it the day a second provider arrived, because a real provider
    legitimately reports no IV for part of a chain. The provider abstraction
    added here is exactly what makes that possible in this repo too, so the
    check comes with it rather than after it."""
    moment = datetime(2026, 8, 12, 20, 0)
    live = pd.Timestamp("2026-09-18")
    rows = [
        {"collected_at": moment, "expiry": live, "implied_volatility": 0.30, "volume": 100},
        {"collected_at": moment, "expiry": live, "implied_volatility": 0.50, "volume": 300},
        # Deep OTM, never traded, no IV quoted — the shape that broke it.
        {"collected_at": moment, "expiry": live, "implied_volatility": np.nan, "volume": 0},
    ]
    result = metrics.iv_weighted_average(pd.DataFrame(rows))
    assert len(result) == 1, result
    value = float(result.iloc[0]["iv_weighted_avg"])
    assert abs(value - (0.30 * 100 + 0.50 * 300) / 400) < 1e-12, value

    # A contract whose expiry has passed carries no volatility, whatever the
    # source reports for it. Found on the hosted side, where the provider
    # returns a sentinel 20.0 for such contracts and they still arrive with the
    # whole session's volume: on SPY that turned a ticker average of 0.163 into
    # 13.53, once a day, every day. The comparison is by date and inclusive —
    # a contract expiring today is real trading during today's session.
    with_expired = pd.DataFrame([
        {"collected_at": moment, "expiry": live, "implied_volatility": 0.30, "volume": 100},
        {"collected_at": moment, "expiry": pd.Timestamp("2026-08-11"),
         "implied_volatility": 20.0, "volume": 900_000},
        {"collected_at": moment, "expiry": pd.Timestamp("2026-08-12"),
         "implied_volatility": 0.30, "volume": 100},
    ])
    expired_out = float(metrics.iv_weighted_average(with_expired).iloc[0]["iv_weighted_avg"])
    assert abs(expired_out - 0.30) < 1e-12, (
        f"an expired contract's sentinel volatility reached the average: {expired_out}"
    )

    # A day with no usable IV at all returns NaN rather than raising.
    only_nan = pd.DataFrame([
        {"collected_at": moment, "expiry": live, "implied_volatility": np.nan, "volume": 5},
    ])
    assert np.isnan(float(metrics.iv_weighted_average(only_nan).iloc[0]["iv_weighted_avg"]))
    print("IV-average checks passed")

def check_pricing_inputs():
    """PricingInputs is the (r, q) pair every greek is computed with. The
    default instance must reproduce the flat-rate model this project used
    before it existed — that is what makes it safe to thread through every
    signature without changing a number."""
    default = metrics.DEFAULT_PRICING
    from app import config
    assert default.rate_for(0.5) == config.RISK_FREE_RATE
    assert default.dividend_yield == 0.0
    rates = default.rate_series(pd.Series([0.1, 1.0, 5.0]))
    assert len(rates) == 3 and all(r == config.RISK_FREE_RATE for r in rates)

    # With a curve, the rate depends on maturity — par yields in percent,
    # converted to a continuously-compounded rate.
    curve = {0.5: 4.0, 2.0: 4.4, 10.0: 4.8}
    priced = metrics.PricingInputs(curve=curve, dividend_yield=0.02)
    short, long_ = priced.rate_for(0.5), priced.rate_for(10.0)
    assert 0.03 < short < long_ < 0.05, (short, long_)
    assert abs(priced.rate_for(1.25) - (short + long_) / 2) < 0.01 or short < priced.rate_for(1.25) < long_
    # Off the ends of the curve it clamps rather than extrapolating to nonsense.
    assert priced.rate_for(0.01) == priced.rate_for(0.5)
    assert priced.rate_for(40.0) == priced.rate_for(10.0)
    assert "tenors=3" in repr(priced) and "q=0.0200" in repr(priced)

    # risk_free_rate() on an empty curve has nothing to interpolate.
    assert metrics.risk_free_rate({}, 1.0) is None
    print("pricing-input checks passed")

def check_unpriceable_contracts_are_skipped():
    """A contract Black-Scholes cannot price must produce no greeks rather than
    a plausible-looking number. Zero or negative time, zero IV, zero spot — and
    an IV so extreme it is a data error, not a market."""
    assert metrics._is_priceable(100.0, 100.0, 0.5, 0.3) is True
    assert metrics._is_priceable(100.0, 100.0, 0.0, 0.3) is False, "expired"
    assert metrics._is_priceable(100.0, 100.0, 0.5, 0.0) is False, "no IV"
    assert metrics._is_priceable(0.0, 100.0, 0.5, 0.3) is False, "no spot"
    # Missing values, not just zeroes: a chain routinely carries None/NaN IV on
    # strikes that never traded, and `None > 0` raises rather than returning
    # False, so the guard has to reject them before comparing.
    assert metrics._is_priceable(100.0, 100.0, 0.5, None) is False
    assert metrics._is_priceable(100.0, 100.0, np.nan, 0.3) is False

    # A genuinely expired contract prices to zero greeks rather than raising on
    # log(0) or sqrt of a negative. Zero and not NaN is deliberate: a contract
    # past its close really does have no delta left. What made this look like a
    # bug for months was the DATE arithmetic in front of it — measuring to
    # midnight meant a contract still trading through the session arrived here
    # with t <= 0 and every greek collapsed at midnight (see
    # check_years_to_expiry, which is what guards that).
    expired = metrics._black_scholes_greeks(100.0, 100.0, 0.0, 0.3, 0.05, "call")
    assert set(expired) == set(metrics._GREEK_KEYS)
    assert all(value == 0.0 for value in expired.values()), expired

    # A missing IV is not the same statement as a zero one, and the difference
    # is visible on a chart: zero above means an expired contract genuinely has
    # no optionality left, while a source that quotes no volatility for a strike
    # tells us nothing about its delta. Returning 0.0 for the second would draw
    # a flat line where there is no data at all.
    #
    # This crashed in the paid sibling on 14.08.2026 (`None <= 0` raises), and
    # the free product is exposed by the same file: Yahoo quotes an IV on
    # everything, but the provider interface added in v0.3.0 exists precisely so
    # that other sources can be plugged in, and a source with no IV is ordinary.
    for missing in (None, np.nan):
        unknown = metrics._black_scholes_greeks(100.0, 100.0, 0.5, missing, 0.05, "call")
        assert set(unknown) == set(metrics._GREEK_KEYS)
        assert all(np.isnan(value) for value in unknown.values()), (missing, unknown)
        no_spot = metrics._black_scholes_greeks(missing, 100.0, 0.5, 0.3, 0.05, "call")
        assert all(np.isnan(value) for value in no_spot.values()), (missing, no_spot)
    print("unpriceable-contract checks passed")


def check_contract_greeks_history_is_the_scalar_path_in_one_batch():
    """`contract_greeks_history` computes a contract's history in one batch
    instead of one row at a time; row for row it must say what the scalar functions it
    replaced said, on every kind of row a real history has: a live one, one
    with no volatility (NaN greeks, not zeros), one observed after the close
    of expiry (zeros), one with no spot, one whose provider greeks override
    ours, and one the IV guard blanks. Built here from the scalar kernels, so
    a drift in either direction fails with the greek and the row named."""
    from app import metrics
    from app import metrics_core as core

    expiry = pd.Timestamp("2026-10-16")
    curve = {0.08: 4.2, 0.5: 4.0, 1.0: 3.9, 2.0: 3.8}
    pricing = metrics.PricingInputs(curve=curve, dividend_yield=0.012)
    stamp = pd.Timestamp("2026-09-01 19:30")
    rows = []
    for i in range(12):
        rows.append({
            "collected_at": stamp + pd.Timedelta(days=i), "expiry": expiry, "strike": 100.0,
            "option_type": "put", "last_price": 3.0 + 0.05 * i, "underlying_price": 101.0 - 0.2 * i,
            "implied_volatility": 0.22 + 0.002 * i, "delta": None, "gamma": None, "theta": None, "vega": None,
        })
    rows[3]["implied_volatility"] = None                       # no volatility: NaN greeks
    rows[5]["underlying_price"] = None                         # no spot: NaN greeks
    rows[7].update({"delta": -0.44, "gamma": 0.03})            # the provider's delta and gamma win
    rows[9]["implied_volatility"] = 2.5                        # the guard's outlier: blanked
    rows.append({**rows[0], "collected_at": pd.Timestamp("2026-10-17 12:00")})  # after expiry: zeros
    frame = pd.DataFrame(rows)
    # A second contract in the frame, to prove the filter still selects one.
    frame = pd.concat([frame, frame.assign(strike=105.0)], ignore_index=True)

    history = metrics.contract_greeks_history(frame, 100.0, expiry, "put", pricing=pricing)
    assert len(history) == 13 and list(history["collected_at"]) == sorted(history["collected_at"])
    contract = frame[frame["strike"] == 100.0].sort_values("collected_at")
    guarded = core._mark_unreliable_iv(contract)
    assert pd.isna(guarded.loc[contract.index[9]]), "the fixture's outlier must trip the guard"
    for position, row in enumerate(contract.itertuples()):
        years = core.years_to_expiry(expiry, row.collected_at)
        expected = core._black_scholes_greeks(
            row.underlying_price, 100.0, years, guarded[row.Index], pricing.rate_for(years), "put",
            dividend_yield=pricing.dividend_yield,
        )
        for greek in core.PROVIDER_GREEKS:
            supplied = getattr(row, greek)
            if supplied is not None and not pd.isna(supplied):
                expected[greek] = float(supplied)
        got = history.iloc[position]
        for greek in core._GREEK_KEYS:
            same_gap = pd.isna(expected[greek]) and pd.isna(got[greek])
            assert same_gap or abs(expected[greek] - got[greek]) < 1e-12, (
                f"row {position} {greek}: scalar {expected[greek]} batch {got[greek]}"
            )
        assert (pd.isna(guarded[row.Index]) and pd.isna(got["implied_volatility"])) or (
            got["implied_volatility"] == guarded[row.Index]
        )
    assert all(pd.isna(history.iloc[3][list(core._GREEK_KEYS)])), "no volatility is NaN, not zero"
    assert history.iloc[7]["delta"] == -0.44 and history.iloc[7]["gamma"] == 0.03
    assert history.iloc[7]["vega"] != 0 and not pd.isna(history.iloc[7]["vega"]), "ours where the provider has none"
    assert (history.iloc[12][list(core._GREEK_KEYS)] == 0).all(), "past the close of expiry every greek is zero"
    assert history["delta"].dtype == float, history.dtypes
    print("Contract greeks history batch/scalar parity checks passed")


def check_contracts_backing_expiry():
    """How many contracts with open interest stand behind an expiry's numbers.

    Max Pain and GEX are both weighted by open interest, so an expiry where
    almost nothing is open produces a confident-looking number resting on two
    or three strikes — arithmetically correct and meaningless. This is the
    count that lets the interface say which kind it is showing."""
    collected = pd.Timestamp("2026-08-12 20:00:00")
    expiry = pd.Timestamp("2026-09-18")
    other = pd.Timestamp("2026-10-16")
    df = pd.DataFrame([
        {"collected_at": collected, "expiry": expiry, "strike": 100.0,
         "option_type": "call", "open_interest": 500},
        {"collected_at": collected, "expiry": expiry, "strike": 105.0,
         "option_type": "put", "open_interest": 0},
        # Newly listed, quoted but never traded — open_interest arrives null.
        {"collected_at": collected, "expiry": expiry, "strike": 110.0,
         "option_type": "call", "open_interest": None},
        {"collected_at": collected, "expiry": other, "strike": 100.0,
         "option_type": "call", "open_interest": 900},
        # An older snapshot of the same expiry must not be counted alongside
        # the latest one — the count describes one snapshot, not the history.
        {"collected_at": pd.Timestamp("2026-08-11 20:00:00"), "expiry": expiry,
         "strike": 115.0, "option_type": "call", "open_interest": 700},
    ])
    assert metrics.contracts_backing_expiry(df, expiry) == 1, "only the strike with OI counts"
    assert metrics.contracts_backing_expiry(df, other) == 1
    assert metrics.contracts_backing_expiry(df, pd.Timestamp("2027-01-15")) == 0, "unknown expiry"
    print("expiry-backing checks passed")

def check_provider_registry():
    """get_provider() is the single place a name becomes a working object.

    An unknown name has to raise. Falling back to the default would mean
    someone configures a source, sees data appear, and never learns the numbers
    came from somewhere else — the failure would surface weeks later as "these
    figures look wrong" with nothing pointing at the cause.

    Also checks that YahooProvider actually satisfies the Protocol. It is
    runtime-checkable precisely so that "I wrote a provider, does it fit?" is a
    one-line answer for anyone adding their own."""
    from app import providers

    assert providers.known_providers() == ("yahoo",), providers.known_providers()
    assert providers.DEFAULT_PROVIDER in providers.known_providers()

    default = providers.get_provider()
    assert default.name == "yahoo" and default.requires_token is False
    assert providers.get_provider("YAHOO").name == "yahoo", "the name is case-insensitive"
    assert providers.get_provider("  yahoo  ").name == "yahoo", "and surrounded by whitespace"
    assert isinstance(default, providers.DataProvider), (
        "YahooProvider must satisfy the DataProvider protocol"
    )

    try:
        providers.get_provider("definitely-not-a-provider")
    except ValueError as exc:
        assert "definitely-not-a-provider" in str(exc), exc
        assert "yahoo" in str(exc), "the error should say what IS available"
    else:
        raise AssertionError("an unknown provider name must raise, not fall back")

    # Every column the reader expects, in the order db.insert_snapshot writes.
    assert providers.CHAIN_COLUMNS[:3] == ["expiry", "strike", "option_type"]
    for greek in ("delta", "gamma", "theta", "vega"):
        assert greek in providers.CHAIN_COLUMNS, f"{greek} missing from the provider contract"
    print("provider registry checks passed")


def check_timezone_database_is_available():
    """Both daylight-saving transitions, resolved by the actual database.

    This is a check on the ENVIRONMENT as much as on the code. Every market-hours
    decision and every timestamp shown to a reader goes through zoneinfo, which
    reads the system timezone database — `python:3.12-slim` ships one, an image
    built on something slimmer does not, and the failure is ZoneInfo raising at
    import time on somebody else's machine. `tzdata` is in requirements.txt so
    the product carries its own copy; this asserts that whatever is being used
    actually knows when the clocks move.
    """
    market = ZoneInfo("America/New_York")

    def offset(day, hour=9, minute=30):
        return dt.datetime(*day, hour, minute, tzinfo=market).utcoffset()

    # Spring forward 2026 is 8 March, autumn back is 1 November.
    assert offset((2026, 3, 7)) == dt.timedelta(hours=-5), "before the spring change: EST"
    assert offset((2026, 3, 9)) == dt.timedelta(hours=-4), "after it: EDT"
    assert offset((2026, 10, 31)) == dt.timedelta(hours=-4), "before the autumn change: EDT"
    assert offset((2026, 11, 2)) == dt.timedelta(hours=-5), "after it: EST"

    # And the consequence that matters: 09:30 in New York is a DIFFERENT UTC
    # instant either side of a transition. A fixed offset would put the open an
    # hour out for weeks at a time, in the direction of thinking the market is
    # already trading when it is not.
    from app import market_calendar as calendar

    winter = dt.datetime(2026, 1, 5, 14, 30, tzinfo=dt.timezone.utc)   # 09:30 EST
    summer = dt.datetime(2026, 8, 17, 13, 30, tzinfo=dt.timezone.utc)  # 09:30 EDT
    assert calendar.state_from_clock(winter) == calendar.OPEN
    assert calendar.state_from_clock(summer) == calendar.OPEN
    assert calendar.state_from_clock(winter - dt.timedelta(hours=1)) == calendar.CLOSED
    assert calendar.state_from_clock(summer - dt.timedelta(hours=1)) == calendar.CLOSED
    print("Timezone-database checks passed (both DST transitions)")


def _chain_row(expiry, strike, option_type, **extra):
    row = {
        "expiry": expiry, "strike": strike, "option_type": option_type,
        "last_price": 1.0, "bid": 0.9, "ask": 1.1, "volume": 5,
        "open_interest": 50, "implied_volatility": 0.25, "in_the_money": False,
    }
    row.update(extra)
    return row


def check_adjusted_contracts_do_not_break_collection():
    """A chain carrying two contracts at one strike must still store.

    THE FAILURE. After a split or a special dividend an adjusted series trades
    alongside the standard one at the same strike, expiry and type — which is
    exactly the key contract_registry is built on. The upsert then tries to
    update one registry row twice in one statement and Postgres refuses the
    whole thing:

        ON CONFLICT DO UPDATE command cannot affect row a second time

    Chain and registry are written in one transaction, so the snapshot dies
    with it: not a degraded collection, none at all, on every cycle, for as
    long as the adjusted series exists. Silent from the outside.

    Run this against the code before the fix and it raises here rather than
    asserting — which is the point of writing it with a real database.
    """
    conn = db.get_connection()
    expiry = "2027-01-15"
    # TSLL1 is the adjusted root: the plain ticker plus a digit. The standard
    # series must be the one that survives — it is where the volume is, and it
    # is what a reader means by "the 100 strike".
    chain = pd.DataFrame([
        _chain_row(expiry, 100.0, "call", contract_symbol="TSLL1270115C00100000",
                   open_interest=3),
        _chain_row(expiry, 100.0, "call", contract_symbol="TSLL270115C00100000",
                   open_interest=4321),
        _chain_row(expiry, 105.0, "put", contract_symbol="TSLL270115P00105000"),
    ])
    moment = datetime(2026, 8, 24, 15, 0)
    db.insert_snapshot(conn, "TSLL", moment, 100.0, chain)

    stored = db.get_snapshots(conn, "TSLL", days=None)
    assert len(stored) == 2, f"one row per contract identity, got {len(stored)}"
    survivor = stored[(stored["strike"] == 100.0) & (stored["option_type"] == "call")]
    assert len(survivor) == 1, survivor
    assert int(survivor["open_interest"].iloc[0]) == 4321, (
        "the standard series must win, not whichever row came first"
    )

    # Without a symbol there is nothing to choose by, and losing one contract
    # still beats losing the ticker.
    blind = pd.DataFrame([
        _chain_row(expiry, 200.0, "call"),
        _chain_row(expiry, 200.0, "call"),
    ])
    db.insert_snapshot(conn, "BLIND", moment, 200.0, blind)
    assert len(db.get_snapshots(conn, "BLIND", days=None)) == 1

    assert db._contract_root("TSLL270115C00100000") == "TSLL"
    assert db._contract_root("TSLL1270115C00100000") == "TSLL1"
    assert db._contract_root("short") is None
    conn.close()
    print("adjusted-contract checks passed")


def check_archiving_goes_through_the_registry():
    """Expired contracts move, and the statements never filter on `expiry`.

    WHY THE SHAPE IS ASSERTED AND NOT THE PLAN. option_snapshots has no index
    on `expiry` alone — it sits third in a composite, behind two equalities,
    where it cannot be seeked — so `WHERE expiry < …` can only be answered by
    scanning the entire hot table, twice per pass, on every pass, including
    days with nothing to archive. Measured on a real 18.5M-row database at
    4,912 ms and 333,025 blocks per scan.

    A check on the query plan would be the direct test and is not honest on a
    database this size: with a few hundred rows the planner picks a sequential
    scan for everything, correctly, and the assertion would fail on code that
    is right. So this asserts the two things that survive being small — the
    statements reach snapshots through contract_registry, and the move loses
    nothing.
    """
    conn = db.get_connection()
    move, remove = db.archive_statements()
    for statement in (move, remove):
        assert "contract_registry" in statement, statement
        assert "o.expiry <" not in statement, (
            "filtering the hot table by expiry is the scan this exists to avoid"
        )
        assert "r.expiry <" in statement, statement

    old = (dt.date.today() - dt.timedelta(days=400)).isoformat()
    live = (dt.date.today() + dt.timedelta(days=90)).isoformat()
    moment = datetime(2026, 8, 24, 16, 0)
    db.insert_snapshot(conn, "ARCH", moment, 50.0, pd.DataFrame([
        _chain_row(old, 10.0, "call"),
        _chain_row(live, 20.0, "call"),
    ]))
    # The count is the whole test database's, not this ticker's: fixtures of
    # other checks carry fixed expiry dates that fall past the grace period as
    # the calendar moves on, and they are archived by the same pass. Which of
    # ARCH's rows moved is asserted on the tables below.
    moved = db.archive_expired_contracts(conn, grace_days=30)
    assert moved >= 1, f"the expired contract moves, got {moved}"

    # The hot table specifically, not db.get_snapshots — that reads both tables
    # by design, so it would show the same two rows whether archiving worked or
    # did nothing at all.
    hot = conn.execute(
        "SELECT expiry FROM option_snapshots WHERE ticker = 'ARCH'"
    ).fetchall()
    assert [str(row[0]) for row in hot] == [live], hot
    archived = conn.execute(
        "SELECT count(*) FROM option_snapshots_archive WHERE ticker = 'ARCH'"
    ).fetchone()[0]
    assert archived == 1, "the row is moved, never deleted"
    # And the reader still sees both halves — which is the point of moving
    # rather than deleting.
    assert len(db.get_snapshots(conn, "ARCH", days=None)) == 2
    conn.close()
    print("archiving checks passed (registry join, nothing lost)")


def check_disk_estimate_respects_the_market_calendar():
    """The growth estimate must not assume collection runs around the clock.

    It did, and was too high by roughly five: the collector has slept through a
    closed market since v0.5.0, and the formula still multiplied by 24 hours
    and 30 days. The error was in the safe direction, which is why it could
    have lived a long time — nobody complains that the disk filled slower than
    promised — but the number is shown at the one moment somebody decides
    whether to switch collection on at all.
    """
    from app import db as database

    naive_15 = (60 / 15) * 24 * 30  # what the old formula gave: 2,880
    actual_15 = database._passes_per_month(15)
    assert 500 < actual_15 < 620, actual_15
    ratio = naive_15 / actual_15
    assert 4.5 < ratio < 5.5, f"expected the old figure to be ~5x too high, got {ratio:.1f}"

    # 21 trading days plus one snapshot on each of the nine closed ones.
    assert actual_15 == 21 * (390 / 15) + 9, actual_15

    # A session starts with a pass at the bell and has one per interval while
    # it is open, so the count is whole: 09:30 … 15:30 is seven at an hourly
    # interval, 09:30 and 13:30 are two at four hours. It used to be 6.5 and
    # 1.625, as if the first pass of a day could land anywhere.
    assert database._passes_per_month(60) == 21 * 7 + 9
    assert database._passes_per_month(240) == 21 * 2 + 9

    # Never below one pass per trading day, however long the interval.
    assert database._passes_per_month(100_000) == 21 + 9
    print("disk-estimate checks passed")


def check_disk_estimate_counts_every_ticker_in_a_pass():
    """The growth figure must price a whole pass, not one ticker's chain.

    THE DEFECT. Each ticker in a pass is stored under its own `collected_at`,
    and the estimate divided every stored row by every distinct moment — rows
    per TICKER per pass, an average chain. On a five-ticker watchlist with SPX
    in it the caption said 0.1 GB a month for what costs about 1.5. On the
    data below the old formula answers 164 rows per pass — the average stored
    chain, a ticker nobody watches any more included; a pass writes 50.

    Own data on an empty database: two tickers collected three times, one
    watched but never collected, one collected but no longer watched, and runs
    that must not count — refused ones, and chains older than the ten most
    recent collections the size is averaged over.
    """
    from app import config
    from app import db as database

    conn = db.get_connection()
    testdb.truncate_all(conn)
    for ticker in ("DISKA", "DISKB", "DISKC"):
        db.add_ticker(conn, ticker)
    live = (dt.date.today() + dt.timedelta(days=90)).isoformat()

    def chain(rows: int) -> pd.DataFrame:
        return pd.DataFrame([
            _chain_row(live, 100.0 + i // 2, "call" if i % 2 == 0 else "put") for i in range(rows)
        ])

    def collect(ticker: str, moment: datetime, rows: int, store: bool = True) -> None:
        if store:
            db.insert_snapshot(conn, ticker, moment, 100.0, chain(rows))
        db.log_run(conn, moment, moment + dt.timedelta(seconds=5), ticker, "success", rows_fetched=rows)

    first = datetime(2026, 9, 1, 14, 0)
    # Two old, larger chains of DISKA's, then ten of 40 rows: only the ten count.
    for k in range(12):
        moment = first + dt.timedelta(hours=k)
        collect("DISKA", moment, 400 if k < 2 else 40, store=k >= 9)
    # Each ticker of a pass gets its own moment, as the collector stores them.
    for k in range(9, 12):
        collect("DISKB", first + dt.timedelta(hours=k, seconds=20), 10)
    # A refused chain is logged with its size and stores nothing.
    db.log_run(conn, first + dt.timedelta(hours=12), first + dt.timedelta(hours=12, seconds=5),
               "DISKB", "failed", rows_fetched=5000)
    # Collected once and then removed from the watchlist: not part of a pass.
    collect("DISKGONE", first, 1000)

    by_ticker = database.rows_per_pass_by_ticker(conn)
    assert by_ticker == {"DISKA": 40.0, "DISKB": 10.0, "DISKC": None}, by_ticker

    passes = database._passes_per_month(60)
    expected = 50 * passes * config.BYTES_PER_SNAPSHOT_ROW / 1_000_000
    got = database.estimated_growth_mb_per_month(conn, 60)
    assert abs(got - expected) < 1e-9, (
        f"{got:.3f} MB a month, not {expected:.3f}: one hourly pass writes 40 + 10 rows "
        f"for the two watched tickers collected so far"
    )
    assert database.estimated_growth_mb_per_month(conn, 60, by_ticker) == got
    assert database.estimated_growth_mb_per_month(conn, 0) == 0.0

    # Nothing collected at all is zero, which the caption reads as "collect first".
    testdb.truncate_all(conn)
    db.add_ticker(conn, "DISKC")
    assert database.rows_per_pass_by_ticker(conn) == {"DISKC": None}
    assert database.estimated_growth_mb_per_month(conn, 60) == 0.0
    testdb.truncate_all(conn)
    conn.close()
    print(f"disk estimate counts the whole pass (50 rows, {got:.2f} MB a month hourly)")


def check_version_comes_from_the_changelog():
    """The app must be able to say which revision it is.

    Every self-hosted installation runs a different one, updated whenever its
    owner felt like it, so a screenshot without a version starts every support
    conversation with a round of correspondence. Read from CHANGELOG.md rather
    than a constant because the changelog cannot be forgotten at release time
    and a constant can — and a version that lies is worse than none.
    """
    from app import config as settings

    assert settings.APP_VERSION.startswith("v"), settings.APP_VERSION
    assert settings._read_version() == settings.APP_VERSION
    assert settings.APP_VERSION[1].isdigit(), settings.APP_VERSION

    # AN EMPTY [Unreleased] HEADING IS NOT UNRELEASED WORK, and the first
    # release cut after this function was written proved it the hard way: Keep
    # a Changelog leaves that heading in the file forever, so the tagged build
    # called itself "+unreleased". The section counts only when something is
    # written under it.
    import pathlib
    lines = pathlib.Path(settings._CHANGELOG).read_text(encoding="utf-8").splitlines()
    headings = [i for i, line in enumerate(lines) if line.startswith("## [")]
    first, second = headings[0], headings[1]
    has_unreleased_content = any(line.strip() for line in lines[first + 1:second])
    assert ("+unreleased" in settings.APP_VERSION) == has_unreleased_content, (
        settings.APP_VERSION, has_unreleased_content
    )
    print(f"version check passed ({settings.APP_VERSION})")


def check_hopeless_symbols_stop_being_asked_for():
    """A symbol that has never worked is suspended; one with history never is.

    That second half is the whole safeguard. A data source having a bad
    afternoon fails everything at once, including tickers that have collected
    happily for months — suspending those would delete a working watchlist over
    an outage.
    """
    from app import config as settings

    conn = db.get_connection()
    limit = settings.UNRESOLVABLE_AFTER_FAILURES
    started = datetime(2026, 8, 24, 9, 0)

    for step in range(limit):
        db.log_run(conn, started + dt.timedelta(minutes=step),
                   started + dt.timedelta(minutes=step), "NOPE", "failed", "no such symbol")
    suspended = db.unresolvable_tickers(conn)
    assert "NOPE" in suspended, suspended
    # The moment it was suspended is the moment of the failure that crossed the
    # threshold — the sixth, not the first. "Failing since" and "given up on"
    # are different dates, and the second is the one worth showing.
    assert suspended["NOPE"] == started + dt.timedelta(minutes=limit - 1), suspended

    # One short of the threshold is not suspended.
    for step in range(limit - 1):
        db.log_run(conn, started + dt.timedelta(minutes=step),
                   started + dt.timedelta(minutes=step), "ALMOST", "failed", "no such symbol")
    assert "ALMOST" not in db.unresolvable_tickers(conn)

    # A symbol with a single success in its whole history is never suspended,
    # however many times it has failed since.
    db.log_run(conn, started, started, "REAL", "success", rows_fetched=10)
    for step in range(limit * 3):
        db.log_run(conn, started + dt.timedelta(minutes=step),
                   started + dt.timedelta(minutes=step), "REAL", "failed", "provider down")
    assert "REAL" not in db.unresolvable_tickers(conn), (
        "an outage must never suspend a ticker that has collected before"
    )

    # And the collector acts on it rather than merely reporting it.
    class Boom:
        name = "yahoo"
        price_history_source = "yahoo"
        requires_token = False

        def fetch_ticker_snapshot(self, ticker):
            raise AssertionError(f"{ticker} must not be requested")

    from app import collector

    results = collector.collect_watchlist(conn, ["NOPE"], provider=Boom())
    assert results["NOPE"].startswith("skipped"), results
    conn.close()
    print("suspension checks passed")


def check_history_depth_is_known_before_the_chart():
    """How much history a ticker has, without touching option_snapshots.

    A self-hosted database starts empty, so the first chart is a single point
    by construction. Saying so before somebody adds the ticker is the whole
    fix; reading it from the rollup rather than the hot table is what keeps it
    affordable enough to say on a text input.
    """
    conn = db.get_connection()
    first = datetime(2026, 8, 20, 15, 0)
    for step in range(3):
        db.insert_snapshot(conn, "DEEP", first + dt.timedelta(days=step), 100.0,
                           pd.DataFrame([_chain_row("2027-01-15", 100.0, "call")]))
    depth = db.collection_depth(conn)
    assert depth["DEEP"] == first.date(), depth
    assert "NEVERCOLLECTED" not in depth
    conn.close()
    print("history-depth checks passed")


def check_being_throttled_stops_the_whole_pass():
    """Rate limiting is the one failure that must not be retried.

    Retrying a throttled source is what extends the throttling, and with_retry
    did it three times per call for every expiry of every ticker. One mistyped
    symbol was enough to burn half a dozen requests before the first valid
    ticker was reached, after which the source refused that one too — and the
    log blamed the ticker that was fine.
    """
    from app import collector, providers

    assert providers.is_rate_limited("HTTP Error 429: Too Many Requests")
    assert providers.is_rate_limited(RuntimeError("Yahoo error 999"))

    class YFRateLimitError(Exception):
        pass

    assert providers.is_rate_limited(YFRateLimitError("slow down"))
    # A strike or a row count that happens to contain 999 is not throttling.
    assert not providers.is_rate_limited("collected 999 rows")
    assert not providers.is_rate_limited(ValueError("Empty option chain"))

    calls = []

    def counted():
        calls.append(1)
        raise RuntimeError("HTTP Error 429: Too Many Requests")

    try:
        providers.with_retry(counted)
    except RuntimeError:
        pass
    assert len(calls) == 1, f"a throttled call must not be retried, made {len(calls)}"

    conn = db.get_connection()
    db.set_setting(conn, db.COOLDOWN_UNTIL_KEY, "")

    class Throttled:
        name = "yahoo"
        price_history_source = "yahoo"
        requires_token = False

        def fetch_ticker_snapshot(self, ticker):
            raise RuntimeError("HTTP Error 429: Too Many Requests")

    results = collector.collect_watchlist(conn, ["ONE", "TWO", "THREE"], provider=Throttled())
    assert results["ONE"].startswith("failed"), results
    assert "limiting requests" in results["ONE"], results["ONE"]
    # The rest of the watchlist is not attempted at all — and is not blamed.
    for ticker in ("TWO", "THREE"):
        assert results[ticker].startswith("skipped"), results[ticker]
    assert db.provider_cooldown_until(conn) is not None

    # And while the cooldown holds, nothing goes near the source.
    class Boom:
        name = "yahoo"
        price_history_source = "yahoo"
        requires_token = False

        def fetch_ticker_snapshot(self, ticker):
            raise AssertionError("the source must not be touched during a cooldown")

    during = collector.collect_watchlist(conn, ["ONE"], provider=Boom())
    assert during["ONE"].startswith("skipped"), during

    db.set_setting(conn, db.COOLDOWN_UNTIL_KEY, "")
    conn.commit()
    assert db.provider_cooldown_until(conn) is None
    conn.close()
    print("rate-limit checks passed")


def check_suggestions_name_a_way_forward():
    """A refusal that only says no leaves the person where they were.

    FOUR KINDS OF WRONG, ONE ANSWER. `propose` is the single entry point, and
    the order it asks in is the order the reasons rule each other out: what the
    source refuses (a fact about us), what has no US-listed options at all (a
    fact about the instrument), a non-US listing of something we do have (a fact
    about form), and only then a near miss (a guess). Before it, three
    mechanisms answered in three voices and left holes between them — SAP.DE,
    BTCUSDT and 9988.HK got nothing at all while the help text under the box
    named ADRs as the answer.
    """
    from app import providers, suggestions

    refused = providers.get_provider().unsupported_symbols

    def propose(typed, known=(), catalogue=()):
        return suggestions.propose(
            typed, list(known),
            in_catalogue=set(catalogue).__contains__ if catalogue else None,
            unsupported=refused, provider="yahoo",
        )

    # 1. The source's own refusal, and it is the ONLY one that blocks: the rest
    # is a reading of what somebody meant, and being wrong about that must cost
    # them a sentence rather than the ability to try.
    spxw = propose("SPXW")
    assert spxw.reason == "source" and spxw.substitute == "SPX", spxw
    assert spxw.blocking, "only the source's refusal takes the button away"
    assert not propose("BTCUSD").blocking
    # SPX itself is collected now, and nothing stands between it and the button.
    spx = propose("SPX")
    assert spx is None or not spx.blocking, spx

    # 2. No US-listed options at all — and the pair as three terminals write it.
    # One form is stored and the spelling is folded before the lookup, so the
    # next spelling somebody pastes is not a new gap.
    for spelling in ("BTCUSD", "BTCUSDT", "BTC-USD", "BTC/USD"):
        answer = propose(spelling)
        assert answer.reason == "instrument" and answer.substitute == "IBIT", (spelling, answer)
        # Quoted back as it was typed: correcting somebody's spelling while
        # answering their question is two conversations at once.
        assert spelling in answer.message, answer.message
    assert propose("EURUSD").substitute is None, "no honest substitute is said, not invented"

    # 3. A non-US listing. The ordinary case needs no map — strip the suffix and
    # ask the directory — and the exceptions are there because stripping gets
    # them wrong: SAN.PA stripped is Banco Santander, and SAN.PA is Sanofi.
    sap = propose("SAP.DE", catalogue=["SAP"])
    assert sap.reason == "foreign" and sap.substitute == "SAP", sap
    assert propose("9988.HK", catalogue=["BABA"]).substitute == "BABA"
    assert propose("SAN.PA", catalogue=["SAN", "SNY"]).substitute == "SNY", \
        "stripping the suffix here names a different company entirely"
    # A dot is not enough to call something foreign: US symbols have them too.
    assert propose("BRK.B", catalogue=["BRK.B"]) is None
    # Foreign and nothing to offer is still a better answer than silence.
    unhelpable = propose("SIE.DE", catalogue=["SAP"])
    assert unhelpable.reason == "foreign" and unhelpable.substitute is None, unhelpable

    # 4. The guess, and it comes last for that reason.
    typo = propose("APPL", known=["AAPL", "SPY"])
    assert typo.reason == "typo" and typo.substitute == "AAPL", typo
    assert propose("NVIDIA", known=["NVDA", "SPY"]).substitute == "NVDA"

    # A SYMBOL IN THE DIRECTORY IS NEVER "A TYPO". Correcting AAPX to AAPL when
    # AAPX is a real security somebody deliberately typed would be the product
    # arguing with its own data.
    assert propose("AAPX", known=["AAPL"], catalogue=["AAPX", "AAPL"]) is None
    # Nor is anything said about a symbol already being collected.
    assert propose("AAPL", known=["AAPL"]) is None
    assert propose("") is None

    # The plain helpers still answer for callers that have no catalogue.
    assert suggestions.suggest("APPL", ["AAPL", "SPY"]) == "AAPL"
    assert suggestions.suggest("BTCUSD", []) == "IBIT"
    assert suggestions.suggest("EURUSD", []) is None
    assert suggestions.suggest("ZZZZ", ["AAPL", "SPY"]) is None
    assert "AAPL" in suggestions.refusal("APPL", ["AAPL"])
    assert "US options exchanges" in suggestions.refusal("EURUSD", [])
    assert "as it trades" in suggestions.refusal("ZZZZ", [])

    # THE DROPDOWN ALIASES ONLY POINT AT REAL SYMBOLS. Each is a row the browser
    # matches literally, so every spelling needs its own entry — and a row
    # offering something the directory does not hold would be the box promising
    # what the Add button then refuses.
    aliases = suggestions.dropdown_aliases()
    assert aliases["BTCUSDT"] == "IBIT" and aliases["BTC/USD"] == "IBIT", aliases
    assert aliases["9988.HK"] == "BABA"
    assert "EURUSD" not in aliases, "an alias with nothing to point at is not a row"
    print("suggestion checks passed (one entry point, four kinds of wrong)")

def check_rollup_fixture_does_not_depend_on_the_weekday():
    """The rollup fixture means the same thing on every day of the year.

    A CLASS OF DEFECT RATHER THAN AN INCIDENT. Three checks in this repository
    built their data from "today" or "yesterday" while the code under them
    counted New York trading days, and each one failed on a specific weekday
    inside code that was correct. The last of them was live: `main` was red
    from Sunday 23.08 because the stored volume baseline saw four days of
    history and the reference saw three — 115 against 20 — and it went green on
    Monday by itself, which is the worst way for a check to be fixed.

    So the fixture builder is checked directly, over a year and a week of
    anchors: that covers every weekday, both daylight-saving changes and a leap
    of the year boundary, and it costs a millisecond.

    THE INVARIANT IS THE ONE `db.rebuild_volume_stats` READS: the newest day of
    the fixture is the anchor itself, and every completed day is strictly
    before it. That is what makes "exclude today" and "exclude the last day of
    the fixture" the same sentence no matter when the suite runs.
    """
    for offset in range(371):
        anchor = dt.date(2026, 1, 1) + dt.timedelta(days=offset)
        days = testdb.rollup_fixture_days(closed=3, today=anchor)
        assert len(days) == 4, (anchor, days)
        assert days[-1] == anchor, (anchor, days)
        completed = days[:-1]
        assert completed == sorted(completed), (anchor, days)
        assert len(set(completed)) == 3, (anchor, days)
        assert all(day < anchor for day in completed), (anchor, days)
        assert all(day.isoweekday() <= 5 for day in completed), (anchor, days)

    # The anchor defaults to the same clock the rule under check reads. Not
    # `market_calendar.last_completed_trading_day()`, and not "yesterday":
    # `db.rebuild_volume_stats` cuts on `dt.date.today()`, so anything else
    # here is a second definition of today waiting to disagree with the first.
    assert testdb.rollup_fixture_days()[-1] == dt.date.today()
    print("rollup fixture checks passed (371 anchors, every weekday)")


def check_the_collector_knows_about_holidays():
    """Thanksgiving is not a trading day, and the calendar is what says so.

    WHY THIS IS NOT A SMALL THING HERE. The clock path used to carry the gap in
    writing — "on Thanksgiving it says open" — and the reason it was acceptable
    was that a provider with a status endpoint answered first and never reached
    it. This product ships one source, Yahoo, and Yahoo has no such endpoint:
    the path with the gap in it was the only path. The cost of a wrong answer
    is a full collection pass against a source that limits requests, plus one
    more "trading day" in the history that OI Delta and the Unusual Activity
    baseline stand on.

    HALF-DAYS ARE THE HALF A HAND-WRITTEN LIST WOULD HAVE GOT WRONG. The day
    after Thanksgiving is a session, and it closes at 13:00 New York.

    THE LAST BLOCK IS THE ROLLBACK. With the package hidden, the same call
    returns "open" for the same instant — so this check is verifying the
    calendar rather than the calendar's absence, and the documented degradation
    is exercised rather than asserted about.
    """
    from app import market_calendar as mc

    # 2026: Thanksgiving falls on 26 November, the half-day on the 27th.
    # 15:00 UTC is 10:00 in New York, inside any regular session.
    assert mc.state_from_clock(dt.datetime(2026, 11, 26, 15, 0)) == mc.CLOSED
    assert mc.state_from_clock(dt.datetime(2026, 11, 18, 15, 0)) == mc.OPEN
    # The half-day: open at 12:00 New York, shut at 13:30.
    assert mc.state_from_clock(dt.datetime(2026, 11, 27, 17, 0)) == mc.OPEN
    assert mc.state_from_clock(dt.datetime(2026, 11, 27, 18, 30)) == mc.CLOSED

    # What the reader is shown, on the evening before a holiday: the next open
    # is Friday morning, not Thursday morning. Seventeen hours against forty.
    hours = mc.seconds_until_open(dt.datetime(2026, 11, 25, 22, 0)) / 3600
    assert 40 < hours < 42, hours
    assert "1d" in mc.time_to_open_phrase(dt.datetime(2026, 11, 25, 22, 0))

    calendar, package = mc._XNYS, mc._xcals
    try:
        mc._XNYS, mc._xcals = None, None
        assert mc.state_from_clock(dt.datetime(2026, 11, 26, 15, 0)) == mc.OPEN, \
            "without the package this must degrade to weekends and hours, not fail"
        assert mc.seconds_until_open(dt.datetime(2026, 11, 25, 22, 0)) / 3600 < 20
    finally:
        mc._XNYS, mc._xcals = calendar, package
    print("market-calendar checks passed (holidays, half-days, and the fallback)")


def check_symbols_the_source_will_not_serve_are_explained():
    """Index options are collected under the index's own symbol; what is still
    refused is refused with something true to say.

    THE INDEX HALF. Yahoo serves SPX, XSP, NDX, RUT and DJX chains under the
    caret (`^SPX`), and serves NONE under the publisher's quote (`^GSPC`,
    `^DJI`: zero expiries, measured on yfinance 1.7.0) — which is how this
    product once concluded there were no index options at all, and refused
    them. One translation, used by every lookup — the chain, the spot, the
    price history and the has-options check — so that the spot a chain is
    valued against comes from the same instrument, and so that a lookup added
    later cannot forget it. DJX in particular must not go to `^DJI`: that is
    the Dow itself, a hundred times DJX's level.

    THE REFUSED HALF. VIX, whose options are priced off futures this source
    does not serve, and the series roots SPXW and NDXP, which are collected
    inside SPX and NDX — the message for a series root says so instead of
    claiming the source will not serve it. Checked through the collector too,
    which is where a refusal has a consequence: every cycle would otherwise
    spend a request per refused symbol against a source that limits requests.
    """
    from app import collector, providers, suggestions
    from app.providers import yahoo as yahoo_provider

    provider = providers.get_provider()
    refused = provider.unsupported_symbols
    for index in ("SPX", "XSP", "NDX", "RUT", "DJX"):
        assert index not in refused, f"{index} is collected now and must not be refused"
    assert refused == {"SPXW": "SPX", "NDXP": "NDX", "VIX": None, "VIXW": None}, refused

    expected = {"SPX": "^SPX", "XSP": "^XSP", "NDX": "^NDX", "RUT": "^RUT", "DJX": "^DJX"}
    for ticker, caret in expected.items():
        assert yahoo_provider._yahoo_symbol(ticker) == caret, ticker
    assert yahoo_provider._yahoo_symbol("spx") == "^SPX", "the caller's case is not its problem"
    assert yahoo_provider._yahoo_symbol("AAPL") == "AAPL", "anything else is passed through"
    assert "^GSPC" not in yahoo_provider.INDEX_SYMBOLS.values()
    assert "^DJI" not in yahoo_provider.INDEX_SYMBOLS.values()

    # Every lookup goes through the translation: the source module's own
    # yf.Ticker is replaced and asked which symbol it was built with.
    asked = []

    class FakeTicker:
        def __init__(self, symbol):
            asked.append(symbol)
            self.ticker = symbol
            self.fast_info = {"lastPrice": 7800.0}
            self.options = ()

        def history(self, period):
            return pd.DataFrame({"Close": [1.0, 2.0]})

    real_ticker = yahoo_provider.yf.Ticker
    yahoo_provider.yf.Ticker = FakeTicker
    try:
        source = yahoo_provider.YahooProvider()
        spot, chain = source.fetch_ticker_snapshot("SPX")
        assert spot == 7800.0 and chain.empty
        assert source.fetch_underlying_price("DJX") == 7800.0
        assert list(source.fetch_price_history("NDX")["close"]) == [1.0, 2.0]
        assert source.underlying_has_options("RUT") is False
    finally:
        yahoo_provider.yf.Ticker = real_ticker
    assert asked == ["^SPX", "^DJX", "^NDX", "^RUT"], asked

    series = suggestions.source_refusal("SPXW", refused["SPXW"], provider.name)
    assert "series of SPX options" in series and "**SPX**" in series, series
    assert "does not serve" not in series, series
    vix = suggestions.source_refusal("VIX", None, provider.name)
    assert "real symbol with listed options" in vix and "no honest substitute" in vix, vix
    assert "priced off VIX futures" in vix, vix
    assert "no options" not in vix and "does not serve its option chain" not in vix, vix

    # A provider written before this attribute existed refuses nothing, rather
    # than crashing every caller that asks.
    class OldProvider:
        name = "old"
    assert getattr(OldProvider(), "unsupported_symbols", {}) == {}

    # The collector skips them without a request and without a run-log entry.
    # THE FAKE PROVIDER RAISES: if the filter ever stops working, this check
    # fails with the request that should never have been made, rather than
    # quietly passing on a mocked success.
    class RefusingProvider:
        name = "refusing"
        unsupported_symbols = {"VIX": None, "SPXW": "SPX"}

        def fetch_ticker_snapshot(self, ticker):
            raise AssertionError(f"asked the source for {ticker}, which it refuses")

    conn = db.get_connection()
    try:
        before = len(db.get_recent_runs(conn, limit=200))
        outcome = collector.collect_watchlist(conn, ["VIX", "SPXW"], provider=RefusingProvider())
        assert outcome["VIX"].startswith("skipped: "), outcome
        assert outcome["SPXW"].startswith("skipped: ") and "SPX" in outcome["SPXW"], outcome
        assert len(db.get_recent_runs(conn, limit=200)) == before, \
            "a decision not to attempt is not an attempt, and does not belong in the log"
    finally:
        conn.close()
    print("index-symbol checks passed (one translation for every lookup, refusals that say something true)")


def check_the_batched_gex_path_returns_the_old_numbers():
    """One matrix per render, and the numbers are the ones from three passes.

    THE DEFECT THIS CLOSES. The heatmap drew a matrix, then asked for the gamma
    flip, then asked for per-expiry net GEX — and the last two each rebuilt the
    matrix internally. Three evaluations of the same greeks for one screen, on
    a screen whose two sliders rerun the whole script on every nudge. Measured
    on the sibling product, whose matrix is this same function: 854.6 ms to
    66.7 ms on a 13,160-contract chain.

    WHICH MAKES THIS CHECK THE POINT OF THE WHOLE CHANGE. A faster path that
    answers differently is not an optimisation, it is a silent change to the
    numbers people read. So the two paths are held against each other here, to
    a floating-point tolerance for the per-expiry sums, where the difference is
    summation ORDER — down the strikes rather than over the raw rows — and
    nothing else. (The flip is no longer read off the matrix at all: it is GEX
    re-priced at hypothetical prices — see `check_gamma_flip_is_repriced`.)

    `expiry_rollup` is checked against the same reference in the same breath.
    Nothing in this product calls it yet; it is part of the shared core, so it
    is here, and an untested function in a file two products read from is worse
    than an unused one.
    """
    moment = pd.Timestamp("2026-08-10 20:00")
    expiries = ["2026-09-18", "2026-10-16"]
    rows = []
    for expiry in expiries:
        for strike in (90.0, 95.0, 100.0, 105.0, 110.0):
            for option_type in ("call", "put"):
                rows.append({
                    "collected_at": moment,
                    "expiry": pd.Timestamp(expiry),
                    "strike": strike,
                    "option_type": option_type,
                    "underlying_price": 100.0,
                    "last_price": 2.0,
                    "bid": 1.9,
                    "ask": 2.1,
                    "volume": 100,
                    "open_interest": int(400 - abs(strike - 100) * 20),
                    "implied_volatility": 0.25,
                    "in_the_money": False,
                    "delta": None, "gamma": None, "theta": None, "vega": None,
                })
    chain = pd.DataFrame(rows)

    matrix = metrics.gex_matrix(chain, as_of=moment, expiries=[pd.Timestamp(e) for e in expiries])
    assert not matrix.empty and len(matrix.columns) == 2, matrix

    # Per-expiry net GEX, read off the matrix against the path that priced the
    # chain again. Relative, because the two sum in different orders.
    read_off = metrics.net_gex_from_matrix(matrix, expiries=[pd.Timestamp(e) for e in expiries])
    priced_again = metrics.net_gex_by_expiry(
        chain, as_of=moment, expiries=[pd.Timestamp(e) for e in expiries]
    )
    assert list(read_off["expiry"]) == list(priced_again["expiry"]), (read_off, priced_again)
    assert np.allclose(
        read_off["net_gex"].to_numpy(dtype=float),
        priced_again["net_gex"].to_numpy(dtype=float),
        rtol=1e-6,
    ), (read_off.to_dict(), priced_again.to_dict())
    # An expiry asked for and absent from the matrix comes back as 0.0, which is
    # what the sidebar has always shown for it — not as a missing row.
    padded = metrics.net_gex_from_matrix(matrix, expiries=[*matrix.columns, pd.Timestamp("2027-01-15")])
    assert float(padded.iloc[-1]["net_gex"]) == 0.0, padded.to_dict()
    assert metrics.net_gex_from_matrix(pd.DataFrame(), expiries=["x"]).iloc[0]["net_gex"] == 0.0

    # Both numbers of the rollup, on one row per (moment, expiry).
    rollup = metrics.expiry_rollup(chain)
    assert list(rollup.columns) == ["collected_at", "expiry", "max_pain", "net_gex"], rollup.columns
    assert len(rollup) == 2, rollup.to_dict()
    assert np.allclose(
        rollup.sort_values("expiry")["net_gex"].to_numpy(dtype=float),
        priced_again.sort_values("expiry")["net_gex"].to_numpy(dtype=float),
        rtol=1e-6,
    ), rollup.to_dict()
    assert metrics.expiry_rollup(pd.DataFrame()).empty
    print("batched GEX checks passed (one matrix, the same numbers)")


def _flip_on_curve(curve: dict[float, float], spot: float) -> float | None:
    """The flip rules applied to a re-priced curve given as {price: total GEX}.

    The rules (strict sign, significant sides, nearest the spot, within reach)
    used to walk the cumulative per-strike profile; they now walk the curve of
    total GEX re-priced at each grid price (`metrics_core._nearest_crossing`).
    The shapes below were written as cumulative profiles and are the same
    arrays now, so each case keeps the answer it had: only what the array
    means changed, not the walk over it.
    """
    from app import metrics_core as core

    prices = np.array(sorted(curve), dtype=float)
    return core._nearest_crossing(prices, np.array([curve[price] for price in prices], dtype=float), spot)


def check_the_flip_is_the_crossing_by_the_money():
    """The flip must be the zero crossing nearest the underlying price.

    The curve is walked over its WHOLE range, and that range reaches far from
    the traded part of the chain, where the total is still hovering around
    nothing. Taking the first crossing therefore reported the deepest one:
    AAPL on prod showed 137.24 against an underlying of 319.70 while the
    visible matrix changed sign between 305 and 307.5. Measured on the local
    base afterwards, 161 of 200 snapshots had more than one crossing.

    The curve below is built to tell the three candidate rules apart rather
    than merely to have a flip: it crosses zero three times, once far below the
    money on values of ±1 (the deep-tail wobble), once just under it, and once
    far above. "First" answers 135.0, "last" answers 608.57, and only "nearest
    to the spot" answers 304.0. Own data throughout — arrays this test builds
    itself, no chain, no database, no reliance on any other check having run.
    """
    spot = 320.0

    three = {130.0: 1.0, 140.0: -1.0, 300.0: -8000.0,
             310.0: 12000.0, 600.0: 3000.0, 610.0: -500.0}
    got = _flip_on_curve(three, spot)
    assert got is not None and abs(got - 304.0) < 1e-9, (
        f"the flip against a spot of {spot} came back {got}, not the crossing at "
        f"304.0 next to the money. 135.0 means the lowest crossing is still being "
        f"taken (the AAPL 137.24 defect); 608.57 means the highest one is"
    )

    # A PRICE CARRYING NOTHING IS NOT A CROSSING. `np.sign` maps an exact zero
    # to 0, so a 0 → -1 step reads as a change of sign and the curve was
    # reported as crossing zero at the point where it merely left it. This is
    # SPX, which reported 2,800 against a spot of 7,711.76 — and
    # nearest-to-the-money does not fix it on its own, because that artefact
    # was the only candidate in the whole curve.
    below_the_chain = {50.0: 0.0, 60.0: 0.0, 300.0: -8000.0, 310.0: 12000.0}
    got = _flip_on_curve(below_the_chain, spot)
    assert got is not None and abs(got - 304.0) < 1e-9, (
        f"a run of prices with no exposure at all produced {got} instead of 304.0 — "
        f"60.0 means leaving zero is still counted as crossing it"
    )

    # Same artefact with nothing real after it: the curve never changes sign,
    # and saying so is the honest answer.
    never_crosses = {50.0: 0.0, 60.0: 0.0, 300.0: -8000.0, 310.0: -12000.0}
    assert _flip_on_curve(never_crosses, spot) is None, (
        "a curve that only ever leaves zero and stays negative has no flip level, "
        f"but one was reported: {_flip_on_curve(never_crosses, spot)}"
    )

    # A curve that passes exactly THROUGH zero on its way over still crosses:
    # the two strictly signed values on either side of the flat part bracket it.
    through_zero = {300.0: -8000.0, 305.0: 0.0, 310.0: 12000.0}
    got = _flip_on_curve(through_zero, spot)
    assert got is not None and abs(got - 304.0) < 1e-9, (
        f"a curve touching 0.0 between two opposite signs lost its crossing: {got}"
    )

    # Without a reference price there is no "nearest", and every distance would
    # be NaN — which compares false and quietly leaves the lowest crossing. The
    # guard lives in the chain-side entry, which reads the spot off the
    # snapshot: a NaN or zero underlying price is no flip, not the first one.
    chain = _ordinary_chain(1.6, 0.6, 0.5, 1.0)
    pricing = metrics.PricingInputs()
    assert metrics.gamma_flip_price(chain, pricing=pricing) is not None, "the fixture must have a flip"
    for broken in (float("nan"), 0.0, None):
        assert metrics.gamma_flip_price(chain.assign(underlying_price=broken), pricing=pricing) is None, broken

    print("Gamma flip picks the crossing by the money (3 crossings, deep wobble ignored)")


def check_a_grazing_crossing_is_not_a_flip():
    """A crossing counts only between values of significant size.

    Found on SPY with the spot at 766: the flip came back 348.81. Far below
    the money the profile wandered between +$0.4K and +$5K, then fell to
    -$1.5B and stayed negative all the way up — no regime change anywhere near
    the price. With no real crossing to prefer, "nearest to the spot" kept the
    only one there was: a curve grazing zero 418 points below the money. A
    crossing counts only when the nearest values on either side larger than
    GAMMA_FLIP_MIN_SHARE of the curve's peak have opposite signs. Own data.
    """
    from app import metrics_core as core

    spot = 766.0
    share = core.GAMMA_FLIP_MIN_SHARE

    # The SPY shape: a positive wobble of a few thousand dollars, then -$1.5B.
    # Moved up to 640, inside the distance rule's reach (next check), so that
    # only the size of the wobble can drop it.
    grazing = {600.0: 400.0, 620.0: 5000.0, 640.0: 3000.0, 650.0: -20000.0,
               700.0: -1.5e9, 766.0: -9e8, 800.0: -6.4e8}
    got = _flip_on_curve(grazing, spot)
    assert got is None, (
        f"a curve that only grazes zero below the money reported a flip of {got} — "
        f"about 641.3 means the +$5K wobble against a -$1.5B curve is still read as a regime change"
    )

    # The same graze at the top end. Not a flip either.
    grazing_up = {600.0: -1.5e9, 760.0: -3e8, 900.0: -2000.0, 910.0: 3000.0}
    assert _flip_on_curve(grazing_up, spot) is None

    # A real flip next to the money survives, interpolated between the two
    # prices that bracket the sign change, whatever the graze below does.
    real = {300.0: 400.0, 320.0: 5000.0, 340.0: 3000.0, 350.0: -20000.0,
            650.0: -1.5e9, 760.0: -2e8, 770.0: 3e8, 800.0: 1e8}
    got = _flip_on_curve(real, spot)
    assert got is not None and abs(got - 764.0) < 1e-9, f"the flip next to the money moved or vanished: {got}"

    # Where the graze is nearer the spot than the real crossing, the real one,
    # further away, is the answer.
    far_real = {480.0: 400.0, 490.0: 5000.0, 500.0: 3000.0, 510.0: -20000.0,
                520.0: -1.5e9, 700.0: -2e8, 710.0: 3e8}
    got = _flip_on_curve(far_real, 600.0)
    assert got is not None and abs(got - 704.0) < 1e-9, (
        f"with the spot at 600 the flip came back {got}, not the real crossing at 704.0; "
        f"about 501.3 means the graze is still preferred for being nearer"
    )

    # The boundary is the share of the peak: a wobble twice the share is a
    # crossing, half of it is not. Pins the constant's meaning, not its value.
    peak = 1.5e9
    for wobble, kept in ((peak * share * 2, True), (peak * share / 2, False)):
        edge = {300.0: wobble, 350.0: -peak, 800.0: -peak / 2}
        got = _flip_on_curve(edge, 330.0)
        assert (got is not None) == kept, (wobble / peak, got)

    print(f"Gamma flip ignores a graze of zero (share {share:g} of the curve's peak)")


def check_a_far_flip_is_no_flip():
    """A crossing further than GAMMA_FLIP_MAX_DISTANCE from the price is no flip.

    With a graze below the money no longer counting, GLD's heatmap flip jumped
    from 212 to 627 against a spot of 378 — a real crossing, 65% away, and no
    more use to the reader than the graze was. The rule drops the nearest
    crossing that passes when it lies further than a quarter of the price
    away, strictly. Own data.
    """
    from app import metrics_core as core

    reach = core.GAMMA_FLIP_MAX_DISTANCE
    spot = 400.0
    # One real crossing at exactly spot * (1 + offset): the curve is -1e9 one
    # point below that level and +1e9 one point above, so it crosses midway.
    for offset, kept in ((reach - 0.01, True), (reach, True), (reach + 0.01, False), (-(reach + 0.01), False)):
        level = spot * (1 + offset)
        got = _flip_on_curve({level - 1.0: -1e9, level + 1.0: 1e9}, spot)
        assert (got is not None) == kept, (
            f"a crossing {offset:+.0%} from the price came back {got}; "
            f"the reach is {reach:.0%} and only a flip within it is shown"
        )

    # The rule looks at the nearest crossing that passes, so a far one behind a
    # near one changes nothing.
    got = _flip_on_curve({380.0: -1e9, 382.0: 1e9, 640.0: 1e9, 642.0: -1e9}, spot)
    assert got is not None and abs(got - 381.0) < 1e-9, got

    print(f"Gamma flip further than {reach:.0%} from the price is not shown")


_FLIP_MOMENT = dt.datetime(2026, 8, 20, 15, 0)


def _flip_chain(rows, spot=100.0, moment=_FLIP_MOMENT):
    """A single-moment chain from (expiry, option_type, strike, open_interest,
    implied_volatility) tuples. The moment and the expiries are literals in
    the past together, so the time left is fixed by the pair and does not
    depend on the day the tests run."""
    frame = pd.DataFrame(rows, columns=["expiry", "option_type", "strike", "open_interest", "implied_volatility"])
    return frame.assign(expiry=pd.to_datetime(frame["expiry"]), strike=frame["strike"].astype(float),
                        open_interest=frame["open_interest"].astype(float), underlying_price=spot,
                        collected_at=moment, volume=0.0)


def _ordinary_chain(put_below, put_above, call_below, call_above, spot=100.0):
    """The usual shape of an index chain: open interest peaked at the money,
    weighted per side and per half — the four factors decide the regime."""
    rows = []
    for expiry in ("2026-08-28", "2026-09-18"):
        for strike in np.arange(70.0, 131.0, 1.0):
            base = 1000.0 * np.exp(-((strike - spot) / 8.0) ** 2)
            below = strike < spot
            rows.append((expiry, "put", strike, base * (put_below if below else put_above), 0.2))
            rows.append((expiry, "call", strike, base * (call_below if below else call_above), 0.2))
    return _flip_chain(rows, spot)


def _cumulative_crossings(chain) -> list[float]:
    """The old flip's candidates: sign changes of the per-strike GEX profile
    summed from the bottom of the chain, at the actual spot — kept here only
    to show the defect the re-priced flip replaced."""
    matrix = metrics.gex_matrix(chain).sort_index()
    running = np.cumsum(matrix.to_numpy(dtype=float).sum(axis=1))
    strikes = matrix.index.to_numpy(dtype=float)
    return [float(strikes[i]) for i in range(1, len(running)) if np.sign(running[i - 1]) * np.sign(running[i]) < 0]


def check_gamma_flip_is_repriced():
    """The gamma flip is where total GEX, RE-PRICED at a hypothetical spot,
    changes sign.

    The defect it replaces: the flip was the zero of the cumulative per-strike
    profile at the actual spot. On an ordinary chain with net GEX below zero
    that sum cannot cross by construction, so SPY, QQQ, SPX, IWM and NVDA all
    showed "no flip" the same morning while other tools put theirs 1-3% above
    the price; with net GEX above zero it crossed above the spot while the
    accepted flip lies below. Own data throughout, answers known in advance.
    """
    from app import config
    from app import metrics_core as core

    pricing = metrics.PricingInputs()
    rate = config.RISK_FREE_RATE

    # A CLOSED-FORM ANSWER. One call at 105 and one put at 95, same open
    # interest, volatility and expiry: their re-priced GEX are equal and
    # opposite where d1 of one is minus d1 of the other, i.e. at
    # S* = sqrt(95 * 105) * exp(-(r - q + sigma^2 / 2) * T). The grid's linear
    # interpolation has to land on it.
    pair = _flip_chain([("2026-09-18", "call", 105.0, 500, 0.2), ("2026-09-18", "put", 95.0, 500, 0.2)])
    years = core.years_to_expiry(pd.Timestamp("2026-09-18"), pd.Timestamp(_FLIP_MOMENT))
    exact = np.sqrt(95.0 * 105.0) * np.exp(-(rate + 0.2 ** 2 / 2) * years)
    got = metrics.gamma_flip_price(pair, pricing=pricing)
    assert got is not None and abs(got - exact) < 1e-3, (
        f"two-contract chain: flip {got}, closed form {exact:.6f} — the re-pricing or the grid is off"
    )

    # THE CURVE IS `_contract_gex` AT EVERY PRICE. Brute force: the same
    # chain with its underlying price replaced, priced row by row through the
    # app's own GEX, against the re-priced curve. At the actual spot the
    # curve is the net GEX the screens show.
    negative = _ordinary_chain(1.6, 0.6, 0.5, 1.0)
    for price in (80.0, 97.3, 100.0, 104.0, 124.0):
        brute = float(core._contract_gex(negative.assign(underlying_price=price), pricing).sum())
        curve = core.repriced_gex_by_group(negative, np.array([price]), np.zeros(len(negative), dtype=int), 1, pricing)
        assert abs(curve[0, 0] - brute) <= 1e-9 * abs(brute), (price, curve[0, 0], brute)
    grid = metrics.gamma_flip_grid(100.0)
    assert len(grid) == 2 * round(core.GAMMA_FLIP_MAX_DISTANCE / core.GAMMA_FLIP_GRID_STEP) + 1
    assert grid[len(grid) // 2] == 100.0 and abs(grid[0] - 75.0) < 1e-9 and abs(grid[-1] - 125.0) < 1e-9

    # NET GEX BELOW ZERO: the old walk had nothing to find, the flip exists
    # and sits above the price (puts dominate here; calls take over higher up).
    net = float(metrics.gex_matrix(negative).to_numpy(dtype=float).sum())
    assert net < 0, net
    assert _cumulative_crossings(negative) == [], "the fixture must reproduce the old defect"
    flip = metrics.gamma_flip_price(negative, pricing=pricing)
    assert flip is not None and 100.0 < flip < 110.0, (
        f"a negative ordinary chain has a re-priced flip above the spot; got {flip}. "
        f"None means the cumulative walk is back"
    )

    # NET GEX ABOVE ZERO: the old walk crossed above the spot, the re-priced
    # flip lies below it — the answer changes sides of the price.
    positive = _ordinary_chain(1.0, 0.6, 0.5, 1.2)
    assert float(metrics.gex_matrix(positive).to_numpy(dtype=float).sum()) > 0
    assert all(level >= 100.0 for level in _cumulative_crossings(positive))
    flip = metrics.gamma_flip_price(positive, pricing=pricing)
    assert flip is not None and 90.0 < flip < 100.0, (
        f"a positive ordinary chain has its re-priced flip below the spot; got {flip}"
    )

    # A PLACEHOLDER VOLATILITY IS NOT A VOLATILITY. A source files deep
    # in-the-money contracts at IV 1e-5; at the spot they carry nothing, but
    # re-priced at their own strike each is a spike ~1e4 times an ordinary
    # contract. One such put with an open interest of 10 must not move the
    # flip. The strike is set so the spike's centre,
    # K * exp(-(r + sigma^2 / 2) * T), lands exactly on the grid price 99.0 —
    # between the flip and the spot, where the curve is positive, so a
    # negative spike there is two new sign changes nearer the spot; between
    # two grid prices it would vanish by luck, not by the floor.
    on_grid = grid[np.argmin(np.abs(grid - 99.0))]
    spike_strike = on_grid * np.exp((rate + 1e-5 ** 2 / 2) * years)
    spiked = pd.concat([positive, _flip_chain([("2026-09-18", "put", spike_strike, 10, 1e-5)])], ignore_index=True)
    assert metrics.gamma_flip_price(spiked, pricing=pricing) == flip, (
        f"a contract at the placeholder IV 1e-5 moved the flip {flip} → "
        f"{metrics.gamma_flip_price(spiked, pricing=pricing)}: the solver's floor is not applied"
    )

    # ONE SIGN EVERYWHERE: calls only, so the curve is positive at every price
    # and there is no flip — not a level at the edge of the range.
    calls_only = negative[negative["option_type"] == "call"]
    assert metrics.gamma_flip_price(calls_only, pricing=pricing) is None

    # Nothing to price: no rows at the moment, an expiry list that matches
    # nothing, no time left, no open interest, no grid.
    assert metrics.gamma_flip_price(negative.iloc[:0], pricing=pricing) is None
    assert metrics.gamma_flip_price(negative, pricing=pricing, expiries=[pd.Timestamp("2030-01-18")]) is None
    expired = negative.assign(collected_at=dt.datetime(2026, 9, 19, 12, 0))
    assert metrics.gamma_flip_price(expired, pricing=pricing) is None
    assert metrics.gamma_flip_price(negative.assign(open_interest=0.0), pricing=pricing) is None
    assert core.repriced_gex_by_group(negative, np.array([]), np.zeros(len(negative), dtype=int), 1).shape == (1, 0)
    print(f"Gamma flip is re-priced: closed form {exact:.4f} → {got:.4f}; negative chain flips above, positive below")


def check_gamma_flip_by_depth_is_each_prefix():
    """`gamma_flip_by_depth` returns the flip of every leading block of
    expiries in one pass; each entry must be `gamma_flip_price` over that
    block's expiries, exactly. Own data: six expiries whose regimes
    alternate, so depths differ."""
    rng = np.random.default_rng(7)
    expiries = list(pd.date_range("2026-08-21", periods=6, freq="7D"))
    rows = []
    for number, expiry in enumerate(expiries):
        tilt = 1.8 if number % 2 else 0.6
        for strike in np.arange(80.0, 120.5, 0.5):
            base = 800.0 * np.exp(-((strike - 100.0) / 7.0) ** 2) * rng.random()
            rows.append((expiry, "put", strike, base * (tilt if strike < 100 else 0.5), 0.15 + 0.1 * rng.random()))
            rows.append((expiry, "call", strike, base * (0.5 if strike < 100 else 1.0), 0.15 + 0.1 * rng.random()))
    chain = _flip_chain(rows, spot=100.3)
    pricing = metrics.PricingInputs(dividend_yield=0.013)
    batch = metrics.gamma_flip_by_depth(chain, expiries, pricing)
    assert len(batch) == len(expiries)
    for depth, flip in enumerate(batch, start=1):
        one = metrics.gamma_flip_price(chain, pricing=pricing, expiries=expiries[:depth])
        assert flip == one, (depth, flip, one)
    assert sum(flip is not None for flip in batch) >= 3, f"the fixture must have flips at most depths: {batch}"
    assert len(set(batch)) > 1, "depths must differ, or the running sum is not exercised"
    assert metrics.gamma_flip_by_depth(chain, [], pricing) == []
    assert metrics.gamma_flip_by_depth(chain.assign(underlying_price=float("nan")), expiries) == [None] * 6
    assert metrics.gamma_flip_by_depth(chain.iloc[:0], expiries[:3]) == [None] * 3
    print(f"Gamma flip by depth: {len(expiries)} depths equal gamma_flip_price on their prefix")


def check_normal_kernels_are_scipys():
    """The core evaluates the normal CDF with `scipy.special.ndtr` and the
    density with scipy's own expression instead of `scipy.stats.norm`, whose
    argument checks cost more than the kernel. Every greek and every solved
    volatility rests on these two, so they must be scipy's answers to the bit —
    across the range, NaN, ±inf and ±0 included — and of the same type for a
    scalar, an array and a Series."""
    from app import metrics_core as core

    grid = np.concatenate([np.linspace(-40.0, 40.0, 40001),
                           [np.nan, np.inf, -np.inf, 0.0, -0.0, 1e-300, -1e-300]])
    for ours, theirs in ((core._norm_cdf, norm.cdf), (core._norm_pdf, norm.pdf)):
        assert np.array_equal(ours(grid), theirs(grid), equal_nan=True), ours.__name__
        series = pd.Series(grid[::97])
        got, expected = ours(series), theirs(series)
        assert type(got) is type(expected) and np.array_equal(got, expected, equal_nan=True), ours.__name__
        for scalar in (0.3, -2.5):
            got, expected = ours(scalar), theirs(scalar)
            assert type(got) is type(expected) and got == expected, (ours.__name__, scalar, got, expected)
    print("Normal CDF and density: scipy's values and types, bit for bit")


def check_expiry_moment_cache_changes_nothing():
    """`_expiry_moment` is memoised — a chain maps every row through it, with a
    few dozen distinct expiries across ten thousand rows — and the memo must be
    invisible: the same instant for every input shape callers pass, on the
    first call and on a repeated one, and an input that raises must keep
    raising rather than being remembered.

    THE MEMO IS KEYED BY THE CALENDAR DATE, not by the caller's value. Two
    tz-aware timestamps of one instant are equal and hash alike while naming
    different dates — 23:30 in New York is 03:30 the next day in UTC — and a
    memo keyed by the value answered the second with the first one's close: a
    time to expiry a day off, depending only on which was asked first.

    A MISSING EXPIRY HAS NO MOMENT. None, NaN and NaT give NaT, so the time
    left is NaN like any other missing input. They used to place the close in
    year 1 and price the contract as expired two thousand years ago.
    """
    from app import metrics_core as core

    def compute(expiry):
        return core._close_of.__wrapped__(pd.Timestamp(expiry).date())

    for expiry in (pd.Timestamp("2026-10-02").date(), pd.Timestamp("2026-12-18"), "2027-01-15"):
        for _ in range(2):
            assert core._expiry_moment(expiry) == compute(expiry), expiry
    as_of = pd.Timestamp("2026-09-29 14:30")
    chain = pd.Series([pd.Timestamp("2026-10-02"), pd.Timestamp("2026-12-18")] * 500)
    years = core.years_to_expiry_series(chain, as_of)
    expected = [(compute(e) - as_of).total_seconds() / core._YEAR_SECONDS for e in chain]
    assert list(years) == expected
    for _ in range(2):
        try:
            core._expiry_moment("not a date")
        except ValueError:
            pass
        else:
            raise AssertionError("a bad expiry must keep raising, not be remembered")

    late_ny = pd.Timestamp("2026-10-16 23:30", tz="America/New_York")
    same_utc = pd.Timestamp("2026-10-17 03:30", tz="UTC")
    for pair in ((late_ny, same_utc), (same_utc, late_ny)):
        core._close_of.cache_clear()
        got = {str(stamp): core._expiry_moment(stamp) for stamp in pair}
        assert got == {
            str(late_ny): pd.Timestamp("2026-10-16 20:00"),
            str(same_utc): pd.Timestamp("2026-10-17 20:00"),
        }, f"one instant, two dates, each its own close: {got}"
    for missing in (None, float("nan"), pd.NaT):
        assert core._expiry_moment(missing) is pd.NaT, missing
        assert pd.isna(core.years_to_expiry(missing, as_of)), missing
    print("Expiry moment cache: same instants, bad input still raises, tz-aware and missing expiries")


def check_expiry_moments_are_the_row_map():
    """`_expiry_moments` evaluates the 16:00 New York close once per distinct
    expiry instead of once per row; the rows must get exactly what the row map
    gives — values, index, dtype — for every shape callers pass, and an
    unreadable expiry must still raise."""
    from app import metrics_core as core

    def row_map(expiry):
        return pd.to_datetime(pd.Series(expiry).map(core._expiry_moment))

    shapes = [
        pd.Series(pd.to_datetime(["2026-10-02", "2026-12-18", "2026-10-02"] * 50), index=range(10, 160)),
        pd.Series(pd.to_datetime(["2026-10-02", "2026-11-20"]).astype("datetime64[s]")),
        pd.Series(["2026-10-02", "2027-01-15", "2026-10-02"]),
        pd.Series([dt.date(2026, 10, 2), dt.date(2026, 3, 20)]),
        pd.Series([], dtype="datetime64[s]"),
        # A missing expiry has no moment (NaT), exactly as the row map says.
        pd.Series([pd.Timestamp("2026-10-02"), pd.NaT]),
    ]
    for shape in shapes:
        got, expected = core._expiry_moments(shape), row_map(shape)
        assert got.dtype == expected.dtype, (shape.dtype, got.dtype, expected.dtype)
        assert got.index.equals(expected.index)
        assert got.equals(expected), (shape.tolist()[:3], got.tolist()[:3], expected.tolist()[:3])
    try:
        core._expiry_moments(pd.Series(["2026-10-02", "not a date"]))
    except ValueError:
        pass
    else:
        raise AssertionError("an unreadable expiry must raise, as the row map does")
    print("Expiry moments per distinct expiry: same values, index and dtype as the row map")


def check_the_strike_count_actually_decides_what_is_drawn():
    """Asking for more strikes has to return more strikes.

    THE DEFECT THIS IS WRITTEN FOR SHIPPED TO PRODUCTION AND WAS REPORTED FROM
    IT. The control asked for a percentage band, the band was computed
    correctly, and then the page trimmed it to a 45-row window around the money
    — so on any symbol with more than 45 strikes inside the narrowest band the
    slider did nothing at all across its whole range. Measured on live data: SPY
    has 77 strikes within ±5% of 769.35, SPX has 154 within ±5% of 7711.76.
    Both are among the most-watched symbols there are, which is why it was
    reported as "the slider is broken" rather than as an edge case.

    So the assertion is not "the filter filters" — that always worked — but that
    the row count RESPONDS. Reintroducing the trim makes the first assertion
    fail with the production symptom: the same number at every position.

    THE MONEY IS ALWAYS IN THE MIDDLE, and that is the property the percentage
    version could not hold: n rows either side is the same request on every
    chain, while ±5% is 8 strikes on MO and 154 on SPX.
    """
    from app.viewtime import strikes_around_money

    # 600 strikes at $1 around 500, so even 100 each side stays inside the grid
    # and the counts can be required to keep rising. The index runs high to low,
    # as the heatmap draws it.
    spot = 500.0
    matrix = pd.DataFrame(
        {"2026-09-18": range(600)},
        index=[float(strike) for strike in range(799, 199, -1)],
    )

    counts = {n: len(strikes_around_money(matrix, spot, n)) for n in (5, 10, 25, 100)}
    assert counts[5] < counts[10] < counts[25] < counts[100], (
        f"the control does not change what is drawn: {counts} — this is the defect "
        "where a 45-row window silently overrode it"
    )
    # n each side means 2n+1 rows: n above, n below, and the money itself.
    assert counts == {5: 11, 10: 21, 25: 51, 100: 201}, counts
    assert counts[10] > 0 and counts[25] > 45, (
        "the fixture is too small to catch the defect it exists for"
    )

    ten = strikes_around_money(matrix, spot, 10)
    assert 500.0 in ten.index, "the money must always be drawn"
    assert list(ten.index).index(500.0) == 10, (
        f"the money is not in the middle: position {list(ten.index).index(500.0)} of {len(ten)}"
    )
    assert ten.index.max() == 510.0 and ten.index.min() == 490.0, (ten.index.max(), ten.index.min())

    # Clamped at the ends rather than backfilled from the other side: a chain
    # with three strikes above the money shows three, not ten borrowed from
    # below.
    near_top = strikes_around_money(matrix, 797.0, 10)
    assert len(near_top) == 13, len(near_top)
    assert near_top.index.max() == 799.0

    # A chain shorter than the request keeps working — the case that looked
    # perfectly fine for the whole time the defect was live, because fewer than
    # 45 strikes never met the window.
    sparse = pd.DataFrame({"2026-09-18": range(5)}, index=[110.0, 105.0, 100.0, 95.0, 90.0])
    assert len(strikes_around_money(sparse, 100.0, 10)) == 5
    assert list(strikes_around_money(sparse, 100.0, 1).index) == [105.0, 100.0, 95.0]
    assert strikes_around_money(pd.DataFrame(), 100.0, 10).empty
    print(f"Strike-count checks passed (5/10/25/100 each side -> {list(counts.values())} rows)")


def check_the_solver_stands_aside_where_it_should():
    """VIX, and a frame with no spot, keep the source's volatility — and say so.

    NOT AN EDGE CASE, A CORRECTNESS ONE. VIX options are written on VIX
    FUTURES, not on the index this product would price them against, so
    inverting a Black-Scholes price for them produces a confident number that
    means nothing. The futures curve is not something this product collects, so
    the honest answer is to have no volatility of our own for VIX rather than an
    invented one.

    THE TWO MARKER COLUMNS ARE PRESENT EITHER WAY, and that is the part worth
    pinning. A caller forced to write `if "iv_is_ours" in frame` before every
    use is a caller that will one day forget — and one did, in the sibling
    product, dying on VIX after twenty minutes of work.
    """
    chain = pd.DataFrame([{
        "collected_at": pd.Timestamp("2026-08-10 20:00"),
        "expiry": pd.Timestamp("2026-09-18"), "strike": 20.0, "option_type": "call",
        "underlying_price": 18.0, "last_price": 1.5, "bid": 1.4, "ask": 1.6,
        "volume": 50, "open_interest": 100, "implied_volatility": 0.85,
    }])

    refused = metrics.with_solved_iv(chain, metrics.DEFAULT_PRICING, ticker="VIX")
    assert not refused["iv_is_ours"].any(), refused.to_dict()
    assert float(refused.iloc[0]["implied_volatility"]) == 0.85, "the source's number stands"
    assert float(refused.iloc[0]["provider_implied_volatility"]) == 0.85

    # No spot to invert against — an imported database, or a provider that
    # serves chains without the underlying's price.
    spotless = metrics.with_solved_iv(chain.drop(columns=["underlying_price"]))
    assert not spotless["iv_is_ours"].any()
    assert "provider_implied_volatility" in spotless.columns

    # And where it does run, it runs: the same chain under its own ticker.
    solved = metrics.with_solved_iv(chain, metrics.DEFAULT_PRICING, ticker="VXX")
    assert bool(solved.iloc[0]["iv_is_ours"]), solved.to_dict()
    assert abs(float(solved.iloc[0]["implied_volatility"]) - 0.85) > 1e-6, \
        "the solved volatility is not the source's, or nothing was solved"

    # An empty frame is a ticker in its first minutes, not an error.
    assert metrics.with_solved_iv(pd.DataFrame()).empty
    print("IV solver checks passed (VIX and a missing spot keep the source's number)")


def check_placeholder_iv_is_filled():
    """In-the-money contracts filed at the source's 1e-5 get the expiry's
    out-of-the-money smile at their strike — the other side of the same strike
    where it exists (parity), interpolation where it does not.

    WHAT BREAKS SILENTLY. The placeholder gives a contract with real open
    interest a gamma of practically zero, and nothing on the screen says so:
    net GEX, the flip and the largest-GEX strike just lose the in-the-money
    side of the chain. Each answer below is known without our code: a flat
    smile returns its own sigma, parity returns the other side's number
    exactly, a linear smile returns the midpoint."""
    from app import metrics_core as core

    # --- 1. A flat smile, end to end through with_solved_iv ------------------
    moment = pd.Timestamp("2026-08-20 15:00:00")
    expiry = pd.Timestamp("2026-09-18")
    sigma = 0.20
    rows = []
    years = core.years_to_expiry(expiry, moment, ticker="FILLTEST")
    rate = core.PricingInputs().rate_for(years)
    for strike in (80.0, 85.0, 90.0, 95.0, 100.0, 105.0, 110.0, 115.0, 120.0):
        for kind in ("call", "put"):
            is_call = kind == "call"
            price = float(core._bs_price(100.0, strike, years, sigma, rate, is_call, 0.0))
            itm = (strike < 100.0) if is_call else (strike > 100.0)
            intrinsic = max(100.0 - strike, 0.0) if is_call else max(strike - 100.0, 0.0)
            rows.append({
                "ticker": "FILLTEST", "collected_at": moment, "expiry": expiry, "strike": strike,
                "option_type": kind, "underlying_price": 100.0, "open_interest": 1000,
                "bid": np.nan, "ask": np.nan,
                # In the money: a stale print below intrinsic and the placeholder.
                "last_price": intrinsic - 0.5 if itm else price,
                "implied_volatility": 1e-5 if itm else 0.33,
            })
    chain = pd.DataFrame(rows)
    solved = metrics.with_solved_iv(chain, metrics.PricingInputs(), ticker="FILLTEST")
    itm = ((solved["option_type"] == "call") & (solved["strike"] < 100)) | (
        (solved["option_type"] == "put") & (solved["strike"] > 100))
    assert list(solved["iv_is_filled"]) == list(itm), "exactly the placeholder rows are filled"
    assert not solved.loc[itm, "iv_is_ours"].any(), (
        "a filled row was not solved — counting it as ours mixes it into the model comparison"
    )
    assert (solved.loc[itm, "provider_implied_volatility"] == 1e-5).all(), "the source's number survives"
    error = (solved["implied_volatility"] - sigma).abs().max()
    assert error < 1e-6, f"a flat smile of {sigma} must come back as {sigma} everywhere, worst {error:.1e}"
    truth = chain.assign(implied_volatility=sigma)
    gex, gex_true = (core._contract_gex(f, core.PricingInputs(), "FILLTEST") for f in (solved, truth))
    worst = (gex - gex_true).abs().max() / gex_true.abs().max()
    assert worst <= 1e-5, (
        f"every contract's GEX with the placeholder filled must equal the flat-sigma chain's, worst rel {worst:.1e}"
    )
    assert gex_true[itm].abs().min() > 0, "the in-the-money rows carry real gamma in the reference"

    # --- 2. The other side, the smile between strikes, then nothing ----------
    def row(strike, kind, iv, at=moment, exp=expiry):
        return {"collected_at": at, "expiry": exp, "strike": strike, "option_type": kind,
                "underlying_price": 100.0, "implied_volatility": iv}

    later = moment + pd.Timedelta(minutes=15)
    other_expiry = pd.Timestamp("2026-10-16")
    frame = pd.DataFrame([
        row(90.0, "put", 0.30), row(95.0, "put", 0.25), row(100.0, "put", 0.20),
        row(100.0, "call", 0.20), row(105.0, "call", 0.18), row(110.0, "call", 0.16),
        row(105.0, "put", 1e-5),    # parity: the 105 call -> 0.18
        row(90.0, "call", 1e-5),    # parity: the 90 put -> 0.30
        row(107.5, "put", 1e-5),    # no 107.5 call: smile midway 105-110 -> 0.17
        row(115.0, "put", 1e-5),    # beyond the last strike: flat -> 0.16
        row(105.0, "call", 0.40, at=later),        # another moment: must not leak
        row(105.0, "put", 1e-5, exp=other_expiry),  # its expiry has no OTM volatility ...
        row(95.0, "call", 0.22, exp=other_expiry),  # ... only an in-the-money one
    ])
    # A frame glued together without a fresh index must not confuse positions.
    frame.index = [0] * len(frame)
    fill = core.placeholder_iv_fill(frame).to_numpy()
    expected = [np.nan] * 6 + [0.18, 0.30, 0.17, 0.16, np.nan, np.nan, np.nan]
    assert np.allclose(fill, expected, equal_nan=True, atol=1e-12), (
        f"the out-of-the-money smile of the same moment and expiry, else nothing; got {fill}"
    )

    # An expired row is never filled: it carries no volatility to borrow.
    expired = core.placeholder_iv_fill(frame, years=pd.Series([-1.0] * len(frame), index=frame.index))
    assert expired.isna().all()
    # Nothing to fill is the common case and must not touch anything.
    assert core.placeholder_iv_fill(frame.iloc[:6]).isna().all()
    assert core.placeholder_iv_fill(frame.iloc[:0]).empty

    # The marker exists on the path that solves nothing as well.
    vix = metrics.with_solved_iv(chain.assign(ticker="VIX"), metrics.PricingInputs(), ticker="VIX")
    assert "iv_is_filled" in vix and not vix["iv_is_filled"].any()
    print("Placeholder IV fill checks passed")


def check_expected_move_ignores_the_placeholder():
    """The at-the-money volatility behind the expected move counts only
    volatilities above the solver's floor, as `wall_reach` already does.

    One of the two contracts at the money is always slightly in the money,
    and a source files it at 1e-5; averaged in, it halved the move. Own data:
    a call at 0.15 and a put at the placeholder, then both at 0.15 and 0.25.
    """
    moment = pd.Timestamp("2026-08-20 15:00:00")
    expiry = pd.Timestamp("2026-09-18")

    def at_the_money(call_iv, put_iv):
        return pd.DataFrame([
            {"collected_at": moment, "expiry": expiry, "strike": strike, "option_type": kind,
             "underlying_price": 100.4, "implied_volatility": iv}
            for strike in (95.0, 100.0, 105.0)
            for kind, iv in (("call", call_iv), ("put", put_iv))
        ])

    got = metrics.atm_implied_volatility(at_the_money(0.15, 1e-5), expiry)
    assert got is not None and abs(got - 0.15) < 1e-12, (
        f"the 1e-5 placeholder was averaged into the at-the-money volatility — the move "
        f"comes out half as wide, got {got}"
    )
    got = metrics.atm_implied_volatility(at_the_money(0.15, 0.25), expiry)
    assert got is not None and abs(got - 0.20) < 1e-12, got
    assert metrics.atm_implied_volatility(at_the_money(1e-5, 1e-5), expiry) is None
    print("Expected move ignores the placeholder volatility")


def check_the_directory_parse_survives_the_real_header():
    """The header is what breaks this, and the failure is silent.

    Cboe's file starts `Company Name, Stock Symbol, DPM Name, Post/Station` —
    with a space after each comma, so the raw field names carry a leading
    blank. Read without stripping, the file parses cleanly into ZERO symbols:
    nothing raises, the catalogue empties, and the search box goes quiet with
    no error anywhere. That is why the parse is a separate function from the
    download, and why it is checked against the real header rather than a tidy
    one.
    """
    from app import catalogue

    payload = (
        "Company Name, Stock Symbol, DPM Name, Post/Station\n"
        "APPLE INC, AAPL, Citadel Securities, 5/1\n"
        "STATE STR SPDR S&P 500 ETF TR TR UNIT, SPY, Citadel Securities, 6/2\n"
    )
    rows = catalogue.parse_directory(payload)
    assert rows == [("AAPL", "APPLE INC"), ("SPY", "STATE STR SPDR S&P 500 ETF TR TR UNIT")], rows

    # A row the file truncates is skipped, not guessed at.
    assert catalogue.parse_directory(
        "Company Name, Stock Symbol\nAPPLE INC, AAPL\nBROKEN\n"
    ) == [("AAPL", "APPLE INC")]

    # EVERY FAILURE RAISES, because the caller's answer to a raise is "keep the
    # catalogue we already have". A parse that returned an empty list instead
    # would be indistinguishable from a market with no listed options.
    for broken, why in (
        ("", "no header at all"),
        ("Company Name, Ticker\nAPPLE INC, AAPL\n", "the symbol column renamed"),
        ("Company Name, Stock Symbol\n", "a header and nothing under it"),
    ):
        try:
            catalogue.parse_directory(broken)
        except ValueError:
            continue
        raise AssertionError(f"parsed {why!r} without complaining")
    print("directory parse checks passed (the real header, and every way it fails)")


def check_a_stopped_collection_does_not_look_healthy():
    """Four states, and the two that are easy to confuse kept apart.

    THE CASE THAT MADE THIS WORTH WRITING is the quiet one: collection stops
    and nothing on screen changes. Every chart still draws, every number still
    reads as today's, and the only clue is a timestamp in a caption on one of
    eight tabs. Suspension does not help here — it only ever fires for symbols
    that have NEVER collected, so the ticker that worked for a month and then
    stopped is precisely the one nothing was watching.

    THE REGRESSION IN THE MIDDLE BLOCK is worth naming because the sibling
    product shipped it and lost a night to it. "The market was shut for the
    whole gap" cannot be written as `traded == 0`: the last cycle before the
    bell lands wherever the interval falls, commonly minutes before it, and
    those minutes stay in the total forever. Written that way, a screen sat
    green and silent all night. It has to ask whether the market is shut NOW.

    Dates are fixed and in the past, and every instant is explicit — the states
    this is about are weekends, holidays and outages, none of which can be
    waited for, and none of which may depend on the day the suite happens to
    run.
    """
    from app import freshness

    # Friday 11 September 2026. 19:54 UTC is 15:54 New York — six minutes
    # before the close, which is where an ordinary 15-minute cycle lands.
    last = dt.datetime(2026, 9, 11, 19, 54, tzinfo=dt.timezone.utc)

    # Ten minutes later, mid-session: nothing to say at all.
    assert freshness.assess(last, 0, 15, now=last + dt.timedelta(minutes=10)) is None

    # THE REGRESSION. Two, six and fourteen hours after that collection the
    # market is shut, the gap is real, and the product must say so calmly —
    # every time, not only when the snapshot landed exactly at the bell.
    for hours in (2, 6, 14):
        answer = freshness.assess(last, 0, 15, now=last + dt.timedelta(hours=hours))
        assert answer is not None, f"{hours}h after the close said nothing"
        state, note = answer
        assert state == freshness.RESTING, f"{hours}h after the close reported {state}"
        assert "Market closed" in note

    # Sunday evening is still resting: two days later the market has not been
    # open for a single second in between.
    state, _ = freshness.assess(last, 0, 15, now=dt.datetime(2026, 9, 13, 22, 0, tzinfo=dt.timezone.utc))
    assert state == freshness.RESTING

    # Monday lunchtime with nothing collected since Friday is NOT resting: the
    # market has been open for hours and nothing arrived.
    monday = dt.datetime(2026, 9, 14, 16, 0, tzinfo=dt.timezone.utc)  # 12:00 New York
    state, note = freshness.assess(last, 0, 15, now=monday)
    assert state == freshness.STALE, state
    assert "not the market being closed" in note
    # And it counts open hours, not elapsed ones: from 15:54 Friday that is the
    # six minutes left of Friday plus 2.5 hours of Monday.
    traded = freshness.open_seconds_between(last, monday)
    assert 2.5 * 3600 < traded < 2.75 * 3600, traded

    # A holiday does not make data stale. Thanksgiving 2026 is 26 November;
    # collected the evening before, read on the holiday itself.
    before_holiday = dt.datetime(2026, 11, 25, 20, 55, tzinfo=dt.timezone.utc)
    holiday_noon = dt.datetime(2026, 11, 26, 17, 0, tzinfo=dt.timezone.utc)
    # 15:55 New York: the five minutes left of that session, and nothing at all
    # from the holiday itself.
    assert freshness.open_seconds_between(before_holiday, holiday_noon) == 5 * 60
    state, _ = freshness.assess(before_holiday, 0, 15, now=holiday_noon)
    assert state == freshness.RESTING, state

    # Refusals outrank age and are named while the data is still fresh.
    state, note = freshness.assess(last, 3, 15, now=last + dt.timedelta(minutes=10))
    assert state == freshness.FAILING, state
    assert "3" in note and "failing" in note.lower()

    # One or two failures are not a story; a symbol that has never collected
    # and is not being refused either has nothing to report yet.
    assert freshness.assess(last, 2, 15, now=last + dt.timedelta(minutes=10)) is None
    assert freshness.assess(None, 1, 15, now=monday) is None
    state, note = freshness.assess(None, 4, 15, now=monday)
    assert state == freshness.FAILING and "Nothing has been collected" in note

    # Durations are read at a glance, never more than two units.
    assert freshness.age_phrase(dt.timedelta(minutes=7)) == "7m"
    assert freshness.age_phrase(dt.timedelta(hours=3, minutes=4, seconds=59)) == "3h 4m"
    assert freshness.age_phrase(dt.timedelta(days=2, hours=4, minutes=30)) == "2d 4h"
    assert freshness.age_phrase(dt.timedelta(days=2)) == "2d"

    print("freshness checks passed (resting, stale, failing, and the bell-minute trap)")


def check_a_closed_market_is_not_a_failure():
    """The zero-open-interest refusal on a closed market is an outcome, not a
    failure — and nothing else is excused.

    Outside regular hours Yahoo serves chains with open interest zeroed on most
    contracts, and the guard rightly refuses them. The worker takes one
    snapshot on each closed day, so Saturday, Sunday and Monday before the open
    made three refusals in a row — the threshold at which every screen says
    "Collection for this symbol is failing", for every symbol, about a market
    that was shut. Classified on read, so the rows already in a run log come
    out right too: the legacy wording is in this fixture alongside the new one.
    """
    from app import collector, config, freshness

    conn = db.get_connection()
    ticker = "CLOSEDCHK"
    friday = dt.datetime(2026, 9, 11, 19, 45)  # 15:45 New York
    legacy = (
        "93% of contracts have open_interest=0 (threshold 50%) — either the data source returned "
        "a corrupted/incomplete snapshot, or the market is closed right now; not saving."
    )
    current = str(collector.ZeroOpenInterestChain(0.93, market_closed=True))

    def run(status, at, message=None, who=ticker):
        db.log_run(conn, at, at + dt.timedelta(seconds=20), who, status, message, source="yahoo")

    run("success", friday)
    run("failed", dt.datetime(2026, 9, 12, 4, 14), legacy)   # Saturday 00:14 New York
    run("failed", dt.datetime(2026, 9, 13, 4, 14), current)  # Sunday
    run("failed", dt.datetime(2026, 9, 14, 4, 14), current)  # Monday, before the open
    assert db.collection_state(conn, ticker) == (friday, 0)
    monday_morning = dt.datetime(2026, 9, 14, 12, 0, tzinfo=dt.timezone.utc)  # 08:00 New York
    verdict = freshness.assess(friday, 0, 15, now=monday_morning)
    assert verdict is not None and verdict[0] == freshness.RESTING, verdict

    # The same refusal inside the session is a failure, and so is anything
    # else on a closed day: being limited by the source on a Saturday is real.
    run("failed", dt.datetime(2026, 9, 12, 16, 0), "the data source is limiting requests")
    run("failed", dt.datetime(2026, 9, 14, 14, 0), current)  # Monday 10:00 New York
    run("failed", dt.datetime(2026, 9, 14, 14, 15), "no price for CLOSEDCHK")
    assert db.collection_state(conn, ticker) == (friday, 3)
    later = dt.datetime(2026, 9, 14, 14, 20, tzinfo=dt.timezone.utc)
    assert freshness.assess(friday, 3, 15, now=later)[0] == freshness.FAILING

    # A holiday is closed by the calendar, not by the weekday: Labor Day noon.
    assert db.is_closed_market_refusal(dt.datetime(2026, 9, 7, 16, 0), current)
    assert not db.is_closed_market_refusal(dt.datetime(2026, 9, 8, 16, 0), current)
    assert not db.is_closed_market_refusal(dt.datetime(2026, 9, 7, 16, 0), "no price for X")

    # Suspension reads the same rule: a symbol whose chain keeps arriving
    # zeroed over a long weekend exists, and is not tidied away.
    fresh = "NEWCLOSED"
    for night in range(config.UNRESOLVABLE_AFTER_FAILURES + 2):
        run("failed", dt.datetime(2026, 9, 5, 4, 14) + dt.timedelta(days=night), current, who=fresh)
    assert fresh not in db.unresolvable_tickers(conn)
    for minute in range(config.UNRESOLVABLE_AFTER_FAILURES):
        run("failed", dt.datetime(2026, 9, 15, 15, minute), "no price for NEWCLOSED", who=fresh)
    assert db.unresolvable_tickers(conn).get(fresh) == dt.datetime(
        2026, 9, 15, 15, config.UNRESOLVABLE_AFTER_FAILURES - 1
    )

    conn.execute("DELETE FROM collection_runs WHERE ticker IN (%s, %s)", (ticker, fresh))
    conn.commit()
    conn.close()
    print("closed-market checks passed (the weekend is quiet, a session failure still counts)")


def check_the_run_log_answers_how_collection_is_going():
    """Last success and failures SINCE it, read in one query and per source.

    TWO QUERIES WOULD LIE. Counting failures separately counts the ones that
    happened before the success, so a symbol that recovered an hour ago would
    be reported as failing until the log was trimmed — which it never is.

    PER SOURCE, because the screen is per source. A ticker one provider serves
    and another refuses is healthy on the screen drawing the provider that
    serves it, and the reader cannot act on a warning about the other one.
    """
    conn = db.get_connection()
    ticker = "FRESHCHK"
    # Naive UTC, which is what the collector writes and what the column holds —
    # asserting on aware values here would be testing a convention this product
    # does not use.
    base = dt.datetime(2026, 9, 11, 14, 0)

    # Nothing logged at all: no success, no failures.
    assert db.collection_state(conn, ticker) == (None, 0)

    def run(status, minutes, source="yahoo"):
        at = base + dt.timedelta(minutes=minutes)
        db.log_run(conn, at, at + dt.timedelta(seconds=30), ticker, status, source=source)

    run("failed", 0)
    run("failed", 15)
    run("success", 30)
    run("failed", 45)
    run("failed", 60)

    last, failures = db.collection_state(conn, ticker)
    assert last == base + dt.timedelta(minutes=30), last
    assert failures == 2, failures  # the two before the success do not count

    # A second source with its own story does not leak into the first.
    run("success", 75, source="other")
    last_yahoo, failures_yahoo = db.collection_state(conn, ticker, source="yahoo")
    assert last_yahoo == base + dt.timedelta(minutes=30)
    assert failures_yahoo == 2
    last_other, failures_other = db.collection_state(conn, ticker, source="other")
    assert last_other == base + dt.timedelta(minutes=75)
    assert failures_other == 0

    conn.execute("DELETE FROM collection_runs WHERE ticker = %s", (ticker,))
    conn.commit()
    conn.close()
    print("collection-state checks passed (one query, failures since the last success, per source)")


def check_realized_volatility_is_stored_once_a_day_and_read_back():
    """The underlying's own volatility is a row, not a download on a page load.

    WHAT THIS IS GUARDING. The figures beside a contract's implied volatility
    come from six months of daily closes, and they used to be fetched from the
    source while the Contract tab was being drawn — behind a thirty-minute
    cache, which is not a fix but a way of choosing who waits. Now the
    collection pass stores them and the screen reads them, so the assertions
    that matter are: one request per ticker per day and not one more, the read
    gives back exactly what was written, and a source that fails costs a
    caption rather than the collection somebody asked for.

    The fetch is injected, so none of this touches the network.
    """
    from app import collector

    conn = db.get_connection()
    ticker = "RVCHECK"
    day = dt.date(2026, 9, 18)
    calls = []

    def fake_fetch(symbol, *args, **kwargs):
        calls.append(symbol)
        # 120 closes that actually move, so all three windows have enough data.
        rng = np.random.default_rng(7)
        steps = rng.normal(0, 0.01, 120)
        return pd.DataFrame({"close": 100 * np.exp(np.cumsum(steps))})

    written = collector.refresh_realized_volatility(conn, [ticker], today=day, fetch=fake_fetch)
    assert written == 3, written               # one row per window
    assert calls == [ticker], calls

    # The second pass of the same day asks the source for nothing at all. This
    # is the whole guard: at a fifteen-minute interval it is the difference
    # between one request and ninety-six identical ones.
    again = collector.refresh_realized_volatility(conn, [ticker], today=day, fetch=fake_fetch)
    assert again == 0, again
    assert calls == [ticker], calls

    as_of, values, source = db.get_realized_volatility(conn, ticker)
    assert as_of == day, as_of
    assert sorted(values) == [10, 20, 30], values
    assert all(0 < v < 2 for v in values.values()), values   # annualised fractions
    assert source

    # A later day supersedes it, and the older row stays on the record.
    collector.refresh_realized_volatility(
        conn, [ticker], today=day + dt.timedelta(days=1), fetch=fake_fetch
    )
    as_of, _, _ = db.get_realized_volatility(conn, ticker)
    assert as_of == day + dt.timedelta(days=1), as_of
    kept = conn.execute(
        "SELECT count(DISTINCT as_of_date) FROM realized_volatility WHERE ticker = %s",
        (ticker,),
    ).fetchone()[0]
    assert kept == 2, kept

    # A source that raises costs a caption, not the pass: nothing is written
    # for the new ticker and nothing propagates out.
    def angry_fetch(symbol, *args, **kwargs):
        raise OSError("the price source is unreachable")

    assert collector.refresh_realized_volatility(
        conn, ["RVANGRY"], today=day, fetch=angry_fetch
    ) == 0
    assert db.get_realized_volatility(conn, "RVANGRY") is None

    # And a symbol whose history is too short to fill any window stores nothing
    # rather than a confident zero.
    assert collector.refresh_realized_volatility(
        conn, ["RVSHORT"], today=day,
        fetch=lambda symbol, *a, **k: pd.DataFrame({"close": [100.0, 101.0, 100.5]}),
    ) == 0
    assert db.get_realized_volatility(conn, "RVSHORT") is None

    conn.execute("DELETE FROM realized_volatility WHERE ticker IN ('RVCHECK','RVANGRY','RVSHORT')")
    conn.commit()
    conn.close()
    print("realized-volatility checks passed (one fetch a day, read back, failures are captions)")


def _future_friday(days_ahead: int = 21) -> dt.date:
    """A Friday at least `days_ahead` away, computed rather than written down.

    A literal expiry in a fixture is a date that arrives: it passes, the
    contract it describes becomes worthless, and checks that were green for
    months turn red on a Tuesday evening with no code having changed. The
    fixture asks for "a normal monthly expiry from here", which is what it
    actually means.
    """
    day = dt.date.today() + dt.timedelta(days=days_ahead)
    return day + dt.timedelta(days=(4 - day.weekday()) % 7)


def _day_chain(moment: dt.datetime, spot: float, expiry: dt.date, oi_scale: float = 1.0):
    """A small but honest chain: five strikes, calls and puts, priced so the
    solver has something to solve and the GEX profile has a shape."""
    rows = []
    for strike in (spot - 10, spot - 5, spot, spot + 5, spot + 10):
        for option_type in ("call", "put"):
            intrinsic = max(0.0, (spot - strike) if option_type == "call" else (strike - spot))
            rows.append({
                "collected_at": moment,
                "expiry": pd.Timestamp(expiry),
                "strike": float(strike),
                "option_type": option_type,
                "underlying_price": spot,
                "last_price": intrinsic + 2.0,
                "bid": intrinsic + 1.9,
                "ask": intrinsic + 2.1,
                "volume": int(100 * oi_scale),
                "open_interest": int(1000 * oi_scale) + int(strike) % 7,
                "implied_volatility": 0.25,
                "delta": None, "gamma": None, "theta": None, "vega": None, "rho": None,
                "in_the_money": strike < spot if option_type == "call" else strike > spot,
            })
    return pd.DataFrame(rows)


def check_every_weather_state_has_its_picture():
    """Each of the five states draws its own glyph on the hosted product's
    48-unit grid, with the colours saying what the state says: a green sun
    wherever hedging still damps, a purple bolt or rain wherever it amplifies,
    and both at once only where the price sits on the flip."""
    from app import theme, weather

    states = (metrics.WEATHER_CLEAR, metrics.WEATHER_FAIR, metrics.WEATHER_UNSETTLED,
              metrics.WEATHER_RAIN, metrics.WEATHER_STORM)
    pictures = set()
    for state in states:
        reading = {
            "state": state, "net_gex": 1.0, "gamma_flip": 100.0, "underlying_price": 101.0,
            "flip_distance_pct": 1.0, "collected_at": "2026-09-09 19:42",
        }
        html = weather.panel(reading)
        assert '<svg width="48" height="48" viewBox="0 0 48 48"' in html, state
        art = weather._ART[state]
        pictures.add(art)
        sunny = state in (metrics.WEATHER_CLEAR, metrics.WEATHER_FAIR, metrics.WEATHER_UNSETTLED)
        wet = state in (metrics.WEATHER_UNSETTLED, metrics.WEATHER_RAIN, metrics.WEATHER_STORM)
        assert (theme.ACCENT in art) == sunny, state
        assert (theme.PRIMARY in art) == wet, state
        # A sun is a disc with rays, not a dot: the rays are what Unsettled lost.
        assert not sunny or art.count("<line") >= 3, state
    assert len(pictures) == len(states)

    # No flip means none within the core's reach, not none in the strike
    # range: a real crossing further away is dropped too, and the sentence
    # has to say what was actually looked at.
    from app.metrics_core import GAMMA_FLIP_MAX_DISTANCE

    flipless = {"state": metrics.WEATHER_STORM, "net_gex": -1.0, "gamma_flip": None,
                "underlying_price": 101.0, "collected_at": "2026-09-09 19:42"}
    sentence = weather.describe(flipless)["sentence"]
    assert f"no gamma flip within {GAMMA_FLIP_MAX_DISTANCE:.0%} of the price" in sentence, sentence
    assert "strike range" not in sentence, sentence

    print("weather glyph checks passed (five states, five pictures, colours by regime)")


def check_the_day_row_and_the_ladder():
    """A day row from a chain, and what two of them say happened.

    WHAT THIS IS REALLY CHECKING. The view built on this exists to answer
    "what changed since yesterday", and the ways that answer can be wrong are
    all in this function rather than in the drawing: a level compared against a
    different expiry, a first day dressed up as a screenful of events, a regime
    that moved reported in the same ink as one that did not.
    """
    from app import day_summary, weather

    expiry = _future_friday()
    monday = dt.datetime(2026, 9, 14, 19, 45)
    tuesday = dt.datetime(2026, 9, 15, 19, 45)

    before_chain = _day_chain(monday, 100.0, expiry)
    after_chain = _day_chain(tuesday, 102.0, expiry, oi_scale=1.2)
    before = day_summary.summarize(
        before_chain, metrics.DEFAULT_PRICING, metrics.gamma_weather(before_chain)
    )
    after = day_summary.summarize(
        after_chain, metrics.DEFAULT_PRICING, metrics.gamma_weather(after_chain)
    )
    assert before is not None and after is not None

    # The day is New York's date of the collection, not UTC's: 19:45 UTC is
    # 15:45 in New York, the same day — and the rule has to be the one the rest
    # of the product uses, or two views disagree about "yesterday".
    assert after["day"] == dt.date(2026, 9, 15), after["day"]
    assert after["state"] in dict(weather.WEATHER_WORDS)
    assert after["contracts"] == len(after_chain)
    assert after["expiries"] == [expiry.strftime("%Y-%m-%d")]
    assert after["gex_by_strike"], "the profile the overlay chart draws must be in the row"
    # The flow by side is stored with the day, because nothing else stores it.
    assert after["call_volume"] == after["put_volume"] == 5 * int(100 * 1.2)
    assert after["call_oi"] > before["call_oi"], "open interest grew between the two days"

    # A chain with no expiry worth reporting on has no max pain and no expected
    # move, and says so with None rather than with a confident number.
    thin = _day_chain(tuesday, 102.0, expiry).head(4)
    thin_row = day_summary.summarize(thin, metrics.DEFAULT_PRICING, metrics.gamma_weather(thin))
    if thin_row is not None:
        assert thin_row["nearest_max_pain"] is None

    rollup_before = {"iv_weighted_avg": 0.24, "call_volume": 500, "put_volume": 500,
                     "call_oi": 5000, "put_oi": 5100}
    rollup_after = {"iv_weighted_avg": 0.29, "call_volume": 600, "put_volume": 900,
                    "call_oi": 6000, "put_oi": 5100}
    ladder = day_summary.changes(before, after, rollup_before, rollup_after)
    by_key = {line["key"]: line for line in ladder}

    assert by_key["price"]["kind"] == day_summary.MOVED
    assert abs(by_key["price"]["delta"] - 2.0) < 1e-9
    assert by_key["put_oi"]["kind"] == day_summary.SAME, "unchanged open interest is not a move"
    assert by_key["iv"]["kind"] == day_summary.MOVED
    assert day_summary.format_delta(by_key["iv"]) == "+5.0 pts"
    assert day_summary.format_delta(by_key["call_oi"]) == "+20.0%"
    # A CHANGE TOO SMALL TO PRINT IS NOT A CHANGE. A ratio that moved in the
    # fourth decimal used to read "+0.00" next to two identical numbers, which
    # asks the reader to find a difference that is not there.
    invisible = day_summary._number_change("pcr_oi", "Put/Call", 0.4612, 0.4613, unit="ratio")
    assert invisible["kind"] == day_summary.MOVED
    assert day_summary.format_delta(invisible) == "unchanged"
    assert by_key["pcr_volume"]["kind"] == day_summary.MOVED

    # Every line has a kind from the closed set — the view colours by it, and
    # an unexpected value would simply not be drawn.
    assert all(line["kind"] in day_summary.KINDS for line in ladder)

    # THE FIRST DAY ON RECORD IS NOT A SCREENFUL OF EVENTS. Nothing to compare
    # means nothing is claimed, and the headline says which case this is.
    first = day_summary.changes(None, after, None, rollup_after)
    assert {line["kind"] for line in first} == {day_summary.UNKNOWN}
    assert "First day" in day_summary.headline(first)
    assert all(day_summary.format_delta(line) == "—" for line in first)

    # MAX PAIN IS COMPARED FOR ONE EXPIRY. When the nearest expiry rolls over,
    # the line names the old one instead of reporting a level that never moved.
    rolled = dict(after)
    rolled["nearest_expiry"] = expiry + dt.timedelta(days=7)
    ladder_rolled = day_summary.changes(before, rolled, rollup_before, rollup_after)
    pain = {line["key"]: line for line in ladder_rolled}["max_pain"]
    assert pain.get("note", "").startswith("nearest expiry was")
    # Given yesterday's number FOR TODAY'S expiry, it is a comparison again.
    ladder_same = day_summary.changes(
        before, rolled, rollup_before, rollup_after, previous_same_expiry_pain=99.0
    )
    pain_same = {line["key"]: line for line in ladder_same}["max_pain"]
    assert pain_same["before"] == 99.0 and pain_same["kind"] in (day_summary.MOVED, day_summary.SAME)

    # A REGIME THAT MOVED IS THE HEADLINE; A LEVEL THAT MOVED IS NOT.
    stormy = dict(after)
    stormy["state"] = metrics.WEATHER_STORM
    calm = dict(before)
    calm["state"] = metrics.WEATHER_CLEAR
    turned = day_summary.changes(calm, stormy, rollup_before, rollup_after)
    state_line = {line["key"]: line for line in turned}["state"]
    assert state_line["kind"] == day_summary.AMPLIFYING
    assert day_summary.headline(turned).startswith("Gamma weather turned")
    assert day_summary.format_delta(state_line) == "amplifying"
    # And the other way round, which is the green one.
    back = day_summary.changes(stormy, calm, rollup_before, rollup_after)
    assert {line["key"]: line for line in back}["state"]["kind"] == day_summary.DAMPING

    # Expiries are named rather than counted: "31 -> 30" says less than which
    # one expired.
    rolled_off = dict(after)
    rolled_off["expiries"] = []
    shape = {line["key"]: line for line in day_summary.changes(
        before, rolled_off, rollup_before, rollup_after)}["expiries"]
    assert shape["rolled_off"] == before["expiries"]

    # Levels move in strikes, because that is the grid they live on.
    step_row = {"gex_by_strike": [[95.0, 1.0], [100.0, 2.0], [105.0, 1.0]]}
    assert day_summary.strike_step(step_row) == 5.0
    moved_wall = day_summary._number_change(
        "call_wall", "Call wall", 100.0, 105.0, unit="strikes", step=5.0
    )
    assert day_summary.format_delta(moved_wall) == "+1 strike · +5.00"
    assert day_summary.format_value(moved_wall, "before") == "100.00"
    # Net GEX takes the unit its own size asks for.
    assert weather.format_gex(-671_670_000) == "-671.67M"
    assert weather.format_gex(2_100_000_000) == "+2.10B"

    print("day-row and ladder checks passed (the day rule, one expiry, the first day, the regime)")


def check_a_day_is_a_session_that_opened():
    """One rule for every reader of a day: a collection counts as its day only
    once that day's session had opened.

    The worker takes one snapshot on a closed day — a weekend, a holiday, and
    just after midnight on any day — and each of those used to become a day of
    its own: Changes compared Saturday with Sunday, Labor Day sat in the
    history as a trading day, and before the open OI Delta compared last
    night's chain with yesterday's and read zero everywhere. All on September
    2026's real calendar (Labor Day is Monday the 7th), stated in UTC.

    Then the rows an older build already wrote: every reader must ignore them,
    and the cleanup must remove exactly those, report the same count dry, and
    find nothing the second time.
    """
    from app import day_summary
    from app import market_calendar as mc

    friday = dt.datetime(2026, 9, 4, 19, 45)        # 15:45 New York
    saturday = dt.datetime(2026, 9, 5, 16, 0)       # weekend
    sunday = dt.datetime(2026, 9, 6, 16, 0)         # weekend
    labor_day = dt.datetime(2026, 9, 7, 4, 26)      # 00:26 New York, a holiday
    tuesday_night = dt.datetime(2026, 9, 8, 4, 14)  # 00:14 New York, before the open
    tuesday = dt.datetime(2026, 9, 8, 19, 45)
    wednesday_night = dt.datetime(2026, 9, 9, 4, 14)  # the day's only collection
    thursday = dt.datetime(2026, 9, 10, 19, 45)
    late_friday = dt.datetime(2026, 9, 12, 1, 15)   # Friday 21:15 New York: Friday's, after the close

    assert mc._exchange_calendar() is not None, "the checks run with the exchange calendar installed"
    opened = {friday, tuesday, thursday, late_friday}
    for moment in (friday, saturday, sunday, labor_day, tuesday_night, tuesday,
                   wednesday_night, thursday, late_friday):
        assert mc.session_started(moment) == (moment in opened), moment
        assert day_summary.is_session_snapshot(moment) == (moment in opened), moment
    # A half-day counts from its open, and after its 13:00 close it still counts.
    assert mc.session_started(dt.datetime(2026, 11, 27, 19, 0))
    assert not mc.session_started(dt.datetime(2026, 11, 26, 19, 0)), "Thanksgiving"
    # And "the last completed trading day" agrees: on the Tuesday after Labor
    # Day it is Friday, or the volume baseline built through Friday looks stale
    # and is rebuilt on every pass of the day.
    assert mc.last_completed_trading_day(tuesday) == dt.date(2026, 9, 4)
    assert mc.last_completed_trading_day(thursday) == dt.date(2026, 9, 9)

    # The row itself: a closed day makes none, whatever the chain looks like.
    expiry = _future_friday()
    for moment in (saturday, labor_day, tuesday_night):
        chain = _day_chain(moment, 100.0, expiry)
        assert day_summary.summarize(chain, metrics.DEFAULT_PRICING, metrics.gamma_weather(chain)) is None, moment

    conn = db.get_connection()
    ticker, source = "SESSCHK", "yahoo"

    # The per-day moment list behind OI Delta and the volume baseline.
    for moment in (friday, saturday, labor_day, tuesday_night, tuesday, wednesday_night):
        db.log_run(conn, moment, moment + dt.timedelta(seconds=20), ticker, "success",
                   rows_fetched=10, source=source)
    per_day = db.get_collection_moments(conn, ticker, days=None, per_day=True, source=source)
    assert per_day == [tuesday, friday], per_day

    # Rows an older build wrote: built for a real session, then filed the way
    # the old rule filed them.
    def stale(day, at):
        chain = _day_chain(friday, 100.0, expiry)
        row = day_summary.summarize(chain, metrics.DEFAULT_PRICING, metrics.gamma_weather(chain))
        row.update(day=day, collected_at=at)
        db.upsert_day_summary(conn, ticker, source, row, day_summary.CODE_SHA)

    stale(dt.date(2026, 9, 4), friday)
    stale(dt.date(2026, 9, 5), saturday)
    stale(dt.date(2026, 9, 6), sunday)
    stale(dt.date(2026, 9, 7), labor_day)
    stale(dt.date(2026, 9, 9), wednesday_night)
    stale(dt.date(2026, 9, 10), thursday)
    stale(dt.date(2026, 9, 12), late_friday)  # filed under the UTC date: a Saturday

    assert db.list_day_summaries(conn, ticker, source) == [dt.date(2026, 9, 10), dt.date(2026, 9, 4)]
    assert db.get_day_summary(conn, ticker, source)["day"] == dt.date(2026, 9, 10)
    assert db.get_day_summary(conn, ticker, source, dt.date(2026, 9, 5)) is None
    assert db.previous_day_summary(conn, ticker, source, dt.date(2026, 9, 10))["day"] == dt.date(2026, 9, 4)

    # Tuesday has a session collection and no row; the closed days are not offered.
    assert db.missing_day_summaries(conn, ticker, source, 100000, day_summary.CODE_SHA) == [tuesday]

    assert db.drop_non_session_day_summaries(conn, [ticker], dry_run=True) == 5
    assert conn.execute("SELECT count(*) FROM ticker_day_summary WHERE ticker = %s", (ticker,)).fetchone()[0] == 7
    assert db.drop_non_session_day_summaries(conn, [ticker]) == 5
    assert db.drop_non_session_day_summaries(conn, [ticker]) == 0, "a second run must find nothing"
    left = conn.execute(
        "SELECT day FROM ticker_day_summary WHERE ticker = %s ORDER BY day DESC", (ticker,)
    ).fetchall()
    assert [r[0] for r in left] == [dt.date(2026, 9, 10), dt.date(2026, 9, 4)], left

    conn.execute("DELETE FROM ticker_day_summary WHERE ticker = %s", (ticker,))
    conn.execute("DELETE FROM collection_runs WHERE ticker = %s", (ticker,))
    conn.commit()
    conn.close()
    print("session-day checks passed (weekend, holiday, before the open, stale rows and their cleanup)")


def check_day_summaries_are_written_and_filled_in():
    """The rows reach the database, and the gaps fill themselves in.

    THE GAP IS THE POINT. These machines are switched off overnight, and an
    upgrade brings the table in empty — a view about what changed, with days
    missing, is indistinguishable from nothing having changed. So the backfill
    is checked for what it does the second time as much as the first: nothing.
    """
    from app import day_summary

    conn = db.get_connection()
    ticker = "DAYCHK"
    source = "yahoo"
    expiry = _future_friday()
    moments = [dt.datetime(2026, 9, 14, 19, 45), dt.datetime(2026, 9, 15, 19, 45)]

    for index, moment in enumerate(moments):
        chain = _day_chain(moment, 100.0 + index, expiry, oi_scale=1 + index * 0.1)
        row = day_summary.summarize(chain, metrics.DEFAULT_PRICING, metrics.gamma_weather(chain))
        db.upsert_day_summary(conn, ticker, source, row, day_summary.CODE_SHA)

    stored = db.get_day_summary(conn, ticker, source)
    assert stored["day"] == dt.date(2026, 9, 15), stored["day"]
    assert stored["core_sha"] == day_summary.CODE_SHA
    assert isinstance(stored["expiries"], list) and stored["gex_by_strike"]

    earlier = db.previous_day_summary(conn, ticker, source, dt.date(2026, 9, 15))
    assert earlier["day"] == dt.date(2026, 9, 14)
    assert db.previous_day_summary(conn, ticker, source, dt.date(2026, 9, 14)) is None
    assert db.list_day_summaries(conn, ticker, source) == [dt.date(2026, 9, 15), dt.date(2026, 9, 14)]

    # The same day written twice keeps one row, describing the later snapshot.
    late = dt.datetime(2026, 9, 15, 20, 55)
    chain = _day_chain(late, 111.0, expiry)
    db.upsert_day_summary(
        conn, ticker, source,
        day_summary.summarize(chain, metrics.DEFAULT_PRICING, metrics.gamma_weather(chain)),
        day_summary.CODE_SHA,
    )
    assert db.list_day_summaries(conn, ticker, source) == [dt.date(2026, 9, 15), dt.date(2026, 9, 14)]
    assert db.get_day_summary(conn, ticker, source)["underlying_price"] == 111.0

    # A row built by other formulas is asked to be rebuilt, exactly as a
    # missing one is: an upgrade that changed a formula must not show its own
    # release as a market event.
    conn.execute(
        "UPDATE ticker_day_summary SET core_sha = 'older' WHERE ticker = %s AND day = %s",
        (ticker, dt.date(2026, 9, 15)),
    )
    conn.commit()

    # Now the real path: snapshots plus a run log, and the backfill reading
    # them. A day nothing was collected on simply has no row to build.
    backfill_ticker = "DAYFILL"
    # A moment inside the last full session, found with the calendar: a day
    # only counts once its session has opened, so "yesterday at this hour"
    # would be a holiday on some days and before the open at some hours.
    from app import market_calendar

    day = dt.date.today() - dt.timedelta(days=1)
    while market_calendar.session_times(day)[0] is None:
        day -= dt.timedelta(days=1)
    at = (
        dt.datetime.combine(day, dt.time(15, 0), tzinfo=market_calendar.MARKET_TZ)
        .astimezone(dt.timezone.utc).replace(tzinfo=None)
    )
    chain = _day_chain(at, 100.0, expiry)
    db.insert_snapshot(
        conn, backfill_ticker, at, 100.0,
        chain.drop(columns=["collected_at", "underlying_price"]), source=source,
    )
    db.log_run(conn, at, at + dt.timedelta(seconds=20), backfill_ticker, "success",
               rows_fetched=len(chain), source=source)

    # The rollup of that same moment: the volatility average this table does
    # hold, read by key. The flow numbers are not here, and the day row is why.
    rollup = db.get_moment_rollup(conn, backfill_ticker, source, at)
    assert rollup is not None and "iv_weighted_avg" in rollup
    assert db.get_moment_rollup(conn, backfill_ticker, source, at - dt.timedelta(days=9)) is None

    missing = db.missing_day_summaries(conn, backfill_ticker, source, 7, day_summary.CODE_SHA)
    assert missing, "a collected day with no row must be offered for building"
    counted = day_summary.backfill(conn, source, [backfill_ticker], 7, dry_run=True)
    assert counted == len(missing)
    assert db.get_day_summary(conn, backfill_ticker, source) is None, "dry run must write nothing"

    written = day_summary.backfill(conn, source, [backfill_ticker], 7)
    assert written == len(missing), written
    built = db.get_day_summary(conn, backfill_ticker, source)
    assert built is not None and built["core_sha"] == day_summary.CODE_SHA

    # Run again: everything is current, so nothing is built and nothing is read
    # beyond the one query that says so.
    assert day_summary.backfill(conn, source, [backfill_ticker], 7) == 0
    assert db.missing_day_summaries(conn, backfill_ticker, source, 7, day_summary.CODE_SHA) == []

    conn.execute("DELETE FROM ticker_day_summary WHERE ticker IN (%s, %s)", (ticker, backfill_ticker))
    conn.execute("DELETE FROM collection_runs WHERE ticker = %s", (backfill_ticker,))
    conn.execute("DELETE FROM option_snapshots WHERE ticker = %s", (backfill_ticker,))
    conn.commit()
    conn.close()
    print("day-summary storage checks passed (upsert, the previous day, backfill, and its second run)")


def check_am_settled_expiry_moment():
    """The standard monthly SPX/NDX/RUT/DJX series settle at the
    09:30 open of the expiration date, everything else at the 16:00 close.
    Known answers, by hand: 20.11.2026 is a third Friday in winter time —
    09:30 ET = 14:30 UTC, 16:00 ET = 21:00 UTC; 18.06.2026 is summer — 13:30."""
    from app import metrics_core as core

    hour = 3600 / core._YEAR_SECONDS
    opex = pd.Timestamp("2026-11-20")
    open_, close = pd.Timestamp("2026-11-20 14:30"), pd.Timestamp("2026-11-20 21:00")
    # (a) the symbol's root decides, with or without the ticker, any prefix.
    for symbol in ("SPX261120C07500000", "O:SPX261120C07500000", "NDX261120P20000000",
                   "RUT261120C02500000", "DJX261120C00450000"):
        assert core._expiry_moment(opex, contract_symbol=symbol) == open_, symbol
    for symbol in ("SPXW261120C07500000", "NDXP261120C20000000", "XSP261120C00750000",
                   "DJXW261120C00450000", "SPY261120C00600000"):
        assert core._expiry_moment(opex, contract_symbol=symbol, ticker="SPX") == close, symbol
    # A known ticker outside the list: the close, whatever the symbol says.
    assert core._expiry_moment(opex, contract_symbol="SPX261120C07500000", ticker="SPY") == close
    # (b) no symbol: the ticker and the date. ^SPX and SPX are one index.
    for ticker in ("SPX", "^SPX", "spx", "NDX", "RUT", "DJX"):
        assert core._expiry_moment(opex, ticker=ticker) == open_, ticker
    for ticker in ("SPY", "XSP", "QQQ", None, ""):
        assert core._expiry_moment(opex, ticker=ticker) == close, ticker
    assert core._expiry_moment(pd.Timestamp("2026-11-13"), ticker="SPX") == pd.Timestamp("2026-11-13 21:00")
    # An empty symbol is no symbol, and neither is a label shorter than any
    # OCC symbol (the backfill's "SPXW0"): the rule decides, row by row.
    assert core._expiry_moment(opex, contract_symbol="", ticker="SPX") == open_
    assert core._expiry_moment(opex, contract_symbol="SPXW0", ticker="SPX") == open_
    assert core._expiry_moments(pd.Series([opex]), pd.Series(["SPXW0"]), "SPX").iloc[0] == open_
    # Holidays on the third Friday move the monthly to Thursday; an ordinary
    # Thursday before a third Friday is a daily PM series.
    for day, monthly in (("2026-06-18", True), ("2026-06-19", False),   # Juneteenth, Friday
                         ("2027-06-17", True), ("2027-06-18", False),   # Juneteenth Sat → Fri 18
                         ("2025-04-17", True), ("2025-04-18", False),   # Good Friday
                         ("2026-11-19", False), ("2026-11-20", True),
                         ("2026-04-17", True), ("2026-12-18", True)):
        assert core._is_monthly_expiry(dt.date.fromisoformat(day)) is monthly, day
    assert core._expiry_moment(pd.Timestamp("2026-06-18"), ticker="SPX") == pd.Timestamp("2026-06-18 13:30")
    # Thursday 15:00 ET before the opex: AM is exactly 6.5 h shorter.
    thursday = pd.Timestamp("2026-11-19 20:00")
    am = core.years_to_expiry(opex, thursday, "SPX261120C07500000")
    pm = core.years_to_expiry(opex, thursday, "SPXW261120C07500000")
    assert abs((pm - am) / hour - 6.5) < 1e-9 and abs(am / hour - 18.5) < 1e-9, (am / hour, pm / hour)
    # Friday 10:00 ET: the AM series has settled, the PM one has six hours.
    friday = pd.Timestamp("2026-11-20 15:00")
    assert core.years_to_expiry(opex, friday, "SPX261120C07500000") < 0
    assert abs(core.years_to_expiry(opex, friday, "SPXW261120C07500000") / hour - 6.0) < 1e-9
    # The date-level question keeps its answer: the date trades until 16:00.
    assert core.years_to_expiry(opex, friday) > 0
    # The rule without a symbol holds until the open; from it, the row is the
    # PM series' stand-in (a stored chain keeps the AM row where both listed).
    assert abs(core.years_to_expiry(opex, thursday, ticker="SPX") / hour - 18.5) < 1e-9
    assert abs(core.years_to_expiry(opex, pd.Timestamp("2026-11-20 14:00"), ticker="SPX") / hour - 0.5) < 1e-9
    assert abs(core.years_to_expiry(opex, pd.Timestamp("2026-11-20 14:30"), ticker="SPX") / hour - 6.5) < 1e-9
    assert abs(core.years_to_expiry(opex, friday, ticker="SPX") / hour - 6.0) < 1e-9
    assert core.years_to_expiry(opex, friday, "SPX261120C07500000", "SPX") < 0, "a symbol still settles at the open"
    # The open itself (14:30 UTC) already reads the close, on the vector path too.
    stamps = pd.Series(pd.to_datetime(["2026-11-19 20:00", "2026-11-20 14:30", "2026-11-20 15:00"]), index=[3, 6, 9])
    by_moment = core.years_to_expiry_by_moment(opex, stamps, ticker="SPX") / hour
    assert list(by_moment.index) == [3, 6, 9], by_moment
    assert [round(v, 9) for v in by_moment] == [18.5, 6.5, 6.0], by_moment
    per_row = core._expiry_moments(pd.Series([opex] * 3, index=[4, 5, 8]), None, "SPX", stamps)
    assert per_row.tolist() == [open_, close, close], per_row
    # Vectorised: one per row, symbol over rule, rule where the symbol is blank.
    expiry = pd.Series([opex, opex, opex, pd.Timestamp("2026-11-13"), pd.NaT], index=[5, 6, 7, 8, 9])
    symbols = pd.Series(["SPX261120C07500000", "SPXW261120C07500000", "", None, None], index=expiry.index)
    got = core._expiry_moments(expiry, symbols, "SPX")
    assert list(got.index) == [5, 6, 7, 8, 9]
    assert got.iloc[:4].tolist() == [open_, close, open_, pd.Timestamp("2026-11-13 21:00")] and pd.isna(got.iloc[4])
    # A chain that is not a listed index is untouched, bit for bit.
    plain = core._expiry_moments(expiry)
    assert core._expiry_moments(expiry, symbols, "SPY").equals(plain)
    assert core._expiry_moments(expiry, None, "SPY").equals(plain)
    assert core._expiry_moments(expiry, None, "SPX").iloc[:3].tolist() == [open_] * 3
    print("AM settlement: root decides, ticker-and-date rule, holidays, DST, vector = scalar")


def check_am_settlement_reaches_every_core_path():
    """Every place the core prices time — the IV solver, the screener, GEX
    (batched and per row), the contract history, the surface — measures an
    AM row to 09:30 and a PM row of the same date to 16:00. Known answer: a
    premium priced at sigma 0.20 to the AM settlement solves back to 0.20
    only if the solver measured to 09:30."""
    from app import metrics_core as core

    opex = pd.Timestamp("2026-11-20")
    thursday = pd.Timestamp("2026-11-19 20:00")   # 15:00 ET
    friday = pd.Timestamp("2026-11-20 15:00")     # 10:00 ET
    spot, strike, sigma = 7500.0, 7500.0, 0.20
    rate = core.DEFAULT_PRICING.rate_for(0.002)

    def chain(at, with_symbols=True, ticker_column=True):
        rows = pd.DataFrame({
            "collected_at": [at] * 4, "underlying_price": [spot] * 4, "expiry": [opex] * 4,
            "strike": [strike, strike, strike + 50, strike + 50],
            "option_type": ["call", "put", "call", "put"],
            "implied_volatility": [sigma] * 4, "open_interest": [1000, 300, 500, 100],
            "last_price": [np.nan] * 4, "bid": [np.nan] * 4, "ask": [np.nan] * 4,
            "delta": [np.nan] * 4, "gamma": [np.nan] * 4, "theta": [np.nan] * 4, "vega": [np.nan] * 4,
        })
        if with_symbols:
            rows["contract_symbol"] = ["SPX261120C07500000", "SPX261120P07500000",
                                       "SPXW261120C07550000", "SPXW261120P07550000"]
        if ticker_column:
            rows["ticker"] = "SPX"
        return rows

    am_years = core.years_to_expiry(opex, thursday, "SPX261120C07500000")
    pm_years = core.years_to_expiry(opex, thursday, "SPXW261120C07550000")
    # The solver: a mid priced at the AM time comes back as sigma.
    frame = chain(thursday)
    price = core._bs_price(spot, strike, am_years, sigma, core.DEFAULT_PRICING.rate_for(am_years), True,
                           core.DEFAULT_PRICING.dividend_yield)
    frame.loc[0, ["bid", "ask", "last_price"]] = [float(price)] * 3
    solved = core.with_solved_iv(frame, core.DEFAULT_PRICING, ticker="SPX")
    assert abs(solved.loc[0, "implied_volatility"] - sigma) < 1e-6, solved.loc[0, "implied_volatility"]
    # The screener: gamma of each row at its own time.
    table = core.screener_table(chain(thursday))
    def gamma(level, years):
        return core._black_scholes_greeks(
            spot, level, years, sigma, core.DEFAULT_PRICING.rate_for(years), "call"
        )["gamma"]

    expected = {(strike, "call"): gamma(strike, am_years), (strike + 50, "call"): gamma(strike + 50, pm_years)}
    for (k, side), want in expected.items():
        got = table[(table["strike"] == k) & (table["option_type"] == side)]["gamma"].iloc[0]
        assert abs(got - want) < 1e-12, (k, side, got, want)
    # GEX: the batched matrix and the per-row profile agree, and on Friday
    # morning the settled AM strike carries nothing while the PM strike does.
    for at in (thursday, friday):
        matrix = core.gex_matrix(chain(at), as_of=at)
        profile = core.gamma_exposure_profile(chain(at), opex, as_of=at).set_index("strike")["gex"]
        for k in (strike, strike + 50):
            assert abs(matrix.loc[k, opex] - profile.loc[k]) < 1e-9, (at, k)
    friday_matrix = core.gex_matrix(chain(friday), as_of=friday)
    assert friday_matrix.loc[strike, opex] == 0 and friday_matrix.loc[strike + 50, opex] != 0
    # Without symbols the ticker rule takes the whole monthly date as AM
    # while the AM series is alive — from the ticker argument or from the
    # frame's own column. Observed after the open, a row without a symbol is
    # the PM series' stand-in and lives to the close: the date is not zeroed
    # on its own expiration day. With neither symbol nor ticker, the close.
    bare_thursday = core.screener_table(chain(thursday, with_symbols=False))
    got = bare_thursday[(bare_thursday["strike"] == strike + 50) & (bare_thursday["option_type"] == "call")]
    assert abs(got["gamma"].iloc[0] - gamma(strike + 50, am_years)) < 1e-12, "before the open: 09:30"
    pm_friday = core.years_to_expiry(opex, friday, "SPXW261120C07500000")
    bare_friday = core.screener_table(chain(friday, False, False), ticker="^SPX")
    got = bare_friday[(bare_friday["strike"] == strike) & (bare_friday["option_type"] == "call")]
    assert abs(got["gamma"].iloc[0] - gamma(strike, pm_friday)) < 1e-12, "after the open: the close"
    assert core.gex_matrix(chain(friday, False, False), as_of=friday, ticker="SPX").equals(
        core.gex_matrix(chain(friday, False, False), as_of=friday)), "after the open = no rule at all"
    assert not core.gex_matrix(chain(thursday, False, False), as_of=thursday, ticker="SPX").equals(
        core.gex_matrix(chain(thursday, False, False), as_of=thursday)), "before the open the rule applies"
    series = core.net_gex_series(chain(friday))
    assert abs(series["net_gex"].iloc[0] - friday_matrix[opex].sum()) < 1e-9
    both = pd.concat([chain(thursday, False, False), chain(friday, False, False)], ignore_index=True)
    rollup = core.expiry_rollup(both, ticker="SPX").set_index("collected_at")["net_gex"]
    alone = {at: core.gex_matrix(chain(at, False, False), as_of=at, ticker="SPX")[opex].sum() for at in (thursday, friday)}
    assert all(abs(rollup[at] - alone[at]) < 1e-6 for at in alone), (rollup, alone)
    # The contract history: one contract, its own settlement.
    history = pd.concat([chain(thursday), chain(friday)], ignore_index=True)
    am_history = core.contract_greeks_history(history, strike, opex, "call")
    pm_history = core.contract_greeks_history(history, strike + 50, opex, "call")
    assert abs(am_history["gamma"].iloc[0] - expected[(strike, "call")]) < 1e-12
    assert am_history["gamma"].iloc[1] == 0 and pm_history["gamma"].iloc[1] > 0
    # The surface: each point's T is its own.
    surface = core.iv_surface(chain(thursday))
    years = dict(zip(surface["strike"], surface["years_to_expiry"]))
    assert abs(years[strike] - am_years) < 1e-12 and abs(years[strike + 50] - pm_years) < 1e-12, years
    assert rate > 0
    print("AM settlement reaches the solver, screener, GEX (both paths), history and surface")


def _walls_chain(at, rows, spot=755.0):
    """A collected moment from (expiry, option_type, strike, open_interest,
    implied_volatility) tuples — the columns the walls and the screens read."""
    frame = pd.DataFrame(rows, columns=["expiry", "option_type", "strike", "open_interest", "implied_volatility"])
    return frame.assign(
        expiry=pd.to_datetime(frame["expiry"]), strike=frame["strike"].astype(float),
        open_interest=frame["open_interest"].astype(float), underlying_price=spot, collected_at=at,
        volume=0.0, bid=0.0, ask=0.0, last_price=0.0, contract_symbol=[f"W{i}" for i in range(len(frame))],
    )


def check_dealer_walls_side_and_window():
    """A call wall stands at or above the price and a put wall at or below
    it, inside a window of max(2 expected moves, 5 %) of the price; a tie goes
    to the strike nearer the price; a side with no open interest there has no
    wall. Own data with known answers; the moment is a literal compared with
    nothing. Then the words every screen prints for an empty side."""
    from app import day_summary, weather
    from app import metrics_core as core

    expiry = pd.Timestamp("2026-11-02")
    close = core._expiry_moment(expiry)
    zero_dte = close - pd.Timedelta(hours=6)
    month = close - pd.Timedelta(days=30)
    sigma = 0.15

    def walls(at, rows, spot=755.0, expiries=None):
        return core.dealer_walls(_walls_chain(at, rows, spot), at, expiries=expiries)

    # SPY 0DTE before the open, 02.11: put 775 above call 774 at a price of
    # 755. The old rule read the chain whole: call 740, put 775 — inverted.
    inverted = [(expiry, "put", 775, 20000, sigma), (expiry, "put", 750, 3000, sigma),
                (expiry, "call", 774, 9000, sigma), (expiry, "call", 760, 4000, sigma),
                (expiry, "call", 740, 50000, sigma)]
    assert walls(zero_dte, inverted) == {"call_wall": 774.0, "put_wall": 750.0}

    # A tie goes to the strike nearer the price, on both sides.
    tied = [(expiry, "call", 760, 9000, sigma), (expiry, "call", 774, 9000, sigma),
            (expiry, "put", 750, 3000, sigma), (expiry, "put", 745, 3000, sigma)]
    assert walls(zero_dte, tied) == {"call_wall": 760.0, "put_wall": 750.0}

    # No put below the price — or only empty ones — is no put wall, not a
    # strike with nothing on it.
    above = [(expiry, "call", 760, 100, sigma), (expiry, "put", 775, 9000, sigma), (expiry, "put", 780, 100, sigma)]
    assert walls(zero_dte, above) == {"call_wall": 760.0, "put_wall": None}
    empty = above + [(expiry, "put", 740, 0, sigma)]
    assert walls(zero_dte, empty)["put_wall"] is None

    # A strike at the price serves both sides.
    at_money = [(expiry, "call", 755, 10, sigma), (expiry, "put", 755, 10, sigma)]
    assert walls(zero_dte, at_money) == {"call_wall": 755.0, "put_wall": 755.0}

    # The window. Thirty days at 15 %: 2 x 0.15 x sqrt(30.x / 365) = 8.6 %
    # of 755 — 700 (-7.3 %) is in, 680 (-9.9 %) is out.
    far_puts = [(expiry, "put", 680, 90000, sigma), (expiry, "put", 700, 50000, sigma),
                (expiry, "put", 750, 3000, sigma), (expiry, "call", 755, 10, sigma)]
    reach = core.wall_reach(_walls_chain(month, far_puts), month)
    assert abs(reach[expiry] - sigma * np.sqrt(core.years_to_expiry(expiry, month))) < 1e-15
    assert 0.085 < core.wall_window(reach) < 0.087, core.wall_window(reach)
    assert walls(month, far_puts)["put_wall"] == 700.0
    # No volatility above the solver floor (a provider's 1e-5 placeholder):
    # the floor alone, 5 %, and 700 is out too.
    no_iv = [(e, side, k, oi, 1e-5) for e, side, k, oi, _ in far_puts]
    assert core.wall_window(core.wall_reach(_walls_chain(month, no_iv), month)) == core.WALL_WINDOW_FLOOR
    assert walls(month, no_iv)["put_wall"] == 750.0
    # A year-long expiry in the set widens the window to 2 x 0.15 x 1 = 30 %:
    # 680 is back in. Taken over the near expiry alone, it is not.
    year = pd.Timestamp("2027-10-29")
    with_year = far_puts + [(year, "call", 755, 0, sigma), (year, "put", 755, 0, sigma)]
    assert walls(month, with_year)["put_wall"] == 680.0
    assert walls(month, with_year, expiries=[expiry])["put_wall"] == 700.0
    # The window's edge is inside it: the floor at 800 is exactly 40 points.
    edge = [(expiry, "call", 840, 10, 1e-5), (expiry, "put", 760, 10, 1e-5)]
    assert walls(month, edge, spot=800.0) == {"call_wall": 840.0, "put_wall": 760.0}
    # On a price in cents the edge survives the floats too: 0.05 has no exact
    # binary form, and at 50.20 the bare |K - S| <= w S drops 47.69, which is
    # exactly 5 % below. A cent past the edge stays out.
    cents = [(expiry, "call", 52.71, 10, 1e-5), (expiry, "put", 47.69, 10, 1e-5)]
    assert walls(month, cents, spot=50.20) == {"call_wall": 52.71, "put_wall": 47.69}
    past = [(expiry, "call", 52.72, 10, 1e-5), (expiry, "put", 47.68, 10, 1e-5)]
    assert walls(month, past, spot=50.20) == {"call_wall": None, "put_wall": None}

    # The words for an empty side, wherever a wall is printed: the shared
    # label, the summary panel's tiles and the day's ladder.
    assert metrics.wall_label(None, "call") == "no wall above price"
    assert metrics.wall_label(float("nan"), "put") == "no wall below price"
    assert metrics.wall_label(774.0, "call") == "774.00" and metrics.wall_label(774.0, "call", "g") == "774"
    panel = weather.panel({"state": metrics.WEATHER_FAIR, "net_gex": 1.0, "gamma_flip": 100.0,
                           "underlying_price": 101.0, "flip_distance_pct": 1.0,
                           "collected_at": "2026-11-02 14:00", "call_wall": 105.0, "put_wall": None})
    assert ">105.00<" in panel and ">no wall below price<" in panel, panel
    day = {"call_wall": 105.0, "put_wall": None, "underlying_price": 101.0}
    walls_moved = {line["key"]: line for line in day_summary.changes({**day, "put_wall": 100.0}, day, None, None)}
    assert day_summary.format_value(walls_moved["put_wall"], "after") == "no wall below price"
    assert day_summary.format_value(walls_moved["put_wall"], "before") == "100.00"
    # The first day on record has nothing before it: no data, not "no wall".
    first = {line["key"]: line for line in day_summary.changes(None, day, None, None)}
    assert day_summary.format_value(first["call_wall"], "before") == "—"
    assert day_summary.format_value(first["put_wall"], "after") == "no wall below price"

    print("Walls keep to their side of the price and to the window; an empty side says so")


def check_stored_chains_reach_the_am_rule():
    """A chain read back from the database carries its ticker and no contract
    symbol, and that is enough: every core function called without a ticker
    takes it from the frame's own `ticker` column. Known answer: before the
    open of a monthly expiration, a ^SPX row's gamma is the one measured to
    09:30; a SPY row on the same date keeps the close."""
    from app import metrics_core as core

    conn = db.get_connection()
    opex = "2026-11-20"
    thursday = datetime(2026, 11, 19, 20, 0)   # 15:00 New York
    for ticker in ("^SPX", "SPY"):
        db.insert_snapshot(conn, ticker, thursday, 7500.0, pd.DataFrame([
            _chain_row(opex, 7500.0, "call", implied_volatility=0.2, open_interest=1000),
            _chain_row(opex, 7500.0, "put", implied_volatility=0.2, open_interest=300),
        ]))
    spx = db.get_latest_snapshot(conn, "^SPX")
    spy = db.get_latest_snapshot(conn, "SPY")
    conn.close()
    assert "ticker" in spx.columns and "contract_symbol" not in spx.columns, list(spx.columns)

    def gamma(years):
        return core._black_scholes_greeks(
            7500.0, 7500.0, years, 0.2, core.DEFAULT_PRICING.rate_for(years), "call"
        )["gamma"]

    am = core.years_to_expiry(pd.Timestamp(opex), thursday, ticker="SPX")
    pm = core.years_to_expiry(pd.Timestamp(opex), thursday)
    assert abs((pm - am) * core._YEAR_SECONDS / 3600 - 6.5) < 1e-9
    for frame, years in ((spx, am), (spy, pm)):
        table = metrics.screener_table(frame)
        got = table[table["option_type"] == "call"]["gamma"].iloc[0]
        assert abs(got - gamma(years)) < 1e-12, (frame["ticker"].iloc[0], got, gamma(years))
    # The heatmap, the summary card and the rollup go through the same frame.
    assert metrics.gex_matrix(spx).equals(metrics.gex_matrix(spx, ticker="SPX"))
    assert not metrics.gex_matrix(spx).equals(metrics.gex_matrix(spx.drop(columns="ticker")))
    assert metrics.gex_matrix(spy).equals(metrics.gex_matrix(spy.drop(columns="ticker")))
    print("Stored chains carry their ticker into the AM settlement rule")


def _exposure_chain(at, ivs, oi, spot=100.0, expiry="2026-12-18"):
    """One expiry of synthetic contracts at moment `at` (both dates literal and
    in the same frame: nothing here is compared with the real clock)."""
    return pd.DataFrame([dict(ticker="UNITDEX", expiry=pd.Timestamp(expiry), strike=float(k), option_type=t,
                              underlying_price=spot, collected_at=pd.Timestamp(at), implied_volatility=ivs[k],
                              open_interest=oi[t][k])
                         for k in ivs for t in ("call", "put")])


def check_dealer_exposures_in_one_greeks_batch():
    """`dealer_exposures`: GEX, DEX, vanna, charm by (expiry, strike) from one
    greeks call. The Max Pain / GEX view reads it through
    `metrics.dealer_greeks_profile` (checked below); the core function itself is
    checked here. The totals are frozen reference values
    computed independently from the definitions, not values read back from
    this code."""
    from app import metrics_core as core

    par = 2 * (np.exp(0.04 / 2) - 1) * 100        # BEY par that is exactly 4 % continuous
    close = pd.Timestamp("2026-12-18 21:00")       # 16:00 ET in December
    ivs = {90: .28, 95: .23, 100: .20, 105: .21, 110: .24}
    oi = {"call": {90: 500, 95: 1500, 100: 4000, 105: 6000, 110: 3000},
          "put": {90: 5000, 95: 7000, 100: 4000, 105: 1500, 110: 500}}
    chain = _exposure_chain(close - pd.Timedelta(days=30), ivs, oi)

    def pricing(q):
        return core.PricingInputs(curve={0.0: par, 30.0: par}, dividend_yield=q)

    def gex_grouped(frame, p):
        gex = core._contract_gex(frame, p, "UNITDEX")
        return frame.assign(g=gex).groupby(["expiry", "strike"])["g"].sum().to_numpy()

    # REFERENCE TOTALS (abs 0.01). dex is the market convention in dollars:
    # shares x S, from the unrounded share count.
    reference = {0.01: {"gex": -301511.25, "dex": 1399519.71, "vanna": 1602688.19, "charm": -632625.63},
               0.0: {"gex": -232607.03, "dex": 2618992.52, "vanna": 1602605.65, "charm": -635440.29}}
    for q, want in reference.items():
        got = core.dealer_exposures(chain, pricing(q), "UNITDEX")
        assert list(got.columns) == ["expiry", "strike", "gex", "dex", "vanna", "charm"], list(got.columns)
        assert list(got["strike"]) == [90.0, 95.0, 100.0, 105.0, 110.0], list(got["strike"])
        totals = got[list(core.EXPOSURE_COLUMNS)].sum()
        bad = {k: float(totals[k]) for k, v in want.items() if abs(totals[k] - v) > 0.01}
        assert not bad, f"q={q}: totals off the reference values: {bad} (want {want})"
        # GEX does not move: exactly the grouped `_contract_gex`, not "close to".
        diff = float(np.abs(gex_grouped(chain, pricing(q)) - got["gex"].to_numpy()).max())
        assert diff == 0.0, f"q={q}: GEX parity broken, max |delta| {diff}"
        # Strike 100, equal OI on both sides: GEX and vanna cancel exactly; market
        # DEX is OI*100*S*(delta_call + delta_put), not zero (no dealer sign).
        atm = got[got["strike"] == 100.0].iloc[0]
        g = core._black_scholes_greeks_batch(pd.Series([100.0, 100.0]), pd.Series([100.0, 100.0]),
                                             pd.Series([30 / 365] * 2), pd.Series([0.2, 0.2]), 0.04,
                                             pd.Series(["call", "put"]), dividend_yield=q)
        assert atm["gex"] == 0.0 and atm["vanna"] == 0.0, atm.to_dict()
        assert abs(atm["dex"] - 4000 * 100 * 100.0 * float(g["delta"].sum())) < 1e-6, atm.to_dict()

    # LONG-DATED PER CONTRACT: the definitions, rel 1e-12. Charm is the dealer
    # DEX of the same chain one calendar day later minus today's — re-priced
    # through the batch kernel, not through the function under test.
    per = core._contract_exposures(chain, pricing(0.01), "UNITDEX")
    years = pd.Series([30 / 365] * len(chain))
    g = core._black_scholes_greeks_batch(chain["underlying_price"], chain["strike"], years,
                                         chain["implied_volatility"], 0.04, chain["option_type"], dividend_yield=0.01)
    g1 = core._black_scholes_greeks_batch(chain["underlying_price"], chain["strike"], years - 1 / 365,
                                          chain["implied_volatility"], 0.04, chain["option_type"], dividend_yield=0.01)
    s = np.where(chain["option_type"] == "put", -1.0, 1.0)
    n = chain["open_interest"].to_numpy(float) * 100 * 100.0
    for col, want in (("dex", g["delta"] * n), ("vanna", s * g["vanna"] * 0.01 * n),
                      ("charm", s * (g1["delta"] - g["delta"]) * n)):
        rel = float((np.abs(per[col] - want) / np.abs(want)).max())
        assert rel < 1e-9, f"{col} per contract off its definition: rel {rel:.2e}"
    # ... and on 30 days it is close to the analytic rate charm/365 (1.6 % on the
    # total here), which is what makes it the same quantity.
    analytic = float((s * g["charm"] / 365 * n).sum())
    assert abs(float(per["charm"].sum()) / analytic - 1) < 0.03, (float(per["charm"].sum()), analytic)
    # The delta-only helper is the batch's delta to the bit.
    alone = core._black_scholes_delta(chain["underlying_price"].to_numpy(float), chain["strike"].to_numpy(float),
                                      years.to_numpy(), chain["implied_volatility"].to_numpy(float), 0.04,
                                      (chain["option_type"] == "put").to_numpy(), 0.01)
    assert np.array_equal(alone, g["delta"].to_numpy()), np.abs(alone - g["delta"].to_numpy()).max()

    # SIGN OF DEX: calls alone positive, puts alone negative.
    calls = chain[chain["option_type"] == "call"]
    puts = chain[chain["option_type"] == "put"]
    assert (core.dealer_exposures(calls, pricing(0.01))["dex"] > 0).all()
    assert (core.dealer_exposures(puts, pricing(0.01))["dex"] < 0).all()

    # ONE BATCH per call — a second call would double the work.
    calls_made = []
    real = core._black_scholes_greeks_batch
    core._black_scholes_greeks_batch = lambda *a, **k: calls_made.append(1) or real(*a, **k)
    try:
        core.dealer_exposures(chain, pricing(0.01), "UNITDEX")
    finally:
        core._black_scholes_greeks_batch = real
    assert len(calls_made) == 1, f"{len(calls_made)} greeks batches per call, want 1"

    # TWO EXPIRIES in one frame: grouped by (expiry, strike), GEX parity holds.
    two = pd.concat([chain, _exposure_chain(close - pd.Timedelta(days=30), ivs, oi, expiry="2027-01-15")],
                    ignore_index=True)
    got = core.dealer_exposures(two, pricing(0.01), "UNITDEX")
    assert len(got) == 10 and got["expiry"].nunique() == 2, got
    assert float(np.abs(gex_grouped(two, pricing(0.01)) - got["gex"].to_numpy()).max()) == 0.0

    # CHARM NEAR EXPIRY: the chain 99.85/100/100.15, 30 minutes before the close.
    # Analytic charm/365 would be -232 M$ per day against a gross bound of
    # 120 M$; the change to expiry is -6.42 M$ (the pinned strike
    # 100 takes +-1/2 as its payoff delta, not 0, or it alone would add -20 M$).
    ivs0 = {99.85: .20, 100.0: .20, 100.15: .20}
    oi0 = {"call": {99.85: 1000, 100.0: 2000, 100.15: 3000}, "put": {99.85: 3000, 100.0: 2000, 100.15: 1000}}
    zero = _exposure_chain(close - pd.Timedelta(minutes=30), ivs0, oi0)
    got = core.dealer_exposures(zero, pricing(0.01), "UNITDEX")
    gross = float(zero["open_interest"].sum()) * 100 * 100.0
    total = float(got["charm"].sum())
    assert abs(total) <= gross and abs(total - (-6_416_893.93)) < 0.01, f"0DTE charm {total:.2f}, gross {gross:.0f}"
    assert float(np.abs(gex_grouped(zero, pricing(0.01)) - got["gex"].to_numpy()).max()) == 0.0
    # Payoff delta per contract: ITM call 1, ITM put -1, ATM and OTM 0 — not the
    # kernel's delta of an expired contract (0), which would flip the ITM call's sign.
    per = core._contract_exposures(zero, pricing(0.01), "UNITDEX")
    tau = 30 * 60 / core._YEAR_SECONDS
    for i, row in zero.iterrows():
        k, kind = row["strike"], row["option_type"]
        delta = core._black_scholes_greeks_batch(pd.Series([100.0]), pd.Series([k]), pd.Series([tau]),
                                                 pd.Series([0.2]), core.PricingInputs(curve={0.0: par, 30.0: par})
                                                 .rate_for(tau), pd.Series([kind]), dividend_yield=0.01)["delta"][0]
        payoff = (1.0 if k < 100 else 0.5 if k == 100 else 0.0) if kind == "call" else (
            -1.0 if k > 100 else -0.5 if k == 100 else 0.0)
        sign = 1.0 if kind == "call" else -1.0
        want = sign * (payoff - delta) * row["open_interest"] * 100 * 100.0
        assert abs(per.loc[i, "charm"] - want) <= 1e-9 * abs(want), (k, kind, per.loc[i, "charm"], want)
    itm_call = per.loc[(zero["strike"] == 99.85) & (zero["option_type"] == "call"), "charm"].iloc[0]
    assert itm_call > 0, f"ITM call near expiry: dealer delta still has to grow to 1, got {itm_call}"

    # THE PIN: spot on the strike to the cent. A call-put pair with equal OI sums
    # to (1 - e^(-qT)) * N whatever the spot — the same at 99.99, 100 and 100.01;
    # a payoff delta of 0 for both at S = K made it -N (-10 M$ here) at 100 only.
    pair = {}
    for spot in (99.99, 100.0, 100.01):
        pin = _exposure_chain(close - pd.Timedelta(minutes=30), {100.0: .20}, {"call": {100.0: 1000}, "put": {100.0: 1000}},
                              spot=spot)
        pair[spot] = float(core._contract_exposures(pin, pricing(0.01), "UNITDEX")["charm"].sum())
    want = (1 - np.exp(-0.01 * 30 * 60 / core._YEAR_SECONDS)) * 1000 * 100
    assert all(abs(v - want * k) < 1e-3 for k, v in pair.items()), (pair, want)

    # CONTINUOUS AT ONE DAY: one second either side of the horizon moves charm
    # by a hair, not by the x13 jump a switch from the rate to the difference
    # made (OTM call 100.15: -0.31 M$ analytic against -4.49 M$ to expiry).
    one = _exposure_chain(close - pd.Timedelta(days=1), {100.15: .20}, {"call": {100.15: 1000}, "put": {100.15: 0}})
    around = [core._contract_exposures(one.assign(collected_at=close - pd.Timedelta(seconds=sec)), pricing(0.0),
                                       "UNITDEX")["charm"].iloc[0] for sec in (86399, 86400, 86401)]
    assert all(abs(a - around[1]) < 1e-5 * abs(around[1]) for a in around), around
    assert abs(around[1] + 4_492_813.50) < 0.01, around

    # ROWS THE KERNEL CANNOT PRICE give 0, as in GEX — including near expiry,
    # where the payoff indicator alone must not produce a number.
    bad = zero.copy()
    bad.loc[0, "implied_volatility"] = np.nan          # 99.85 call, ITM: payoff 1 if unguarded
    bad.loc[1, "implied_volatility"] = 0.0             # 99.85 put
    bad.loc[2, "open_interest"] = np.nan               # 100 call
    bad.loc[5, "collected_at"] = close + pd.Timedelta(minutes=1)   # 100.15 put, expired, ITM
    per = core._contract_exposures(bad, pricing(0.01), "UNITDEX")
    assert (per.loc[[0, 1, 2, 5]] == 0.0).all().all(), per.loc[[0, 1, 2, 5]]
    nospot = zero.assign(underlying_price=np.nan)
    got = core.dealer_exposures(nospot, pricing(0.01), "UNITDEX")
    assert (got[list(core.EXPOSURE_COLUMNS)] == 0.0).all().all(), got

    empty = core.dealer_exposures(chain.iloc[0:0], pricing(0.01), "UNITDEX")
    assert empty.empty and list(empty.columns) == ["expiry", "strike", "gex", "dex", "vanna", "charm"], empty
    print("dealer exposures: reference totals, GEX parity |delta| = 0, one batch, one-day charm continuous and bounded")


def check_dealer_greeks_profile_is_one_expiry_of_the_core():
    """`dealer_greeks_profile`: the core's DEX, vanna and charm for the rows of
    one expiry at one moment — the same numbers as `dealer_exposures` on the
    whole chain, filtered afterwards, on the same strikes as the GEX chart
    beside it. And `charm_to_the_close`: under a day left, and still alive."""
    from app import metrics
    from app import metrics_core as core

    close = pd.Timestamp("2026-12-18 21:00")
    ivs = {95: .23, 100: .20, 105: .21}
    oi = {"call": {95: 1500, 100: 4000, 105: 6000}, "put": {95: 7000, 100: 4000, 105: 1500}}
    expiry = pd.Timestamp("2026-12-18")                 # the date the chain lists
    now = close - pd.Timedelta(days=30)
    chain = pd.concat([
        _exposure_chain(now - pd.Timedelta(days=1), ivs, oi),   # an older moment, ignored
        _exposure_chain(now, ivs, oi),
        _exposure_chain(now, ivs, oi, expiry="2027-01-15"),
    ], ignore_index=True)
    pricing = core.PricingInputs(curve={0.0: 4.0, 60.0: 4.0}, dividend_yield=0.01)

    got = metrics.dealer_greeks_profile(chain, expiry, pricing)
    assert list(got.columns) == ["strike", "dex", "vanna", "charm"], list(got.columns)
    latest = chain[chain["collected_at"] == now]
    whole = core.dealer_exposures(latest, pricing)
    want = whole[whole["expiry"] == expiry].reset_index(drop=True)
    assert got["strike"].tolist() == [95.0, 100.0, 105.0], got["strike"].tolist()
    for column in metrics.DEALER_GREEKS:
        assert np.allclose(got[column].to_numpy(), want[column].to_numpy(), rtol=0, atol=1e-6), column
    # The bars line up with the GEX chart's: the same strikes, in the same order.
    gex = metrics.gamma_exposure_profile(chain, expiry, pricing)
    assert gex["strike"].tolist() == got["strike"].tolist()
    # DEX is the market convention: calls positive, puts negative.
    calls = metrics.dealer_greeks_profile(latest[latest["option_type"] == "call"], expiry, pricing)
    puts = metrics.dealer_greeks_profile(latest[latest["option_type"] == "put"], expiry, pricing)
    assert (calls["dex"] > 0).all() and (puts["dex"] < 0).all()
    # A choice the snapshot does not hold, and no snapshot at all, are empty.
    for empty in (metrics.dealer_greeks_profile(chain, pd.Timestamp("2030-01-18"), pricing),
                  metrics.dealer_greeks_profile(chain.iloc[0:0], expiry, pricing)):
        assert empty.empty and list(empty.columns) == ["strike", "dex", "vanna", "charm"]

    day = 1 / 365
    assert metrics.charm_to_the_close(0.5 * day)
    assert not metrics.charm_to_the_close(day)          # a full day: per day, as everywhere else
    assert not metrics.charm_to_the_close(30 * day)
    assert not metrics.charm_to_the_close(0.0)          # settled: nothing left to count
    # Read with the ticker, as the view does: an AM-settled monthly is under a
    # day from its 09:30 open on Thursday afternoon, while the same date read
    # to the 16:00 close is still over a day away.
    thursday = pd.Timestamp("2026-11-19 18:00")         # 13:00 ET
    monthly = pd.Timestamp("2026-11-20")                # third Friday, SPX settles at the open
    assert metrics.charm_to_the_close(metrics.years_to_expiry(monthly, thursday, ticker="SPX"))
    assert not metrics.charm_to_the_close(metrics.years_to_expiry(monthly, thursday))
    print("ok  dealer greeks by strike for one expiry, charm to the close under a day")


# ---------------------------------------------------------------------------
# Dealer exposures, checked from the outside: a Black-Scholes written out here
# with scipy's normal, not the core's kernels, so a slip shared by the kernel
# and the aggregation cannot agree with itself. Every moment is a literal next
# to its expiry; nothing below reads the clock.

_QA_TICKER = "TESTDEALER"
_QA_CLOSE = pd.Timestamp("2026-12-18 21:00")      # 16:00 ET on a December expiry
_QA_DAY = 24 * 3600 / (365 * 24 * 3600)


def _qa_reference(spot, strike, years, iv, rate, q, kind):
    """delta, gamma and vanna (per 1.00 of sigma) by the textbook formulas;
    an expired contract gets its payoff delta (+-1/2 on the strike)."""
    if years <= 0:
        if kind == "call":
            return (1.0 if spot > strike else 0.5 if spot == strike else 0.0), 0.0, 0.0
        return (-1.0 if spot < strike else -0.5 if spot == strike else 0.0), 0.0, 0.0
    root = iv * np.sqrt(years)
    d1 = (np.log(spot / strike) + (rate - q + iv * iv / 2) * years) / root
    d2 = d1 - root
    carry = np.exp(-q * years)
    delta = carry * norm.cdf(d1) if kind == "call" else carry * (norm.cdf(d1) - 1)
    gamma = carry * norm.pdf(d1) / (spot * root)
    vanna = -carry * norm.pdf(d1) * d2 / iv
    return delta, gamma, vanna


def _qa_expected(row, rate, q, horizon_years):
    """One contract's four exposures straight from the definitions."""
    years = (_QA_CLOSE - row["collected_at"]).total_seconds() / (365 * 24 * 3600)
    spot, strike, iv, kind = row["underlying_price"], row["strike"], row["implied_volatility"], row["option_type"]
    if not (years > 0 and iv > 0 and spot > 0):
        return dict(gex=0.0, dex=0.0, vanna=0.0, charm=0.0)
    sign = 1.0 if kind == "call" else -1.0
    notional = row["open_interest"] * 100 * spot
    delta, gamma, vanna = _qa_reference(spot, strike, years, iv, rate, q, kind)
    later, _g, _v = _qa_reference(spot, strike, years - min(horizon_years, years), iv, rate, q, kind)
    return dict(gex=sign * gamma * notional, dex=delta * notional, vanna=sign * vanna * 0.01 * notional,
                charm=sign * (later - delta) * notional)


def _qa_chain(before_close, rows, spot=100.0):
    """Contracts (strike, type, iv, oi) of the one expiry, all collected
    `before_close` ahead of the close."""
    return pd.DataFrame([dict(ticker=_QA_TICKER, expiry=pd.Timestamp(_QA_CLOSE.date()), strike=float(k),
                              option_type=t, underlying_price=spot, collected_at=_QA_CLOSE - before_close,
                              implied_volatility=iv, open_interest=oi) for k, t, iv, oi in rows])


def check_dealer_exposures_match_an_independent_black_scholes():
    """Each exposure per contract equals its definition computed here (rel
    1e-9), the strike sum equals the contract sum, and the documented signs
    hold: calls-only DEX > 0 and puts-only DEX < 0 (no dealer sign), vanna of
    an out-of-the-money contract on either side > 0 (dealer sign included),
    charm of a far-OTM call < 0 and of a deep-ITM call > 0."""
    from app import config
    from app import metrics_core as core

    rate, q = config.RISK_FREE_RATE, 0.013
    pricing = core.PricingInputs(dividend_yield=q)
    rows = [(80, "call", .30, 700), (95, "call", .22, 1200), (100, "call", .20, 900), (100, "put", .20, 900),
            (112, "call", .19, 2500), (88, "put", .27, 3100), (104, "put", .21, 400), (125, "put", .26, 50)]
    for before in (pd.Timedelta(days=45), pd.Timedelta(days=3, hours=5)):
        chain = _qa_chain(before, rows)
        per = core._contract_exposures(chain, pricing, _QA_TICKER)
        for i, row in chain.iterrows():
            want = _qa_expected(row, rate, q, _QA_DAY)
            for col, value in want.items():
                got = float(per.loc[i, col])
                assert abs(got - value) <= 1e-9 * max(abs(value), 1.0), (
                    f"{before} K={row['strike']} {row['option_type']}: {col} {got!r}, definition gives {value!r}")
        grouped = core.dealer_exposures(chain, pricing, _QA_TICKER)
        assert list(grouped.columns) == ["expiry", "strike", *core.EXPOSURE_COLUMNS], list(grouped.columns)
        assert grouped["strike"].is_unique and len(grouped) == chain["strike"].nunique(), grouped
        for col in core.EXPOSURE_COLUMNS:
            assert abs(grouped[col].sum() - per[col].sum()) <= 1e-6 * max(abs(per[col].sum()), 1.0), col

    chain = _qa_chain(pd.Timedelta(days=45), rows)
    per = core._contract_exposures(chain, pricing, _QA_TICKER)
    calls, puts = chain["option_type"] == "call", chain["option_type"] == "put"
    assert (per.loc[calls, "dex"] > 0).all() and (per.loc[puts, "dex"] < 0).all(), per["dex"].tolist()
    at = {(r["strike"], r["option_type"]): i for i, r in chain.iterrows()}
    assert per.loc[at[(112.0, "call")], "vanna"] > 0, "OTM call: dealer vanna must be positive"
    assert per.loc[at[(88.0, "put")], "vanna"] > 0, "OTM put: dealer vanna must be positive (sign -1 x negative)"
    assert per.loc[at[(80.0, "call")], "vanna"] < 0, "deep ITM call: dealer vanna must be negative"
    assert per.loc[at[(112.0, "call")], "charm"] < 0, "OTM call loses delta with time: charm must be negative"
    assert per.loc[at[(80.0, "call")], "charm"] > 0, "deep ITM call gains delta with time: charm must be positive"
    # The ATM pair with equal OI: dealer GEX and vanna cancel to the bit, DEX does not.
    pair = core.dealer_exposures(chain[chain["strike"] == 100.0], pricing, _QA_TICKER).iloc[0]
    assert pair["gex"] == 0.0 and pair["vanna"] == 0.0, pair.to_dict()
    assert pair["dex"] > 0, f"ATM call delta beats ATM put |delta| at r > q: {pair['dex']}"
    # Two rows on one strike and side are summed, not deduplicated.
    twice = core.dealer_exposures(pd.concat([chain, chain], ignore_index=True), pricing, _QA_TICKER)
    once = core.dealer_exposures(chain, pricing, _QA_TICKER)
    for col in core.EXPOSURE_COLUMNS:
        assert np.allclose(twice[col], 2 * once[col], rtol=1e-12, atol=0), col
    print("dealer exposures: every contract equals its textbook definition, signs as documented")


def check_dealer_exposures_charm_horizon():
    """`charm_horizon_years`: None is the one-day horizon to the bit; a given
    horizon h prices the later delta at T - min(h, T); a horizon past expiry
    lands on the payoff delta; one horizon per row equals the scalar calls."""
    from app import config
    from app import metrics_core as core

    rate, q = config.RISK_FREE_RATE, 0.0
    pricing = core.PricingInputs(dividend_yield=q)
    rows = [(90, "call", .25, 300), (100, "call", .2, 800), (100, "put", .2, 800), (108, "put", .23, 600),
            (115, "call", .22, 1000)]
    frames = {
        "30 days": _qa_chain(pd.Timedelta(days=30), rows),
        "30 minutes": _qa_chain(pd.Timedelta(minutes=30), rows, spot=100.0),
        "two expiries": pd.concat([_qa_chain(pd.Timedelta(days=30), rows),
                                   _qa_chain(pd.Timedelta(days=30), rows).assign(
                                       expiry=pd.Timestamp("2027-01-15"))], ignore_index=True),
    }
    for name, frame in frames.items():
        default = core.dealer_exposures(frame, pricing, _QA_TICKER)
        none = core.dealer_exposures(frame, pricing, _QA_TICKER, charm_horizon_years=None)
        day = core.dealer_exposures(frame, pricing, _QA_TICKER, charm_horizon_years=24 * 3600 / core._YEAR_SECONDS)
        for col in core.EXPOSURE_COLUMNS:
            assert np.array_equal(default[col].to_numpy(), none[col].to_numpy()), f"{name}: None moved {col}"
            assert np.array_equal(default[col].to_numpy(), day[col].to_numpy()), f"{name}: None is not one day ({col})"

    chain = frames["30 days"]
    three = 3 * _QA_DAY
    per = core._contract_exposures(chain, pricing, _QA_TICKER, charm_horizon_years=three)
    base = core._contract_exposures(chain, pricing, _QA_TICKER)
    for i, row in chain.iterrows():
        want = _qa_expected(row, rate, q, three)["charm"]
        assert abs(per.loc[i, "charm"] - want) <= 1e-9 * abs(want), (
            f"three-day horizon, K={row['strike']} {row['option_type']}: charm {per.loc[i, 'charm']!r}, "
            f"the definition over three days gives {want!r}")
    for col in ("gex", "dex", "vanna"):
        assert np.array_equal(per[col].to_numpy(), base[col].to_numpy()), f"the horizon moved {col}"
    assert not np.allclose(per["charm"], base["charm"]), "a three-day horizon gave the one-day charm"

    # Past expiry: clipped to T, so the later delta is the payoff indicator.
    beyond = core._contract_exposures(chain, pricing, _QA_TICKER, charm_horizon_years=60 * _QA_DAY)
    for i, row in chain.iterrows():
        want = _qa_expected(row, rate, q, 1e9)["charm"]
        assert abs(beyond.loc[i, "charm"] - want) <= 1e-9 * abs(want), (
            f"horizon past expiry, K={row['strike']} {row['option_type']}: charm {beyond.loc[i, 'charm']!r}, "
            f"the payoff delta gives {want!r}")

    # One horizon per row is the same as each row's scalar.
    horizons = np.array([_QA_DAY, 2 * _QA_DAY, 0.5 * _QA_DAY, 3 * _QA_DAY, 7 * _QA_DAY])
    rowwise = core._contract_exposures(chain, pricing, _QA_TICKER, charm_horizon_years=horizons)
    for i, h in enumerate(horizons):
        alone = core._contract_exposures(chain, pricing, _QA_TICKER, charm_horizon_years=float(h))
        assert rowwise["charm"].iloc[i] == alone["charm"].iloc[i], (i, rowwise["charm"].iloc[i], alone["charm"].iloc[i])
    print("dealer exposures: charm horizon None is one day to the bit, a given horizon is honoured and clipped")


def check_dealer_exposures_at_the_edges():
    """Expiry day, expired, no IV, no spot, one contract, nothing at all."""
    from app import config
    from app import metrics_core as core

    rate, q = config.RISK_FREE_RATE, 0.0
    pricing = core.PricingInputs(dividend_yield=q)
    rows = [(99.8, "call", .2, 2000), (99.8, "put", .2, 500), (100, "call", .2, 3000), (100, "put", .2, 3000),
            (100.2, "call", .2, 400), (100.2, "put", .2, 2500)]
    zero = _qa_chain(pd.Timedelta(minutes=45), rows)
    per = core._contract_exposures(zero, pricing, _QA_TICKER)
    gross = float((zero["open_interest"] * 100 * zero["underlying_price"]).sum())
    assert abs(per["charm"].sum()) <= gross, (per["charm"].sum(), gross)
    for i, row in zero.iterrows():
        want = _qa_expected(row, rate, q, _QA_DAY)["charm"]       # min(1 day, 45 min) -> to the close
        assert abs(per.loc[i, "charm"] - want) <= 1e-9 * max(abs(want), 1.0), (row["strike"], row["option_type"])
    itm_call = per.loc[(zero["strike"] == 99.8) & (zero["option_type"] == "call"), "charm"].iloc[0]
    assert itm_call > 0, f"ITM call on its expiry day still gains delta to the close, got {itm_call}"

    expired = _qa_chain(-pd.Timedelta(minutes=1), rows)
    got = core.dealer_exposures(expired, pricing, _QA_TICKER)
    assert (got[list(core.EXPOSURE_COLUMNS)] == 0.0).all().all(), got

    for blank in (np.nan, 0.0):
        no_iv = core.dealer_exposures(zero.assign(implied_volatility=blank), pricing, _QA_TICKER)
        values = no_iv[list(core.EXPOSURE_COLUMNS)].to_numpy()
        assert np.isfinite(values).all() and (values == 0.0).all(), (blank, no_iv)
    no_spot = core.dealer_exposures(zero.assign(underlying_price=np.nan), pricing, _QA_TICKER)
    assert (no_spot[list(core.EXPOSURE_COLUMNS)] == 0.0).all().all(), no_spot

    one = _qa_chain(pd.Timedelta(days=10), [(105, "put", .24, 77)])
    got = core.dealer_exposures(one, pricing, _QA_TICKER)
    want = _qa_expected(one.iloc[0], rate, q, _QA_DAY)
    assert len(got) == 1 and got["strike"].iloc[0] == 105.0, got
    for col, value in want.items():
        assert abs(got[col].iloc[0] - value) <= 1e-9 * abs(value), (col, got[col].iloc[0], value)

    empty = core.dealer_exposures(one.iloc[0:0], pricing, _QA_TICKER)
    assert empty.empty and list(empty.columns) == ["expiry", "strike", *core.EXPOSURE_COLUMNS], empty
    print("dealer exposures: expiry day bounded and to the close, expired/no IV/no spot are zeros, one row, none")


def check_dealer_greeks_profile_is_the_gex_charts_twin():
    """The view draws GEX from `gamma_exposure_profile` and the other three from
    `dealer_greeks_profile`: on one chain at one moment the core's gex column
    for that expiry equals the GEX chart to the bit, so the four bars stand on
    the same model. And the chain's own ticker reaches the AM settlement rule:
    an SPX monthly the evening before is priced to the open, not the close."""
    from app import metrics
    from app import metrics_core as core

    rows = [(95, "call", .22, 900), (95, "put", .24, 3000), (100, "call", .2, 2500), (100, "put", .2, 2600),
            (105, "call", .19, 4000), (105, "put", .21, 700)]
    chain = pd.concat([_qa_chain(pd.Timedelta(days=9), rows),
                       _qa_chain(pd.Timedelta(days=9), rows).assign(expiry=pd.Timestamp("2027-01-15"))],
                      ignore_index=True)
    expiry = pd.Timestamp(_QA_CLOSE.date())
    gex = metrics.gamma_exposure_profile(chain, expiry)
    whole = metrics.dealer_exposures(chain, metrics.DEFAULT_PRICING)
    mine = whole[whole["expiry"] == expiry].reset_index(drop=True)
    assert gex["strike"].tolist() == mine["strike"].tolist()
    diff = float(np.abs(gex["gex"].to_numpy() - mine["gex"].to_numpy()).max())
    assert diff == 0.0, f"GEX chart and dealer exposures disagree by {diff}"

    at = pd.Timestamp("2026-11-19 18:00")                      # Thursday 13:00 ET
    monthly = pd.Timestamp("2026-11-20")                        # third Friday: SPX settles 09:30 ET
    spx = pd.DataFrame([dict(ticker="SPX", expiry=monthly, strike=k, option_type=t, underlying_price=6000.0,
                             collected_at=at, implied_volatility=.15, open_interest=1000)
                        for k in (5950.0, 6000.0, 6050.0) for t in ("call", "put")])
    got = metrics.dealer_greeks_profile(spx, monthly)
    by_open = core.dealer_exposures(spx, metrics.DEFAULT_PRICING, "SPX")
    by_close = core.dealer_exposures(spx.assign(ticker="SPY"), metrics.DEFAULT_PRICING, "SPY")
    for col in metrics.DEALER_GREEKS:
        assert np.array_equal(got[col].to_numpy(), by_open[col].to_numpy()), f"{col}: the AM rule was lost"
    assert not np.allclose(by_open["charm"], by_close["charm"]), "fixture cannot tell the open from the close"
    print("dealer greeks profile: GEX parity with the chart |delta| = 0, AM settlement reached")


def check_day_rows_follow_the_shared_core():
    """`day_summary.CODE_SHA` changes with every byte of the shared core (and of
    the two other formula files) — the trigger that makes the worker rebuild
    day rows after an upgrade of the core."""
    import shutil
    import tempfile
    from pathlib import Path

    from app import day_summary

    # Named here, not read from `_FORMULA_FILES`: the list itself is what is
    # under test, and a core dropped from it must fail this check.
    formula_files = ("metrics_core.py", "metrics.py", "day_summary.py")
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder)
        for name in formula_files:
            shutil.copy(day_summary._HERE / name, copy / name)
        real = day_summary._HERE
        try:
            day_summary._HERE = copy
            assert day_summary._code_sha() == day_summary.CODE_SHA, "the copy is not the running code"
            for name in formula_files:
                original = (copy / name).read_bytes()
                (copy / name).write_bytes(original + b"\n")
                changed = day_summary._code_sha()
                (copy / name).write_bytes(original)
                assert changed != day_summary.CODE_SHA, f"a change to {name} leaves CODE_SHA as it was"
        finally:
            day_summary._HERE = real
    print("CODE_SHA follows every byte of the shared core and the formula files")


def main():
    # Start from an empty database, like the other two suites already do. This
    # one did not, and got away with it only because nothing it left behind
    # collided with itself — until a check inserted a snapshot at a moment a
    # leftover registry row already described, and the failure surfaced as a
    # cardinality violation inside application code that was working correctly.
    reset = db.get_connection()
    testdb.truncate_all(reset)
    reset.close()

    # First, and empty again when it returns: it owns the whole watchlist.
    check_disk_estimate_counts_every_ticker_in_a_pass()
    check_timezone_database_is_available()
    check_years_to_expiry()
    check_greeks_respond_to_time()
    check_put_call_ratio_matches_sql()
    check_collector_isolation()
    check_watchlist_and_snapshot_dates()
    check_screener_expiry_awareness()
    check_provider_registry()
    check_metrics_core_is_pristine()
    check_env_file_stays_local()
    check_dividend_yield_defaults_to_the_old_model()
    check_iv_average_survives_a_contract_without_iv()
    check_pricing_inputs()
    check_unpriceable_contracts_are_skipped()
    check_contract_greeks_history_is_the_scalar_path_in_one_batch()
    check_contracts_backing_expiry()
    check_adjusted_contracts_do_not_break_collection()
    check_archiving_goes_through_the_registry()
    check_disk_estimate_respects_the_market_calendar()
    check_version_comes_from_the_changelog()
    check_hopeless_symbols_stop_being_asked_for()
    check_history_depth_is_known_before_the_chart()
    check_being_throttled_stops_the_whole_pass()
    check_suggestions_name_a_way_forward()
    check_the_directory_parse_survives_the_real_header()
    check_rollup_fixture_does_not_depend_on_the_weekday()
    check_the_collector_knows_about_holidays()
    check_symbols_the_source_will_not_serve_are_explained()
    check_the_batched_gex_path_returns_the_old_numbers()
    check_the_flip_is_the_crossing_by_the_money()
    check_a_grazing_crossing_is_not_a_flip()
    check_a_far_flip_is_no_flip()
    check_gamma_flip_is_repriced()
    check_gamma_flip_by_depth_is_each_prefix()
    check_normal_kernels_are_scipys()
    check_expiry_moment_cache_changes_nothing()
    check_expiry_moments_are_the_row_map()
    check_the_strike_count_actually_decides_what_is_drawn()
    check_the_solver_stands_aside_where_it_should()
    check_placeholder_iv_is_filled()
    check_expected_move_ignores_the_placeholder()
    check_a_stopped_collection_does_not_look_healthy()
    check_the_run_log_answers_how_collection_is_going()
    check_a_closed_market_is_not_a_failure()
    check_realized_volatility_is_stored_once_a_day_and_read_back()
    check_every_weather_state_has_its_picture()
    check_the_day_row_and_the_ladder()
    check_a_day_is_a_session_that_opened()
    check_day_summaries_are_written_and_filled_in()
    check_am_settled_expiry_moment()
    check_am_settlement_reaches_every_core_path()
    check_stored_chains_reach_the_am_rule()
    check_dealer_walls_side_and_window()
    check_dealer_exposures_in_one_greeks_batch()
    check_dealer_greeks_profile_is_one_expiry_of_the_core()
    check_dealer_exposures_match_an_independent_black_scholes()
    check_dealer_exposures_charm_horizon()
    check_dealer_exposures_at_the_edges()
    check_dealer_greeks_profile_is_the_gex_charts_twin()
    check_day_rows_follow_the_shared_core()
    print("\nALL UNIT CHECKS PASSED")

if __name__ == "__main__":
    main()
