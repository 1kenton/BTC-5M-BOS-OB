"""
Break of Structure (BOS) + Order Block (OB) strategy — BTC/USD 5m chart.

Strategy (video transcript):
  Step 1 — 15m trend: Identify an aggressive buy or sell movement (series of
            pushes with consolidations) to establish directional bias.
  Step 2 — 5m BOS: On the 5m chart, a strong impulse candle breaks above a
            previous swing high (bullish BOS) or below a swing low (bearish BOS).
  Step 3 — Order Block: The last OPPOSITE candle just before the BOS impulse
            is the Order Block.
            * Bullish: last red candle before the bullish BOS impulse.
            * Bearish: last green candle before the bearish BOS impulse.
  Entry   — When price retraces BACK into the OB zone.
            Entry at the OB top (long) or OB bottom (short).
  Stop    — Just beyond the far edge of the OB (+ ob_buffer_pct).
  Target  — The swing extreme prior to the BOS (targeting ~1:5 R:R).
  Filter  — Skip if R:R < min_rr.
"""
import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

import yaml
from hermes_trading.adapters.price import fetch_ohlcv

logging.basicConfig(level=logging.INFO, format="%(levelname)s:%(name)s:%(message)s")
logger = logging.getLogger(__name__)

PAPER_MODE    = os.getenv("HERMES_TRADING_MODE", "paper") == "paper"
STATE_FILE    = Path("state/worker_state.json")
TRADES_FILE   = Path("state/trades.jsonl")
STRATEGY_FILE = Path("state/strategy.yaml")
GOAL_FILE     = Path("state/goal.yaml")

GRAN_15M = 900
GRAN_5M  = 300


def load_params() -> dict:
    try:
        raw = yaml.safe_load(STRATEGY_FILE.read_text()) or {}
        e = raw.get("entry", {})
        return {
            "swing_n":           int(e.get("swing_n",            3)),
            "impulse_threshold": float(e.get("impulse_threshold", 1.5)),
            "bos_lookback":      int(e.get("bos_lookback",       50)),
            "ob_buffer_pct":     float(e.get("ob_buffer_pct",    0.001)),
            "min_rr":            float(e.get("min_rr",           3.0)),
        }
    except Exception:
        return {
            "swing_n": 3, "impulse_threshold": 1.5,
            "bos_lookback": 50, "ob_buffer_pct": 0.001, "min_rr": 3.0,
        }


def reflection_due() -> bool:
    try:
        goal = yaml.safe_load(GOAL_FILE.read_text()) or {}
    except Exception:
        goal = {}
    every = int(goal.get("reflection_every", 5))
    if not TRADES_FILE.exists():
        return False
    closed = sum(1 for line in TRADES_FILE.read_text().splitlines() if line.strip())
    return closed > 0 and closed % every == 0


def load_state() -> dict:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            pass
    return {"current_trade": None, "used_ob_ts": [], "balance": 100.0}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2))


def log_trade(record: dict) -> None:
    TRADES_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(TRADES_FILE, "a") as f:
        f.write(json.dumps(record) + "\n")


# ── helpers ────────────────────────────────────────────────────────────────────

def _atr(candles: list, period: int = 14) -> float:
    window = candles[-period:] if len(candles) >= period else candles
    trs = [c["high"] - c["low"] for c in window]
    return sum(trs) / len(trs) if trs else 1.0


def _swing_highs(candles: list, n: int) -> list:
    result = []
    for i in range(n, len(candles) - n):
        c = candles[i]
        if all(c["high"] >= candles[j]["high"]
               for j in range(i - n, i + n + 1) if j != i):
            result.append({"price": c["high"], "ts": c["timestamp"], "idx": i})
    return result


def _swing_lows(candles: list, n: int) -> list:
    result = []
    for i in range(n, len(candles) - n):
        c = candles[i]
        if all(c["low"] <= candles[j]["low"]
               for j in range(i - n, i + n + 1) if j != i):
            result.append({"price": c["low"], "ts": c["timestamp"], "idx": i})
    return result


def detect_15m_trend(candles_15m: list, n: int = 3) -> str | None:
    highs = _swing_highs(candles_15m, n)
    lows  = _swing_lows(candles_15m, n)
    if len(highs) < 2 or len(lows) < 2:
        return None
    if highs[-1]["price"] > highs[-2]["price"] and lows[-1]["price"] > lows[-2]["price"]:
        return "uptrend"
    if highs[-1]["price"] < highs[-2]["price"] and lows[-1]["price"] < lows[-2]["price"]:
        return "downtrend"
    return None


def find_bos_and_ob(candles: list, trend: str, params: dict) -> dict | None:
    """
    Scan backward through 5m candles to find the most recent BOS + Order Block.
    Returns setup dict or None.
    """
    n         = params["swing_n"]
    threshold = params["impulse_threshold"]
    lookback  = params["bos_lookback"]
    atr       = _atr(candles)
    start     = max(n * 2 + 5, len(candles) - lookback)

    for i in range(len(candles) - 2, start, -1):
        c       = candles[i]
        c_range = c["high"] - c["low"]
        if atr <= 0 or c_range / atr < threshold:
            continue

        pre = candles[max(0, i - 25): i]
        if len(pre) < n * 2:
            continue

        if trend == "uptrend" and c["close"] > c["open"]:
            prior_high = max(c2["high"] for c2 in pre)
            if c["close"] <= prior_high:
                continue
            for j in range(i - 1, max(0, i - 20), -1):
                if candles[j]["close"] < candles[j]["open"]:
                    swing_highs_above = [sh["price"] for sh in _swing_highs(candles, n)
                                         if sh["price"] > prior_high]
                    tp = min(swing_highs_above) if swing_highs_above else prior_high * 1.01
                    return {
                        "direction": "long",
                        "bos_level": prior_high,
                        "bos_ts": c["timestamp"],
                        "ob_low": candles[j]["low"],
                        "ob_high": candles[j]["high"],
                        "ob_ts": candles[j]["timestamp"],
                        "tp_target": tp,
                    }

        elif trend == "downtrend" and c["close"] < c["open"]:
            prior_low = min(c2["low"] for c2 in pre)
            if c["close"] >= prior_low:
                continue
            for j in range(i - 1, max(0, i - 20), -1):
                if candles[j]["close"] > candles[j]["open"]:
                    swing_lows_below = [sl["price"] for sl in _swing_lows(candles, n)
                                        if sl["price"] < prior_low]
                    tp = max(swing_lows_below) if swing_lows_below else prior_low * 0.99
                    return {
                        "direction": "short",
                        "bos_level": prior_low,
                        "bos_ts": c["timestamp"],
                        "ob_low": candles[j]["low"],
                        "ob_high": candles[j]["high"],
                        "ob_ts": candles[j]["timestamp"],
                        "tp_target": tp,
                    }

    return None


def ob_still_valid(setup: dict, candles: list) -> bool:
    for c in (c for c in candles if c["timestamp"] > setup["bos_ts"]):
        if setup["direction"] == "long" and c["close"] < setup["ob_low"]:
            return False
        if setup["direction"] == "short" and c["close"] > setup["ob_high"]:
            return False
    return True


def price_in_ob(candle: dict, setup: dict) -> bool:
    if setup["direction"] == "long":
        return candle["low"] <= setup["ob_high"] and candle["close"] >= setup["ob_low"]
    return candle["high"] >= setup["ob_low"] and candle["close"] <= setup["ob_high"]


# ── main loop tick ─────────────────────────────────────────────────────────────

async def loop_once(state: dict) -> dict:
    now_ts = int(datetime.now(timezone.utc).timestamp())
    p = load_params()

    candles_15m, candles_5m = await asyncio.gather(
        fetch_ohlcv(granularity=GRAN_15M, limit=50),
        fetch_ohlcv(granularity=GRAN_5M,  limit=120),
    )

    if len(candles_5m) < 20 or len(candles_15m) < 6:
        logger.warning("Not enough candle history — skipping")
        return state

    completed_5m = candles_5m[:-1]
    last         = completed_5m[-1]
    price        = last["close"]

    # ── exit check ─────────────────────────────────────────────────────────────
    if state["current_trade"]:
        trade = state["current_trade"]
        sl, tp = trade["stop_loss"], trade["target"]
        closed = None

        if trade["direction"] == "long":
            if last["high"] >= tp:
                closed = {**trade, "exit_price": tp, "exit_reason": "tp",
                          "pnl_pct": round((tp - trade["entry_price"]) / trade["entry_price"], 6)}
            elif last["low"] <= sl:
                closed = {**trade, "exit_price": sl, "exit_reason": "sl",
                          "pnl_pct": round((sl - trade["entry_price"]) / trade["entry_price"], 6)}
        else:
            if last["low"] <= tp:
                closed = {**trade, "exit_price": tp, "exit_reason": "tp",
                          "pnl_pct": round((trade["entry_price"] - tp) / trade["entry_price"], 6)}
            elif last["high"] >= sl:
                closed = {**trade, "exit_price": sl, "exit_reason": "sl",
                          "pnl_pct": round((trade["entry_price"] - sl) / trade["entry_price"], 6)}

        if closed:
            closed["close_ts"] = now_ts
            _sd = abs(trade["entry_price"] - trade["stop_loss"]) / trade["entry_price"]
            _pos = (state.get("balance", 100.0) * 0.01 / _sd) if _sd > 0 else 0.0
            pnl_usd = round(closed["pnl_pct"] * _pos, 4)
            state["balance"] = round(state.get("balance", 100.0) + pnl_usd, 4)
            closed["pnl_usd"] = pnl_usd
            closed["balance"] = state["balance"]
            log_trade(closed)
            logger.info(
                f"Trade CLOSED | {closed['direction']} | entry={closed['entry_price']:.2f} "
                f"exit={closed['exit_price']:.2f} reason={closed['exit_reason']} "
                f"pnl={closed['pnl_pct']*100:.3f}% (${pnl_usd:+.4f}) bal=${state['balance']:.4f}"
            )
            state["current_trade"] = None
            if reflection_due():
                logger.info("Reflection triggered")
                try:
                    from hermes_trading.reflect import run_reflection
                    run_reflection()
                except Exception as e:
                    logger.error(f"Reflection failed: {e}")
        else:
            logger.info(
                f"Trade OPEN | {trade['direction']} @ {trade['entry_price']:.2f} "
                f"SL={sl:.2f} TP={tp:.2f} R:R={trade.get('rr','?')} | price={price:.2f}"
            )
        return state

    # ── 15m trend ──────────────────────────────────────────────────────────────
    trend = detect_15m_trend(candles_15m[:-1], n=p["swing_n"])
    if not trend:
        logger.info(f"No clear 15m trend — standing by | price={price:.2f}")
        return state

    # ── find BOS + OB ──────────────────────────────────────────────────────────
    setup = find_bos_and_ob(completed_5m, trend, p)
    if not setup:
        logger.info(f"No BOS+OB found | trend={trend} | price={price:.2f}")
        return state

    used = set(state.get("used_ob_ts", []))
    if setup["ob_ts"] in used:
        logger.info(f"OB already used | ob=[{setup['ob_low']:.0f}-{setup['ob_high']:.0f}]")
        return state

    if not ob_still_valid(setup, completed_5m):
        logger.info("OB invalidated — price already closed through it")
        return state

    if not price_in_ob(last, setup):
        logger.info(
            f"Waiting for OB retest | trend={trend} | price={price:.2f} | "
            f"ob=[{setup['ob_low']:.0f}-{setup['ob_high']:.0f}]"
        )
        return state

    # ── build and enter trade ──────────────────────────────────────────────────
    buf = p["ob_buffer_pct"]
    if setup["direction"] == "long":
        entry = setup["ob_high"]
        sl    = setup["ob_low"] * (1 - buf)
        tp    = setup["tp_target"]
        risk  = entry - sl
    else:
        entry = setup["ob_low"]
        sl    = setup["ob_high"] * (1 + buf)
        tp    = setup["tp_target"]
        risk  = sl - entry

    if risk <= 0:
        logger.warning("OB risk <= 0 — skipping")
        return state

    rr = abs(entry - tp) / risk
    if rr < p["min_rr"]:
        logger.info(f"R:R={rr:.2f} < {p['min_rr']} — skipping")
        return state

    new_trade = {
        "direction": setup["direction"],
        "entry_price": round(entry, 2),
        "stop_loss": round(sl, 2),
        "target": round(tp, 2),
        "rr": round(rr, 2),
        "entry_ts": now_ts,
        "open_ts": now_ts,
        "mode": "paper",
        "bos_level": round(setup["bos_level"], 2),
        "ob_low": round(setup["ob_low"], 2),
        "ob_high": round(setup["ob_high"], 2),
    }
    state["current_trade"] = new_trade
    used.add(setup["ob_ts"])
    state["used_ob_ts"] = list(used)[-100:]
    logger.info(
        f"ENTRY | {new_trade['direction']} @ {entry:.2f} SL={sl:.2f} TP={tp:.2f} "
        f"R:R={rr:.2f} | trend={trend} BOS={setup['bos_level']:.0f} "
        f"OB=[{setup['ob_low']:.0f}-{setup['ob_high']:.0f}]"
    )
    return state


async def loop_forever() -> None:
    logger.info("Booting hermes-trading worker | BTC-5M-BOS-OB | paper mode")
    logger.info("Strategy: 15m trend + 5m BOS + Order Block retest")

    state = load_state()
    tick  = 0

    while True:
        tick += 1
        logger.info(f"[{datetime.now(timezone.utc).isoformat()}] Tick {tick}")
        try:
            state = await loop_once(state)
            save_state(state)
        except Exception as e:
            logger.error(f"Tick error: {e}", exc_info=True)
        await asyncio.sleep(GRAN_5M)
