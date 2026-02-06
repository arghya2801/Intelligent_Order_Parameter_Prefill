"""
Prefill Service — Rule-based intelligent order parameter suggestions.

Analyzes client profile, market conditions, instrument characteristics, and
order size to recommend algo type, parameters, order type, limit price,
time window, and order notes. Every suggestion includes an explanation string
for the trader to understand *why* the system recommends it.
"""

import json
import math
import statistics
from collections import Counter
from datetime import datetime, time as dtime, timedelta
from typing import Any
from database import get_db

MARKET_OPEN = dtime(9, 15)
MARKET_CLOSE = dtime(15, 30)


def _minutes_to_close() -> int:
    """Minutes remaining until NSE market close."""
    now = datetime.now().time()
    close_dt = datetime.combine(datetime.today(), MARKET_CLOSE)
    now_dt = datetime.combine(datetime.today(), now)
    diff = (close_dt - now_dt).total_seconds() / 60
    return max(0, int(diff))


def _format_time(t: dtime) -> str:
    return t.strftime("%H:%M")


def _round_to_tick(price: float, tick_size: float) -> float:
    return round(round(price / tick_size) * tick_size, 2)


def _client_tag(notes: str) -> str:
    """Extract a rough classification from the client notes field."""
    lower = notes.lower()
    if "eod" in lower or "close" in lower or "compliance" in lower:
        return "eod_compliance"
    if "stealth" in lower or "minimize" in lower or "impact" in lower:
        return "stealth"
    if "arrival" in lower or "benchmark" in lower or "block" in lower:
        return "arrival_price"
    if "conservative" in lower or "restricted" in lower:
        return "conservative"
    if "high frequency" in lower or "hf" in lower or "proprietary" in lower:
        return "hft"
    return "default"


def _get_historical_pattern(client_id: str, symbol: str) -> dict:
    """Query the last 10 orders for this client–symbol pair, correlate with
    market conditions at order time, and compute statistical summaries.

    Returns a rich dict with:
      - preferred_algo (mode of algo_type)
      - preferred_order_type (mode of order_type)
      - avg_aggression (average aggression level mapped to numeric)
      - median_quantity / avg_quantity
      - order_count
      - last_params (most recent algo_params for preferred algo)
      - market_conditions: list of {volatility, spread_bps, ltp} at each order's time
      - avg_hist_volatility / avg_hist_spread (market conditions when orders were placed)
    """
    db = get_db()
    try:
        rows = db.execute(
            """
            SELECT o.algo_type, o.order_type, o.direction, o.quantity,
                   o.algo_params, o.order_notes, o.created_at, o.limit_price,
                   o.avg_fill_price
            FROM orders o
            WHERE o.client_id = ? AND o.symbol = ?
            ORDER BY o.created_at DESC
            LIMIT 10
            """,
            (client_id, symbol),
        ).fetchall()

        if not rows:
            return {}

        # ── Algo type: mode ──
        algo_list = [r["algo_type"] or "NONE" for r in rows]
        algo_counter = Counter(algo_list)
        preferred_algo = algo_counter.most_common(1)[0][0]

        # ── Order type: mode ──
        order_type_list = [r["order_type"] for r in rows]
        order_type_counter = Counter(order_type_list)
        preferred_order_type = order_type_counter.most_common(1)[0][0]

        # ── Quantity: median + avg ──
        quantities = [r["quantity"] for r in rows]
        median_qty = int(statistics.median(quantities))
        avg_qty = sum(quantities) // len(quantities)

        # ── Aggression level: average (Low=1, Medium=2, High=3) ──
        aggression_map = {"low": 1, "medium": 2, "high": 3}
        aggression_values = []
        for r in rows:
            try:
                params = json.loads(r["algo_params"] or "{}")
                level = params.get("aggression_level", "").lower()
                if level in aggression_map:
                    aggression_values.append(aggression_map[level])
            except (json.JSONDecodeError, AttributeError):
                pass
        avg_aggression_num = (
            statistics.mean(aggression_values) if aggression_values else 2.0
        )
        # Map back to label
        if avg_aggression_num <= 1.4:
            avg_aggression = "Low"
        elif avg_aggression_num >= 2.6:
            avg_aggression = "High"
        else:
            avg_aggression = "Medium"

        # ── Last algo_params for the preferred algo ──
        last_params: dict = {}
        for r in rows:
            if (r["algo_type"] or "NONE") == preferred_algo:
                try:
                    last_params = json.loads(r["algo_params"] or "{}")
                except json.JSONDecodeError:
                    pass
                break

        # ── Correlate market conditions at each order's time ──
        market_conditions = _correlate_market_conditions(db, symbol, rows)
        avg_hist_volatility = 0.0
        avg_hist_spread = 0.0
        if market_conditions:
            vols = [m["volatility"] for m in market_conditions if m["volatility"] > 0]
            spreads = [m["spread_bps"] for m in market_conditions if m["spread_bps"] > 0]
            avg_hist_volatility = statistics.mean(vols) if vols else 0.0
            avg_hist_spread = statistics.mean(spreads) if spreads else 0.0

        return {
            "preferred_algo": preferred_algo,
            "preferred_order_type": preferred_order_type,
            "avg_aggression": avg_aggression,
            "median_quantity": median_qty,
            "avg_quantity": avg_qty,
            "order_count": len(rows),
            "last_params": last_params,
            "market_conditions": market_conditions,
            "avg_hist_volatility": round(avg_hist_volatility, 3),
            "avg_hist_spread": round(avg_hist_spread, 2),
        }
    finally:
        db.close()


def _correlate_market_conditions(
    db, symbol: str, order_rows: list
) -> list[dict]:
    """For each order, fetch the closest market_data snapshot (within ±60s of
    the order's created_at).  Returns a list of dicts with volatility,
    spread_bps, and ltp at order time."""
    results = []
    for row in order_rows:
        created_at = row["created_at"]
        if not created_at:
            continue
        # Query nearest market snapshot within ±60 seconds
        snap = db.execute(
            """
            SELECT ltp, bid, ask, volatility,
                   CASE WHEN ltp > 0
                        THEN ((ask - bid) / ltp) * 10000
                        ELSE 0 END AS spread_bps
            FROM market_data
            WHERE symbol = ?
              AND ABS(strftime('%s', timestamp) - strftime('%s', ?)) <= 60
            ORDER BY ABS(strftime('%s', timestamp) - strftime('%s', ?)) ASC
            LIMIT 1
            """,
            (symbol, created_at, created_at),
        ).fetchone()
        if snap:
            results.append({
                "ltp": snap["ltp"],
                "volatility": snap["volatility"],
                "spread_bps": round(snap["spread_bps"], 2),
            })
    return results


def compute_prefill(
    client_id: str,
    symbol: str,
    direction: str,
    quantity: int | None,
    market_data: dict[str, Any],
) -> dict:
    """
    Main prefill engine.  Accepts contextual inputs and returns a dict of
    suggested field values + explanations.

    Returns:
        {
            "suggestions": { field_name: value, ... },
            "explanations": { field_name: "Human-readable reason", ... },
            "confidence": { field_name: 0.0–1.0, ... },
        }
    """
    db = get_db()
    try:
        # ── Gather context ──
        client_row = db.execute(
            "SELECT * FROM clients WHERE client_id = ?", (client_id,)
        ).fetchone()
        instrument_row = db.execute(
            "SELECT * FROM instruments WHERE symbol = ?", (symbol,)
        ).fetchone()
    finally:
        db.close()

    if not client_row or not instrument_row:
        return {"suggestions": {}, "explanations": {}, "confidence": {}}

    client = dict(client_row)
    instrument = dict(instrument_row)
    tag = _client_tag(client.get("notes", ""))
    risk_aversion = client.get("risk_aversion", 50)  # 0=aggressive, 100=conservative

    adv = instrument.get("adv", 1_000_000) or 1_000_000
    tick_size = instrument.get("tick_size", 0.05)
    ltp = market_data.get("ltp", 0)
    bid = market_data.get("bid", ltp)
    ask = market_data.get("ask", ltp)
    volatility = market_data.get("volatility", 2.0)
    avg_trade_size = market_data.get("avg_trade_size", 500)
    time_to_close = market_data.get("time_to_close", _minutes_to_close())
    spread_bps = market_data.get("spread_bps", 5.0)

    # Historical pattern for this client-symbol
    history = _get_historical_pattern(client_id, symbol)
    hist_count = history.get("order_count", 0)
    # History weight: 0% below 3 orders, scales to 30% at 5+ orders
    hist_weight = min(0.30, max(0.0, (hist_count - 2) * 0.10)) if hist_count >= 3 else 0.0
    rule_weight = 1.0 - hist_weight

    # Size metrics (use quantity if given, else median from history, else 5% of ADV)
    qty = quantity or history.get("median_quantity") or history.get("avg_quantity") or int(adv * 0.05)
    size_pct_adv = (qty / adv) * 100 if adv > 0 else 0
    notional = qty * ltp if ltp else 0

    suggestions: dict[str, Any] = {}
    explanations: dict[str, str] = {}
    confidence: dict[str, float] = {}

    # ─────────────────────────────────────────────
    # 1. ALGO TYPE
    # ─────────────────────────────────────────────
    algo_type = "NONE"
    algo_reason = ""
    algo_conf = 0.5

    if tag == "eod_compliance":
        algo_type = "VWAP"
        algo_reason = (
            f"Client has EOD compliance pattern — VWAP recommended to "
            f"distribute execution over remaining {time_to_close} min"
        )
        algo_conf = 0.9
    elif tag == "stealth":
        algo_type = "ICEBERG"
        algo_reason = (
            "Client prefers stealth execution — ICEBERG hides true order "
            "size to minimize market impact"
        )
        algo_conf = 0.85
    elif tag == "arrival_price":
        algo_type = "POV"
        algo_reason = (
            "Client benchmarks against arrival price — POV provides "
            "controlled participation to minimise slippage from entry"
        )
        algo_conf = 0.85
    elif tag == "hft":
        # Small, fast orders — usually direct
        if size_pct_adv < 2:
            algo_type = "NONE"
            algo_reason = (
                f"Small order ({size_pct_adv:.1f}% of ADV) for HF client — "
                f"direct execution recommended for speed"
            )
            algo_conf = 0.8
        else:
            algo_type = "POV"
            algo_reason = (
                f"Larger order ({size_pct_adv:.1f}% of ADV) for HF client — "
                f"POV recommended to control participation"
            )
            algo_conf = 0.7
    else:
        # Default rules based on size and conditions
        if size_pct_adv > 20:
            algo_type = "ICEBERG"
            algo_reason = (
                f"Large order ({size_pct_adv:.1f}% of ADV) — ICEBERG "
                f"recommended to hide size and reduce market impact"
            )
            algo_conf = 0.75
        elif size_pct_adv > 10:
            algo_type = "VWAP"
            algo_reason = (
                f"Significant order ({size_pct_adv:.1f}% of ADV) — VWAP "
                f"recommended to distribute execution evenly"
            )
            algo_conf = 0.7
        elif size_pct_adv > 3:
            algo_type = "POV"
            algo_reason = (
                f"Mid-size order ({size_pct_adv:.1f}% of ADV) — POV "
                f"provides good balance of speed and impact"
            )
            algo_conf = 0.6
        else:
            algo_type = "NONE"
            algo_reason = (
                f"Small order ({size_pct_adv:.1f}% of ADV) — direct "
                f"execution is sufficient"
            )
            algo_conf = 0.65

    # ── Blend rules (70%) with historical patterns (30%) ──
    if hist_weight > 0 and history.get("preferred_algo"):
        hist_algo = history["preferred_algo"]
        if hist_algo != algo_type:
            # Check if current market conditions resemble historical ones
            condition_similarity = 1.0  # default: assume similar
            avg_hist_vol = history.get("avg_hist_volatility", 0)
            if avg_hist_vol > 0 and volatility > 0:
                vol_ratio = min(volatility, avg_hist_vol) / max(volatility, avg_hist_vol)
                condition_similarity = vol_ratio  # 0..1, 1 = identical

            # Weighted decision: history overrides rules only when
            # hist_weight × condition_similarity is strong enough
            effective_hist = hist_weight * condition_similarity
            if effective_hist >= 0.20:  # ≥20% effective weight → switch
                rule_algo = algo_type
                algo_type = hist_algo
                algo_reason = (
                    f"Blended: history ({hist_count} orders) prefers {hist_algo} "
                    f"(weight {effective_hist:.0%}), rules suggested {rule_algo}. "
                    f"Market conditions similar to past orders "
                    f"(hist vol {avg_hist_vol:.1f}% vs current {volatility:.1f}%) "
                    f"— following historical preference"
                )
                algo_conf = min(0.95, algo_conf * rule_weight + 0.9 * effective_hist)
            else:
                algo_reason += (
                    f". Note: client used {hist_algo} in {hist_count} past "
                    f"{symbol} orders (hist weight {hist_weight:.0%}, "
                    f"condition match {condition_similarity:.0%})"
                )
                algo_conf = min(0.95, algo_conf + hist_weight * 0.1)

    suggestions["algo_type"] = algo_type
    explanations["algo_type"] = algo_reason
    confidence["algo_type"] = round(algo_conf, 2)

    # ─────────────────────────────────────────────
    # 2. ORDER TYPE
    # ─────────────────────────────────────────────
    if algo_type != "NONE":
        # Algos manage their own execution — use LIMIT
        suggestions["order_type"] = "LIMIT"
        explanations["order_type"] = (
            "LIMIT order recommended with algo execution — "
            "provides price protection while algo manages timing"
        )
        confidence["order_type"] = 0.8
    elif time_to_close < 15:
        suggestions["order_type"] = "MARKET"
        explanations["order_type"] = (
            f"Only {time_to_close} min to close — MARKET order "
            f"recommended for guaranteed fill before session ends"
        )
        confidence["order_type"] = 0.85
    elif volatility > 3.0:
        suggestions["order_type"] = "LIMIT"
        explanations["order_type"] = (
            f"High volatility ({volatility:.1f}%) — LIMIT order "
            f"recommended to avoid adverse fills"
        )
        confidence["order_type"] = 0.75
    else:
        suggestions["order_type"] = "LIMIT"
        explanations["order_type"] = (
            "LIMIT order recommended as default for price control"
        )
        confidence["order_type"] = 0.6

    # Blend order type with historical preference
    if hist_weight > 0 and history.get("preferred_order_type"):
        hist_ot = history["preferred_order_type"]
        if hist_ot != suggestions["order_type"]:
            rule_ot = suggestions["order_type"]
            if hist_count >= 5:
                suggestions["order_type"] = hist_ot
                explanations["order_type"] = (
                    f"Blended: history favors {hist_ot} ({hist_count} orders), "
                    f"rules suggested {rule_ot} — following client preference"
                )
                confidence["order_type"] = round(
                    confidence["order_type"] * rule_weight + 0.85 * hist_weight, 2
                )
            else:
                explanations["order_type"] += (
                    f". Client has used {hist_ot} in {hist_count} recent orders"
                )

    # ─────────────────────────────────────────────
    # 3. LIMIT PRICE (if LIMIT recommended)
    # ─────────────────────────────────────────────
    if suggestions["order_type"] == "LIMIT" and ltp > 0:
        # Aggressive offset based on urgency
        if time_to_close < 30:
            offset_bps = 15  # more aggressive near close
        elif volatility > 2.5:
            offset_bps = 12
        else:
            offset_bps = 8

        if direction == "BUY":
            limit_price = ltp * (1 + offset_bps / 10000)
            limit_price = _round_to_tick(limit_price, tick_size)
            explanations["limit_price"] = (
                f"Limit set {offset_bps} bps above LTP (₹{ltp:.2f}) — "
                f"provides fill probability while capping upside risk"
            )
        else:
            limit_price = ltp * (1 - offset_bps / 10000)
            limit_price = _round_to_tick(limit_price, tick_size)
            explanations["limit_price"] = (
                f"Limit set {offset_bps} bps below LTP (₹{ltp:.2f}) — "
                f"provides fill probability while protecting downside"
            )

        suggestions["limit_price"] = limit_price
        confidence["limit_price"] = 0.6

    # ─────────────────────────────────────────────
    # 4. TIME WINDOW (if algo selected)
    # ─────────────────────────────────────────────
    if algo_type != "NONE":
        now = datetime.now()
        # Start from now (rounded up to next 5 min)
        start_min = now.minute + (5 - now.minute % 5) if now.minute % 5 else now.minute
        start_time = now.replace(minute=start_min % 60, second=0, microsecond=0)
        if start_min >= 60:
            start_time += timedelta(hours=1)

        # Clamp to market hours
        market_open_dt = datetime.combine(now.date(), MARKET_OPEN)
        market_close_dt = datetime.combine(now.date(), MARKET_CLOSE)
        if start_time < market_open_dt:
            start_time = market_open_dt
        if start_time >= market_close_dt:
            start_time = market_close_dt - timedelta(minutes=30)

        if tag == "eod_compliance":
            # Always run to close
            end_time = market_close_dt
            time_reason = (
                f"EOD client — window set to run until market close ({_format_time(MARKET_CLOSE)})"
            )
        elif time_to_close < 60:
            end_time = market_close_dt
            time_reason = (
                f"Less than 1 hour to close — window extends to {_format_time(MARKET_CLOSE)}"
            )
        else:
            # Spread over 60–70% of remaining time
            remaining_min = (market_close_dt - start_time).total_seconds() / 60
            window_min = max(30, int(remaining_min * 0.65))
            end_time = start_time + timedelta(minutes=window_min)
            if end_time > market_close_dt:
                end_time = market_close_dt
            time_reason = (
                f"Window spans {window_min} min (~65% of remaining session) "
                f"for balanced execution"
            )

        suggestions["start_time"] = _format_time(start_time.time())
        suggestions["end_time"] = _format_time(end_time.time())
        explanations["start_time"] = time_reason
        explanations["end_time"] = time_reason
        confidence["start_time"] = 0.75
        confidence["end_time"] = 0.75

    # ─────────────────────────────────────────────
    # 5. ALGO PARAMETERS
    # ─────────────────────────────────────────────

    # --- Aggression level (common to all algos) ---
    # Factor in client's risk_aversion: 0=aggressive → High, 100=conservative → Low
    if algo_type != "NONE":
        # Start with rule-based aggression
        if time_to_close < 30:
            rule_aggression = "High"
            agg_reason = (
                f"Only {time_to_close} min to close — high aggression to ensure completion"
            )
            agg_conf = 0.85
        elif tag == "stealth" or size_pct_adv > 15:
            rule_aggression = "Low"
            agg_reason = (
                "Low aggression to minimize market footprint and information leakage"
            )
            agg_conf = 0.8
        elif tag == "arrival_price":
            rule_aggression = "Medium"
            agg_reason = (
                "Medium aggression — balances arrival price benchmark with market impact"
            )
            agg_conf = 0.7
        else:
            rule_aggression = "Medium"
            agg_reason = (
                "Medium aggression — balanced approach for current conditions"
            )
            agg_conf = 0.6

        # Apply risk_aversion override (strong influence)
        # risk_aversion 0-29 → aggressive bias, 30-69 → neutral, 70-100 → conservative bias
        if risk_aversion >= 70:
            risk_bias = "Low"
        elif risk_aversion <= 29:
            risk_bias = "High"
        else:
            risk_bias = "Medium"

        # Blend: if risk bias disagrees with rule, risk wins except for time-critical
        if risk_bias != rule_aggression and time_to_close >= 30:
            suggestions["aggression_level"] = risk_bias
            explanations["aggression_level"] = (
                f"Client risk aversion is {risk_aversion}/100 → {risk_bias} aggression "
                f"(rules suggested {rule_aggression}: {agg_reason})"
            )
            confidence["aggression_level"] = round(agg_conf * 0.8 + 0.15, 2)
        else:
            suggestions["aggression_level"] = rule_aggression
            risk_note = f" Client risk aversion: {risk_aversion}/100."
            explanations["aggression_level"] = agg_reason + risk_note
            confidence["aggression_level"] = agg_conf

        # Blend aggression with historical average
        if hist_weight > 0 and history.get("avg_aggression"):
            hist_agg = history["avg_aggression"]
            rule_agg = suggestions["aggression_level"]
            if hist_agg != rule_agg:
                # If history is strong enough, adopt historical preference
                if hist_count >= 5:
                    suggestions["aggression_level"] = hist_agg
                    explanations["aggression_level"] = (
                        f"Blended: history avg is {hist_agg} across {hist_count} orders, "
                        f"rules suggested {rule_agg} — following client's typical aggression"
                    )
                    confidence["aggression_level"] = round(
                        confidence["aggression_level"] * rule_weight + 0.8 * hist_weight, 2
                    )
                else:
                    explanations["aggression_level"] += (
                        f". Client tends toward {hist_agg} aggression ({hist_count} orders)"
                    )

    # --- POV-specific ---
    if algo_type == "POV":
        if size_pct_adv > 15:
            target_pct = 5
            pov_reason = f"Large order ({size_pct_adv:.1f}% ADV) — low participation to limit impact"
        elif size_pct_adv > 8:
            target_pct = 10
            pov_reason = f"Mid-size order ({size_pct_adv:.1f}% ADV) — moderate participation rate"
        elif time_to_close < 60:
            target_pct = 20
            pov_reason = f"Limited time ({time_to_close}m to close) — higher participation to ensure fill"
        else:
            target_pct = 12
            pov_reason = "Standard participation rate for current order profile"

        suggestions["target_participation_rate"] = str(target_pct)
        explanations["target_participation_rate"] = pov_reason
        confidence["target_participation_rate"] = 0.7

        # Min/max order sizes based on avg trade size
        min_size = max(50, int(avg_trade_size * 0.3))
        max_size = max(min_size * 10, int(avg_trade_size * 3))
        suggestions["min_order_size"] = str(min_size)
        suggestions["max_order_size"] = str(max_size)
        explanations["min_order_size"] = (
            f"Set to ~30% of avg trade size ({avg_trade_size:.0f}) to avoid odd lots"
        )
        explanations["max_order_size"] = (
            f"Set to ~3x avg trade size ({avg_trade_size:.0f}) to stay within normal flow"
        )
        confidence["min_order_size"] = 0.6
        confidence["max_order_size"] = 0.6

    # --- VWAP-specific ---
    if algo_type == "VWAP":
        if tag == "eod_compliance":
            curve = "Back-loaded"
            curve_reason = "EOD compliance — back-loaded curve concentrates volume toward close"
        elif time_to_close < 90:
            curve = "Front-loaded"
            curve_reason = f"Limited time remaining ({time_to_close}m) — front-loaded to ensure completion"
        else:
            curve = "Historical"
            curve_reason = "Historical curve — follows natural volume distribution for minimal impact"

        suggestions["volume_curve"] = curve
        explanations["volume_curve"] = curve_reason
        confidence["volume_curve"] = 0.75

        max_vol = 25 if size_pct_adv > 10 else 15 if size_pct_adv > 5 else 20
        suggestions["max_volume_pct"] = str(max_vol)
        explanations["max_volume_pct"] = (
            f"Max volume cap at {max_vol}% — limits any single interval's market participation"
        )
        confidence["max_volume_pct"] = 0.65

    # --- ICEBERG-specific ---
    if algo_type == "ICEBERG":
        # Display qty: ~8% of total or 1.5x avg trade size, whichever is smaller
        display_by_pct = max(100, int(qty * 0.08))
        display_by_avg = max(100, int(avg_trade_size * 1.5))
        display_qty = min(display_by_pct, display_by_avg)
        display_qty = max(display_qty, 100)  # floor

        suggestions["display_quantity"] = str(display_qty)
        explanations["display_quantity"] = (
            f"Display ~{(display_qty / qty * 100):.0f}% of total order "
            f"(≈{display_qty:,} shares) — blends with average trade flow ({avg_trade_size:.0f})"
        )
        confidence["display_quantity"] = 0.7

    # ─────────────────────────────────────────────
    # 6. QUANTITY HINT (if not provided)
    # ─────────────────────────────────────────────
    if not quantity and history.get("median_quantity"):
        suggestions["quantity"] = str(history["median_quantity"])
        explanations["quantity"] = (
            f"Median quantity from {history['order_count']} previous "
            f"{symbol} orders (median: {history['median_quantity']:,}, "
            f"avg: {history['avg_quantity']:,})"
        )
        confidence["quantity"] = round(0.4 + min(0.3, hist_count * 0.04), 2)
    elif not quantity and history.get("avg_quantity"):
        suggestions["quantity"] = str(history["avg_quantity"])
        explanations["quantity"] = (
            f"Based on average of {history['order_count']} previous "
            f"{symbol} orders by this client"
        )
        confidence["quantity"] = 0.5

    # ─────────────────────────────────────────────
    # 7. ORDER NOTES TEMPLATE
    # ─────────────────────────────────────────────
    notes_parts = []
    if tag == "eod_compliance":
        notes_parts.append("EOD compliance required")
    if tag == "stealth":
        notes_parts.append("Minimize market impact — stealth execution")
    if tag == "arrival_price":
        notes_parts.append(f"Benchmark: arrival price (₹{ltp:.2f})")
    if size_pct_adv > 15:
        notes_parts.append(f"Large block: {size_pct_adv:.1f}% of ADV")

    if hist_weight > 0:
        hist_vol = history.get("avg_hist_volatility", 0)
        hist_spread = history.get("avg_hist_spread", 0)
        if hist_vol > 0:
            notes_parts.append(
                f"Hist avg vol: {hist_vol:.1f}% (current: {volatility:.1f}%)"
            )
        if hist_spread > 0:
            notes_parts.append(
                f"Hist avg spread: {hist_spread:.1f} bps (current: {spread_bps:.1f} bps)"
            )

    if notes_parts:
        suggestions["order_notes"] = " | ".join(notes_parts)
        explanations["order_notes"] = (
            "Auto-generated from client profile, order characteristics"
            + (f", and {hist_count} historical orders" if hist_weight > 0 else "")
        )
        confidence["order_notes"] = 0.5

    return {
        "suggestions": suggestions,
        "explanations": explanations,
        "confidence": confidence,
    }
