#!/usr/bin/env python3
"""
MCD SIGNAL V3.2 - XAUUSD M5
Manual execution only. No broker orders are sent.

Data:
- OHLC: Twelve Data
- Live sampled quote: Biquote
- Economic calendar: Finance Calendar API

What changed in V3.2 (see README.md):
- TP/SL are decided on closed M5 candle high/low (not on one sampled quote),
  gaps are priced realistically, and every setup EXPIRES after
  SETUP_MAX_AGE_MIN minutes so a result always belongs to the setup's own life.
- Real higher-timeframe gate (H1 and M15 may not oppose the signal).
- Score 0-10 is built from non-overlapping factors (the mandatory conditions
  no longer hand out free points, so MIN_SCORE now filters).
- Entry is re-based to the executable quote (ask for BUY, bid for SELL); the
  drift limit is 0.30 ATR, with a spread gate and an active-setup limit.
- Higher-timeframe trends and the economic calendar are cached, so the free
  Twelve Data quota (800 credits/day) is no longer exceeded.
- Notifications go through a persisted queue (new setup AND TP/SL/EXPIRED).
- Performance reports expectancy in R, a confidence interval and breakdowns;
  legacy rows that were settled long after their own lifetime are excluded.

Important:
- Calendar failure does NOT block signal generation (a cached calendar is used
  while it is still usable).
- A successfully loaded calendar can block new entries within +-30 minutes.
- Existing active setups are monitored even when the signal engine cannot run.
- Results are modelled on Twelve Data candles and Biquote quotes, not on
  broker fills; spread/slippage at the broker will differ.
"""

import json
import math
import os
import re
import statistics
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

BASE = "https://biquote.io/api"
TD_BASE = "https://api.twelvedata.com"
CALENDAR_URL = "https://www.financecalendar.com/wp-json/fc/v1/calendar"
CALENDAR_PAGE = "https://www.financecalendar.com/api/economic-calendar/"

SYMBOL = "XAUUSD"
TD_SYMBOL = os.getenv("TWELVE_DATA_SYMBOL", "XAU/USD").strip()
TD_KEY = os.getenv("TWELVE_DATA_API_KEY", "").strip()
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "").strip()
NTFY_SERVER = os.getenv("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
# "1" = only queue notifications; a later `--flush` step sends them after the
# state has been pushed (the GitHub workflow does this).
DEFER_NOTIFY = os.getenv("MCD_DEFER_NOTIFY", "").strip() == "1"

STATE_FILE = ".mcd_signal_state.json"
STATUS_FILE = "signal_status.json"

VERSION = "V3.2-MULTI-SETUP"
SCORE_VERSION = 2

# ---- signal rules ---------------------------------------------------------
MIN_BARS = 100
MAX_CANDLE_AGE = 900
MAX_QUOTE_AGE = 300
MAX_ENTRY_DRIFT_ATR = 0.30      # was 1.2 (SL is only 1.5 ATR away)
MAX_SPREAD_RISK_FRAC = 0.15     # spread may not exceed 15% of the stop distance
MIN_SCORE = 6                   # now meaningful: score is not padded any more
MIN_VOTES = 3
TP_R = 1.5
STRONG_BODY_ATR = 0.50
STRONG_CLOSE_FRAC = 0.70        # close in the top/bottom 30% of the candle range
SESSION_ANCHOR_UTC_HOUR = 22    # gold's trading day starts ~22:00 UTC
SESSION_MIN_BARS = 12

# ---- setup lifecycle ------------------------------------------------------
SETUP_MAX_AGE_MIN = 180         # an M5 setup that has not resolved in 3 h expires
MAX_ACTIVE_SETUPS = 2           # at most one per side, two in total
MAX_HISTORY = 1000
PUBLIC_HISTORY_ROWS = 60
LEGACY_FLAG = "LEGACY_STALE"

# ---- news / cache ---------------------------------------------------------
NEWS_LOCK_MINUTES = 30
CALENDAR_REFRESH_MIN = 60
CALENDAR_MAX_STALE_HOURS = 72
# seconds a cached higher-timeframe trend stays valid (a little under one bar)
TREND_TTL = {"15m": 840, "30m": 1740, "1h": 3540, "4h": 3540, "1d": 10740}
TREND_INTERVALS = (
    ("d1", "1d"), ("h4", "4h"), ("h1", "1h"), ("m30", "30m"), ("m15", "15m"),
)

NOTIFY_MAX_TRIES = 5
MAX_NOTIFIED_KEYS = 300

SETUP_ID_PREFIX = "MCD"
MYT = timezone(timedelta(hours=8))


class StateCorruptError(RuntimeError):
    """The saved state exists but cannot be read; never overwrite it blindly."""


# ============================================================
# GENERAL HELPERS
# ============================================================

def now():
    return datetime.now(timezone.utc)


def iso(value):
    return value.astimezone(timezone.utc).isoformat()


def iso_epoch(epoch):
    return iso(datetime.fromtimestamp(epoch, timezone.utc))


def finite(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def fmt(value):
    return f"{value:.2f}" if finite(value) else "N/A"


def safe_text(value, limit=200):
    """Text that is safe to publish: no API key, no huge messages."""
    text = str(value)
    if TD_KEY:
        text = text.replace(TD_KEY, "***")
    text = re.sub(r"(?i)(apikey|api_key|token)=[^&\s]+", r"\1=***", text)
    return text[:limit]


def get_json(url, timeout=20, headers=None):
    request = urllib.request.Request(
        url, headers={"User-Agent": "MCD-SIGNAL/3.2", **(headers or {})}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        if not 200 <= response.status < 300:
            raise RuntimeError(f"HTTP {response.status}")
        return json.loads(response.read().decode("utf-8"))


def write_json(path, data, compact=False):
    temp_path = path + ".tmp"
    with open(temp_path, "w", encoding="utf-8") as handle:
        if compact:
            json.dump(data, handle, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)
        else:
            json.dump(data, handle, indent=2, ensure_ascii=False,
                      allow_nan=False)
    os.replace(temp_path, path)


def read_state():
    """Missing file -> empty state. Unreadable file -> StateCorruptError.

    The old behaviour (silently starting from {}) would have erased the whole
    signal history on the next write.
    """
    try:
        with open(STATE_FILE, encoding="utf-8") as handle:
            value = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise StateCorruptError(
            f"{STATE_FILE} tidak boleh dibaca ({safe_text(exc)}). "
            "Dihentikan supaya sejarah tidak ditimpa; baiki atau pulihkan fail."
        ) from exc
    return value if isinstance(value, dict) else {}


def _fingerprint(state):
    clean = {k: v for k, v in state.items() if k != "last_run_utc"}
    return json.dumps(clean, sort_keys=True, default=str)


def write_state_if_changed(state):
    """Write the state only when something other than the run time changed."""
    try:
        with open(STATE_FILE, encoding="utf-8") as handle:
            disk = json.load(handle)
        if isinstance(disk, dict) and _fingerprint(disk) == _fingerprint(state):
            return False
    except (OSError, ValueError):
        pass
    write_json(STATE_FILE, state)
    return True


def parse_datetime(value, naive_tz=timezone.utc):
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=naive_tz)
    return parsed.astimezone(timezone.utc)


# ============================================================
# QUOTE AND OHLC DATA
# ============================================================

def get_quote():
    payload = get_json(f"{BASE}/{SYMBOL}?allowStale=false")
    try:
        bid = float(payload["bid"])
        ask = float(payload["ask"])
        mid = float(payload["mid"])
        stamp = parse_datetime(payload["timestamp"])
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError(f"Quote tidak lengkap: {exc}") from exc

    if not all(finite(x) and x > 0 for x in (bid, ask, mid)):
        raise RuntimeError("Quote tidak sah")
    if ask < bid:
        raise RuntimeError("Ask lebih rendah daripada Bid")

    age = int((now() - stamp).total_seconds())
    if age < -60 or age > MAX_QUOTE_AGE:
        raise RuntimeError(f"Quote lapuk: {age}s")
    if str(payload.get("marketState", "")).lower() != "open":
        raise RuntimeError("Pasaran bukan OPEN")

    spread = float(payload.get("spread", ask - bid))
    if not finite(spread) or spread < 0:
        spread = ask - bid

    return {
        "bid": bid,
        "ask": ask,
        "mid": mid,
        "spread": spread,
        "timestamp": iso(stamp),
        "age": max(0, age),
    }


def get_bars(interval="5m", limit=1000):
    if not TD_KEY:
        raise RuntimeError("TWELVE_DATA_API_KEY belum ditetapkan")

    interval_map = {
        "5m": ("5min", 300),
        "15m": ("15min", 900),
        "30m": ("30min", 1800),
        "1h": ("1h", 3600),
        "4h": ("4h", 14400),
        "1d": ("1day", 86400),
    }
    if interval not in interval_map:
        raise RuntimeError(f"Interval tidak disokong: {interval}")

    td_interval, seconds = interval_map[interval]
    query = urllib.parse.urlencode({
        "symbol": TD_SYMBOL,
        "interval": td_interval,
        "outputsize": min(max(int(limit), 1), 5000),
        "timezone": "UTC",
        "apikey": TD_KEY,
    })
    payload = get_json(f"{TD_BASE}/time_series?{query}")
    if not isinstance(payload, dict) or payload.get("status") == "error":
        message = payload.get("message", "respons tidak sah") \
            if isinstance(payload, dict) else "respons tidak sah"
        raise RuntimeError(f"Twelve Data: {safe_text(message)}")

    values = payload.get("values")
    if not isinstance(values, list):
        raise RuntimeError("Data OHLC tidak tersedia")

    epoch_now = int(now().timestamp())
    unique = {}

    for item in values:
        try:
            stamp = parse_datetime(item["datetime"])
            epoch = int(stamp.timestamp())
            o = float(item["open"])
            h = float(item["high"])
            low = float(item["low"])
            close = float(item["close"])
            raw_volume = item.get("volume")
            volume = float(raw_volume) if raw_volume not in (None, "") else 0.0

            if not all(finite(x) and x > 0 for x in (o, h, low, close)):
                continue
            if h < max(o, low, close) or low > min(o, h, close):
                continue
            if volume < 0 or not finite(volume):
                volume = 0.0

            unique[epoch] = {
                "t": epoch,
                "o": o,
                "h": h,
                "l": low,
                "c": close,
                "v": volume,
                "is_open": epoch + seconds > epoch_now,
            }
        except (KeyError, TypeError, ValueError, OverflowError):
            continue

    return [unique[key] for key in sorted(unique)]


def get_trend(interval):
    candles = [x for x in get_bars(interval, 150) if not x["is_open"]]
    if len(candles) < 60:
        return "UNKNOWN"
    closes = [x["c"] for x in candles]
    fast = ema(closes, 20)[-1]
    slow = ema(closes, 50)[-1]
    if fast > slow:
        return "BULLISH"
    if fast < slow:
        return "BEARISH"
    return "FLAT"


def resolve_trends(state, run_epoch):
    """Higher-timeframe trends with a per-timeframe cache.

    Without the cache every run spent 6 Twelve Data credits (1,728/day); the
    free plan allows 800. With it a day costs roughly 490.
    """
    cache = state.setdefault("trend_cache", {})
    valid = {"BULLISH", "BEARISH", "FLAT"}
    trends = {}

    for key, interval in TREND_INTERVALS:
        ttl = TREND_TTL[interval]
        entry = cache.get(key) if isinstance(cache.get(key), dict) else None
        age = None
        if entry and entry.get("trend") in valid and finite(entry.get("fetched_epoch")):
            age = run_epoch - entry["fetched_epoch"]

        if age is not None and 0 <= age < ttl:
            trends[key] = entry["trend"]
            continue

        try:
            trend = get_trend(interval)
            if trend in valid:
                cache[key] = {"trend": trend, "fetched_epoch": run_epoch}
            trends[key] = trend
        except Exception as exc:
            if age is not None and 0 <= age < ttl * 3:
                trends[key] = entry["trend"]       # stale but still usable
            else:
                trends[key] = "UNKNOWN"
            print(f"Trend {key} unavailable: {safe_text(exc)}")

    return trends


# ============================================================
# INDICATORS
# ============================================================

def ema(values, period):
    if len(values) < period:
        raise RuntimeError(f"Data tidak cukup untuk EMA{period}")
    alpha = 2.0 / (period + 1)
    result = [float(values[0])]
    for value in values[1:]:
        result.append(alpha * float(value) + (1 - alpha) * result[-1])
    return result


def atr_series(candles, period=14):
    true_ranges = []
    for index in range(1, len(candles)):
        current = candles[index]
        previous_close = candles[index - 1]["c"]
        true_ranges.append(max(
            current["h"] - current["l"],
            abs(current["h"] - previous_close),
            abs(current["l"] - previous_close),
        ))
    if len(true_ranges) < period:
        raise RuntimeError("Data tidak cukup untuk ATR")
    result = [None] * period
    value = sum(true_ranges[:period]) / period
    result.append(value)
    for item in true_ranges[period:]:
        value = (value * (period - 1) + item) / period
        result.append(value)
    return result


def rsi(values, period=14):
    if len(values) < period + 1:
        raise RuntimeError("Data tidak cukup untuk RSI")
    changes = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains = [max(x, 0.0) for x in changes]
    losses = [max(-x, 0.0) for x in changes]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for index in range(period, len(changes)):
        avg_gain = (avg_gain * (period - 1) + gains[index]) / period
        avg_loss = (avg_loss * (period - 1) + losses[index]) / period
    if avg_loss == 0:
        return 100.0
    relative_strength = avg_gain / avg_loss
    return 100 - (100 / (1 + relative_strength))


def macd(values):
    fast = ema(values, 12)
    slow = ema(values, 26)
    line = [fast[i] - slow[i] for i in range(len(values))]
    signal = ema(line, 9)
    histogram = [line[i] - signal[i] for i in range(len(line))]
    return line, signal, histogram


def _session_key(epoch):
    return (int(epoch) - SESSION_ANCHOR_UTC_HOUR * 3600) // 86400


def session_vwap(candles):
    """Session average price.

    Twelve Data sends no volume for XAU/USD, so this is normally an equal-weight
    mean of typical prices (flagged in vwap_method), anchored at the gold
    trading-day start. Right after the anchor, when too few bars exist, it falls
    back to a rolling window so the vote is not decided by one candle.
    """
    key = _session_key(candles[-1]["t"])
    session = [c for c in candles if _session_key(c["t"]) == key]
    rolled = False
    if len(session) < SESSION_MIN_BARS:
        session = candles[-SESSION_MIN_BARS:]
        rolled = True
    if not session:
        raise RuntimeError("Session VWAP tidak tersedia")

    total_volume = sum(c.get("v", 0.0) for c in session)
    typical = [(c["h"] + c["l"] + c["c"]) / 3 for c in session]
    suffix = "_ROLLING" if rolled else ""

    if total_volume > 0:
        value = sum(
            typical[i] * session[i].get("v", 0.0)
            for i in range(len(session))
        ) / total_volume
        return value, "VOLUME_WEIGHTED" + suffix

    # Explicit fallback: not a true volume-weighted VWAP.
    return sum(typical) / len(typical), "EQUAL_WEIGHT_FALLBACK" + suffix


# ============================================================
# SIGNAL ENGINE - 10 POINTS
# ============================================================

def htf_check(side, trends):
    """Higher-timeframe gate. Returns (ok, note).

    H1 and M15 may not oppose the signal, and at least two timeframes must
    agree with it (and not fewer than the number that disagree).
    """
    want = "BULLISH" if side == "BUY" else "BEARISH"
    opp = "BEARISH" if side == "BUY" else "BULLISH"
    values = list((trends or {}).values())
    aligned = sum(v == want for v in values)
    opposed = sum(v == opp for v in values)

    for label, key in (("H1", "h1"), ("M15", "m15")):
        if (trends or {}).get(key) == opp:
            return False, f"{label} {opp} berlawanan dengan {side}"
    if aligned < 2 or aligned < opposed:
        return False, (
            f"trend searah hanya {aligned}/5 (berlawanan {opposed}); "
            "data trend tidak mencukupi atau bercanggah"
        )
    return True, ""


def evaluate(candles, trends):
    if len(candles) < MIN_BARS:
        raise RuntimeError(f"Candle M5 tidak cukup: {len(candles)}")

    closes = [x["c"] for x in candles]
    current = candles[-1]
    previous = candles[-2]
    price = current["c"]

    ema9 = ema(closes, 9)
    ema21 = ema(closes, 21)
    atrs = atr_series(candles, 14)
    atr14 = atrs[-1]
    rsi14 = rsi(closes, 14)
    macd_line, macd_signal, macd_hist = macd(closes)
    vwap, vwap_method = session_vwap(candles)

    ma_bull = ema9[-1] > ema21[-1]
    ma_bear = ema9[-1] < ema21[-1]
    prev_bull = ema9[-2] > ema21[-2]
    prev_bear = ema9[-2] < ema21[-2]

    if ma_bull and not prev_bull:
        ma_cross = "BULLISH CROSS"
    elif ma_bear and not prev_bear:
        ma_cross = "BEARISH CROSS"
    elif ma_bull:
        ma_cross = "BULLISH"
    elif ma_bear:
        ma_cross = "BEARISH"
    else:
        ma_cross = "NEUTRAL"

    vwap_bull = price > vwap
    vwap_bear = price < vwap
    vwap_bias = "BULLISH" if vwap_bull else "BEARISH" if vwap_bear else "NEUTRAL"

    rsi_bull = rsi14 >= 52
    rsi_bear = rsi14 <= 48
    rsi_bias = "BULLISH" if rsi_bull else "BEARISH" if rsi_bear else "NEUTRAL"

    macd_bull = macd_line[-1] > macd_signal[-1] and macd_hist[-1] > 0
    macd_bear = macd_line[-1] < macd_signal[-1] and macd_hist[-1] < 0
    macd_bias = "BULLISH" if macd_bull else "BEARISH" if macd_bear else "NEUTRAL"

    recent_atrs = [x for x in atrs[-51:] if finite(x) and x > 0]
    median_atr = statistics.median(recent_atrs) if recent_atrs else atr14
    atr_ratio = atr14 / median_atr if median_atr else 1.0
    atr_pass = 0.55 <= atr_ratio <= 2.50

    high20 = max(x["h"] for x in candles[-21:-1])
    low20 = min(x["l"] for x in candles[-21:-1])
    high10 = max(x["h"] for x in candles[-11:-1])
    low10 = min(x["l"] for x in candles[-11:-1])
    high30 = max(x["h"] for x in candles[-31:-1])
    low30 = min(x["l"] for x in candles[-31:-1])

    bullish = price > current["o"]
    bearish = price < current["o"]
    body_ok = abs(price - current["o"]) >= atr14 * 0.10
    extension_ok = abs(price - ema21[-1]) <= atr14 * 2.0

    buy_breakout = price > high20 and previous["c"] <= high20
    sell_breakout = price < low20 and previous["c"] >= low20
    buy_sweep = current["l"] < low10 and price > low10 and bullish
    sell_sweep = current["h"] > high10 and price < high10 and bearish
    buy_rejection = current["l"] <= low30 + atr14 * 0.25 and price > low30 and bullish
    sell_rejection = current["h"] >= high30 - atr14 * 0.25 and price < high30 and bearish
    buy_engulf = (
        bullish and previous["c"] < previous["o"]
        and current["o"] <= previous["c"] and price >= previous["o"]
    )
    sell_engulf = (
        bearish and previous["c"] > previous["o"]
        and current["o"] >= previous["c"] and price <= previous["o"]
    )

    buy_structure = any((buy_breakout, buy_sweep, buy_rejection, buy_engulf))
    sell_structure = any((sell_breakout, sell_sweep, sell_rejection, sell_engulf))

    buy_votes = sum((ma_bull, vwap_bull, rsi_bull, macd_bull))
    sell_votes = sum((ma_bear, vwap_bear, rsi_bear, macd_bear))

    # ---- score 0-10, non-overlapping factors -----------------------------
    # 4 indicator votes + 3 higher-timeframe points + 3 candle-quality points.
    # Structure / direction / body / extension are MANDATORY conditions below
    # and therefore carry no points (they used to add a free 4).
    candle_range = current["h"] - current["l"]
    close_pos = (price - current["l"]) / candle_range if candle_range > 0 else 0.5
    strong_body = abs(price - current["o"]) >= atr14 * STRONG_BODY_ATR
    get = (trends or {}).get

    buy_htf_points = (
        int(get("h1") == "BULLISH") + int(get("m15") == "BULLISH")
        + int("BULLISH" in (get("d1"), get("h4")))
    )
    sell_htf_points = (
        int(get("h1") == "BEARISH") + int(get("m15") == "BEARISH")
        + int("BEARISH" in (get("d1"), get("h4")))
    )
    buy_score = (
        buy_votes + buy_htf_points + int(buy_breakout)
        + int(strong_body and bullish) + int(close_pos >= STRONG_CLOSE_FRAC)
    )
    sell_score = (
        sell_votes + sell_htf_points + int(sell_breakout)
        + int(strong_body and bearish) + int(close_pos <= 1 - STRONG_CLOSE_FRAC)
    )

    buy_htf_ok, buy_htf_note = htf_check("BUY", trends)
    sell_htf_ok, sell_htf_note = htf_check("SELL", trends)

    buy_base = (
        buy_structure and bullish and body_ok and extension_ok
        and atr_pass and not sell_structure
    )
    sell_base = (
        sell_structure and bearish and body_ok and extension_ok
        and atr_pass and not buy_structure
    )
    buy_valid = (
        buy_base and buy_votes >= MIN_VOTES and buy_htf_ok
        and buy_score >= MIN_SCORE
    )
    sell_valid = (
        sell_base and sell_votes >= MIN_VOTES and sell_htf_ok
        and sell_score >= MIN_SCORE
    )

    side = "WAIT"
    setup_type = "NONE"
    score = max(buy_score, sell_score)
    blocked_by = None
    reason = None

    if buy_valid and not sell_valid:
        side, score = "BUY", buy_score
        setup_type = (
            "BREAKOUT" if buy_breakout else
            "LIQUIDITY SWEEP" if buy_sweep else
            "BULLISH ENGULFING" if buy_engulf else
            "SUPPORT REJECTION"
        )
    elif sell_valid and not buy_valid:
        side, score = "SELL", sell_score
        setup_type = (
            "BREAKOUT" if sell_breakout else
            "LIQUIDITY SWEEP" if sell_sweep else
            "BEARISH ENGULFING" if sell_engulf else
            "RESISTANCE REJECTION"
        )
    else:
        # Say WHY there is no setup (the old text was always "Menunggu data.").
        if not atr_pass:
            blocked_by = "ATR"
            reason = f"WAIT — volatiliti ATR di luar julat (nisbah {atr_ratio:.2f})."
        elif not (buy_structure or sell_structure):
            blocked_by = "NO_STRUCTURE"
            reason = "WAIT — tiada struktur (breakout/sweep/rejection/engulfing)."
        elif buy_structure and sell_structure:
            blocked_by = "CONFLICT"
            reason = "WAIT — struktur BUY dan SELL bercanggah."
        else:
            cand = "BUY" if buy_structure else "SELL"
            direction_ok = bullish if cand == "BUY" else bearish
            votes = buy_votes if cand == "BUY" else sell_votes
            cand_score = buy_score if cand == "BUY" else sell_score
            htf_ok, htf_note = (
                (buy_htf_ok, buy_htf_note) if cand == "BUY"
                else (sell_htf_ok, sell_htf_note)
            )
            if not direction_ok:
                blocked_by, reason = "DIRECTION", f"WAIT — {cand} tidak sah: arah candle bertentangan."
            elif not extension_ok:
                blocked_by, reason = "EXTENSION", f"WAIT — {cand} disekat: harga terlalu jauh dari EMA21."
            elif not body_ok:
                blocked_by, reason = "BODY", f"WAIT — {cand} disekat: badan candle terlalu kecil."
            elif votes < MIN_VOTES:
                blocked_by, reason = "VOTES", f"WAIT — {cand} disekat: undi indikator {votes}/4 (min {MIN_VOTES})."
            elif not htf_ok:
                blocked_by, reason = "HTF", f"WAIT — {cand} disekat: {htf_note}."
            else:
                blocked_by, reason = "SCORE", f"WAIT — {cand} skor {cand_score}/10 < {MIN_SCORE}."

    quality = (
        "STRONG (A)" if side != "WAIT" and score >= 8 else
        "MODERATE (B)" if side != "WAIT" and score >= MIN_SCORE else
        "WAIT"
    )

    support = low30
    resistance = high30
    indicators = {
        "ma_cross": ma_cross,
        "ma_bias": "BULLISH" if ma_bull else "BEARISH" if ma_bear else "NEUTRAL",
        "ema9": ema9[-1],
        "ema21": ema21[-1],
        "vwap": vwap,
        "vwap_bias": vwap_bias,
        "vwap_method": vwap_method,
        "rsi14": rsi14,
        "rsi_bias": rsi_bias,
        "macd": macd_line[-1],
        "macd_signal": macd_signal[-1],
        "macd_histogram": macd_hist[-1],
        "macd_bias": macd_bias,
        "atr14": atr14,
        "atr_ratio": atr_ratio,
        "atr_filter": "PASS" if atr_pass else "BLOCK",
        "buy_votes": buy_votes,
        "sell_votes": sell_votes,
    }

    result = {
        "signal": side,
        "score": score,
        "quality": quality,
        "strategy": setup_type,
        "buy_score": buy_score,
        "sell_score": sell_score,
        "atr14": atr14,
        "support": support,
        "resistance": resistance,
        "trend": trends,
        "indicators": indicators,
        "blocked_by": blocked_by,
        "reason": reason,
        "techniques": {
            "snr": bool(buy_rejection or sell_rejection),
            "smc": bool(buy_sweep or sell_sweep),
            "pa": bool(buy_engulf or sell_engulf),
            "breakout": bool(buy_breakout or sell_breakout),
        },
    }

    if side in ("BUY", "SELL"):
        entry = price
        distance = max(atr14 * 1.5, (current["h"] - current["l"]) * 1.2)
        if side == "BUY":
            sl = min(current["l"] - atr14 * 0.15, entry - distance)
            tp = entry + (entry - sl) * TP_R
        else:
            sl = max(current["h"] + atr14 * 0.15, entry + distance)
            tp = entry - (sl - entry) * TP_R

        result.update({
            "entry": entry,
            "zone_low": entry - atr14 * 0.15,
            "zone_high": entry + atr14 * 0.15,
            "sl": sl,
            "tp1": tp,
            "risk_distance": abs(entry - sl),
        })
    else:
        result.update({
            "entry": None, "zone_low": None, "zone_high": None,
            "sl": None, "tp1": None, "risk_distance": None,
        })

    return result


# ============================================================
# ECONOMIC CALENDAR AND NEWS LOCK
# ============================================================

# Short tokens must match as whole words ("ppi" used to match "shipping").
_NEWS_TOKENS = re.compile(r"\b(?:fomc|fed|cpi|pce|ppi|gdp|ism)\b")
_NEWS_PHRASES = (
    "federal reserve", "interest rate", "rate decision", "inflation",
    "nonfarm", "non-farm", "payroll", "unemployment", "jobless claims",
    "retail sales", "producer price", "powell", "minutes", "jolts",
    "adp employment", "personal income", "personal spending",
    "employment cost", "consumer confidence", "durable goods",
)


def is_news_event(name):
    text = str(name).lower()
    return bool(_NEWS_TOKENS.search(text)) or any(p in text for p in _NEWS_PHRASES)


# Which field of a calendar item carries the time, and which zone a value
# WITHOUT an offset belongs to (the request asks the API for Asia/Kuala_Lumpur).
_CALENDAR_TIME_FIELDS = (
    ("release_at_utc", timezone.utc),
    ("time_utc", timezone.utc),
    ("time_local", MYT),
    ("date", MYT),
)


def fetch_economic_calendar():
    query = urllib.parse.urlencode({
        "country": "US",
        "impact": "high,medium",
        "tz": "Asia/Kuala_Lumpur",
        "limit": "500",
    })
    try:
        key = os.environ.get("FC_API_KEY", "").strip()
        headers = {"X-API-Key": key} if key else None
        try:
            payload = get_json(f"{CALENDAR_URL}?{query}", headers=headers)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403) and not key:
                raise RuntimeError(
                    f"HTTP {exc.code}: Finance Calendar kini perlukan API key "
                    "(tetapkan secret FC_API_KEY)"
                ) from None
            raise
        if not isinstance(payload, dict) or not isinstance(payload.get("events"), list):
            raise RuntimeError("Format kalendar tidak sah")

        events = []

        for item in payload["events"]:
            if not isinstance(item, dict):
                continue
            impact = str(item.get("impact") or "").lower()
            importance = {"high": 3, "medium": 2, "low": 1}.get(impact, 0)
            name = str(
                item.get("title") or item.get("name")
                or item.get("series_name") or ""
            ).strip()
            if importance < 2 or not name:
                continue
            if not is_news_event(name):
                continue

            raw_date, naive_tz = None, timezone.utc
            for field, zone in _CALENDAR_TIME_FIELDS:
                if item.get(field):
                    raw_date, naive_tz = item[field], zone
                    break
            if not raw_date:
                continue

            # Normalise to an explicit-offset UTC string: a UTC field without
            # an offset used to be read as Malaysia time (8 hours wrong).
            time_known = bool(re.search(r"\d{1,2}:\d{2}", str(raw_date)))
            try:
                date_value = iso(parse_datetime(raw_date, naive_tz))
            except (TypeError, ValueError):
                date_value, time_known = str(raw_date), False

            events.append({
                "date": date_value,
                "time_known": time_known,
                "country": item.get("country", "US"),
                "event": name,
                "importance": importance,
                "actual": item.get("actual") or "",
                "forecast": item.get("consensus") or item.get("forecast") or "",
                "previous": item.get("prior") or item.get("previous") or "",
                "currency": "USD",
                "source_url": item.get("url") or CALENDAR_PAGE,
            })

        return {
            "status": "FRESH",
            "source": "Finance Calendar API",
            "updated_utc": now().isoformat(),
            "events": events[:100],
            "message": "Kalendar berjaya dimuatkan.",
            "url": CALENDAR_PAGE,
            "attribution_url": "https://www.financecalendar.com/",
            "timezone_note": "Waktu paparan Asia/Kuala_Lumpur.",
        }
    except Exception as exc:
        return {
            "status": "ERROR",
            "source": "Finance Calendar API",
            "updated_utc": now().isoformat(),
            "events": [],
            "message": f"Kalendar tidak tersedia: {safe_text(exc)}",
            "url": CALENDAR_PAGE,
            "attribution_url": "https://www.financecalendar.com/",
            "timezone_note": "Waktu acara tidak dapat disahkan.",
        }


def get_calendar(state, run_time):
    """Calendar with a cache: fetched at most once per CALENDAR_REFRESH_MIN.

    A failed fetch falls back to the cached copy (up to
    CALENDAR_MAX_STALE_HOURS old) so the news lock does not silently switch
    off every time the free calendar API hiccups.
    """
    cache = state.get("calendar_cache")
    cached = None
    age_min = None
    if isinstance(cache, dict) and isinstance(cache.get("calendar"), dict):
        try:
            age_min = (run_time - parse_datetime(cache["fetched_utc"])).total_seconds() / 60
            cached = cache["calendar"]
        except (KeyError, TypeError, ValueError):
            cached = None

    if cached is not None and 0 <= age_min < CALENDAR_REFRESH_MIN:
        out = dict(cached)
        out["from_cache"] = True
        out["cache_age_minutes"] = round(age_min)
        return out

    fresh = fetch_economic_calendar()
    if isinstance(fresh, dict) and fresh.get("status") == "FRESH":
        state["calendar_cache"] = {"fetched_utc": iso(run_time), "calendar": fresh}
        return fresh

    if cached is not None and 0 <= age_min <= CALENDAR_MAX_STALE_HOURS * 60:
        out = dict(cached)
        out["from_cache"] = True
        out["cache_age_minutes"] = round(age_min)
        out["message"] = (
            f"Kalendar daripada cache ({round(age_min)} minit lalu); "
            "sambungan semasa gagal."
        )
        return out

    return fresh


def news_lock(calendar):
    """
    Calendar failure is fail-open:
    - CALENDAR_ERROR is reported.
    - blocks_signal remains False.
    - Signal generation continues without news filtering.

    A valid calendar can still block new entries within +-30 minutes.
    """
    if not isinstance(calendar, dict) or calendar.get("status") != "FRESH":
        return {
            "status": "CALENDAR_ERROR",
            "blocks_signal": False,
            "event": None,
            "minutes_to_event": None,
            "message": (
                "Calendar unavailable — signal continues without "
                "news filtering."
            ),
        }

    current = now()
    active_locks = []

    for event in calendar.get("events", []):
        if not isinstance(event, dict) or event.get("time_known") is False:
            continue          # a date without a time cannot lock a window
        try:
            event_time = parse_datetime(event["date"], MYT)
        except (KeyError, TypeError, ValueError):
            continue

        delta_minutes = (event_time - current).total_seconds() / 60
        if -NEWS_LOCK_MINUTES <= delta_minutes <= NEWS_LOCK_MINUTES:
            active_locks.append((abs(delta_minutes), delta_minutes, event))

    if active_locks:
        _, delta, event = min(active_locks, key=lambda x: x[0])
        return {
            "status": "NEWS_LOCK",
            "blocks_signal": True,
            "event": event.get("event"),
            "minutes_to_event": round(delta),
            "message": (
                f"NEWS LOCK: {event.get('event')} dalam tetingkap "
                f"{NEWS_LOCK_MINUTES} minit sebelum/selepas berita."
            ),
        }

    return {
        "status": "NORMAL",
        "blocks_signal": False,
        "event": None,
        "minutes_to_event": None,
        "message": "Tiada berita terpilih dalam tetingkap sekatan ±30 minit.",
    }


# ============================================================
# NOTIFICATIONS (persisted queue)
# ============================================================

def notify(title, message):
    if not NTFY_TOPIC:
        print("NTFY skipped: NTFY_TOPIC belum ditetapkan.")
        return False

    request = urllib.request.Request(
        f"{NTFY_SERVER}/{NTFY_TOPIC}",
        data=message.encode("utf-8"),
        method="POST",
        headers={
            "Title": title.encode("ascii", "replace").decode("ascii"),
            "Priority": "high",
            "Tags": "chart",
        },
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        if not 200 <= response.status < 300:
            raise RuntimeError(f"ntfy HTTP {response.status}")
    return True


def enqueue_notification(state, key, title, message):
    """Queue one message; the same key is never queued or sent twice."""
    sent = state.setdefault("notified_keys", [])
    queue = state.setdefault("notify_queue", [])
    if key in sent or any(item.get("key") == key for item in queue):
        return False
    queue.append({
        "key": key, "title": title, "message": message,
        "tries": 0, "queued_utc": iso(now()),
    })
    return True


def flush_notifications(state):
    """Send queued messages. Failed ones stay queued (up to NOTIFY_MAX_TRIES)."""
    queue = state.get("notify_queue")
    if not isinstance(queue, list) or not queue:
        return 0
    if not NTFY_TOPIC:
        state["notify_queue"] = []        # nothing configured: do not pile up
        return 0

    sent_keys = state.setdefault("notified_keys", [])
    remaining, delivered = [], 0
    for item in queue:
        if not isinstance(item, dict):
            continue
        try:
            ok = bool(notify(item.get("title", "MCD"), item.get("message", "")))
        except Exception as exc:
            ok = False
            item["last_error"] = safe_text(exc)
        if ok:
            sent_keys.append(item.get("key"))
            delivered += 1
            continue
        item["tries"] = int(item.get("tries", 0)) + 1
        if item["tries"] < NOTIFY_MAX_TRIES:
            remaining.append(item)
        else:
            sent_keys.append(item.get("key"))     # give up, do not re-queue
    state["notify_queue"] = remaining
    state["notified_keys"] = sent_keys[-MAX_NOTIFIED_KEYS:]
    return delivered


def setup_message(setup):
    return (
        f'MCD SIGNAL {setup["side"]}\n'
        f'Symbol: {SYMBOL} | M5\n'
        f'Entry: {fmt(setup.get("entry"))} (harga boleh dilaksana semasa isyarat)\n'
        f'SL: {fmt(setup.get("sl"))}\n'
        f'TP: {fmt(setup.get("tp1"))} ({TP_R:g}R)\n'
        f'Skor: {setup.get("score")}/10 | Setup: {setup.get("strategy")}\n'
        f'Tamat tempoh jika belum selesai: {SETUP_MAX_AGE_MIN} minit\n'
        'Manual execution only; no order was sent.'
    )


def result_message(setup):
    r = setup.get("r_multiple")
    r_text = f"{r:+.2f}R" if finite(r) else "N/A"
    return (
        f'MCD HASIL {setup.get("status")} - {setup.get("side")}\n'
        f'Entry: {fmt(setup.get("entry"))} | Keluar: {fmt(setup.get("exit_price"))}\n'
        f'Keputusan: {r_text} ({setup.get("exit_source", "")})\n'
        f'ID: {setup.get("id")}'
    )


# ============================================================
# MULTIPLE ACTIVE SETUPS AND HISTORY
# ============================================================

def _valid_active_setup(setup):
    """Return True only for a structurally valid ACTIVE setup."""
    if not isinstance(setup, dict):
        return False
    if setup.get("status") != "ACTIVE":
        return False
    if setup.get("side") not in ("BUY", "SELL"):
        return False

    entry = setup.get("entry")
    sl = setup.get("sl")
    tp = setup.get("tp1")

    if not all(finite(x) for x in (entry, sl, tp)):
        return False

    if setup["side"] == "BUY":
        return sl < entry < tp

    return sl > entry > tp


def tag_legacy_rows(history):
    """Flag old rows that were settled long after their own lifetime.

    Before V3.2 a setup could stay ACTIVE for days and then be marked TP/SL at
    whatever price the next quote showed (up to 49R past the level). Those rows
    say nothing about the signal, so they are kept but excluded from the stats.
    """
    limit = SETUP_MAX_AGE_MIN * 60
    for item in history:
        if not isinstance(item, dict) or item.get("quality_flag"):
            continue
        if item.get("status") not in ("TP_HIT", "SL_HIT") or "r_multiple" in item:
            continue
        try:
            created = parse_datetime(item["created_utc"])
            closed = parse_datetime(item["closed_utc"])
        except (KeyError, TypeError, ValueError):
            continue
        if (closed - created).total_seconds() > limit:
            item["quality_flag"] = LEGACY_FLAG


def ensure_state(state):
    """
    Normalize saved state and recover active setups.

    Recovery order:
    1. active_setups
    2. legacy active_setup
    3. ACTIVE records from signal_history

    Terminal TP_HIT and SL_HIT history rows are never reactivated.
    """
    if not isinstance(state, dict):
        state = {}

    raw_active = state.get("active_setups")
    if not isinstance(raw_active, list):
        raw_active = []

    history = state.get("signal_history")
    if not isinstance(history, list):
        history = []

    candidates = []

    # First priority: current active_setups.
    candidates.extend(raw_active)

    # Second priority: legacy single active_setup.
    legacy = state.get("active_setup")
    if isinstance(legacy, dict):
        candidates.append(legacy)

    # Third priority: recover ACTIVE rows missing from active_setups.
    candidates.extend(
        item for item in history
        if isinstance(item, dict) and item.get("status") == "ACTIVE"
    )

    recovered = []
    seen_ids = set()

    for setup in candidates:
        if not _valid_active_setup(setup):
            continue

        setup_id = setup.get("id")

        # Setup records created by this monitor always have IDs.
        # For older records without IDs, use a stable fallback key.
        if not setup_id:
            setup_id = (
                f"LEGACY-{setup.get('side')}-"
                f"{setup.get('created_candle_t', setup.get('created_utc', 'UNKNOWN'))}"
            )
            setup = dict(setup)
            setup["id"] = setup_id

        if setup_id in seen_ids:
            continue

        seen_ids.add(setup_id)
        recovered.append(dict(setup))

    state["active_setups"] = recovered

    # Keep history rows, including terminal rows.
    valid_history = [
        item for item in history
        if isinstance(item, dict)
    ]

    # Ensure each recovered active setup is represented in history.
    history_by_id = {
        item.get("id"): item
        for item in valid_history
        if item.get("id")
    }

    for setup in recovered:
        setup_id = setup["id"]
        if setup_id in history_by_id:
            history_by_id[setup_id].update(setup)
        else:
            valid_history.append(dict(setup))

    # Remove only the legacy field after migration.
    state.pop("active_setup", None)

    # Preserve active setups even if history exceeds MAX_HISTORY.
    active_ids = {x["id"] for x in recovered}
    if len(valid_history) > MAX_HISTORY:
        active_rows = [
            item for item in valid_history
            if item.get("id") in active_ids
        ]
        terminal_and_old_rows = [
            item for item in valid_history
            if item.get("id") not in active_ids
        ]
        keep_count = max(0, MAX_HISTORY - len(active_rows))
        valid_history = terminal_and_old_rows[-keep_count:] + active_rows

    tag_legacy_rows(valid_history)
    state["signal_history"] = valid_history

    # V3.2 containers.
    if not isinstance(state.get("notify_queue"), list):
        state["notify_queue"] = []
    if not isinstance(state.get("notified_keys"), list):
        state["notified_keys"] = []
    if not isinstance(state.get("trend_cache"), dict):
        state["trend_cache"] = {}
    return state


def setup_id_for(side, candle_t):
    return f"{SETUP_ID_PREFIX}-{side}-{candle_t}"


def find_history_row(state, setup_id):
    for item in state.get("signal_history", []):
        if isinstance(item, dict) and item.get("id") == setup_id:
            return item
    return None


def rebase_to_quote(result, quote):
    """Re-price the entry at what a trader can actually get (ask / bid).

    The stop stays where the structure puts it; the target is recomputed so the
    reward is still TP_R times the REAL risk. Returns False if the geometry no
    longer makes sense.
    """
    side = result["signal"]
    ref = quote["ask"] if side == "BUY" else quote["bid"]
    sl = result["sl"]
    atr = result["atr14"]
    if side == "BUY":
        if not sl < ref:
            return False
    elif not sl > ref:
        return False

    risk = abs(ref - sl)
    if risk <= 0:
        return False
    tp = ref + risk * TP_R if side == "BUY" else ref - risk * TP_R
    result.update({
        "signal_close": result["entry"],
        "entry": ref,
        "zone_low": ref - atr * 0.15,
        "zone_high": ref + atr * 0.15,
        "tp1": tp,
        "risk_distance": risk,
    })
    return True


def create_setup(result, candle, quote, run_time=None):
    side = result["signal"]
    key = f"{side}-{candle['t']}"
    run_time = run_time or now()
    entered_epoch = int(run_time.timestamp())

    return {
        "id": f"{SETUP_ID_PREFIX}-{key}",
        "key": key,
        "side": side,
        "status": "ACTIVE",
        "entry": result["entry"],
        "zone_low": result["zone_low"],
        "zone_high": result["zone_high"],
        "sl": result["sl"],
        "tp1": result["tp1"],
        "risk_distance": result["risk_distance"],
        "strategy": result["strategy"],
        "score": result["score"],
        "score_ver": SCORE_VERSION,
        "quality": result["quality"],
        "atr14": result.get("atr14"),
        "signal_close": result.get("signal_close"),
        "spread_at_entry": quote["spread"],
        "htf": dict(result.get("trend") or {}),
        "created_candle_t": candle["t"],
        "created_utc": iso(datetime.fromtimestamp(
            candle["t"] + 300, timezone.utc
        )),
        "entered_utc": iso(run_time),
        "expires_utc": iso_epoch(entered_epoch + SETUP_MAX_AGE_MIN * 60),
        "created_quote_utc": quote["timestamp"],
        "last_checked_quote_timestamp": None,
        "last_checked_candle_t": None,
        "closed_utc": None,
        "exit_price": None,
        "exit_reason": None,
    }


def setup_epochs(setup):
    """(entered_epoch, expires_epoch) for a setup, or (None, None)."""
    for key in ("entered_utc", "created_utc"):
        raw = setup.get(key)
        if not raw:
            continue
        try:
            entered = int(parse_datetime(raw).timestamp())
        except (TypeError, ValueError):
            continue
        return entered, entered + SETUP_MAX_AGE_MIN * 60
    return None, None


def r_multiple(side, entry, risk, exit_price):
    if not all(finite(x) for x in (entry, risk, exit_price)) or risk <= 0:
        return None
    move = exit_price - entry if side == "BUY" else entry - exit_price
    return round(move / risk, 3)


def _close_setup(setup, status, exit_price, price_type, source, closed_epoch,
                 ambiguous=False, quote_stamp=None):
    risk = abs(float(setup["entry"]) - float(setup["sl"]))
    setup["status"] = status
    setup["exit_reason"] = status
    setup["exit_price"] = exit_price
    setup["exit_price_type"] = price_type
    setup["exit_source"] = source
    setup["closed_utc"] = iso_epoch(closed_epoch)
    setup["r_multiple"] = r_multiple(
        setup["side"], float(setup["entry"]), risk, exit_price
    )
    if ambiguous:
        setup["ambiguous_bar"] = True
    if quote_stamp:
        setup["exit_quote_utc"] = quote_stamp
    return setup


def monitor_active_setups(state, quote=None, candles=None, run_time=None):
    """Decide TP / SL / EXPIRED for every active setup.

    1. Closed M5 candles after the signal candle are replayed in order, so a
       late or skipped run cannot miss a touch. If SL and TP are both inside one
       candle the order is unknown and SL is recorded (pessimistic). A gap past
       the stop is priced at the open, not at the stop; a gap past the target is
       credited at the target only.
    2. The sampled quote then covers the candle that is still forming.
    3. A setup that is still unresolved after SETUP_MAX_AGE_MIN minutes
       EXPIRES, marked at the last close inside its lifetime.
    """
    run_time = run_time or now()
    run_epoch = int(run_time.timestamp())
    bars = sorted(candles or [], key=lambda c: c["t"])
    still_active, changed = [], []

    for setup in state["active_setups"]:
        if not isinstance(setup, dict) or setup.get("status") != "ACTIVE":
            continue
        side = setup.get("side")
        if side not in ("BUY", "SELL"):
            continue
        try:
            sl = float(setup["sl"])
            tp = float(setup["tp1"])
            float(setup["entry"])
        except (KeyError, TypeError, ValueError):
            still_active.append(setup)
            continue

        entered, expires = setup_epochs(setup)

        after_t = setup.get("created_candle_t")
        if not isinstance(after_t, int):
            after_t = (entered - 300) if entered is not None else run_epoch
        checked_t = setup.get("last_checked_candle_t")
        if isinstance(checked_t, int):
            after_t = max(after_t, checked_t)

        outcome = None
        for c in bars:
            if c["t"] <= after_t:
                continue
            close_t = c["t"] + 300
            if expires is not None and close_t > expires:
                break
            setup["last_checked_candle_t"] = c["t"]
            setup["last_mark_price"] = c["c"]
            setup["last_mark_epoch"] = close_t

            if side == "BUY":
                sl_hit, tp_hit = c["l"] <= sl, c["h"] >= tp
            else:
                sl_hit, tp_hit = c["h"] >= sl, c["l"] <= tp

            if sl_hit:
                if side == "BUY":
                    exit_price = min(sl, c["o"])
                    gap = c["o"] < sl
                else:
                    exit_price = max(sl, c["o"])
                    gap = c["o"] > sl
                outcome = ("SL_HIT", exit_price, "GAP_OPEN" if gap else "LEVEL",
                           "CANDLE", close_t, tp_hit, None)
                break
            if tp_hit:
                outcome = ("TP_HIT", tp, "LEVEL", "CANDLE", close_t, False, None)
                break

        in_life = expires is None or run_epoch < expires
        if outcome is None and quote is not None and in_life:
            stamp = quote["timestamp"]
            if setup.get("last_checked_quote_timestamp") != stamp:
                setup["last_checked_quote_timestamp"] = stamp
                sampled = quote["bid"] if side == "BUY" else quote["ask"]
                if side == "BUY":
                    sl_hit, tp_hit = sampled <= sl, sampled >= tp
                else:
                    sl_hit, tp_hit = sampled >= sl, sampled <= tp
                try:
                    q_epoch = int(parse_datetime(stamp).timestamp())
                except (TypeError, ValueError):
                    q_epoch = run_epoch
                if sl_hit:
                    exit_price = min(sl, sampled) if side == "BUY" else max(sl, sampled)
                    outcome = ("SL_HIT", exit_price,
                               "QUOTE", "QUOTE", q_epoch, False, stamp)
                elif tp_hit:
                    outcome = ("TP_HIT", tp, "LEVEL", "QUOTE", q_epoch, False, stamp)

        if outcome is None and expires is not None and run_epoch >= expires:
            mark = setup.get("last_mark_price")
            if finite(mark):
                outcome = ("EXPIRED", mark, "MARK", "EXPIRY", expires, False, None)
            elif quote is not None:
                sampled = quote["bid"] if side == "BUY" else quote["ask"]
                outcome = ("EXPIRED", sampled, "QUOTE", "EXPIRY", expires, False,
                           quote["timestamp"])

        if outcome is None:
            still_active.append(setup)
            continue

        status, exit_price, price_type, source, closed_epoch, ambiguous, q_stamp = outcome
        _close_setup(setup, status, exit_price, price_type, source,
                     closed_epoch, ambiguous, q_stamp)
        changed.append(setup)

    state["active_setups"] = still_active
    return changed


def update_history(state, changed_setups):
    history = state["signal_history"]
    by_id = {
        item.get("id"): item for item in history
        if isinstance(item, dict) and item.get("id")
    }

    for setup in changed_setups:
        setup_id = setup["id"]
        if setup_id in by_id:
            by_id[setup_id].update(setup)
        else:
            history.append(dict(setup))

    # Keep active and terminal records in the same history ledger.
    known = {x.get("id") for x in history if isinstance(x, dict)}
    for setup in state["active_setups"]:
        if setup.get("id") not in known:
            history.append(dict(setup))

    # Update any existing active history row from the current active state.
    by_id = {
        item.get("id"): item for item in history
        if isinstance(item, dict) and item.get("id")
    }
    for setup in state["active_setups"]:
        if setup.get("id") in by_id:
            by_id[setup["id"]].update(setup)

    # Keep all active rows; trim older non-active rows first.
    active_ids = {
        setup.get("id") for setup in state["active_setups"]
        if isinstance(setup, dict)
    }
    if len(history) > MAX_HISTORY:
        active_rows = [
            item for item in history
            if isinstance(item, dict) and item.get("id") in active_ids
        ]
        other_rows = [
            item for item in history
            if not (isinstance(item, dict) and item.get("id") in active_ids)
        ]
        keep_count = max(0, MAX_HISTORY - len(active_rows))
        history = other_rows[-keep_count:] + active_rows

    state["signal_history"] = history


# ============================================================
# PERFORMANCE
# ============================================================

def row_r(item):
    """Result of one closed row in R (risk units), or None if unknown."""
    value = item.get("r_multiple")
    if finite(value):
        return float(value)
    status = item.get("status")
    if status == "SL_HIT":
        return -1.0
    if status == "TP_HIT":
        entry, sl, tp = item.get("entry"), item.get("sl"), item.get("tp1")
        if all(finite(x) for x in (entry, sl, tp)) and entry != sl:
            return abs(tp - entry) / abs(entry - sl)
    return None


def wilson_interval(wins, n, z=1.96):
    """95% Wilson interval for a win rate, in percent."""
    if n <= 0:
        return None
    p = wins / n
    denom = 1 + z * z / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return [round(max(0.0, (centre - margin) / denom) * 100, 1),
            round(min(1.0, (centre + margin) / denom) * 100, 1)]


def _group_stats(rows):
    tp = sum(x.get("status") == "TP_HIT" for x in rows)
    sl = sum(x.get("status") == "SL_HIT" for x in rows)
    expired = sum(x.get("status") == "EXPIRED" for x in rows)
    decided = tp + sl
    rs = [r for r in (row_r(x) for x in rows) if r is not None]
    return {
        "n": len(rows),
        "tp": tp,
        "sl": sl,
        "expired": expired,
        "win_rate_percent": round(tp / decided * 100, 1) if decided else None,
        "avg_r": round(statistics.mean(rs), 3) if rs else None,
    }


def _score_bucket(score):
    if not finite(score):
        return None
    return "8-10" if score >= 8 else "6-7"


def calculate_performance(history):
    rows = [x for x in history if isinstance(x, dict)]
    excluded = [x for x in rows if x.get("quality_flag") == LEGACY_FLAG]
    counted = [x for x in rows if x.get("quality_flag") != LEGACY_FLAG]

    terminal = [x for x in counted if x.get("status") in ("TP_HIT", "SL_HIT")]
    expired = [x for x in counted if x.get("status") == "EXPIRED"]
    closed = terminal + expired

    tp = sum(item.get("status") == "TP_HIT" for item in terminal)
    sl = sum(item.get("status") == "SL_HIT" for item in terminal)
    decided = len(terminal)

    r_values = []
    profit_usd = loss_usd = 0.0
    for item in closed:
        r = row_r(item)
        if r is None:
            continue
        r_values.append(r)
        entry, sl_level = item.get("entry"), item.get("sl")
        if all(finite(x) for x in (entry, sl_level)):
            # price distance x 1 oz = USD for 0.01 lot XAUUSD
            value = r * abs(entry - sl_level)
            if value >= 0:
                profit_usd += value
            else:
                loss_usd += -value

    by_strategy = {}
    for item in closed:
        name = str(item.get("strategy") or "—").upper()
        by_strategy.setdefault(name, []).append(item)
    by_score = {}
    for item in closed:
        if item.get("score_ver") != SCORE_VERSION:
            continue
        bucket = _score_bucket(item.get("score"))
        if bucket:
            by_score.setdefault(bucket, []).append(item)

    return {
        "total_entries": len(history),
        "active_entries": sum(x.get("status") == "ACTIVE" for x in history),
        "tp_hits": tp,
        "sl_hits": sl,
        "expired_entries": len(expired),
        "decided_entries": decided,
        "win_rate_percent": round(tp / decided * 100, 2) if decided else None,
        "win_rate_ci95": wilson_interval(tp, decided),
        "break_even_win_rate_percent": round(100 / (1 + TP_R), 1),
        "avg_r": round(statistics.mean(r_values), 3) if r_values else None,
        "total_r": round(sum(r_values), 2) if r_values else None,
        "gross_profit_usd_001": round(profit_usd, 2),
        "gross_loss_usd_001": round(loss_usd, 2),
        "net_usd_001": round(profit_usd - loss_usd, 2),
        "excluded_stale_entries": len(excluded),
        "sample_warning": decided < 30,
        "by_side": {
            side: _group_stats([x for x in closed if x.get("side") == side])
            for side in ("BUY", "SELL")
        },
        "by_strategy": {k: _group_stats(v) for k, v in sorted(by_strategy.items())},
        "by_score": {k: _group_stats(v) for k, v in sorted(by_score.items())},
        "note": (
            "Keputusan dimodelkan daripada candle M5 Twelve Data dan quote "
            "Biquote, bukan pengesahan fill broker. Rekod lama yang diselesaikan "
            "jauh selepas tempoh setup dikecualikan."
        ),
    }


def public_row(item):
    keys = (
        "id", "side", "status", "entry", "sl", "tp1", "strategy", "score",
        "score_ver", "quality", "created_utc", "closed_utc", "exit_price",
        "exit_reason", "exit_source", "r_multiple", "quality_flag",
        "ambiguous_bar",
    )
    return {k: item[k] for k in keys if k in item}


# ============================================================
# MAIN LOOP
# ============================================================

def _block(result, label, code, reason):
    result.update({
        "signal": "WAIT", "quality": "WAIT", "strategy": label,
        "entry": None, "zone_low": None, "zone_high": None,
        "sl": None, "tp1": None, "risk_distance": None,
        "blocked_by": code, "reason": reason,
    })


def apply_gates(result, quote, news, state, candle, run_time):
    """Run the execution-side gates on a BUY/SELL candidate.

    Returns a NEW setup dict when the candidate may be recorded, otherwise
    None (and `result` has been turned into a WAIT with the reason).
    """
    side = result["signal"]
    if side not in ("BUY", "SELL"):
        return None

    existing = find_history_row(state, setup_id_for(side, candle["t"]))
    if existing is not None:
        if existing.get("status") == "ACTIVE":
            for key in ("entry", "zone_low", "zone_high", "sl", "tp1", "risk_distance"):
                if key in existing:
                    result[key] = existing[key]
            result["reason"] = "Setup aktif direkodkan (candle yang sama)."
        else:
            _block(result, "DUPLIKAT", "DUPLICATE",
                   f"WAIT — setup candle ini sudah {existing.get('status')}.")
        return None

    if news["blocks_signal"]:
        _block(result, "NEWS FILTER", "NEWS", news["message"])
        return None

    executable = quote["ask"] if side == "BUY" else quote["bid"]
    drift = abs(executable - result["entry"])
    if drift > result["atr14"] * MAX_ENTRY_DRIFT_ATR:
        _block(result, "NO CHASE", "DRIFT",
               f"WAIT — harga sudah bergerak {drift / result['atr14']:.2f} ATR "
               f"dari isyarat (maks {MAX_ENTRY_DRIFT_ATR:g}).")
        return None

    if not rebase_to_quote(result, quote):
        _block(result, "GEOMETRY", "GEOMETRY",
               "WAIT — harga semasa sudah melepasi SL; setup tidak sah.")
        return None

    if quote["spread"] > MAX_SPREAD_RISK_FRAC * result["risk_distance"]:
        _block(result, "SPREAD", "SPREAD",
               f"WAIT — spread {quote['spread']:.2f} terlalu besar berbanding "
               f"jarak SL {result['risk_distance']:.2f}.")
        return None

    active = state["active_setups"]
    if any(item.get("side") == side for item in active):
        _block(result, "ACTIVE LIMIT", "ACTIVE_LIMIT",
               f"WAIT — setup {side} masih aktif; tunggu ia selesai.")
        return None
    if len(active) >= MAX_ACTIVE_SETUPS:
        _block(result, "ACTIVE LIMIT", "ACTIVE_LIMIT",
               f"WAIT — sudah ada {len(active)} setup aktif (had {MAX_ACTIVE_SETUPS}).")
        return None

    return create_setup(result, candle, quote, run_time)


def _new_public(run_time, calendar, news, state):
    return {
        "version": VERSION,
        "symbol": SYMBOL,
        "timeframe": "M5",
        "data_source": "Twelve Data OHLC + Biquote sampled quote",
        "data_note": (
            "Bukan feed rasmi broker HFM XAUUSDc. Bandingkan harga "
            "dengan MT5 sebelum membuat keputusan."
        ),
        "updated_utc": run_time.isoformat(),
        "data_status": "DATA_ERROR",
        "signal": "WAIT",
        "score": 0,
        "quality": "WAIT",
        "reason": "Menunggu data.",
        "blocked_by": None,
        "entry": None,
        "zone_low": None,
        "zone_high": None,
        "sl": None,
        "tp1": None,
        "risk_distance": None,
        "price": None,
        "quote_bid": None,
        "quote_ask": None,
        "quote_mid": None,
        "quote_spread": None,
        "quote_timestamp_utc": None,
        "quote_age_seconds": None,
        "trend": {
            "d1": "UNKNOWN", "h4": "UNKNOWN", "h1": "UNKNOWN",
            "m30": "UNKNOWN", "m15": "UNKNOWN",
        },
        "trend_45m": "UNKNOWN",
        "indicators": {},
        "techniques": {
            "snr": False, "smc": False, "pa": False, "breakout": False,
        },
        "economic_calendar": calendar,
        "news_impact": news,
        "config": {
            "score_version": SCORE_VERSION,
            "min_score": MIN_SCORE,
            "min_votes": MIN_VOTES,
            "tp_r": TP_R,
            "setup_max_age_min": SETUP_MAX_AGE_MIN,
            "max_entry_drift_atr": MAX_ENTRY_DRIFT_ATR,
            "max_active_setups": MAX_ACTIVE_SETUPS,
        },
        "chart_candles": [],
    }


def _attach_book(public, state):
    """Active setups, history (compact) and performance from the full state."""
    history = state["signal_history"]
    public["active_setups"] = state["active_setups"]
    public["active_setup"] = (
        state["active_setups"][-1] if state["active_setups"] else None
    )
    public["signal_history"] = [public_row(x) for x in history[-PUBLIC_HISTORY_ROWS:]]
    public["history_total"] = len(history)
    public["performance"] = calculate_performance(history)
    public["notify_queue_size"] = len(state.get("notify_queue", []))


def main():
    run_time = now()
    run_epoch = int(run_time.timestamp())
    state = ensure_state(read_state())

    # Calendar failure is handled by news_lock() as non-blocking.
    calendar = get_calendar(state, run_time)
    news = news_lock(calendar)
    public = _new_public(run_time, calendar, news, state)

    quote, candles, data_error = None, None, None
    try:
        quote = get_quote()
    except Exception as exc:
        data_error = exc

    # Weekend / closed market and nothing to watch: do not burn API credits.
    if quote is not None or state["active_setups"]:
        try:
            candles = [x for x in get_bars("5m", 1000) if not x["is_open"]]
        except Exception as exc:
            data_error = data_error or exc

    # 1. Existing setups are monitored whatever the signal engine does next.
    try:
        changed = monitor_active_setups(state, quote, candles, run_time)
        update_history(state, changed)
        for setup in changed:
            enqueue_notification(
                state, f'{setup["id"]}:{setup["status"]}',
                f'MCD HASIL - {setup["status"]}', result_message(setup),
            )
    except Exception as exc:
        public["monitor_error"] = safe_text(exc)
        print("MCD monitor error:", safe_text(exc))

    # 2. New signal.
    try:
        if data_error is not None:
            raise data_error
        if not candles or len(candles) < MIN_BARS:
            raise RuntimeError(f"Candle M5 tidak mencukupi: {len(candles or [])}")

        last = candles[-1]
        candle_age = run_epoch - (last["t"] + 300)

        if candle_age < 0 or candle_age > MAX_CANDLE_AGE:
            raise RuntimeError(f"Candle M5 lapuk: {candle_age}s")
        if len(candles) > 1 and last["t"] - candles[-2]["t"] > 600:
            raise RuntimeError("Jurang candle M5 terlalu besar")

        trends = resolve_trends(state, run_epoch)
        result = evaluate(candles, trends)

        setup = apply_gates(result, quote, news, state, last, run_time)
        if setup is not None:
            state["active_setups"].append(setup)
            state["signal_history"].append(dict(setup))
            enqueue_notification(
                state, f'{setup["id"]}:NEW',
                f'MCD SIGNAL - {setup["side"]}', setup_message(setup),
            )

        update_history(state, [])

        public.update(result)
        public.update({
            "data_status": "FRESH",
            "updated_utc": run_time.isoformat(),
            "last_candle_utc": iso_epoch(last["t"] + 300),
            "candle_age_seconds": candle_age,
            "price": quote["mid"],
            "quote_bid": quote["bid"],
            "quote_ask": quote["ask"],
            "quote_mid": quote["mid"],
            "quote_spread": quote["spread"],
            "quote_timestamp_utc": quote["timestamp"],
            "quote_age_seconds": quote["age"],
            "quote_source": "Biquote API",
            "ohlc_source": "Twelve Data",
            "market_state": "open",
            "trend": trends,
            "trend_45m": (
                "BULLISH" if candles[-1]["c"] > candles[-10]["c"]
                else "BEARISH" if candles[-1]["c"] < candles[-10]["c"]
                else "FLAT"
            ),
            "chart_candles": [
                {key: candle[key] for key in ("t", "o", "h", "l", "c")}
                for candle in candles[-60:]
            ],
        })

        if public["signal"] in ("BUY", "SELL"):
            if setup is not None:
                public["reason"] = (
                    "Setup baharu direkodkan. Sahkan harga, spread dan "
                    "risiko pada platform broker sebelum entry manual."
                )
            else:
                public["reason"] = result.get("reason") or "Setup aktif direkodkan."
        elif not public.get("reason"):
            public["reason"] = (
                f'WAIT — BUY {result["buy_score"]}/10; '
                f'SELL {result["sell_score"]}/10.'
            )

        # Keep calendar status visible even when the signal engine runs normally.
        if news["status"] == "CALENDAR_ERROR":
            public["calendar_notice"] = news["message"]

        state["last_status"] = "DATA_VALID"
        state["last_error"] = None
        state["last_run_utc"] = run_time.isoformat()
        state["last_candle_t"] = last["t"]

    except Exception as exc:
        text = safe_text(exc)
        public.update({
            "data_status": "DATA_ERROR",
            "signal": "WAIT",
            "score": 0,
            "quality": "WAIT",
            "reason": f"DATA_ERROR — {text}. Signal baharu disekat.",
            "entry": None,
            "zone_low": None,
            "zone_high": None,
            "sl": None,
            "tp1": None,
            "risk_distance": None,
            "indicators": {},
            "chart_candles": [],
        })
        state["last_status"] = "DATA_ERROR"
        state["last_error"] = text
        state["last_run_utc"] = run_time.isoformat()
        print("MCD DATA_ERROR:", text)

    _attach_book(public, state)

    # Persist first, notify afterwards: a crash can never lose a recorded setup
    # and then send a second alert for it on the next run.
    write_json(STATUS_FILE, public, compact=True)
    write_state_if_changed(state)

    if not DEFER_NOTIFY:
        flush_notifications(state)
        write_state_if_changed(state)


def flush_only():
    """`--flush`: send queued notifications and save the updated queue."""
    state = ensure_state(read_state())
    delivered = flush_notifications(state)
    write_state_if_changed(state)
    print(f"Notifikasi dihantar: {delivered}; baki dalam giliran: "
          f"{len(state.get('notify_queue', []))}")


if __name__ == "__main__":
    try:
        if "--flush" in sys.argv[1:]:
            flush_only()
        else:
            main()
    except StateCorruptError as exc:
        print("FATAL:", exc, file=sys.stderr)
        raise SystemExit(1)
