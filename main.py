#!/usr/bin/env python3
"""
CRT KING AI — Strict multi-timeframe scanner (OKX public market data).
READ ONLY: this program never places or manages orders.

Required Railway variables:
  TELEGRAM_BOT_TOKEN
  TELEGRAM_CHAT_ID

Optional:
  SCAN_INTERVAL_SECONDS=180
  TOP_N=20
  ENABLE_SCALPING=true
  ENABLE_SWING=true

Strict, rule-based definitions are documented in the alert and README comments.
This is an educational scanner, not a guarantee of profitable signals.
"""
import os
import time
import logging
import csv
import threading
import math
from bisect import bisect_right
from datetime import datetime, timezone, timedelta

import requests

# -------------------- SETTINGS --------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)
log = logging.getLogger("CRT_KING_STRICT")

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
SCAN_INTERVAL = max(60, int(os.getenv("SCAN_INTERVAL_SECONDS", "180")))
TOP_N = max(5, min(50, int(os.getenv("TOP_N", "20"))))
ENABLE_SCALPING = os.getenv("ENABLE_SCALPING", "true").lower() == "true"
ENABLE_SWING = os.getenv("ENABLE_SWING", "true").lower() == "true"

OKX = "https://www.okx.com"
COOLDOWN_SECONDS = 3600
TIMEFRAMES = ("4H", "1H", "5m", "15m")
ENTRY_TIMEFRAMES = ("5m", "15m")

http = requests.Session()
http.headers.update({"User-Agent": "CRT-KING-AI-STRICT/3.0"})
last_alert = {}
telegram_update_id = 0
telegram_conflict_until = 0
telegram_poll_lock = threading.Lock()
scan_status = "Starting"
last_scan_time = "Not scanned yet"
last_scan_alerts = 0


# -------------------- TELEGRAM / API --------------------
def okx_get(path, params=None):
    response = http.get(OKX + path, params=params, timeout=20)
    response.raise_for_status()
    payload = response.json()
    if payload.get("code") != "0":
        raise RuntimeError("OKX API error: " + str(payload.get("msg", "unknown")))
    return payload.get("data", [])


def telegram_send(text, chat_id=None):
    target = str(chat_id or CHAT_ID)
    response = http.post(
        f"https://api.telegram.org/bot{TOKEN}/sendMessage",
        json={
            "chat_id": target,
            "text": text,
            "disable_web_page_preview": True
        },
        timeout=15
    )
    if not response.ok:
        log.error("Telegram send failed: %s", response.text[:300])
        return False
    log.info("Telegram message sent to %s", target)
    return True


def poll_telegram_commands():
    """
    Long-poll Telegram updates from ONE process only.
    A 409 response means another getUpdates consumer is active; back off rather
    than repeatedly hammering Telegram. This code cannot coordinate two
    separate Railway replicas, so set the service replica count to one.
    """
    global telegram_update_id, telegram_conflict_until

    now = time.time()
    if now < telegram_conflict_until:
        return

    if not telegram_poll_lock.acquire(blocking=False):
        return

    try:
        response = http.get(
            f"https://api.telegram.org/bot{TOKEN}/getUpdates",
            params={
                "offset": telegram_update_id + 1,
                "timeout": 2,
                "allowed_updates": ["message", "edited_message"]
            },
            timeout=6
        )

        if response.status_code == 409:
            # Avoid repeated warning spam. Resolve the second poller in Railway.
            telegram_conflict_until = time.time() + 30
            log.error(
                "Telegram 409 Conflict: another process is polling this bot token. "
                "Stop duplicate Railway deployments/replicas or other polling scripts."
            )
            return

        if not response.ok:
            log.warning(
                "Telegram getUpdates failed (%s): %s",
                response.status_code, response.text[:200]
            )
            return

        payload = response.json()
        if not payload.get("ok"):
            log.warning("Telegram getUpdates returned not-ok: %s", str(payload)[:250])
            return

        for update in payload.get("result", []):
            telegram_update_id = max(telegram_update_id, update.get("update_id", 0))
            message = update.get("message") or update.get("edited_message") or {}
            command_parts = (message.get("text") or "").strip().split()
            if not command_parts:
                continue

            chat = str(message.get("chat", {}).get("id", ""))
            command = command_parts[0].split("@")[0].lower()

            if command in ("/start", "/help"):
                telegram_send(
                    "👑 CRT KING AI — ICT / SMC STRICT MODE\n\n"
                    "/start - Start\n/help - Help\n/status - Scanner status\n"
                    "/diagnostic - Signal rules\n/backtest - 12-month 15m historical backtest + CSV\n\n"
                    "4H = context only; alignment is NOT mandatory\n"
                    "1H = directional market structure bias\n"
                    "5m + 15m = independent entry setups\n"
                    "Core sequence: liquidity sweep → BOS/CHoCH → OB/FVG retest → candle confirmation\n"
                    "If confirmation is incomplete, the bot waits.\n"
                    "READ-ONLY: no orders are placed.",
                    chat
                )

            elif command == "/diagnostic":
                telegram_send(
                    "🔎 CRT KING AI — DIAGNOSTIC RULES\n\n"
                    "1H structure bias must agree with the setup direction.\n"
                    "4H is context only (not a hard filter).\n"
                    "Entry timeframe (5m or 15m):\n"
                    "1. Recent liquidity sweep\n"
                    "2. BOS / CHoCH after the sweep\n"
                    "3. Current candle retests aligned OB or FVG\n"
                    "4. Candle closes in the trade direction\n"
                    "5. Long in Discount / Short in Premium\n\n"
                    "The sweep, shift and retest may occur across several recent "
                    "closed candles; they do not need to happen on one candle.\n"
                    "No EMA/RSI scoring. No orders are placed.",
                    chat
                )

            elif command == "/status":
                telegram_send(
                    "👑 CRT KING AI STATUS\n"
                    f"Status: {scan_status}\n"
                    f"Last scan: {last_scan_time}\n"
                    f"Alerts last scan: {last_scan_alerts}\n"
                    f"Top markets: {TOP_N} OKX USDT swaps\n"
                    "Timeframes: 4H context / 1H bias / 5m + 15m entries\n"
                    "Mode: ICT/SMC STRICT | READ-ONLY",
                    chat
                )

            elif command == "/backtest":
                threading.Thread(
                    target=run_backtest, args=(chat,), daemon=True
                ).start()

    except requests.RequestException as exc:
        log.warning("Telegram polling network error: %s", str(exc)[:200])
    except Exception:
        log.exception("Telegram command polling error")
    finally:
        telegram_poll_lock.release()


# -------------------- MARKET DATA --------------------
def get_universe():
    tickers = okx_get("/api/v5/market/tickers", {"instType": "SWAP"})
    ranked = []
    for ticker in tickers:
        instrument = ticker.get("instId", "")
        if not instrument.endswith("-USDT-SWAP"):
            continue
        try:
            volume = float(ticker.get("volCcy24h") or 0)
            if volume > 0:
                ranked.append((volume, instrument))
        except (ValueError, TypeError):
            continue
    ranked.sort(reverse=True)
    return [instrument for _, instrument in ranked[:TOP_N]]


def get_candles(instrument, timeframe, limit=220):
    rows = okx_get(
        "/api/v5/market/candles",
        {"instId": instrument, "bar": timeframe, "limit": str(limit)}
    )
    candles = []
    for row in reversed(rows):
        try:
            candles.append({
                "ts": int(row[0]),
                "open": float(row[1]),
                "high": float(row[2]),
                "low": float(row[3]),
                "close": float(row[4]),
                "volume": float(row[5]),
                "confirm": str(row[8]) if len(row) > 8 else "1"
            })
        except (ValueError, TypeError, IndexError):
            continue

    # Never use an unfinished candle for signal confirmation.
    if candles and candles[-1]["confirm"] == "0":
        candles.pop()
    return candles


# -------------------- INDICATORS / STRUCTURE --------------------
def ema(values, period):
    if len(values) < period:
        return None
    result = sum(values[:period]) / period
    alpha = 2.0 / (period + 1)
    for value in values[period:]:
        result = alpha * value + (1 - alpha) * result
    return result


def average_true_range(candles, period=14):
    if len(candles) < period + 1:
        return None
    true_ranges = []
    for index in range(1, len(candles)):
        current = candles[index]
        previous = candles[index - 1]
        true_ranges.append(max(
            current["high"] - current["low"],
            abs(current["high"] - previous["close"]),
            abs(current["low"] - previous["close"])
        ))
    return sum(true_ranges[-period:]) / period


def find_swings(candles, left=3, right=3):
    swing_highs, swing_lows = [], []
    for index in range(left, len(candles) - right):
        high = candles[index]["high"]
        low = candles[index]["low"]
        if all(
            high > candles[j]["high"]
            for j in range(index-left, index+right+1) if j != index
        ):
            swing_highs.append((index, high))
        if all(
            low < candles[j]["low"]
            for j in range(index-left, index+right+1) if j != index
        ):
            swing_lows.append((index, low))
    return swing_highs, swing_lows


def structure_analysis(candles):
    """Confirmed pivot sequence, directional structure and latest BOS/CHoCH."""
    if len(candles) < 35:
        return None

    # Exclude the most recent candle from pivot confirmation to avoid repainting.
    highs, lows = find_swings(candles[:-1])
    if len(highs) < 2 or len(lows) < 2:
        return None

    last_highs = [value for _, value in highs[-2:]]
    last_lows = [value for _, value in lows[-2:]]
    higher_high = last_highs[-1] > last_highs[-2]
    higher_low = last_lows[-1] > last_lows[-2]
    lower_high = last_highs[-1] < last_highs[-2]
    lower_low = last_lows[-1] < last_lows[-2]

    if higher_high and higher_low:
        bias = "Bullish"
    elif lower_high and lower_low:
        bias = "Bearish"
    else:
        bias = "Neutral"

    last = candles[-1]
    previous = candles[-2]
    broken_up = last["close"] > last_highs[-1] and previous["close"] <= last_highs[-1]
    broken_down = last["close"] < last_lows[-1] and previous["close"] >= last_lows[-1]

    bos = "None"
    choch = "None"
    if broken_up:
        bos = "Bullish" if bias == "Bullish" else "None"
        choch = "Bullish" if bias == "Bearish" else "None"
    elif broken_down:
        bos = "Bearish" if bias == "Bearish" else "None"
        choch = "Bearish" if bias == "Bullish" else "None"

    return {
        "bias": bias,
        "swing_high": last_highs[-1],
        "swing_low": last_lows[-1],
        "bos": bos,
        "choch": choch,
        "higher_high": higher_high,
        "higher_low": higher_low,
        "lower_high": lower_high,
        "lower_low": lower_low,
        "all_highs": highs,
        "all_lows": lows
    }



def liquidity_pools(candles, atr_value, lookback=80):
    """Cluster confirmed swing highs/lows into equal-high/equal-low liquidity."""
    highs, lows = find_swings(candles[:-1])
    recent = len(candles) - lookback
    hi = [v for i, v in highs if i >= recent]
    lo = [v for i, v in lows if i >= recent]
    price = candles[-1]["close"]
    tolerance = max(price * 0.001, atr_value * 0.15)

    def cluster(values):
        groups = []
        for value in values:
            group = next((g for g in groups if abs(value-sum(g)/len(g)) <= tolerance), None)
            if group is None:
                groups.append([value])
            else:
                group.append(value)
        levels = [sum(g)/len(g) for g in groups if len(g) >= 2]
        return min(levels, key=lambda x: abs(x-price)) if levels else None

    return cluster(hi), cluster(lo)


def detect_liquidity_sweep(candles, structure, atr_value):
    last = candles[-1]
    eqh, eql = liquidity_pools(candles, atr_value)
    buy_level = eqh if eqh is not None else structure["swing_high"]
    sell_level = eql if eql is not None else structure["swing_low"]
    buy_sweep = last["high"] > buy_level and last["close"] < buy_level
    sell_sweep = last["low"] < sell_level and last["close"] > sell_level
    return {
        "label": "Sell-side" if sell_sweep else "Buy-side" if buy_sweep else "None",
        "equal_high": eqh, "equal_low": eql,
        "buy_level": buy_level, "sell_level": sell_level
    }


def detect_fvg_zone(candles, atr_value, lookback=80):
    """Latest unfilled 3-candle FVG with a minimum displacement body."""
    zones = []
    for i in range(max(2, len(candles)-lookback), len(candles)):
        a, b, c = candles[i-2], candles[i-1], candles[i]
        if abs(b["close"]-b["open"]) < atr_value*0.5:
            continue
        if c["low"] > a["high"]:
            direction, low, high = "Bullish", a["high"], c["low"]
            invalid = any(x["low"] <= low for x in candles[i+1:])
        elif c["high"] < a["low"]:
            direction, low, high = "Bearish", c["high"], a["low"]
            invalid = any(x["high"] >= high for x in candles[i+1:])
        else:
            continue
        if not invalid:
            zones.append((direction, low, high, i))
    return zones[-1] if zones else None


def detect_order_block(candles, structure, atr_value, lookback=60):
    """Last opposite candle before a >=1 ATR displacement through a swing."""
    highs, lows = find_swings(candles[:-1])
    found = None
    for i in range(max(5, len(candles)-lookback), len(candles)):
        candle, previous = candles[i], candles[i-1]
        if abs(candle["close"]-candle["open"]) < atr_value:
            continue
        bull_break = any(candle["close"] > level and previous["close"] <= level
                         for idx, level in highs if idx < i)
        bear_break = any(candle["close"] < level and previous["close"] >= level
                         for idx, level in lows if idx < i)
        direction = "Bullish" if bull_break else "Bearish" if bear_break else None
        if not direction:
            continue
        for j in range(i-1, max(max(5, len(candles)-lookback)-1, i-8), -1):
            candidate = candles[j]
            opposite = ((direction == "Bullish" and candidate["close"] < candidate["open"])
                        or (direction == "Bearish" and candidate["close"] > candidate["open"]))
            if not opposite:
                continue
            low, high = candidate["low"], candidate["high"]
            later = candles[i+1:]
            invalid = (any(x["close"] < low for x in later) if direction == "Bullish"
                       else any(x["close"] > high for x in later))
            if not invalid:
                found = (direction, low, high, j, i)
            break
    return found


def zone_retest(candle, zone, direction):
    if not zone or zone[0] != direction:
        return False
    _, low, high = zone[:3]
    overlap = candle["low"] <= high and candle["high"] >= low
    if direction == "Bullish":
        return overlap and candle["close"] > candle["open"] and candle["close"] >= low
    return overlap and candle["close"] < candle["open"] and candle["close"] <= high


def premium_discount(candles):
    recent = candles[-50:-1]
    dealing_high = max(x["high"] for x in recent)
    dealing_low = min(x["low"] for x in recent)
    midpoint = (dealing_high + dealing_low) / 2
    price = candles[-1]["close"]
    location = "Discount" if price < midpoint else "Premium" if price > midpoint else "Equilibrium"
    return location, dealing_low, dealing_high, midpoint


def crt_range_reclaim(candles, direction):
    """
    Mechanical CRT proxy: sweep the prior four closed-candle range edge,
    then close back inside the range with a confirming candle.
    This is not a full session-based CRT implementation.
    """
    prior = candles[-5:-1]
    current = candles[-1]
    range_high = max(x["high"] for x in prior)
    range_low = min(x["low"] for x in prior)
    if direction == "Bullish":
        valid = current["low"] < range_low and current["close"] > range_low and current["close"] > current["open"]
    else:
        valid = current["high"] > range_high and current["close"] < range_high and current["close"] < current["open"]
    return valid, range_high, range_low


def ema_bias(candles):
    closes = [x["close"] for x in candles]
    e9, e20, e50 = ema(closes, 9), ema(closes, 20), ema(closes, 50)
    if None in (e9, e20, e50):
        return "Neutral", (e9, e20, e50)
    if e9 > e20 > e50 and closes[-1] > e20:
        return "Bullish", (e9, e20, e50)
    if e9 < e20 < e50 and closes[-1] < e20:
        return "Bearish", (e9, e20, e50)
    return "Neutral", (e9, e20, e50)


# -------------------- ICT / SMC SETUP ENGINE --------------------
def evaluate_market(instrument, candles_4h, candles_1h, candles_entry, entry_tf="15m"):
    """
    Sequence-based ICT/SMC evaluator.

    Requirements:
    - 1H market structure bias aligns with direction.
    - 4H is informational only; it never blocks a trade.
    - Recent entry-TF liquidity sweep, followed by BOS/CHoCH.
    - Latest candle retests a matching OB or FVG and closes directionally.
    - Longs must be in Discount; shorts must be in Premium.

    Unlike the previous same-candle logic, sweep and structure shift can occur
    on earlier closed candles, with the current candle providing the retest.
    """
    if len(candles_1h) < 60 or len(candles_entry) < 60:
        return {"direction": "WAIT"}

    s1 = structure_analysis(candles_1h)
    se = structure_analysis(candles_entry)
    atr_e = average_true_range(candles_entry)
    atr_1h = average_true_range(candles_1h)

    if not s1 or not se or not atr_e or not atr_1h:
        return {"direction": "WAIT"}

    s4 = structure_analysis(candles_4h) if len(candles_4h) >= 60 else None
    bias_1h = s1["bias"]
    bias_4h = s4["bias"] if s4 else "Unavailable"

    # The latest candle is the retest/confirmation candle.
    last = candles_entry[-1]
    prior = candles_entry[:-1]
    if len(prior) < 20:
        return {"direction": "WAIT"}

    # Detect a sweep in the recent closed-candle window. A sweep is not
    # required to be on the same candle as the structure break/retest.
    recent_window = candles_entry[-9:]
    sweep_index = None
    sweep_label = "None"
    sweep_detail = None

    for idx in range(len(recent_window) - 2, -1, -1):
        prefix_end = len(candles_entry) - len(recent_window) + idx + 1
        prefix = candles_entry[:prefix_end]
        if len(prefix) < 35:
            continue
        local_structure = structure_analysis(prefix)
        local_atr = average_true_range(prefix)
        if not local_structure or not local_atr:
            continue
        sweep = detect_liquidity_sweep(prefix, local_structure, local_atr)
        if sweep["label"] != "None":
            sweep_index = prefix_end - 1
            sweep_label = sweep["label"]
            sweep_detail = sweep
            break

    # Fallback to latest candle sweep, if no earlier one was found.
    if sweep_detail is None:
        sweep_detail = detect_liquidity_sweep(candles_entry, se, atr_e)
        if sweep_detail["label"] != "None":
            sweep_index = len(candles_entry) - 1
            sweep_label = sweep_detail["label"]

    fvg = detect_fvg_zone(candles_entry, atr_e)
    ob = detect_order_block(candles_entry, se, atr_e)
    fvg_1h = detect_fvg_zone(candles_1h, atr_1h)
    ob_1h = detect_order_block(candles_1h, s1, atr_1h)

    pd_location, dealing_low, dealing_high, midpoint = premium_discount(candles_entry)
    crt_high = max(x["high"] for x in candles_entry[-5:-1])
    crt_low = min(x["low"] for x in candles_entry[-5:-1])

    # Check for a directional structure break after the sweep.
    # The structure_analysis helper reports the latest BOS/CHoCH.
    shift_index = len(candles_entry) - 1
    shift_direction = (
        se["choch"] if se["choch"] != "None" else se["bos"]
    )

    for direction in ("Bullish", "Bearish"):
        is_long = direction == "Bullish"

        if bias_1h != direction:
            continue

        expected_sweep = "Sell-side" if is_long else "Buy-side"
        expected_location = "Discount" if is_long else "Premium"

        if sweep_label != expected_sweep or sweep_index is None:
            continue
        if shift_direction != direction or shift_index <= sweep_index:
            # If sweep and shift are reported on the same final candle, permit
            # only when the latest candle itself shows the directional close.
            if not (shift_index == sweep_index and
                    ((is_long and last["close"] > last["open"]) or
                     ((not is_long) and last["close"] < last["open"]))):
                continue

        candle_ok = (
            last["close"] > last["open"] if is_long
            else last["close"] < last["open"]
        )
        ob_ok = zone_retest(last, ob, direction)
        fvg_ok = bool(
            fvg and fvg[0] == direction
            and last["low"] <= fvg[2]
            and last["high"] >= fvg[1]
            and candle_ok
        )
        location_ok = pd_location == expected_location

        if not (candle_ok and (ob_ok or fvg_ok) and location_ok):
            continue

        entry = last["close"]
        if is_long:
            zone_low = ob[1] if ob_ok and ob else (
                fvg[1] if fvg_ok and fvg else last["low"]
            )
            stop = min(last["low"], zone_low) - atr_e * 0.20
            risk = entry - stop
            targets = [entry + risk * r for r in (1, 2, 3)]
        else:
            zone_high = ob[2] if ob_ok and ob else (
                fvg[2] if fvg_ok and fvg else last["high"]
            )
            stop = max(last["high"], zone_high) + atr_e * 0.20
            risk = stop - entry
            targets = [entry - risk * r for r in (1, 2, 3)]

        if risk <= 0:
            continue

        checks = [
            "1H market structure bias aligned",
            f"{entry_tf} recent {expected_sweep} liquidity sweep",
            f"{entry_tf} BOS / CHoCH confirmation",
            f"{entry_tf} " + ("Order Block retest" if ob_ok else "Fair Value Gap retest"),
            f"{entry_tf} directional candle confirmation",
            "Premium / Discount location aligned"
        ]

        return {
            "direction": "LONG" if is_long else "SHORT",
            "trade_type": "SWING TRADE" if entry_tf == "15m" else "SCALPING TRADE",
            "entry_tf": entry_tf,
            "instrument": instrument,
            "entry": entry,
            "stop": stop,
            "targets": targets,
            "risk_reward": "1:1 / 1:2 / 1:3",
            "bias_4h": bias_4h,
            "bias_1h": bias_1h,
            "structure_4h": s4 or {"bias": "Unavailable", "bos": "N/A", "choch": "N/A"},
            "structure_1h": s1,
            "structure_entry": se,
            "sweep": sweep_label,
            "liquidity_1h": detect_liquidity_sweep(candles_1h, s1, atr_1h),
            "liquidity_entry": sweep_detail,
            "ob": ob,
            "ob_1h": ob_1h,
            "fvg": fvg,
            "fvg_1h": fvg_1h,
            "crt_high": crt_high,
            "crt_low": crt_low,
            "pd_location": pd_location,
            "dealing_low": dealing_low,
            "dealing_high": dealing_high,
            "midpoint": midpoint,
            "checks": checks
        }

    return {"direction": "WAIT"}


# -------------------- 12-MONTH HISTORICAL BACKTEST --------------------
BACKTEST_MONTHS = 12
BACKTEST_SYMBOLS = max(1, min(10, int(os.getenv("BACKTEST_SYMBOLS", "5"))))
BACKTEST_FEE_RATE = float(os.getenv("BACKTEST_FEE_RATE", "0.0005"))  # 0.05% per side
BACKTEST_SLIPPAGE = float(os.getenv("BACKTEST_SLIPPAGE", "0.0002"))  # 0.02% per side
BACKTEST_RUNNING = False
BACKTEST_LOCK = threading.Lock()


def get_history_candles(instrument, timeframe, start_ms, end_ms):
    """Download closed historical OKX candles, paging backwards."""
    all_rows = {}
    cursor = end_ms
    page_count = 0

    while cursor > start_ms:
        rows = okx_get(
            "/api/v5/market/history-candles",
            {
                "instId": instrument,
                "bar": timeframe,
                "after": str(cursor),
                "limit": "100"
            }
        )
        if not rows:
            break

        oldest = None
        for row in rows:
            try:
                ts = int(row[0])
                if start_ms <= ts <= end_ms and str(row[8]) == "1":
                    all_rows[ts] = {
                        "ts": ts,
                        "open": float(row[1]),
                        "high": float(row[2]),
                        "low": float(row[3]),
                        "close": float(row[4]),
                        "volume": float(row[5]),
                        "confirm": "1"
                    }
                oldest = ts if oldest is None else min(oldest, ts)
            except (ValueError, TypeError, IndexError):
                continue

        if oldest is None or oldest >= cursor:
            break
        cursor = oldest
        page_count += 1
        if page_count > 600:
            log.warning("Historical paging safety limit reached for %s %s", instrument, timeframe)
            break
        time.sleep(0.12)

    return [all_rows[k] for k in sorted(all_rows)]


def candle_duration_ms(timeframe):
    return {"5m": 5 * 60_000, "15m": 15 * 60_000, "1H": 60 * 60_000, "4H": 4 * 60 * 60_000}[timeframe]


def simulate_trade(candles, signal_index, signal):
    """
    Enter at the next candle open on the backtested entry timeframe. Split exits equally at 1R/2R/3R.
    If SL and a target are touched in the same candle, count SL first.
    """
    if signal_index + 1 >= len(candles):
        return None

    direction = signal["direction"]
    raw_entry = candles[signal_index + 1]["open"]
    stop = signal["stop"]
    if direction == "LONG":
        risk = raw_entry - stop
        if risk <= 0:
            return None
        targets = [raw_entry + risk * r for r in (1, 2, 3)]
    else:
        risk = stop - raw_entry
        if risk <= 0:
            return None
        targets = [raw_entry - risk * r for r in (1, 2, 3)]

    remaining = 1.0
    realized_r = 0.0
    hit_targets = 0
    exit_index = None
    exit_reason = "OPEN"
    entry_fill = raw_entry * (1 + BACKTEST_SLIPPAGE if direction == "LONG" else 1 - BACKTEST_SLIPPAGE)

    for j in range(signal_index + 1, len(candles)):
        bar = candles[j]
        if direction == "LONG":
            stop_hit = bar["low"] <= stop
            target_hits = [bar["high"] >= t for t in targets]
        else:
            stop_hit = bar["high"] >= stop
            target_hits = [bar["low"] <= t for t in targets]

        # Conservative intrabar rule: stop is assumed first if both sides touched.
        if stop_hit:
            stop_fill = stop * (1 - BACKTEST_SLIPPAGE if direction == "LONG" else 1 + BACKTEST_SLIPPAGE)
            pnl_fraction = ((stop_fill - entry_fill) / entry_fill if direction == "LONG"
                            else (entry_fill - stop_fill) / entry_fill)
            realized_r += remaining * (pnl_fraction / (risk / raw_entry))
            exit_index = j
            exit_reason = "SL" if hit_targets == 0 else "SL_AFTER_PARTIAL"
            remaining = 0.0
            break

        for target_number, is_hit in enumerate(target_hits):
            if is_hit and target_number >= hit_targets:
                fraction = 1.0 / 3.0
                target = targets[target_number]
                target_fill = target * (1 - BACKTEST_SLIPPAGE if direction == "LONG" else 1 + BACKTEST_SLIPPAGE)
                pnl_fraction = ((target_fill - entry_fill) / entry_fill if direction == "LONG"
                                else (entry_fill - target_fill) / entry_fill)
                realized_r += fraction * (pnl_fraction / (risk / raw_entry))
                remaining -= fraction
                hit_targets = target_number + 1
                if remaining <= 1e-9:
                    exit_index = j
                    exit_reason = "TP3"
                    break

        if remaining <= 1e-9:
            break

    if remaining > 1e-9:
        # Close remaining size at final available candle close.
        last_close = candles[-1]["close"]
        close_fill = last_close * (1 - BACKTEST_SLIPPAGE if direction == "LONG" else 1 + BACKTEST_SLIPPAGE)
        pnl_fraction = ((close_fill - entry_fill) / entry_fill if direction == "LONG"
                        else (entry_fill - close_fill) / entry_fill)
        realized_r += remaining * (pnl_fraction / (risk / raw_entry))
        exit_index = len(candles) - 1
        exit_reason = "DATA_END"

    # Approximate round-trip taker fees on full notional (entry + weighted exits).
    # Fee drag converted to R using the initial price risk.
    fee_r = (2 * BACKTEST_FEE_RATE) / max(risk / raw_entry, 1e-9)
    net_r = realized_r - fee_r
    return {
        "direction": direction,
        "trade_type": signal.get("trade_type", ""),
        "entry_time": datetime.fromtimestamp(candles[signal_index + 1]["ts"] / 1000, timezone.utc).isoformat(),
        "entry": raw_entry,
        "stop": stop,
        "tp1": targets[0],
        "tp2": targets[1],
        "tp3": targets[2],
        "exit_time": datetime.fromtimestamp(candles[exit_index]["ts"] / 1000, timezone.utc).isoformat(),
        "exit_reason": exit_reason,
        "targets_hit": hit_targets,
        "gross_R": realized_r,
        "fees_R_est": fee_r,
        "net_R": net_r
    }


def max_drawdown_r(trades):
    equity = 0.0
    peak = 0.0
    worst = 0.0
    for trade in trades:
        equity += trade["net_R"]
        peak = max(peak, equity)
        worst = min(worst, equity - peak)
    return worst


def run_backtest(chat_id):
    global BACKTEST_RUNNING
    with BACKTEST_LOCK:
        if BACKTEST_RUNNING:
            telegram_send("⏳ 12-month backtest already running. Please wait.", chat_id)
            return
        BACKTEST_RUNNING = True

    try:
        telegram_send(
            "👑 CRT KING AI — 12 MONTH 15m BACKTEST STARTED\n"
            f"Period: last {BACKTEST_MONTHS} months\n"
            f"Markets: top {BACKTEST_SYMBOLS} OKX USDT perpetuals by 24h volume\n"
            "Backtest timeframe: 15m entries with 1H bias + 4H context (5m live alerts are not included)\n"
            "Entry: next 15m candle open\n"
            "Fees/slippage included; conservative same-candle SL rule.\n"
            "This may take a while. No live orders are placed.",
            chat_id
        )

        end_dt = datetime.now(timezone.utc)
        start_dt = end_dt - timedelta(days=365)
        start_ms = int(start_dt.timestamp() * 1000)
        end_ms = int(end_dt.timestamp() * 1000)

        symbols = get_universe()[:BACKTEST_SYMBOLS]
        all_trades = []
        symbol_stats = []
        errors = []

        for symbol in symbols:
            try:
                telegram_send(f"📥 Downloading 12-month history: {symbol}", chat_id)
                c15 = get_history_candles(symbol, "15m", start_ms, end_ms)
                c1 = get_history_candles(symbol, "1H", start_ms - 60*60_000*100, end_ms)
                c4 = get_history_candles(symbol, "4H", start_ms - 4*60*60_000*100, end_ms)

                if len(c15) < 500 or len(c1) < 100 or len(c4) < 60:
                    errors.append(f"{symbol}: insufficient historical candles (15m={len(c15)}, 1H={len(c1)}, 4H={len(c4)})")
                    continue

                t1 = [x["ts"] + candle_duration_ms("1H") for x in c1]
                t4 = [x["ts"] + candle_duration_ms("4H") for x in c4]
                symbol_trades = []
                next_allowed_index = 0

                # Signal is evaluated only on a closed 15m candle.
                for i in range(220, len(c15) - 2):
                    if i < next_allowed_index:
                        continue
                    signal_close_time = c15[i]["ts"] + candle_duration_ms("15m")
                    idx1 = bisect_right(t1, signal_close_time)
                    idx4 = bisect_right(t4, signal_close_time)
                    hist1 = c1[max(0, idx1 - 220):idx1]
                    hist4 = c4[max(0, idx4 - 220):idx4]
                    hist15 = c15[max(0, i - 219):i + 1]

                    if len(hist1) < 60 or len(hist4) < 60:
                        continue

                    signal = evaluate_market(symbol, hist4, hist1, hist15)
                    if not signal or signal.get("direction") == "WAIT":
                        continue

                    trade = simulate_trade(c15, i, signal)
                    if trade:
                        trade["symbol"] = symbol
                        symbol_trades.append(trade)
                        # One open trade per symbol; do not overlap positions.
                        exit_ts = int(datetime.fromisoformat(trade["exit_time"]).timestamp() * 1000)
                        next_allowed_index = bisect_right([x["ts"] for x in c15], exit_ts)

                all_trades.extend(symbol_trades)
                wins = sum(1 for x in symbol_trades if x["net_R"] > 0)
                losses = sum(1 for x in symbol_trades if x["net_R"] <= 0)
                symbol_stats.append((symbol, len(symbol_trades), wins, losses,
                                     sum(x["net_R"] for x in symbol_trades)))
                telegram_send(
                    f"✅ Finished {symbol}\nTrades: {len(symbol_trades)} | "
                    f"Wins: {wins} | Losses: {losses} | Net: {sum(x['net_R'] for x in symbol_trades):.2f}R",
                    chat_id
                )
            except Exception as exc:
                log.exception("Backtest failed for %s", symbol)
                errors.append(f"{symbol}: {str(exc)[:180]}")

        if not all_trades:
            msg = "⚠️ Backtest completed, but no qualifying trades were found."
            if errors:
                msg += "\n\nIssues:\n" + "\n".join(errors[:8])
            msg += "\n\nThis strict strategy may be too restrictive; zero trades is a valid result, not a failure to be hidden."
            telegram_send(msg, chat_id)
            return

        all_trades.sort(key=lambda x: x["entry_time"])
        total = len(all_trades)
        wins = [x for x in all_trades if x["net_R"] > 0]
        losses = [x for x in all_trades if x["net_R"] <= 0]
        net_r = sum(x["net_R"] for x in all_trades)
        gross_profit = sum(x["net_R"] for x in wins)
        gross_loss = abs(sum(x["net_R"] for x in losses))
        profit_factor = gross_profit / gross_loss if gross_loss else float("inf")
        avg_r = net_r / total
        win_rate = 100 * len(wins) / total
        dd = max_drawdown_r(all_trades)

        report_path = "/tmp/CRT_KING_AI_12_MONTH_BACKTEST.csv"
        with open(report_path, "w", newline="", encoding="utf-8") as csvfile:
            fields = ["symbol", "direction", "trade_type", "entry_time", "entry", "stop",
                      "tp1", "tp2", "tp3", "exit_time", "exit_reason", "targets_hit",
                      "gross_R", "fees_R_est", "net_R"]
            writer = csv.DictWriter(csvfile, fieldnames=fields)
            writer.writeheader()
            for trade in all_trades:
                writer.writerow({k: trade.get(k, "") for k in fields})

        summary = (
            "👑 CRT KING AI — 12 MONTH 15m BACKTEST RESULT\n\n"
            f"Period: {start_dt.date()} to {end_dt.date()} UTC\n"
            f"Markets tested: {len(symbols)} selected | completed trades: {total}\n"
            f"Win rate: {win_rate:.2f}% ({len(wins)} wins / {len(losses)} losses)\n"
            f"Net result: {net_r:.2f}R | Average: {avg_r:.3f}R/trade\n"
            f"Profit factor: {'∞' if math.isinf(profit_factor) else f'{profit_factor:.2f}'}\n"
            f"Max drawdown: {dd:.2f}R\n"
            f"Estimated fees: {BACKTEST_FEE_RATE*100:.3f}% per side; "
            f"slippage: {BACKTEST_SLIPPAGE*100:.3f}% per side\n\n"
            "PER MARKET\n" +
            "\n".join(f"{sym}: {n} trades | {w}W/{l}L | {r:.2f}R"
                      for sym, n, w, l, r in symbol_stats) +
            "\n\n⚠️ Historical simulation only. Funding costs, spread variation, market impact "
            "and intrabar tick order are not fully modeled. Past results do not guarantee future results."
        )
        if errors:
            summary += "\n\nDATA/API ISSUES:\n" + "\n".join(errors[:5])
        telegram_send(summary, chat_id)

        # Send detailed trade-by-trade CSV to Telegram.
        try:
            with open(report_path, "rb") as file_obj:
                response = http.post(
                    f"https://api.telegram.org/bot{TOKEN}/sendDocument",
                    data={"chat_id": chat_id, "caption": "CRT KING AI — 12-month trade-by-trade backtest CSV"},
                    files={"document": ("CRT_KING_AI_12_MONTH_BACKTEST.csv", file_obj, "text/csv")},
                    timeout=60
                )
                if not response.ok:
                    log.error("Could not send backtest CSV: %s", response.text[:300])
        except Exception:
            log.exception("Could not upload backtest CSV")

    except Exception as exc:
        log.exception("12-month backtest failed")
        telegram_send("❌ Backtest error: " + str(exc)[:500], chat_id)
    finally:
        with BACKTEST_LOCK:
            BACKTEST_RUNNING = False


# -------------------- ALERT FORMAT --------------------
def price(value):
    return f"{value:.10g}"


def format_alert(signal):
    tf = signal.get("entry_tf", "15m")
    se = signal["structure_entry"]
    s1 = signal["structure_1h"]
    s4 = signal["structure_4h"]
    return (
        "👑 CRT KING AI — ICT / SMC CONFIRMED SIGNAL\n\n"
        f"Coin: {signal['instrument'].replace('-', '/')}\n"
        f"Signal: {signal['direction']}\n"
        f"Trade Type: {signal['trade_type']}\n"
        f"Entry Timeframe: {tf}\n\n"
        "MARKET STRUCTURE\n"
        f"4H Context: {s4['bias']} (context only; not a mandatory filter)\n"
        f"1H Bias: {s1['bias']} | BOS: {s1['bos']} | CHoCH: {s1['choch']}\n"
        f"{tf} Structure: {se['bias']} | BOS: {se['bos']} | CHoCH: {se['choch']}\n\n"
        "ENTRY PLAN\n"
        f"Entry: {price(signal['entry'])}\n"
        f"Stop Loss: {price(signal['stop'])}\n"
        f"TP1 (1R): {price(signal['targets'][0])}\n"
        f"TP2 (2R): {price(signal['targets'][1])}\n"
        f"TP3 (3R): {price(signal['targets'][2])}\n"
        f"Risk/Reward: {signal['risk_reward']}\n\n"
        "ICT / SMC DETAILS\n"
        f"Liquidity Sweep: {signal['sweep']}\n"
        f"{tf} Order Block: {signal['ob']}\n"
        f"{tf} Fair Value Gap: {signal['fvg']}\n"
        f"1H Order Block: {signal['ob_1h']}\n"
        f"1H Fair Value Gap: {signal['fvg_1h']}\n"
        f"Premium / Discount: {signal['pd_location']}\n"
        f"Dealing Range Low/High: {price(signal['dealing_low'])} / {price(signal['dealing_high'])}\n"
        f"CRT proxy range Low/High: {price(signal['crt_low'])} / {price(signal['crt_high'])}\n\n"
        "CONFIRMATIONS PASSED\n" + "\n".join("✅ " + item for item in signal["checks"]) +
        "\n\n⚠️ Educational rule-based alert only. Verify before trading. READ-ONLY: no orders are placed."
    )



# -------------------- MAIN LOOP --------------------
def main():
    global scan_status, last_scan_time, last_scan_alerts
    if not TOKEN or not CHAT_ID:
        raise RuntimeError("Railway Variables missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID")
    telegram_send(
        "👑 CRT KING AI ICT/SMC scanner online.\n"
        "OKX USDT swaps | 1H structure bias | independent 5m + 15m entries.\n"
        "4H is context only, not a required alignment. READ-ONLY."
    )
    while True:
        try:
            poll_telegram_commands()
            scan_status = "Scanning"
            alerts = 0
            symbols = get_universe()
            for instrument in symbols:
                poll_telegram_commands()
                try:
                    c4h = get_candles(instrument, "4H")
                    c1h = get_candles(instrument, "1H")
                    for tf in ENTRY_TIMEFRAMES:
                        if (tf == "5m" and not ENABLE_SCALPING) or (tf == "15m" and not ENABLE_SWING):
                            continue
                        centry = get_candles(instrument, tf)
                        signal = evaluate_market(instrument, c4h, c1h, centry, tf)
                        if not signal or signal.get("direction") == "WAIT":
                            continue
                        key = (instrument, tf, signal["direction"], signal["trade_type"])
                        now = time.time()
                        cooldown = 1800 if tf == "5m" else COOLDOWN_SECONDS
                        if now - last_alert.get(key, 0) < cooldown:
                            continue
                        if telegram_send(format_alert(signal)):
                            last_alert[key] = now
                            alerts += 1
                        time.sleep(0.15)
                except Exception as error:
                    log.warning("%s scan error: %s", instrument, error)
            last_scan_alerts = alerts
            last_scan_time = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
            scan_status = "Running"
            log.info("Scan complete: %d markets, %d alerts", len(symbols), alerts)
        except Exception as error:
            scan_status = "Error: " + str(error)
            log.exception("Scan cycle failed")
        for _ in range(max(1, SCAN_INTERVAL // 5)):
            try:
                poll_telegram_commands()
            except Exception:
                log.exception("Telegram command polling failed")
            time.sleep(5)


if __name__ == "__main__":
    main()

