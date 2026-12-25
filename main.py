"""Regime-aware dip buyer for the hourly SOL/USDC paper-trading replay.

Original strategy, written for this entry. It is deliberately not a plain
momentum rotator:

* Each asset is scored on trend (12h return, EMA gap), relative strength
  versus the cross-sectional median, and a mean-reversion term that rewards
  buying a dip below the 24h mean only while the longer trend is intact.
  In a broken downtrend the same term flips sign, so falling knives are
  avoided instead of averaged into.
* Gross exposure follows market breadth (share of assets rising over 6h and
  the median 12h return), so the bot stays heavily invested in a rising
  market, which is what beating buy-and-hold requires, and steps back when
  breadth collapses.
* A drawdown brake on equity cuts the gross cap in stages, and re-entry
  after de-risking is staged (the cap climbs slowly) rather than all at once.
* Weights are volatility-aware, capped below the protocol max weight, and
  rebalancing has a dead-band plus a per-symbol cooldown to limit churn and
  fees. Orders are also shrunk or skipped when modelled pool impact is high.

Deterministic: no clock, no environment, no randomness, sorted iteration.
No network. One reply per batch is handled by the vendored SDK shim.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

HISTORY = {}          # symbol -> list of closes (float, quote per unit)
LAST_TRADE_SEQ = {}   # symbol -> seq of last order sent
ORDERS_SENT = 0
PEAK_EQUITY = 0
GROSS_CAP = 0.92      # staged re-entry state: current ceiling on gross weight
LAST_SEQ_SEEN = -1
SMOOTH_SCORE = {}     # symbol -> exponentially smoothed score

MAX_WEIGHT = 0.235        # safely under the 2500 bps protocol cap
CASH_RESERVE = 0.05       # sells never fund buys in the same reply
MIN_WEIGHT = 0.045
REBALANCE_BAND = 0.045    # ignore target drift smaller than this (of equity)
COOLDOWN_BARS = 5
MAX_POSITIONS = 5
MAX_ORDERS = 8
BUY_SLIPPAGE_BPS = 180
SELL_SLIPPAGE_BPS = 220
MAX_IMPACT_BPS = 70


def clip(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def ret(closes, bars):
    if len(closes) <= bars or closes[-1 - bars] <= 0:
        return None
    return closes[-1] / closes[-1 - bars] - 1.0


def ema(closes, span):
    if not closes:
        return None
    k = 2.0 / (span + 1.0)
    out = closes[0]
    for price in closes[1:]:
        out = price * k + out * (1.0 - k)
    return out


def mean(xs):
    return sum(xs) / len(xs) if xs else 0.0


def stdev(xs):
    if len(xs) < 2:
        return 0.0
    m = mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def median(xs):
    if not xs:
        return 0.0
    ys = sorted(xs)
    mid = len(ys) // 2
    return ys[mid] if len(ys) % 2 else 0.5 * (ys[mid - 1] + ys[mid])


def hourly_vol(closes):
    window = closes[-25:]
    logs = [math.log(window[i] / window[i - 1]) for i in range(1, len(window))
            if window[i] > 0 and window[i - 1] > 0]
    return stdev(logs) if len(logs) >= 3 else 0.012


def record_bars(state, batch):
    for bar in batch.get("bars", []):
        symbol = bar["symbol"]
        info = state.symbols.get(symbol)
        if info is None:
            continue
        price = int(bar["c"]) / (10 ** info["price_scale"])
        if price > 0:
            HISTORY.setdefault(symbol, []).append(price)


def asset_features(symbol):
    closes = HISTORY.get(symbol, [])
    if not closes:
        return None
    r6 = ret(closes, 6)
    r12 = ret(closes, 12)
    r24 = ret(closes, 24)
    # Early in the window (or without warm-up) fall back to what exists.
    if r12 is None:
        r12 = ret(closes, max(1, len(closes) - 1)) or 0.0
    if r6 is None:
        r6 = r12
    if r24 is None:
        r24 = r12
    fast = ema(closes[-30:], 6)
    slow = ema(closes[-40:], 18)
    ema_gap = (fast / slow - 1.0) if fast and slow else 0.0
    window = closes[-24:]
    sd = stdev(window)
    z = (closes[-1] - mean(window)) / sd if sd > 0 and len(window) >= 6 else 0.0
    return {
        "r6": r6, "r12": r12, "r24": r24, "ema_gap": ema_gap,
        "z": clip(z, -3.0, 3.0), "vol": max(hourly_vol(closes), 0.002),
        "bars": len(closes),
    }


def score_assets(features):
    med12 = median([f["r12"] for f in features.values()])
    scores = {}
    for symbol in sorted(features):
        f = features[symbol]
        trend = clip(f["r12"] / 0.08, -2.0, 2.0)
        gap = clip(f["ema_gap"] / 0.03, -2.0, 2.0)
        relative = clip((f["r12"] - med12) / 0.06, -2.0, 2.0)
        trend_intact = f["r24"] > -0.06 and f["ema_gap"] > -0.025
        # Buy the dip only inside an intact trend; in a broken trend the
        # stretched-down asset is a falling knife, so penalise it instead.
        if trend_intact:
            # Bonus for a dip, only a mild trim signal when very extended:
            # selling strong winners outright is how this bot would churn.
            dip = clip(-f["z"], -0.5, 2.0)
        else:
            dip = clip(f["z"], -2.0, 0.5)
        vol_penalty = clip((f["vol"] - 0.015) / 0.02, 0.0, 1.0) * 0.35
        raw = (0.85 * trend + 0.55 * gap + 0.70 * relative
               + 0.38 * dip - vol_penalty)
        prev = SMOOTH_SCORE.get(symbol)
        SMOOTH_SCORE[symbol] = raw if prev is None else 0.65 * prev + 0.35 * raw
        scores[symbol] = SMOOTH_SCORE[symbol]
    return scores, med12


def desired_gross(features, med12, drawdown):
    rising = [1.0 if f["r6"] > 0 else 0.0 for f in features.values()]
    breadth = mean(rising) if rising else 0.5
    if breadth >= 0.6 and med12 > -0.01:
        gross = 0.93
    elif breadth >= 0.45 and med12 > 0.005:
        gross = 0.85
    elif breadth >= 0.45 and med12 > -0.04:
        gross = 0.62
    elif breadth >= 0.3:
        gross = 0.55
    else:
        gross = 0.42
    # Drawdown brake: staged cuts well before the 25% guardrail.
    if drawdown > 0.12:
        gross = min(gross, 0.18)
    elif drawdown > 0.08:
        gross = min(gross, 0.34)
    elif drawdown > 0.045:
        gross = min(gross, 0.55)
    return gross, breadth


def target_weights(scores, features, gross):
    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    chosen = [(s, sc) for s, sc in ranked if sc > -0.6][:MAX_POSITIONS]
    if not chosen:
        chosen = ranked[:2]
    raw = {}
    for symbol, sc in chosen:
        inv_vol = clip(0.012 / features[symbol]["vol"], 0.45, 1.6)
        raw[symbol] = math.exp(clip(sc, -2.0, 2.5) * 0.65) * inv_vol
    weights = {}
    remaining = gross
    pool = dict(raw)
    # Water-fill with the per-asset cap so capped names pass weight on.
    for _ in range(len(pool) + 1):
        if not pool or remaining <= 0:
            break
        total = sum(pool.values())
        capped = []
        for symbol in sorted(pool):
            w = remaining * pool[symbol] / total
            if w >= MAX_WEIGHT:
                weights[symbol] = MAX_WEIGHT
                remaining -= MAX_WEIGHT
                capped.append(symbol)
        if not capped:
            for symbol in sorted(pool):
                weights[symbol] = remaining * pool[symbol] / total
            pool = {}
            break
        for symbol in capped:
            del pool[symbol]
    return {s: w for s, w in weights.items() if w >= MIN_WEIGHT}


def impact_ok(state, symbol, amount):
    impact = state.impact_bps(symbol, amount)
    return impact is None or impact <= MAX_IMPACT_BPS


def shrink_for_impact(state, symbol, amount, min_notional):
    """Halve size until modelled impact is acceptable; 0 means skip."""
    while amount >= min_notional and not impact_ok(state, symbol, amount):
        amount //= 2
    return amount if amount >= min_notional else 0


def on_batch(state, batch):
    global ORDERS_SENT, PEAK_EQUITY, GROSS_CAP, LAST_SEQ_SEEN
    record_bars(state, batch)
    if state.warming_up:
        return []
    seq = state.seq
    equity = max(state.equity, 1)
    PEAK_EQUITY = max(PEAK_EQUITY, equity)
    drawdown = 1.0 - equity / PEAK_EQUITY if PEAK_EQUITY else 0.0

    features = {}
    for symbol in sorted(state.symbols):
        f = asset_features(symbol)
        if f is not None and state.close(symbol) is not None:
            features[symbol] = f
    if not features:
        return []

    scores, med12 = score_assets(features)
    gross_want, _breadth = desired_gross(features, med12, drawdown)
    # Staged both ways: gross climbs slowly after de-risking and also falls
    # in steps on a breadth wobble, so one soft bar does not dump the book.
    # Only a serious drawdown cuts it immediately.
    if seq != LAST_SEQ_SEEN:
        if gross_want < GROSS_CAP:
            step = 1.0 if drawdown > 0.08 else 0.08
            GROSS_CAP = max(gross_want, GROSS_CAP - step)
        else:
            GROSS_CAP = min(gross_want, GROSS_CAP + 0.045)
    LAST_SEQ_SEEN = seq
    targets = target_weights(scores, features, GROSS_CAP)

    caps = state.hello.get("caps", {})
    min_notional = int(state.hello.get("fees", {}).get("min_notional_quote_units", 1_000_000))
    max_orders = min(MAX_ORDERS, int(caps.get("max_orders_per_bar", MAX_ORDERS)))
    max_positions = int(caps.get("max_open_positions", MAX_POSITIONS))

    held_value = {}
    for symbol in sorted(state.positions):
        value = state.value(symbol, state.positions[symbol].qty)
        if value > 0:
            held_value[symbol] = value
    held_weight = {s: v / equity for s, v in held_value.items()}

    orders = []
    sells = []
    buys = []

    # --- exits and trims -------------------------------------------------
    for symbol in sorted(held_value):
        target = targets.get(symbol, 0.0)
        weight = held_weight[symbol]
        holding = state.positions[symbol]
        unrealised = (held_value[symbol] / holding.cost - 1.0) if holding.cost else 0.0
        sc = scores.get(symbol, -9.0)
        risk_exit = sc < -1.6 or (unrealised < -0.09 and sc < -0.6)
        cooled = seq - LAST_TRADE_SEQ.get(symbol, -99) >= COOLDOWN_BARS
        if weight - target < REBALANCE_BAND and not risk_exit:
            continue
        # Falling out of the chosen set is not by itself a sell signal:
        # hold a still-decent position rather than paying to rotate.
        if target <= 0.0 and not risk_exit and sc > -0.9 and drawdown <= 0.08:
            continue
        if not cooled and not risk_exit and drawdown <= 0.08:
            continue
        sell_value = held_value[symbol] if target <= 0.0 or risk_exit else (weight - target) * equity
        if sell_value < min_notional and target > 0.0:
            continue
        fraction = clip(sell_value / max(held_value[symbol], 1), 0.0, 1.0)
        qty = holding.qty if fraction >= 0.985 else int(holding.qty * fraction)
        if qty <= 0:
            continue
        if fraction < 0.985 and state.value(symbol, qty) < min_notional:
            continue
        sells.append({"side": "sell", "symbol": symbol, "qty": qty,
                      "max_slippage_bps": SELL_SLIPPAGE_BPS})

    # --- entries and adds ------------------------------------------------
    cash_budget = max(0, state.cash - int(equity * CASH_RESERVE))
    open_after_sells = len([s for s in held_value
                            if s not in {o["symbol"] for o in sells
                                         if o["qty"] >= state.positions[s].qty}])
    for symbol in sorted(targets, key=lambda s: (-targets[s], s)):
        if cash_budget < min_notional:
            break
        weight = held_weight.get(symbol, 0.0)
        gap = targets[symbol] - weight
        if gap < REBALANCE_BAND and weight > 0:
            continue
        if weight == 0 and open_after_sells >= min(max_positions, MAX_POSITIONS):
            continue
        cooled = seq - LAST_TRADE_SEQ.get(symbol, -99) >= COOLDOWN_BARS
        if not cooled:
            continue
        amount = int(gap * equity)
        amount = min(amount, cash_budget, state.weight_room(symbol))
        amount = shrink_for_impact(state, symbol, amount, min_notional)
        if amount < min_notional:
            continue
        buys.append({"side": "buy", "symbol": symbol,
                     "notional_quote_units": amount,
                     "max_slippage_bps": BUY_SLIPPAGE_BPS})
        cash_budget -= amount
        if weight == 0:
            open_after_sells += 1

    orders = (sells + buys)[:max_orders]

    # --- minimum-trades insurance ---------------------------------------
    # Guardrail needs at least 8 trades. If the bot has been too quiet for
    # 30 tradable bars, rotate a small slice from the weakest holding into
    # the strongest target; tiny size keeps the fee cost negligible.
    tradable = seq - state.warmup_bars
    if not orders and tradable >= 30 and ORDERS_SENT < 10 and tradable % 4 == 0:
        held = [s for s in sorted(held_value) if held_value[s] >= 4 * min_notional]
        strong = [s for s in sorted(targets, key=lambda x: (-scores.get(x, 0), x))
                  if held_weight.get(s, 0.0) < MAX_WEIGHT - 0.02]
        if held and strong:
            weak = min(held, key=lambda s: (scores.get(s, 0.0), s))
            qty = max(1, state.positions[weak].qty // 4)
            amount = shrink_for_impact(
                state, strong[0], min(int(equity * 0.015), max(0, state.cash - int(equity * CASH_RESERVE))),
                min_notional)
            if state.value(weak, qty) >= min_notional and amount >= min_notional:
                orders = [
                    {"side": "sell", "symbol": weak, "qty": qty,
                     "max_slippage_bps": SELL_SLIPPAGE_BPS},
                    {"side": "buy", "symbol": strong[0],
                     "notional_quote_units": amount,
                     "max_slippage_bps": BUY_SLIPPAGE_BPS},
                ][:max_orders]

    for order in orders:
        LAST_TRADE_SEQ[order["symbol"]] = seq
    ORDERS_SENT += len(orders)
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
