"""V3.2 tests: engine rules, candle-based monitoring, caches, notifications,
state safety, performance maths, validator, dashboard/PWA files and the
GitHub helper script.

Everything is offline: network functions are patched and time is injected.
"""

import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import mcd_monitor as m          # noqa: E402
import validate_status as vs     # noqa: E402

UTC = timezone.utc
BASE_T = 1_800_000_000 // 300 * 300          # fixed, 5-minute aligned epoch
BULL = {k: "BULLISH" for k in ("d1", "h4", "h1", "m30", "m15")}
BEAR = {k: "BEARISH" for k in ("d1", "h4", "h1", "m30", "m15")}
CAL_OK = {
    "status": "FRESH", "source": "Finance Calendar API", "events": [],
    "updated_utc": "2026-01-01T00:00:00+00:00", "message": "ok",
}


# ============================================================
# FIXTURES
# ============================================================

def when(epoch):
    return datetime.fromtimestamp(epoch, UTC)


def candle(t, o, h, low, c):
    return {"t": t, "o": o, "h": h, "l": low, "c": c, "v": 0.0, "is_open": False}


def build_candles(last_t, n=130, body=(-0.4, 0.3), breakout=True):
    """A gentle uptrend; the final candle breaks the 20-bar high (a BUY)."""
    rows = []
    for i in range(n - 1):
        c = 2300 + 0.06 * i + math.sin(i / 2.5) * 0.5
        o = rows[-1]["c"] if rows else c - 0.1
        rows.append(candle(last_t - (n - 1 - i) * 300, o,
                           max(o, c) + 0.35, min(o, c) - 0.35, c))
    if breakout:
        hi20 = max(x["h"] for x in rows[-20:])
        o, c = hi20 + body[0], hi20 + body[1]
        rows.append(candle(last_t, o, c + 0.05, o - 0.1, c))
    else:
        c = 2300 + 0.06 * (n - 1) + math.sin((n - 1) / 2.5) * 0.5
        o = rows[-1]["c"]
        rows.append(candle(last_t, o, max(o, c) + 0.35, min(o, c) - 0.35, c))
    return rows


def mirror(rows, k=4600.0):
    return [candle(r["t"], k - r["o"], k - r["l"], k - r["h"], k - r["c"])
            for r in rows]


def quote_at(price, stamp_epoch, spread=0.14):
    return {"bid": price - spread / 2, "ask": price + spread / 2, "mid": price,
            "spread": spread, "timestamp": m.iso_epoch(stamp_epoch), "age": 0}


def book(bid, ask, stamp_epoch):
    return {"bid": bid, "ask": ask, "mid": (bid + ask) / 2, "spread": ask - bid,
            "timestamp": m.iso_epoch(stamp_epoch), "age": 0}


def mk_setup(side="BUY", entry=100.0, sl=98.0, tp=103.0,
             created_candle_t=BASE_T, **extra):
    setup = {
        "id": f"MCD-{side}-{created_candle_t}", "side": side, "status": "ACTIVE",
        "entry": entry, "sl": sl, "tp1": tp, "strategy": "BREAKOUT",
        "created_candle_t": created_candle_t,
        "created_utc": m.iso_epoch(created_candle_t + 300),
        "entered_utc": m.iso_epoch(created_candle_t + 320),
        "last_checked_quote_timestamp": None, "last_checked_candle_t": None,
    }
    setup.update(extra)
    return setup


def state_with(*setups):
    return m.ensure_state({
        "active_setups": [dict(s) for s in setups],
        "signal_history": [dict(s) for s in setups],
    })


def monitor(setup, candles=None, quote=None, at=None):
    state = state_with(setup)
    changed = m.monitor_active_setups(
        state, quote, candles, when(at if at is not None else BASE_T + 1200))
    return state, changed


class TmpDirCase(unittest.TestCase):
    """Runs each test inside its own empty working directory."""

    def setUp(self):
        self._old_cwd = os.getcwd()
        self._tmp = tempfile.mkdtemp(prefix="mcd-test-")
        os.chdir(self._tmp)

    def tearDown(self):
        os.chdir(self._old_cwd)
        shutil.rmtree(self._tmp, ignore_errors=True)

    def status(self):
        return json.loads(Path("signal_status.json").read_text(encoding="utf-8"))

    def state(self):
        return json.loads(Path(".mcd_signal_state.json").read_text(encoding="utf-8"))

    def run_main(self, candles=None, price=None, run_epoch=None, trend="BULLISH",
                 calendar=None, topic="", defer=False, notify_result=True,
                 quote=None, quote_error=None, bars_error=None, spread=0.14):
        run_epoch = run_epoch if run_epoch is not None else candles[-1]["t"] + 320
        if quote is None and quote_error is None:
            quote = quote_at(price if price is not None else candles[-1]["c"],
                             run_epoch, spread)
        trend_fn = (lambda interval: trend) if isinstance(trend, str) \
            else (lambda interval: trend[interval])
        self.mocks = {
            "get_quote": MagicMock(return_value=quote) if quote_error is None
            else MagicMock(side_effect=quote_error),
            "get_bars": MagicMock(return_value=candles) if bars_error is None
            else MagicMock(side_effect=bars_error),
            "get_trend": MagicMock(side_effect=trend_fn),
            "fetch_economic_calendar": MagicMock(return_value=calendar or CAL_OK),
            "notify": MagicMock(return_value=notify_result),
        }
        with patch.multiple(m, NTFY_TOPIC=topic, DEFER_NOTIFY=defer, **self.mocks), \
                patch.object(m, "now", return_value=when(run_epoch)):
            m.main()
        return self.status(), self.state()


# ============================================================
# SIGNAL ENGINE
# ============================================================

class EngineTests(unittest.TestCase):

    def test_clean_breakout_scores_ten_when_everything_agrees(self):
        r = m.evaluate(build_candles(BASE_T), BULL)
        self.assertEqual((r["signal"], r["strategy"]), ("BUY", "BREAKOUT"))
        self.assertEqual(r["score"], 10)
        self.assertEqual(r["quality"], "STRONG (A)")
        self.assertIsNone(r["blocked_by"])
        self.assertLess(r["sl"], r["entry"])
        self.assertAlmostEqual(r["tp1"] - r["entry"], (r["entry"] - r["sl"]) * m.TP_R)

    def test_sell_mirror_is_symmetric(self):
        r = m.evaluate(mirror(build_candles(BASE_T)), BEAR)
        self.assertEqual((r["signal"], r["score"]), ("SELL", 10))
        self.assertGreater(r["sl"], r["entry"])
        self.assertLess(r["tp1"], r["entry"])

    def test_h1_against_the_signal_blocks_it(self):
        r = m.evaluate(build_candles(BASE_T), dict(BULL, h1="BEARISH"))
        self.assertEqual((r["signal"], r["blocked_by"]), ("WAIT", "HTF"))
        self.assertIn("H1", r["reason"])

    def test_m15_against_the_signal_blocks_it(self):
        r = m.evaluate(build_candles(BASE_T), dict(BULL, m15="BEARISH"))
        self.assertEqual((r["signal"], r["blocked_by"]), ("WAIT", "HTF"))
        self.assertIn("M15", r["reason"])

    def test_missing_trend_data_does_not_count_as_confirmation(self):
        unknown = {k: "UNKNOWN" for k in BULL}
        r = m.evaluate(build_candles(BASE_T), unknown)
        self.assertEqual((r["signal"], r["blocked_by"]), ("WAIT", "HTF"))
        ok, note = m.htf_check("BUY", dict(unknown, d1="BULLISH"))
        self.assertFalse(ok)
        self.assertIn("1/5", note)

    def test_more_timeframes_against_than_for_blocks_it(self):
        trends = {"d1": "BEARISH", "h4": "BEARISH", "h1": "BULLISH",
                  "m30": "BEARISH", "m15": "BULLISH"}
        self.assertFalse(m.htf_check("BUY", trends)[0])                       # 2 for, 3 against
        self.assertTrue(m.htf_check("BUY", dict(trends, m30="FLAT"))[0])      # 2 for, 2 against: tie is allowed
        self.assertTrue(m.htf_check("BUY", dict(trends, d1="FLAT", h4="FLAT"))[0])  # 2 for, 1 against

    def test_score_is_not_padded_by_mandatory_conditions(self):
        """Old score: any valid setup was already >= 7 for free. With flat HTF
        and only the candle factors the score must stay low (4 + 0 + 3)."""
        flat = {k: "FLAT" for k in BULL}
        r = m.evaluate(build_candles(BASE_T), flat)
        self.assertEqual(r["buy_score"], 7)          # 4 votes + breakout + body + close
        self.assertEqual(r["sell_score"], 0)
        self.assertEqual(r["blocked_by"], "HTF")     # but the HTF gate stops it

    def test_min_score_now_filters(self):
        with patch.object(m, "MIN_SCORE", 11):
            r = m.evaluate(build_candles(BASE_T), BULL)
        self.assertEqual((r["signal"], r["blocked_by"]), ("WAIT", "SCORE"))
        self.assertIn("10/10 < 11", r["reason"])

    def test_wait_reason_is_specific_not_a_placeholder(self):
        r = m.evaluate(build_candles(BASE_T, breakout=False), BULL)
        self.assertEqual(r["signal"], "WAIT")
        self.assertNotEqual(r["reason"], "Menunggu data.")
        self.assertTrue(r["reason"].startswith("WAIT"))
        self.assertIsNotNone(r["blocked_by"])

    def test_oversized_candle_is_blocked_as_extended(self):
        r = m.evaluate(build_candles(BASE_T, body=(-0.4, 1.4)), BULL)
        self.assertEqual((r["signal"], r["blocked_by"]), ("WAIT", "EXTENSION"))

    def test_session_average_is_anchored_at_gold_day_start(self):
        day = int(datetime(2026, 12, 1, tzinfo=UTC).timestamp())
        # last candle 00:20 UTC: 29 bars since the 22:00 UTC anchor
        rows = [candle(day - 3 * 3600 + i * 300, 100, 101, 99, 100.5) for i in range(40)]
        _, method = m.session_vwap(rows)
        self.assertEqual(method, "EQUAL_WEIGHT_FALLBACK")
        # last candle 22:25 UTC: only 6 bars in the new session -> rolling window
        rows = [candle(day - 2 * 3600 + i * 300, 100, 101, 99, 100.5)
                for i in range(12 * 3 + 6)][: 12 * 3 + 6]
        start = day + 22 * 3600 - 30 * 300
        rows = [candle(start + i * 300, 100, 101, 99, 100.5) for i in range(36)]
        self.assertEqual(rows[-1]["t"], day + 22 * 3600 + 5 * 300)
        _, method = m.session_vwap(rows)
        self.assertEqual(method, "EQUAL_WEIGHT_FALLBACK_ROLLING")

    def test_session_average_uses_volume_when_present(self):
        rows = [candle(BASE_T + i * 300, 100, 101, 99, 100) for i in range(20)]
        for i, row in enumerate(rows):
            row["v"] = 1.0 if i < 19 else 1000.0
            row["c"] = 100.0 if i < 19 else 110.0
            row["h"] = max(row["h"], row["c"])
        value, method = m.session_vwap(rows)
        self.assertTrue(method.startswith("VOLUME_WEIGHTED"))
        self.assertGreater(value, 105)       # dominated by the heavy candle


# ============================================================
# EXECUTION GATES
# ============================================================

class GateTests(unittest.TestCase):

    def setUp(self):
        self.candles = build_candles(BASE_T)
        self.last = self.candles[-1]
        self.run_time = when(BASE_T + 320)
        self.news = {"blocks_signal": False, "message": ""}

    def candidate(self):
        return m.evaluate(self.candles, BULL)

    def gate(self, result, quote, state=None, news=None):
        state = state or m.ensure_state({})
        setup = m.apply_gates(result, quote, news or self.news, state,
                              self.last, self.run_time)
        return setup, result, state

    def test_clean_candidate_becomes_a_setup_priced_at_the_ask(self):
        result = self.candidate()
        signal_close = result["entry"]
        quote = quote_at(signal_close, BASE_T + 320)
        setup, result, _ = self.gate(result, quote)
        self.assertIsNotNone(setup)
        self.assertAlmostEqual(setup["entry"], quote["ask"])
        self.assertAlmostEqual(setup["signal_close"], signal_close)
        risk = setup["entry"] - setup["sl"]
        self.assertAlmostEqual(setup["risk_distance"], risk)
        self.assertAlmostEqual(setup["tp1"], setup["entry"] + risk * m.TP_R)
        self.assertEqual(setup["score_ver"], m.SCORE_VERSION)
        self.assertEqual(setup["id"], f"MCD-BUY-{self.last['t']}")
        self.assertEqual(setup["entered_utc"], m.iso(self.run_time))
        self.assertEqual(setup["expires_utc"],
                         m.iso_epoch(BASE_T + 320 + m.SETUP_MAX_AGE_MIN * 60))

    def test_sell_is_priced_at_the_bid(self):
        self.candles = mirror(self.candles)
        self.last = self.candles[-1]
        result = m.evaluate(self.candles, BEAR)
        quote = quote_at(result["entry"], BASE_T + 320)
        setup, _, _ = self.gate(result, quote)
        self.assertAlmostEqual(setup["entry"], quote["bid"])
        self.assertAlmostEqual(setup["tp1"], setup["entry"] - (setup["sl"] - setup["entry"]) * m.TP_R)

    def test_chasing_beyond_the_drift_limit_is_blocked(self):
        result = self.candidate()
        atr = result["atr14"]
        quote = quote_at(result["entry"] + 0.45 * atr, BASE_T + 320)
        setup, result, _ = self.gate(result, quote)
        self.assertIsNone(setup)
        self.assertEqual((result["signal"], result["blocked_by"]), ("WAIT", "DRIFT"))
        self.assertEqual(result["strategy"], "NO CHASE")
        self.assertIsNone(result["entry"])

    def test_small_drift_is_allowed_and_old_limit_would_not_have_blocked_it(self):
        result = self.candidate()
        atr = result["atr14"]
        self.assertGreater(m.MAX_ENTRY_DRIFT_ATR, 0.2)
        self.assertLess(m.MAX_ENTRY_DRIFT_ATR, 0.5)      # was 1.2
        quote = quote_at(result["entry"] + 0.2 * atr, BASE_T + 320)
        setup, _, _ = self.gate(result, quote)
        self.assertIsNotNone(setup)

    def test_price_moving_against_the_signal_is_blocked_too(self):
        result = self.candidate()
        quote = quote_at(result["entry"] - 0.5 * result["atr14"], BASE_T + 320)
        setup, result, _ = self.gate(result, quote)
        self.assertIsNone(setup)
        self.assertEqual(result["blocked_by"], "DRIFT")

    def test_geometry_blocks_when_price_is_through_the_stop(self):
        result = self.candidate()
        quote = quote_at(result["sl"] - 0.5, BASE_T + 320)
        with patch.object(m, "MAX_ENTRY_DRIFT_ATR", 50):
            setup, result, _ = self.gate(result, quote)
        self.assertIsNone(setup)
        self.assertEqual(result["blocked_by"], "GEOMETRY")

    def test_wide_spread_is_blocked(self):
        result = self.candidate()
        # a spread of 0.3 moves the ask only 0.15 from the close (inside the drift limit)
        # but is wider than 15% of the ~1.3 stop distance
        quote = quote_at(result["entry"], BASE_T + 320, spread=0.3)
        setup, result, _ = self.gate(result, quote)
        self.assertIsNone(setup)
        self.assertEqual(result["blocked_by"], "SPREAD")

    def test_news_lock_blocks_new_setups(self):
        result = self.candidate()
        quote = quote_at(result["entry"], BASE_T + 320)
        news = {"blocks_signal": True, "message": "NEWS LOCK: US CPI"}
        setup, result, _ = self.gate(result, quote, news=news)
        self.assertIsNone(setup)
        self.assertEqual((result["strategy"], result["blocked_by"]), ("NEWS FILTER", "NEWS"))
        self.assertEqual(result["reason"], "NEWS LOCK: US CPI")

    def test_only_one_setup_per_side_and_two_in_total(self):
        quote = quote_at(self.candidate()["entry"], BASE_T + 320)

        state = state_with(mk_setup("BUY", created_candle_t=BASE_T - 3000))
        setup, result, _ = self.gate(self.candidate(), quote, state)
        self.assertIsNone(setup)
        self.assertEqual(result["blocked_by"], "ACTIVE_LIMIT")

        state = state_with(mk_setup("SELL", entry=2300, sl=2302, tp=2297,
                                    created_candle_t=BASE_T - 3000))
        setup, _, _ = self.gate(self.candidate(), quote, state)
        self.assertIsNotNone(setup, "the opposite side may run next to it")

        with patch.object(m, "MAX_ACTIVE_SETUPS", 1):
            setup, result, _ = self.gate(self.candidate(), quote, state)
        self.assertIsNone(setup)
        self.assertEqual(result["blocked_by"], "ACTIVE_LIMIT")

    def test_same_candle_that_is_already_active_keeps_its_recorded_levels(self):
        result = self.candidate()
        recorded = mk_setup("BUY", entry=2305.5, sl=2303.5, tp=2308.5,
                            created_candle_t=self.last["t"])
        state = state_with(recorded)
        quote = quote_at(result["entry"], BASE_T + 400)
        setup, result, _ = self.gate(result, quote, state)
        self.assertIsNone(setup, "never record the same candle twice")
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual((result["entry"], result["sl"], result["tp1"]),
                         (2305.5, 2303.5, 2308.5))

    def test_same_candle_that_already_closed_is_not_shown_as_live(self):
        result = self.candidate()
        closed = mk_setup("BUY", created_candle_t=self.last["t"], status="SL_HIT")
        state = m.ensure_state({"signal_history": [closed]})
        quote = quote_at(result["entry"], BASE_T + 400)
        setup, result, _ = self.gate(result, quote, state)
        self.assertIsNone(setup)
        self.assertEqual((result["signal"], result["blocked_by"]), ("WAIT", "DUPLICATE"))


# ============================================================
# TP / SL / EXPIRY MONITORING
# ============================================================

class MonitorTests(unittest.TestCase):

    def test_tp_is_detected_on_the_candle_high_and_paid_at_the_target(self):
        candles = [
            candle(BASE_T, 100, 100.2, 89, 95),             # the signal candle: ignored
            candle(BASE_T + 300, 100, 101, 99.5, 100.5),
            candle(BASE_T + 600, 100.5, 103.2, 100.4, 103.0),
        ]
        state, changed = monitor(mk_setup(), candles)
        s = changed[0]
        self.assertEqual((s["status"], s["exit_price"], s["exit_source"]),
                         ("TP_HIT", 103.0, "CANDLE"))
        self.assertEqual(s["r_multiple"], 1.5)
        self.assertEqual(s["closed_utc"], m.iso_epoch(BASE_T + 900))
        self.assertEqual(state["active_setups"], [])

    def test_the_signal_candle_itself_never_closes_the_setup(self):
        state, changed = monitor(mk_setup(), [candle(BASE_T, 100, 110, 80, 95)])
        self.assertEqual(changed, [])
        self.assertEqual(len(state["active_setups"]), 1)

    def test_sl_is_detected_on_the_candle_low(self):
        state, changed = monitor(mk_setup(), [candle(BASE_T + 300, 100, 100.5, 97.9, 98.5)])
        s = changed[0]
        self.assertEqual((s["status"], s["exit_price"], s["exit_price_type"]),
                         ("SL_HIT", 98.0, "LEVEL"))
        self.assertEqual(s["r_multiple"], -1.0)

    def test_sell_side_mirrors_buy_side(self):
        sell = mk_setup("SELL", entry=100, sl=102, tp=97)
        _, changed = monitor(sell, [candle(BASE_T + 300, 100, 102.1, 99.9, 101)])
        self.assertEqual((changed[0]["status"], changed[0]["r_multiple"]), ("SL_HIT", -1.0))
        _, changed = monitor(sell, [candle(BASE_T + 300, 100, 100.5, 96.9, 97.2)])
        self.assertEqual((changed[0]["status"], changed[0]["r_multiple"]), ("TP_HIT", 1.5))

    def test_both_levels_in_one_candle_is_recorded_as_a_loss(self):
        _, changed = monitor(mk_setup(), [candle(BASE_T + 300, 100, 103.5, 97.5, 100)])
        self.assertEqual(changed[0]["status"], "SL_HIT")
        self.assertTrue(changed[0]["ambiguous_bar"])
        self.assertEqual(changed[0]["r_multiple"], -1.0)

    def test_gap_through_the_stop_is_priced_at_the_open(self):
        _, changed = monitor(mk_setup(), [candle(BASE_T + 300, 96.5, 97.0, 96.0, 96.8)])
        s = changed[0]
        self.assertEqual((s["exit_price"], s["exit_price_type"]), (96.5, "GAP_OPEN"))
        self.assertEqual(s["r_multiple"], -1.75)
        sell = mk_setup("SELL", entry=100, sl=102, tp=97)
        _, changed = monitor(sell, [candle(BASE_T + 300, 103.5, 104, 103.1, 103.7)])
        self.assertEqual(changed[0]["r_multiple"], -1.75)

    def test_gap_past_the_target_is_credited_at_the_target_only(self):
        _, changed = monitor(mk_setup(), [candle(BASE_T + 300, 104, 105, 103.5, 104.5)])
        self.assertEqual((changed[0]["exit_price"], changed[0]["r_multiple"]), (103.0, 1.5))

    def test_a_late_run_still_finds_a_touch_that_price_has_since_left(self):
        """The old monitor compared ONE sampled quote with the levels, so a dip
        to the stop that recovered before the (late) run was never seen."""
        candles = [
            candle(BASE_T + 300, 100, 100.4, 97.9, 99.0),     # touched the stop
            candle(BASE_T + 600, 99.0, 101.0, 98.8, 100.8),   # recovered
        ]
        quote = quote_at(100.8, BASE_T + 1000)
        state, changed = monitor(mk_setup(), candles, quote)
        self.assertEqual(changed[0]["status"], "SL_HIT")
        self.assertEqual(changed[0]["closed_utc"], m.iso_epoch(BASE_T + 600))

    def test_only_the_first_event_counts(self):
        candles = [
            candle(BASE_T + 300, 100, 103.5, 99.5, 103),       # TP first
            candle(BASE_T + 600, 103, 103.2, 90, 91),          # later crash: irrelevant
        ]
        _, changed = monitor(mk_setup(), candles)
        self.assertEqual(changed[0]["status"], "TP_HIT")

    def test_the_forming_candle_is_covered_by_the_sampled_quote(self):
        state, changed = monitor(mk_setup(), [], book(97.6, 97.9, BASE_T + 400))
        s = changed[0]
        self.assertEqual((s["status"], s["exit_price"], s["exit_source"]),
                         ("SL_HIT", 97.6, "QUOTE"))
        self.assertEqual(s["r_multiple"], -1.2)
        self.assertEqual(s["exit_quote_utc"], m.iso_epoch(BASE_T + 400))
        _, changed = monitor(mk_setup(), [], book(103.4, 103.6, BASE_T + 400))
        self.assertEqual((changed[0]["status"], changed[0]["exit_price"]), ("TP_HIT", 103.0))
        sell = mk_setup("SELL", entry=100, sl=102, tp=97)
        _, changed = monitor(sell, [], book(102.3, 102.5, BASE_T + 400))
        self.assertEqual((changed[0]["status"], changed[0]["exit_price"]), ("SL_HIT", 102.5))

    def test_buy_uses_the_bid_and_sell_uses_the_ask(self):
        q = {"bid": 97.9, "ask": 99.0, "mid": 98.5, "spread": 1.1,
             "timestamp": m.iso_epoch(BASE_T + 400), "age": 0}
        _, changed = monitor(mk_setup("BUY"), [], q)
        self.assertEqual(changed[0]["status"], "SL_HIT")          # bid <= sl
        sell = mk_setup("SELL", entry=100, sl=102, tp=97)
        q = {"bid": 100.5, "ask": 102.0, "mid": 101.2, "spread": 1.5,
             "timestamp": m.iso_epoch(BASE_T + 400), "age": 0}
        _, changed = monitor(sell, [], q)
        self.assertEqual(changed[0]["status"], "SL_HIT")          # ask >= sl

    def test_a_setup_expires_instead_of_living_for_days(self):
        life = m.SETUP_MAX_AGE_MIN * 60
        entered = BASE_T + 320
        expires = entered + life
        candles = [candle(BASE_T + 300 * i, 100.2, 100.8, 99.6, 100.4)
                   for i in range(1, 38)]
        candles.append(candle(expires - 200, 100.4, 110.0, 100.0, 109.0))   # closes after expiry
        in_life = [c for c in candles if c["t"] + 300 <= expires]
        self.assertLess(len(in_life), len(candles))
        state, changed = monitor(mk_setup(), candles, None, at=expires + 120)
        s = changed[0]
        self.assertEqual((s["status"], s["exit_source"]), ("EXPIRED", "EXPIRY"))
        self.assertEqual(s["exit_price"], in_life[-1]["c"])
        self.assertEqual(s["r_multiple"], 0.2)
        self.assertEqual(s["closed_utc"], m.iso_epoch(expires))
        self.assertEqual(state["active_setups"], [])

    def test_expiry_without_candles_is_marked_at_the_quote(self):
        expires = BASE_T + 320 + m.SETUP_MAX_AGE_MIN * 60
        q = quote_at(100.5, expires + 50)
        _, changed = monitor(mk_setup(), [], q, at=expires + 60)
        self.assertEqual(changed[0]["status"], "EXPIRED")
        self.assertEqual(changed[0]["exit_price"], q["bid"])

    def test_without_any_price_an_expired_setup_waits_rather_than_guessing(self):
        expires = BASE_T + 320 + m.SETUP_MAX_AGE_MIN * 60
        state, changed = monitor(mk_setup(), [], None, at=expires + 60)
        self.assertEqual(changed, [])
        self.assertEqual(len(state["active_setups"]), 1)

    def test_a_quote_after_expiry_cannot_score_a_late_win(self):
        expires = BASE_T + 320 + m.SETUP_MAX_AGE_MIN * 60
        q = quote_at(105.0, expires + 50)                      # far above TP
        _, changed = monitor(mk_setup(), [], q, at=expires + 60)
        self.assertEqual(changed[0]["status"], "EXPIRED")

    def test_candles_are_not_replayed_twice(self):
        setup = mk_setup()
        state = state_with(setup)
        quiet = [candle(BASE_T + 300, 100, 100.8, 99.5, 100.4)]
        self.assertEqual(m.monitor_active_setups(state, None, quiet, when(BASE_T + 700)), [])
        self.assertEqual(state["active_setups"][0]["last_checked_candle_t"], BASE_T + 300)
        # same candle again, but pretend it now shows a hit: must be ignored
        hit = [candle(BASE_T + 300, 100, 105, 99.5, 104)]
        self.assertEqual(m.monitor_active_setups(state, None, hit, when(BASE_T + 800)), [])
        hit.append(candle(BASE_T + 600, 100.4, 103.5, 100.3, 103.2))
        changed = m.monitor_active_setups(state, None, hit, when(BASE_T + 1000))
        self.assertEqual(changed[0]["status"], "TP_HIT")

    def test_the_same_quote_is_not_evaluated_twice(self):
        state = state_with(mk_setup())
        q = quote_at(100.5, BASE_T + 400)
        m.monitor_active_setups(state, q, [], when(BASE_T + 410))
        self.assertEqual(state["active_setups"][0]["last_checked_quote_timestamp"], q["timestamp"])

    def test_a_malformed_setup_is_kept_not_crashed_on(self):
        state = {"active_setups": [mk_setup(sl="oops"), "junk", {"status": "ACTIVE", "side": "HOLD"}],
                 "signal_history": []}
        changed = m.monitor_active_setups(state, None, [], when(BASE_T + 400))
        self.assertEqual(changed, [])
        self.assertEqual(len(state["active_setups"]), 1)

    def test_legacy_active_row_without_candle_time_uses_its_creation_time(self):
        legacy = mk_setup()
        for key in ("created_candle_t", "entered_utc"):
            legacy.pop(key)
        candles = [candle(BASE_T, 100, 100.4, 90, 95),         # before the setup: ignored
                   candle(BASE_T + 300, 100, 103.2, 99.8, 103)]
        _, changed = monitor(legacy, candles)
        self.assertEqual(changed[0]["status"], "TP_HIT")


# ============================================================
# NEWS CALENDAR
# ============================================================

class NewsTests(unittest.TestCase):

    def test_short_keywords_match_whole_words_only(self):
        for name in ("US PPI", "Core PCE Price Index", "FOMC Meeting Minutes",
                     "Fed Chair Powell Speaks", "ISM Manufacturing PMI",
                     "Non-Farm Payrolls", "GDP Growth Rate QoQ", "CPI YoY"):
            self.assertTrue(m.is_news_event(name), name)
        for name in ("Shipping Cost Index", "Organism Report", "Federation Cup",
                     "Opinion Poll", "Housing Starts"):
            self.assertFalse(m.is_news_event(name), name)

    def calendar_for(self, **times):
        item = {"title": "US CPI", "impact": "high", "country": "US"}
        item.update(times)
        with patch.object(m, "get_json", return_value={"events": [item]}):
            return m.fetch_economic_calendar()["events"]

    def test_a_utc_field_without_offset_is_read_as_utc(self):
        ev = self.calendar_for(release_at_utc="2026-10-22 12:30:00")[0]
        self.assertEqual(ev["date"], "2026-10-22T12:30:00+00:00")
        self.assertTrue(ev["time_known"])

    def test_a_local_field_without_offset_is_read_as_malaysia_time(self):
        ev = self.calendar_for(time_local="2026-10-22T20:30:00")[0]
        self.assertEqual(ev["date"], "2026-10-22T12:30:00+00:00")

    def test_explicit_offsets_are_respected(self):
        ev = self.calendar_for(release_at_utc="2026-10-22T12:30:00Z")[0]
        self.assertEqual(ev["date"], "2026-10-22T12:30:00+00:00")

    def test_a_date_without_a_time_cannot_lock_a_window(self):
        ev = self.calendar_for(date="2026-10-22")[0]
        self.assertFalse(ev["time_known"])
        self.assertEqual(ev["date"], "2026-10-21T16:00:00+00:00")        # midnight MYT
        fixed = datetime(2026, 10, 21, 16, 0, tzinfo=UTC)               # exactly then
        cal = {"status": "FRESH", "events": [ev]}
        with patch.object(m, "now", return_value=fixed):
            self.assertFalse(m.news_lock(cal)["blocks_signal"])

    def test_a_dated_event_with_a_time_still_locks(self):
        ev = self.calendar_for(release_at_utc="2026-10-22T12:30:00Z")[0]
        cal = {"status": "FRESH", "events": [ev]}
        with patch.object(m, "now", return_value=datetime(2026, 10, 22, 12, 10, tzinfo=UTC)):
            lock = m.news_lock(cal)
        self.assertTrue(lock["blocks_signal"])
        self.assertEqual(lock["minutes_to_event"], 20)

    def test_calendar_is_cached_and_refetched_after_an_hour(self):
        state = {}
        run = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
        fetch = MagicMock(return_value=dict(CAL_OK, updated_utc=m.iso(run)))
        with patch.object(m, "fetch_economic_calendar", fetch):
            first = m.get_calendar(state, run)
            again = m.get_calendar(state, run.replace(minute=40))
            later = m.get_calendar(state, run.replace(hour=11, minute=5))
        self.assertEqual(fetch.call_count, 2)
        self.assertNotIn("from_cache", first)
        self.assertTrue(again["from_cache"])
        self.assertEqual(again["cache_age_minutes"], 40)
        self.assertNotIn("from_cache", later)

    def test_failed_fetch_falls_back_to_the_cached_calendar(self):
        run = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
        event = {"date": "2026-12-02T10:30:00+00:00", "event": "US CPI", "time_known": True}
        state = {"calendar_cache": {"fetched_utc": m.iso(run), "calendar": dict(CAL_OK, events=[event])}}
        failing = MagicMock(return_value={"status": "ERROR", "events": [], "message": "down"})
        with patch.object(m, "fetch_economic_calendar", failing):
            out = m.get_calendar(state, run.replace(hour=12))          # 2 h later
        self.assertEqual(out["status"], "FRESH")
        self.assertTrue(out["from_cache"])
        self.assertIn("cache", out["message"])
        self.assertEqual(out["events"], [event])
        with patch.object(m, "now", return_value=run.replace(minute=15)):
            self.assertTrue(m.news_lock(out)["blocks_signal"])

    def test_a_cache_that_is_too_old_is_not_trusted(self):
        run = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
        state = {"calendar_cache": {"fetched_utc": m.iso(run), "calendar": dict(CAL_OK)}}
        failing = MagicMock(return_value={"status": "ERROR", "events": [], "message": "down"})
        later = run.replace(day=6)                                      # 4 days
        with patch.object(m, "fetch_economic_calendar", failing):
            out = m.get_calendar(state, later)
        self.assertEqual(out["status"], "ERROR")
        self.assertEqual(m.news_lock(out)["status"], "CALENDAR_ERROR")


# ============================================================
# HIGHER-TIMEFRAME CACHE
# ============================================================

class TrendCacheTests(unittest.TestCase):

    def test_each_timeframe_is_refetched_only_when_its_ttl_has_passed(self):
        state, calls = {}, []

        def fake(interval):
            calls.append(interval)
            return "BULLISH"

        with patch.object(m, "get_trend", side_effect=fake):
            first = m.resolve_trends(state, BASE_T)
            self.assertEqual(sorted(calls), ["15m", "1d", "1h", "30m", "4h"])
            self.assertEqual(first, BULL)

            calls.clear()
            m.resolve_trends(state, BASE_T + 300)
            self.assertEqual(calls, [])

            m.resolve_trends(state, BASE_T + 900)
            self.assertEqual(calls, ["15m"])

            calls.clear()
            m.resolve_trends(state, BASE_T + 3600)
            self.assertEqual(sorted(calls), ["15m", "1h", "30m", "4h"])      # d1 still cached

            calls.clear()
            m.resolve_trends(state, BASE_T + 10800)
            self.assertIn("1d", calls)

    def test_a_failed_refresh_keeps_a_recent_value_then_gives_up(self):
        state = {}
        with patch.object(m, "get_trend", return_value="BEARISH"):
            m.resolve_trends(state, BASE_T)
        with patch.object(m, "get_trend", side_effect=RuntimeError("quota")):
            soon = m.resolve_trends(state, BASE_T + 1000)       # m15 expired, stale OK
            self.assertEqual(soon["m15"], "BEARISH")
            old = m.resolve_trends(state, BASE_T + 840 * 3 + 5)
            self.assertEqual(old["m15"], "UNKNOWN")             # too old to trust
            self.assertEqual(old["d1"], "BEARISH")              # d1 ttl is far longer

    def test_unknown_results_are_not_cached(self):
        state = {}
        with patch.object(m, "get_trend", return_value="UNKNOWN") as fake:
            m.resolve_trends(state, BASE_T)
            m.resolve_trends(state, BASE_T + 300)
        self.assertEqual(fake.call_count, 10)
        self.assertEqual(state["trend_cache"], {})

    def test_a_full_day_of_runs_stays_inside_the_free_quota(self):
        """288 runs/day. Old design: 6 credits each = 1,728. Free plan: 800."""
        tmp = tempfile.mkdtemp(prefix="mcd-credit-")
        old = os.getcwd()
        os.chdir(tmp)
        try:
            bars, trend, calendar = MagicMock(), MagicMock(return_value="BULLISH"), MagicMock(return_value=CAL_OK)
            for step in range(288):
                run_epoch = BASE_T + step * 300 + 20
                candles = build_candles(run_epoch - 20 - 300, breakout=False)
                bars.return_value = candles
                quote = quote_at(candles[-1]["c"], run_epoch)
                with patch.multiple(m, get_quote=MagicMock(return_value=quote), get_bars=bars,
                                    get_trend=trend, fetch_economic_calendar=calendar,
                                    notify=MagicMock(return_value=True), NTFY_TOPIC="",
                                    DEFER_NOTIFY=False), \
                        patch.object(m, "now", return_value=when(run_epoch)):
                    m.main()
            credits = bars.call_count + trend.call_count
            self.assertEqual(bars.call_count, 288)
            self.assertLess(credits, 600, f"{credits} credits/day")
            self.assertLess(credits, 800)
            self.assertLessEqual(calendar.call_count, 25)
        finally:
            os.chdir(old)
            shutil.rmtree(tmp, ignore_errors=True)


# ============================================================
# PERFORMANCE
# ============================================================

class PerformanceTests(unittest.TestCase):

    def rows(self):
        return [
            {"id": "1", "side": "BUY", "status": "TP_HIT", "strategy": "Breakout", "score": 9,
             "score_ver": 2, "entry": 100, "sl": 98, "tp1": 103, "r_multiple": 1.5},
            {"id": "2", "side": "SELL", "status": "SL_HIT", "strategy": "BREAKOUT", "score": 6,
             "score_ver": 2, "entry": 100, "sl": 102, "tp1": 97, "r_multiple": -1.75},
            {"id": "3", "side": "BUY", "status": "EXPIRED", "strategy": "BREAKOUT", "score": 7,
             "score_ver": 2, "entry": 100, "sl": 98, "tp1": 103, "r_multiple": 0.2},
            {"id": "4", "side": "BUY", "status": "TP_HIT", "strategy": "Engulfing", "score": 10,
             "entry": 200, "sl": 196, "tp1": 206},                         # legacy-style, no r_multiple
            {"id": "5", "side": "SELL", "status": "TP_HIT", "quality_flag": m.LEGACY_FLAG,
             "entry": 100, "sl": 102, "tp1": 97},
            {"id": "6", "side": "BUY", "status": "ACTIVE"},
        ]

    def test_counts_rates_and_r(self):
        p = m.calculate_performance(self.rows())
        self.assertEqual((p["total_entries"], p["active_entries"]), (6, 1))
        self.assertEqual((p["tp_hits"], p["sl_hits"], p["expired_entries"]), (2, 1, 1))
        self.assertEqual(p["decided_entries"], 3)
        self.assertAlmostEqual(p["win_rate_percent"], 66.67)
        self.assertEqual(p["excluded_stale_entries"], 1)
        # R: 1.5, -1.75, 0.2 (expired counted at its marked result), 1.5 (derived)
        self.assertAlmostEqual(p["avg_r"], round((1.5 - 1.75 + 0.2 + 1.5) / 4, 3))
        self.assertAlmostEqual(p["total_r"], 1.45)
        self.assertEqual(p["break_even_win_rate_percent"], 40.0)
        self.assertTrue(p["sample_warning"])

    def test_money_is_price_distance_times_one_ounce(self):
        p = m.calculate_performance(self.rows())
        # winners: 1.5*2 + 1.5*4 + 0.2*2 ; loser: 1.75*2
        self.assertAlmostEqual(p["gross_profit_usd_001"], 3.0 + 6.0 + 0.4)
        self.assertAlmostEqual(p["gross_loss_usd_001"], 3.5)
        self.assertAlmostEqual(p["net_usd_001"], 5.9)

    def test_breakdowns(self):
        p = m.calculate_performance(self.rows())
        self.assertEqual(p["by_side"]["BUY"]["n"], 3)
        self.assertEqual(p["by_side"]["SELL"]["sl"], 1)
        self.assertEqual(sorted(p["by_strategy"]), ["BREAKOUT", "ENGULFING"])      # case-insensitive
        # only rows scored by the V3.2 model are bucketed
        self.assertEqual(p["by_score"]["8-10"]["n"], 1)
        self.assertEqual(p["by_score"]["6-7"]["n"], 2)
        self.assertNotIn("10", p["by_score"])

    def test_empty_history(self):
        p = m.calculate_performance([])
        self.assertIsNone(p["win_rate_percent"])
        self.assertIsNone(p["avg_r"])
        self.assertIsNone(p["win_rate_ci95"])
        self.assertEqual(p["by_side"]["BUY"]["n"], 0)

    def test_wilson_interval(self):
        lo, hi = m.wilson_interval(30, 61)
        self.assertTrue(36.5 <= lo <= 38.0 and 61.0 <= hi <= 62.5, (lo, hi))
        self.assertIsNone(m.wilson_interval(0, 0))
        self.assertEqual(m.wilson_interval(5, 5)[1], 100.0)
        self.assertEqual(m.wilson_interval(0, 5)[0], 0.0)

    def test_legacy_rows_settled_after_their_own_lifetime_are_excluded(self):
        history = [
            {"id": "a", "status": "TP_HIT", "created_utc": "2026-10-21T10:20:00+00:00",
             "closed_utc": "2026-10-30T16:07:08+00:00"},
            {"id": "b", "status": "SL_HIT", "created_utc": "2026-10-21T13:20:00+00:00",
             "closed_utc": "2026-10-21T14:20:00+00:00"},
            {"id": "c", "status": "TP_HIT", "created_utc": "2026-10-21T10:20:00+00:00",
             "closed_utc": "2026-10-30T16:07:08+00:00", "r_multiple": 1.5},
            {"id": "d", "status": "SL_HIT"},
        ]
        m.tag_legacy_rows(history)
        flags = {x["id"]: x.get("quality_flag") for x in history}
        self.assertEqual(flags, {"a": m.LEGACY_FLAG, "b": None, "c": None, "d": None})
        m.tag_legacy_rows(history)                                       # idempotent
        self.assertEqual(sum(1 for x in history if x.get("quality_flag")), 1)
        state = m.ensure_state({"signal_history": history})
        self.assertEqual(m.calculate_performance(state["signal_history"])["excluded_stale_entries"], 1)

    def test_the_committed_state_file_obeys_the_exclusion_invariant(self):
        path = ROOT / ".mcd_signal_state.json"
        if not path.exists():
            self.skipTest("no committed state file")
        state = m.ensure_state(json.loads(path.read_text(encoding="utf-8")))
        limit = m.SETUP_MAX_AGE_MIN * 60
        for row in state["signal_history"]:
            if row.get("status") not in ("TP_HIT", "SL_HIT") or "r_multiple" in row:
                continue
            if not (row.get("closed_utc") and row.get("created_utc")):
                continue
            life = (m.parse_datetime(row["closed_utc"]) - m.parse_datetime(row["created_utc"])).total_seconds()
            self.assertEqual(row.get("quality_flag") == m.LEGACY_FLAG, life > limit, row["id"])


# ============================================================
# NOTIFICATIONS
# ============================================================

class NotificationTests(unittest.TestCase):

    def test_the_same_key_is_queued_once(self):
        state = m.ensure_state({})
        self.assertTrue(m.enqueue_notification(state, "k1", "T", "M"))
        self.assertFalse(m.enqueue_notification(state, "k1", "T", "M"))
        state["notified_keys"].append("k2")
        self.assertFalse(m.enqueue_notification(state, "k2", "T", "M"))

    def test_success_empties_the_queue_and_remembers_the_key(self):
        state = m.ensure_state({})
        m.enqueue_notification(state, "k1", "T", "M")
        notify = MagicMock(return_value=True)
        with patch.multiple(m, NTFY_TOPIC="t", notify=notify):
            self.assertEqual(m.flush_notifications(state), 1)
            self.assertEqual(m.flush_notifications(state), 0)
        notify.assert_called_once_with("T", "M")
        self.assertEqual((state["notify_queue"], state["notified_keys"]), ([], ["k1"]))

    def test_failures_stay_queued_then_are_dropped_after_the_limit(self):
        state = m.ensure_state({})
        m.enqueue_notification(state, "k1", "T", "M")
        with patch.multiple(m, NTFY_TOPIC="t", notify=MagicMock(side_effect=OSError("down apikey=SECRET"))):
            for attempt in range(1, m.NOTIFY_MAX_TRIES):
                m.flush_notifications(state)
                self.assertEqual(state["notify_queue"][0]["tries"], attempt)
            m.flush_notifications(state)
        self.assertEqual(state["notify_queue"], [])
        self.assertIn("k1", state["notified_keys"])                      # not re-queued forever

    def test_error_text_kept_in_the_queue_is_scrubbed(self):
        state = m.ensure_state({})
        m.enqueue_notification(state, "k1", "T", "M")
        with patch.multiple(m, NTFY_TOPIC="t", notify=MagicMock(side_effect=OSError("boom apikey=SECRET123"))):
            m.flush_notifications(state)
        self.assertNotIn("SECRET123", json.dumps(state))

    def test_without_a_topic_nothing_piles_up(self):
        state = m.ensure_state({})
        m.enqueue_notification(state, "k1", "T", "M")
        with patch.multiple(m, NTFY_TOPIC="", notify=MagicMock()) as _:
            self.assertEqual(m.flush_notifications(state), 0)
        self.assertEqual(state["notify_queue"], [])

    def test_messages_carry_the_numbers_a_trader_needs(self):
        setup = mk_setup(score=8, entry=2305.55, sl=2303.55, tp=2308.55)
        text = m.setup_message(setup)
        for part in ("MCD SIGNAL BUY", "2305.55", "2303.55", "2308.55", "8/10", "no order was sent"):
            self.assertIn(part, text)
        closed = dict(setup, status="TP_HIT", exit_price=2308.55, r_multiple=1.5, exit_source="CANDLE")
        self.assertIn("+1.50R", m.result_message(closed))
        self.assertIn("TP_HIT", m.result_message(closed))


# ============================================================
# STATE SAFETY
# ============================================================

class StateTests(TmpDirCase):

    def test_missing_state_is_empty_but_corrupt_state_is_never_overwritten(self):
        self.assertEqual(m.read_state(), {})
        Path(".mcd_signal_state.json").write_text('{"signal_history": [ {"id": 1}, ', encoding="utf-8")
        before = Path(".mcd_signal_state.json").read_text(encoding="utf-8")
        with self.assertRaises(m.StateCorruptError):
            m.read_state()
        with self.assertRaises(m.StateCorruptError):
            m.main()
        self.assertEqual(Path(".mcd_signal_state.json").read_text(encoding="utf-8"), before)
        self.assertFalse(Path("signal_status.json").exists())

    def test_a_non_object_state_file_is_treated_as_empty(self):
        Path(".mcd_signal_state.json").write_text("[1, 2]", encoding="utf-8")
        self.assertEqual(m.read_state(), {})

    def test_state_is_rewritten_only_when_something_real_changed(self):
        state = m.ensure_state({})
        self.assertTrue(m.write_state_if_changed(state))
        state["last_run_utc"] = "2026-12-02T10:00:00+00:00"
        self.assertFalse(m.write_state_if_changed(state))              # only the run time moved
        state["last_status"] = "DATA_ERROR"
        self.assertTrue(m.write_state_if_changed(state))

    def test_ensure_state_adds_the_new_containers_and_keeps_old_data(self):
        old = {"signal_history": [{"id": "x", "status": "TP_HIT"}], "last_signal_key": "SELL-1"}
        state = m.ensure_state(old)
        self.assertEqual((state["notify_queue"], state["notified_keys"], state["trend_cache"]), ([], [], {}))
        self.assertEqual(state["last_signal_key"], "SELL-1")
        self.assertEqual(len(state["signal_history"]), 1)


# ============================================================
# END TO END (main)
# ============================================================

class MainFlowTests(TmpDirCase):

    def test_new_setup_is_recorded_notified_once_and_resolved_with_a_result_alert(self):
        last = BASE_T
        candles = build_candles(last)
        status, state = self.run_main(candles, topic="t")
        self.assertEqual((status["signal"], status["data_status"]), ("BUY", "FRESH"))
        self.assertEqual(len(state["active_setups"]), 1)
        setup = state["active_setups"][0]
        self.assertEqual(setup["id"], f"MCD-BUY-{last}")
        self.assertEqual(vs.validate(status), [])
        self.assertIn("Setup baharu", status["reason"])
        self.mocks["notify"].assert_called_once()
        self.assertEqual(self.mocks["notify"].call_args.args[0], "MCD SIGNAL - BUY")

        # same candle, a minute later: no second record, no second alert
        status, state = self.run_main(candles, run_epoch=last + 380, topic="t")
        self.assertEqual(len(state["active_setups"]), 1)
        self.assertEqual(len(state["signal_history"]), 1)
        self.mocks["notify"].assert_not_called()
        self.assertEqual(status["signal"], "BUY")
        self.assertEqual(status["entry"], setup["entry"])

        # next candle trades through the target
        nxt = candle(last + 300, candles[-1]["c"], setup["tp1"] + 0.5, candles[-1]["c"] - 0.1, setup["tp1"] + 0.2)
        status, state = self.run_main(candles + [nxt], run_epoch=last + 620, topic="t")
        row = next(x for x in state["signal_history"] if x["id"] == setup["id"])
        self.assertEqual((row["status"], row["r_multiple"]), ("TP_HIT", 1.5))
        self.assertEqual(status["performance"]["tp_hits"], 1)
        self.assertEqual(status["performance"]["avg_r"], 1.5)
        titles = [c.args[0] for c in self.mocks["notify"].call_args_list]
        self.assertEqual(titles, ["MCD HASIL - TP_HIT"])

    def test_wait_shows_a_real_reason_and_still_validates(self):
        status, _ = self.run_main(build_candles(BASE_T, breakout=False))
        self.assertEqual(status["signal"], "WAIT")
        self.assertNotEqual(status["reason"], "Menunggu data.")
        self.assertEqual(vs.validate(status), [])
        self.assertIsNotNone(status["blocked_by"])

    def test_a_wait_without_a_reason_still_gets_a_readable_one(self):
        real = m.evaluate

        def bare(candles, trends):
            return dict(real(candles, trends), signal="WAIT", reason=None, blocked_by=None)

        with patch.object(m, "evaluate", side_effect=bare):
            status, _ = self.run_main(build_candles(BASE_T, breakout=False))
        self.assertRegex(status["reason"], r"^WAIT — BUY \d+/10; SELL \d+/10\.$")

    def test_htf_block_is_visible_in_the_published_reason(self):
        trend = {"1d": "BULLISH", "4h": "BULLISH", "1h": "BEARISH", "30m": "BULLISH", "15m": "BULLISH"}
        status, state = self.run_main(build_candles(BASE_T), trend=trend)
        self.assertEqual((status["signal"], status["blocked_by"]), ("WAIT", "HTF"))
        self.assertIn("H1", status["reason"])
        self.assertEqual(state["active_setups"], [])

    def test_deferred_notifications_are_queued_then_sent_by_flush(self):
        status, state = self.run_main(build_candles(BASE_T), topic="t", defer=True)
        self.mocks["notify"].assert_not_called()
        self.assertEqual(len(state["notify_queue"]), 1)
        self.assertEqual(status["notify_queue_size"], 1)
        notify = MagicMock(return_value=True)
        with patch.multiple(m, NTFY_TOPIC="t", notify=notify):
            m.flush_only()
            m.flush_only()
        notify.assert_called_once()
        state = self.state()
        self.assertEqual((state["notify_queue"], len(state["notified_keys"])), ([], 1))

    def test_a_failed_send_is_retried_on_the_next_run(self):
        candles = build_candles(BASE_T)
        _, state = self.run_main(candles, topic="t", notify_result=False)
        self.assertEqual(state["notify_queue"][0]["tries"], 1)
        _, state = self.run_main(candles, run_epoch=BASE_T + 400, topic="t", notify_result=True)
        self.assertEqual(state["notify_queue"], [])
        self.mocks["notify"].assert_called_once()

    def test_open_setups_are_still_judged_when_the_quote_feed_is_down(self):
        last = BASE_T + 1200
        candles = build_candles(last)
        setup = mk_setup("BUY", entry=2305.0, sl=2303.0, tp=2308.0, created_candle_t=last - 900)
        Path(".mcd_signal_state.json").write_text(json.dumps(
            {"active_setups": [setup], "signal_history": [setup]}), encoding="utf-8")
        candles[-3] = candle(candles[-3]["t"], 2305.0, 2305.4, 2302.5, 2303.5)   # dips through the stop
        status, state = self.run_main(candles, quote_error=RuntimeError("Pasaran bukan OPEN"))
        self.assertEqual(status["data_status"], "DATA_ERROR")
        self.assertIn("Pasaran bukan OPEN", status["reason"])
        self.assertEqual(state["active_setups"], [])
        self.assertEqual(state["signal_history"][0]["status"], "SL_HIT")
        self.assertEqual(status["performance"]["sl_hits"], 1)
        self.assertEqual(vs.validate(status), [])

    def test_closed_market_with_nothing_to_watch_spends_no_credits(self):
        status, _ = self.run_main(build_candles(BASE_T), quote_error=RuntimeError("Pasaran bukan OPEN"))
        self.assertEqual(status["data_status"], "DATA_ERROR")
        self.mocks["get_bars"].assert_not_called()
        self.mocks["get_trend"].assert_not_called()

    def test_api_key_never_reaches_published_files(self):
        secret = "KEY-abc123-secret"
        err = RuntimeError(f"HTTP 429 for https://api.twelvedata.com/x?apikey={secret}&y=1 ({secret})")
        with patch.object(m, "TD_KEY", secret):
            status, state = self.run_main(None, quote=quote_at(2300, BASE_T), bars_error=err,
                                          run_epoch=BASE_T + 320)
        blob = json.dumps(status) + json.dumps(state)
        self.assertNotIn(secret, blob)
        self.assertEqual(status["data_status"], "DATA_ERROR")

    def test_twelve_data_error_message_is_scrubbed_at_the_source(self):
        with patch.object(m, "TD_KEY", "ABC123"), \
                patch.object(m, "get_json", return_value={"status": "error", "message": "bad apikey=ABC123"}):
            with self.assertRaises(RuntimeError) as ctx:
                m.get_bars("5m", 10)
        self.assertNotIn("ABC123", str(ctx.exception))

    def test_published_history_is_trimmed_but_performance_uses_everything(self):
        history = [mk_setup("BUY", created_candle_t=BASE_T - 300 * i, status="TP_HIT",
                            r_multiple=1.5, closed_utc=m.iso_epoch(BASE_T - 300 * i + 600),
                            extra_big_field="x" * 50) for i in range(200, 0, -1)]
        Path(".mcd_signal_state.json").write_text(json.dumps(
            {"active_setups": [], "signal_history": history}), encoding="utf-8")
        status, state = self.run_main(build_candles(BASE_T + 100000, breakout=False))
        self.assertEqual(len(status["signal_history"]), m.PUBLIC_HISTORY_ROWS)
        self.assertEqual(status["history_total"], 200)
        self.assertEqual(status["performance"]["tp_hits"], 200)
        self.assertEqual(len(state["signal_history"]), 200)
        self.assertNotIn("extra_big_field", status["signal_history"][0])
        for key in ("tp2", "tp3"):
            self.assertNotIn(key, status)
            self.assertTrue(all(key not in row for row in status["signal_history"]))

    def test_status_file_is_compact_and_state_file_is_readable(self):
        self.run_main(build_candles(BASE_T, breakout=False))
        self.assertEqual(Path("signal_status.json").read_text(encoding="utf-8").count("\n"), 0)
        self.assertGreater(Path(".mcd_signal_state.json").read_text(encoding="utf-8").count("\n"), 5)

    def test_news_lock_blocks_a_signal_end_to_end(self):
        candles = build_candles(BASE_T)
        event = {"date": m.iso_epoch(BASE_T + 320 + 600), "event": "US CPI", "time_known": True}
        status, state = self.run_main(candles, calendar=dict(CAL_OK, events=[event]))
        self.assertEqual((status["signal"], status["strategy"]), ("WAIT", "NEWS FILTER"))
        self.assertEqual(status["news_impact"]["status"], "NEWS_LOCK")
        self.assertEqual(state["active_setups"], [])

    def test_calendar_outage_does_not_block_and_is_reported(self):
        down = {"status": "ERROR", "events": [], "message": "down"}
        status, _ = self.run_main(build_candles(BASE_T), calendar=down)
        self.assertEqual(status["signal"], "BUY")
        self.assertIn("calendar_notice", status)

    def test_stale_candles_block_new_signals(self):
        candles = build_candles(BASE_T)
        status, _ = self.run_main(candles, run_epoch=BASE_T + 300 + m.MAX_CANDLE_AGE + 60)
        self.assertEqual(status["data_status"], "DATA_ERROR")
        self.assertIn("lapuk", status["reason"])


# ============================================================
# VALIDATOR
# ============================================================

class ValidatorTests(unittest.TestCase):

    def good(self):
        return {
            "signal": "WAIT", "score": 7, "data_status": "FRESH", "reason": "WAIT — x",
            "updated_utc": "2026-12-02T10:00:00+00:00", "indicators": {},
            "active_setups": [], "signal_history": [], "news_impact": {},
            "performance": {"tp_hits": 0, "sl_hits": 0, "win_rate_percent": None, "decided_entries": 0},
        }

    def test_good_document_passes(self):
        self.assertEqual(vs.validate(self.good()), [])

    def test_each_rule_catches_its_own_problem(self):
        cases = {
            "missing fields": lambda d: d.pop("performance"),
            "invalid signal": lambda d: d.update(signal="HOLD"),
            "invalid data_status": lambda d: d.update(data_status="OK"),
            "only one TP": lambda d: d.update(tp2=1.0),
            "placeholder": lambda d: d.update(reason="Menunggu data."),
            "non-empty": lambda d: d.update(reason=" "),
            "requires numeric": lambda d: d.update(signal="BUY", entry=None, sl=1, tp1=2),
            "BUY geometry": lambda d: d.update(signal="BUY", entry=100, sl=101, tp1=102),
            "SELL geometry": lambda d: d.update(signal="SELL", entry=100, sl=99, tp1=98),
            "FRESH data": lambda d: d.update(signal="BUY", data_status="DATA_ERROR", entry=100, sl=99, tp1=101),
            "active_setups must": lambda d: d.update(active_setups={}),
            "signal_history must": lambda d: d.update(signal_history=None),
            "non-finite": lambda d: d["indicators"].update(rsi=float("nan")),
            "performance missing": lambda d: d.update(performance={}),
        }
        for needle, mutate in cases.items():
            doc = self.good()
            mutate(doc)
            problems = " | ".join(vs.validate(doc))
            self.assertIn(needle, problems, needle)

    def test_valid_buy_passes(self):
        doc = self.good()
        doc.update(signal="BUY", entry=100, sl=98, tp1=103)
        self.assertEqual(vs.validate(doc), [])
        self.assertEqual(vs.validate([]), ["root is not a JSON object"])

    def test_cli_exit_codes(self):
        tmp = tempfile.mkdtemp()
        try:
            good, bad = Path(tmp, "g.json"), Path(tmp, "b.json")
            good.write_text(json.dumps(self.good()))
            bad.write_text("{not json")
            run = lambda p: subprocess.run([sys.executable, str(ROOT / "validate_status.py"), str(p)],
                                           capture_output=True, text=True)
            self.assertEqual(run(good).returncode, 0)
            self.assertEqual(run(bad).returncode, 1)
            self.assertEqual(run(Path(tmp, "missing.json")).returncode, 1)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# ============================================================
# DASHBOARD / PWA FILES
# ============================================================

class DashboardFileTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.html = (ROOT / "index.html").read_text(encoding="utf-8")
        cls.sw = (ROOT / "sw.js").read_text(encoding="utf-8")
        cls.manifest = json.loads((ROOT / "manifest.webmanifest").read_text(encoding="utf-8"))

    def test_manifest_is_linked_and_installable(self):
        self.assertIn('rel="manifest" href="manifest.webmanifest"', self.html)
        sizes = {icon["sizes"] for icon in self.manifest["icons"]}
        self.assertTrue({"192x192", "512x512"} <= sizes)
        self.assertTrue(any(i.get("purpose") == "maskable" for i in self.manifest["icons"]))
        for icon in self.manifest["icons"]:
            self.assertTrue((ROOT / icon["src"]).exists(), icon["src"])
        self.assertEqual(self.manifest["start_url"], "./")

    def test_icon_files_really_have_the_declared_size(self):
        for name, size in (("icon-192.png", 192), ("icon-512.png", 512), ("icon-maskable-512.png", 512)):
            head = (ROOT / name).read_bytes()[:24]
            self.assertEqual(head[:8], b"\x89PNG\r\n\x1a\n", name)
            self.assertEqual(struct.unpack(">II", head[16:24]), (size, size), name)

    def test_service_worker_is_registered_and_never_caches_signals(self):
        self.assertIn("serviceWorker.register('sw.js')", self.html)
        self.assertIn("addEventListener('fetch'", self.sw)
        self.assertIn("signal_status.json", self.sw)
        self.assertIn("url.origin !== self.location.origin", self.sw)
        self.assertIn("notificationclick", self.sw)

    @unittest.skipUnless(shutil.which("node"), "node not available")
    def test_service_worker_behaviour_under_node(self):
        harness = r"""
        const fs = require('fs'), vm = require('vm');
        const listeners = {}, cached = [];
        const ctx = vm.createContext({
          URL, Promise, console,
          self: { location: { origin: 'https://user.github.io' },
                  addEventListener: (t, f) => { listeners[t] = f; },
                  skipWaiting: () => Promise.resolve(),
                  clients: { claim: () => Promise.resolve(), matchAll: () => Promise.resolve([]),
                             openWindow: () => Promise.resolve() } },
          caches: { open: () => Promise.resolve({ addAll: () => Promise.resolve(), put: (r) => { cached.push(r.url); return Promise.resolve(); } }),
                    keys: () => Promise.resolve([]), delete: () => Promise.resolve(true),
                    match: () => Promise.resolve(undefined) },
          fetch: () => Promise.resolve({ ok: true, clone() { return this; } }),
        });
        vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);
        const hijacked = (url, method = 'GET') => {
          let taken = false;
          listeners.fetch({ request: { method, url }, respondWith: () => { taken = true; } });
          return taken;
        };
        process.stdout.write(JSON.stringify({
          events: Object.keys(listeners).sort(),
          signal: hijacked('https://user.github.io/mcd/signal_status.json?ts=1'),
          quote: hijacked('https://biquote.io/api/XAUUSD'),
          post: hijacked('https://user.github.io/mcd/index.html', 'POST'),
          shell: hijacked('https://user.github.io/mcd/index.html'),
        }));
        """
        out = subprocess.run(["node", "-e", harness, str(ROOT / "sw.js")],
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        seen = json.loads(out.stdout)
        self.assertEqual(seen["events"], ["activate", "fetch", "install", "notificationclick"])
        self.assertFalse(seen["signal"], "signals must always come from the network")
        self.assertFalse(seen["quote"], "cross-origin quotes must never be intercepted")
        self.assertFalse(seen["post"])
        self.assertTrue(seen["shell"], "the app shell is served with offline fallback")

    def test_notifications_go_through_the_service_worker(self):
        self.assertIn("reg.showNotification", self.html)
        self.assertNotIn("=>new Notification(", self.html)

    def test_dashboard_reads_fields_the_backend_really_sends(self):
        self.assertNotIn("d.ema20", self.html)
        self.assertNotIn("d.ema50", self.html)
        self.assertIn("(d.indicators||{}).ema9", self.html)
        self.assertIn("EMA 9 / 21", self.html)

    def test_setup_fields_are_escaped_before_going_into_innerhtml(self):
        self.assertEqual(re.findall(r"\$\{String\(x\.", self.html), [])
        self.assertIn("esc(x.id||'—')", self.html)
        self.assertIn("esc(x.side||'—')", self.html)

    def test_stats_come_from_the_backend_performance_block(self):
        start = self.html.index("function updateStats")
        body = self.html[start:self.html.index("function esc(", start)]
        for needle in ("p.decided_entries", "p.win_rate_ci95", "p.avg_r", "p.excluded_stale_entries",
                       "p.break_even_win_rate_percent", "EXPIRED"):
            self.assertIn(needle, body)

    def test_backend_keys_used_by_the_dashboard_exist_in_a_real_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = os.getcwd()
            os.chdir(tmp)
            try:
                candles = build_candles(BASE_T)
                quote = quote_at(candles[-1]["c"], BASE_T + 320)
                with patch.multiple(m, get_quote=MagicMock(return_value=quote),
                                    get_bars=MagicMock(return_value=candles),
                                    get_trend=MagicMock(return_value="BULLISH"),
                                    fetch_economic_calendar=MagicMock(return_value=CAL_OK),
                                    notify=MagicMock(return_value=True), NTFY_TOPIC="", DEFER_NOTIFY=False), \
                        patch.object(m, "now", return_value=when(BASE_T + 320)):
                    m.main()
                data = json.loads(Path("signal_status.json").read_text(encoding="utf-8"))
            finally:
                os.chdir(old)
        # property reads like d.signal, not method calls like d.getTime()
        used = set(re.findall(r"\bd\.([A-Za-z_][A-Za-z_0-9]*)(?!\w)(?!\s*\()", self.html))
        optional = {"active_setup", "history", "stats", "ema20", "ema50", "calendar_notice"}
        missing = sorted(k for k in used if k not in data and k not in optional)
        self.assertEqual(missing, [])
        used_perf = set(re.findall(r"\bp\.([a-z_0-9]+)", self.html[self.html.index("function updateStats"):]))
        self.assertEqual(sorted(k for k in used_perf if k not in data["performance"]), [])


# ============================================================
# GITHUB FILES
# ============================================================

class WorkflowFileTests(unittest.TestCase):

    def load(self, name):
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML not installed")
        return yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))

    def test_monitor_workflow(self):
        wf = self.load("mcd-monitor.yml")
        triggers = wf.get("on") or wf.get(True)
        self.assertEqual(triggers["schedule"][0]["cron"], "*/5 * * * *")   # backup only
        self.assertIn("workflow_dispatch", triggers)
        self.assertEqual(wf["permissions"], {"contents": "write", "actions": "write"})
        self.assertFalse(wf["concurrency"]["cancel-in-progress"])
        job = wf["jobs"]["monitor"]
        steps = job["steps"]
        checkout = next(s for s in steps if str(s.get("uses", "")).startswith("actions/checkout"))
        self.assertEqual(checkout["with"]["fetch-depth"], 1)
        loop_step = next(s for s in steps if s.get("run") == "bash .github/scripts/monitor_loop.sh")
        env = loop_step["env"]
        self.assertEqual(env["MCD_DEFER_NOTIFY"], "1")
        interval, duration = int(env["MCD_LOOP_INTERVAL_SEC"]), int(env["MCD_LOOP_DURATION_SEC"])
        self.assertGreaterEqual(interval, 360)              # <= 10 Pages builds per hour
        self.assertLess(duration + 5 * 60, job["timeout-minutes"] * 60)
        for secret in ("TWELVE_DATA_API_KEY", "NTFY_TOPIC", "FC_API_KEY"):
            self.assertIn("secrets." + secret, str(env[secret]))
        chain = next(s for s in steps if "gh workflow run" in str(s.get("run", "")))
        self.assertIn("mcd-monitor.yml", chain["run"])
        self.assertIn("!cancelled()", str(chain["if"]))       # a manual cancel stops the chain
        text = " ".join(str(s.get("run", "")) for s in steps)
        self.assertNotIn("git add -A", text)
        self.assertNotIn("unittest", text)                       # tests moved to ci.yml

    def test_monitor_loop_script(self):
        text = (ROOT / ".github" / "scripts" / "monitor_loop.sh").read_text(encoding="utf-8")
        for needle in ("python mcd_monitor.py", "validate_status.py signal_status.json",
                       "commit_data.sh", "--flush", "git reset -q --hard"):
            self.assertIn(needle, text)
        self.assertNotIn("git add -A", text)
        if shutil.which("bash"):
            done = subprocess.run(["bash", "-n", str(ROOT / ".github" / "scripts" / "monitor_loop.sh")],
                                  capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)

    def test_ci_workflow(self):
        wf = self.load("ci.yml")
        triggers = wf.get("on") or wf.get(True)
        self.assertIn("pull_request", triggers)
        self.assertIn("signal_status.json", triggers["push"]["paths-ignore"])
        text = " ".join(str(s.get("run", "")) for s in wf["jobs"]["test"]["steps"])
        for needle in ("unittest discover", "node --check", "py_compile", "bash -n"):
            self.assertIn(needle, text)


@unittest.skipUnless(shutil.which("git") and shutil.which("bash"), "git/bash not available")
class CommitScriptTests(unittest.TestCase):
    """Runs .github/scripts/commit_data.sh against real (local) git repositories."""

    SCRIPT = ROOT / ".github" / "scripts" / "commit_data.sh"

    def git(self, cwd, *args, check=True):
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
        return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=check)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mcd-git-"))
        self.remote = self.tmp / "remote.git"
        self.git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.remote))
        seed = self.tmp / "seed"
        self.git(self.tmp, "clone", "-q", str(self.remote), str(seed))
        self.git(seed, "checkout", "-q", "-b", "main")
        (seed / "signal_status.json").write_text('{"v": 0}')
        (seed / ".mcd_signal_state.json").write_text('{"s": 0}')
        (seed / "README.md").write_text("one")
        self.git(seed, "add", "-A")
        self.git(seed, "commit", "-q", "-m", "seed")
        self.git(seed, "push", "-q", "origin", "main")
        self.seed = seed

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def clone(self, name, shallow=True):
        path = self.tmp / name
        args = ["clone", "-q", "-b", "main"] + (["--depth", "1"] if shallow else [])
        self.git(self.tmp, *args, f"file://{self.remote}", str(path))
        return path

    def run_script(self, cwd, message="data"):
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
        return subprocess.run(["bash", str(self.SCRIPT), message], cwd=cwd, env=env,
                              capture_output=True, text=True, timeout=60)

    def remote_file(self, name):
        return self.git(self.tmp, "--git-dir", str(self.remote), "show", f"main:{name}").stdout

    def test_no_change_means_no_commit(self):
        work = self.clone("a")
        result = self.run_script(work)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("No data changes", result.stdout)
        self.assertEqual(self.git(work, "rev-list", "--count", "HEAD").stdout.strip(), "1")

    def test_plain_push(self):
        work = self.clone("a")
        (work / "signal_status.json").write_text('{"v": 1}')
        result = self.run_script(work)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.remote_file("signal_status.json"), '{"v": 1}')

    def test_only_the_two_data_files_are_committed(self):
        work = self.clone("a")
        (work / "signal_status.json").write_text('{"v": 1}')
        (work / "stray.txt").write_text("do not commit me")
        self.assertEqual(self.run_script(work).returncode, 0)
        names = self.git(self.tmp, "--git-dir", str(self.remote), "ls-tree", "-r", "--name-only", "main").stdout
        self.assertNotIn("stray.txt", names)

    def test_a_rejected_push_is_retried_on_top_of_the_new_tip(self):
        work = self.clone("a")                      # shallow, like actions/checkout fetch-depth: 1
        other = self.clone("b")
        (other / "signal_status.json").write_text('{"v": "other-run"}')
        (other / "README.md").write_text("changed by a human")
        self.git(other, "add", "-A")
        self.git(other, "commit", "-q", "-m", "human + older data")
        self.git(other, "push", "-q", "origin", "main")

        (work / "signal_status.json").write_text('{"v": "mine"}')
        (work / ".mcd_signal_state.json").write_text('{"s": "mine"}')
        result = self.run_script(work)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Push rejected", result.stdout)
        self.assertEqual(self.remote_file("signal_status.json"), '{"v": "mine"}')
        self.assertEqual(self.remote_file(".mcd_signal_state.json"), '{"s": "mine"}')
        self.assertEqual(self.remote_file("README.md"), "changed by a human")        # not lost

    def test_identical_data_on_the_remote_is_not_an_error(self):
        work = self.clone("a")
        other = self.clone("b")
        for repo in (work, other):
            (repo / "signal_status.json").write_text('{"v": "same"}')
        self.git(other, "add", "-A")
        self.git(other, "commit", "-q", "-m", "same")
        self.git(other, "push", "-q", "origin", "main")
        self.assertEqual(self.run_script(work).returncode, 0)

    def test_the_script_is_valid_bash(self):
        self.assertEqual(subprocess.run(["bash", "-n", str(self.SCRIPT)]).returncode, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
