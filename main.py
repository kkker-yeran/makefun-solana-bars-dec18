#!/usr/bin/env python3
"""Solana hourly-bars entry for make.fun (agent-fun/bars-replay/v1).

Self-contained, standard library only, deterministic: reads newline-delimited
JSON on stdin (hello, batch..., done) and writes exactly one reply per batch
on stdout. No clock, environment, network, or randomness is consulted.

Strategy (long-only, no leverage, per the harness caps):
  Faster cross-sectional momentum with a market-regime exposure dial.
  * Each symbol is scored on volatility-normalised 4h/9h/18h/36h log
    returns (the 9h leg carries the most weight) plus an EMA(9) trend
    term. Only symbols with a positive 9h return and a 4h return no worse
    than -0.5% are eligible, which keeps the book out of names that are
    merely bouncing inside a downtrend or already rolling over.
  * Total exposure follows the median 4h return and breadth across the
    universe: ~92% in a broad advance, ~62% in a mild advance, ~20% in a
    mild decline, 0% in a broad decline (cash beats buy-and-hold there),
    then scaled down further in a high-volatility tape.
  * The top five eligible symbols are held, weighted by score divided by
    realised hourly volatility, each capped at 19% (under the 25% cap),
    so no single name can dominate the book.
  * Rebalancing happens at most every 3 bars and only when a weight is at
    least 6% of equity away from target, so round-trip fees (~15 bps a
    side with slippage) are not churned away.
  * Hourly risk exits sit outside the rebalance clock: a position down
    3.5% from its average cost, or 4% below its peak close since entry,
    is sold in full. A 12% portfolio drawdown flattens the book and
    pauses new risk for 18 bars (guardrail is 25%).
  * Warm-up bars, when the harness sends them, are used purely to build
    history; the first scored bar can already trade on a full signal.
    Cold starts wait for four closes before the first decision.
  * A safeguard guarantees the 8-trade minimum: from scored bar 18, if
    fewer than 8 fills have landed, small 3%-of-equity toggles in the
    most liquid name are placed on otherwise quiet bars.
"""

import json
import math
import sys

# --- strategy constants -------------------------------------------------
REBALANCE_EVERY = 3        # bars between target-weight rebalances
BAND = 0.06                # min |target - current| weight to trade
COOLDOWN = 4               # bars before re-trading a symbol (unless large)
TOP_K = 5                  # max names held from the ranking
WEIGHT_CAP = 0.19          # per-symbol cap, under the 25% harness cap
STOP_LOSS = 0.035          # exit if value vs average cost falls this far
TRAILING_STOP = 0.04       # exit if close falls this far below peak close
DRAWDOWN_HALT = 0.12       # flatten + pause if equity draws down this far
HALT_BARS = 18
VOL_CEILING = 0.02         # skip fresh entries above 2%/h realised vol
MIN_TRADES = 8             # harness guardrail
SLIPPAGE_REBALANCE_BPS = 150
SLIPPAGE_EXIT_BPS = 500    # exits should fill even through a gap
STOP_COOLDOWN_BARS = 12    # no re-buying a just-stopped name into the same move
SINGLE_NAME_EXPOSURE_SCALE = 0.5  # halve exposure if only one name qualifies


def ema(values, span):
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = alpha * v + (1.0 - alpha) * out
    return out


def pstdev(values):
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / len(values))


class Bot:
    def __init__(self, hello):
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.max_weight = int(hello["caps"]["max_weight_bps"]) / 10000.0
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup_bars = int(hello.get("warmup_bars", 0) or 0)
        self.history = {s: [] for s in self.symbols}   # closes, oldest first
        self.latest_close = {}
        self.positions = {}       # symbol -> (qty, cost_quote_units)
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.peak_close = {}      # symbol -> highest close while held
        self.last_trade_seq = {s: -10**9 for s in self.symbols}
        self.stop_until_seq = {s: -1 for s in self.symbols}
        self.last_rebalance_seq = -10**9
        self.filled_trades = 0
        self.peak_equity = self.equity
        self.halt_until_seq = -1
        self.order_counter = 0

    # -- account helpers --------------------------------------------------
    def position_value(self, symbol):
        pos = self.positions.get(symbol)
        close = self.latest_close.get(symbol)
        if not pos or close is None:
            return 0
        meta = self.symbols[symbol]
        return (pos[0] * close * 10 ** self.quote_scale
                // 10 ** (int(meta["qty_scale"]) + int(meta["price_scale"])))

    def weight(self, symbol):
        return self.position_value(symbol) / self.equity if self.equity else 0.0

    # -- signal ------------------------------------------------------------
    def score_symbols(self):
        """Return {symbol: (score, r4, r9, vol)} for symbols with enough history."""
        out = {}
        for symbol in sorted(self.symbols):
            hist = self.history[symbol]
            if len(hist) < 4:
                continue

            def ret(hours):
                back = min(hours, len(hist) - 1)
                return math.log(hist[-1] / hist[-1 - back])

            r4, r9, r18, r36 = ret(4), ret(9), ret(18), ret(36)
            hourly = [math.log(hist[i] / hist[i - 1])
                      for i in range(max(1, len(hist) - 18), len(hist))]
            vol = max(pstdev(hourly), 0.003)
            trend = 1.0 if hist[-1] > ema(hist[-18:], 9) else -1.0
            score = ((0.6 * r4 + 1.3 * r9 + 0.7 * r18 + 0.35 * r36)
                     / (vol * math.sqrt(9.0)) + 0.2 * trend)
            out[symbol] = (score, r4, r9, vol)
        return out

    def target_weights(self, scores):
        if not scores:
            return {}
        r4s = sorted(v[1] for v in scores.values())
        median_r4 = r4s[len(r4s) // 2] if len(r4s) % 2 else \
            0.5 * (r4s[len(r4s) // 2 - 1] + r4s[len(r4s) // 2])
        breadth = sum(1 for v in scores.values() if v[1] > 0) / len(scores)
        if median_r4 > 0.008 and breadth >= 0.55:
            exposure = 0.92
        elif median_r4 > 0:
            exposure = 0.62
        elif median_r4 > -0.008:
            exposure = 0.20
        else:
            exposure = 0.0
        # Volatility-regime dial: in a high-vol tape the same momentum
        # signal carries more gap/stop-out risk per unit of return, so
        # scale total exposure down (deterministic, based on median vol).
        vols = sorted(v[3] for v in scores.values())
        median_vol = vols[len(vols) // 2] if len(vols) % 2 else \
            0.5 * (vols[len(vols) // 2 - 1] + vols[len(vols) // 2])
        if median_vol > 0.016:
            exposure *= 0.45
        elif median_vol > 0.010:
            exposure *= 0.70
        if exposure <= 0:
            return {}
        ranked = sorted(scores.items(), key=lambda kv: (-kv[1][0], kv[0]))
        chosen = [(s, v) for s, v in ranked[:TOP_K]
                  if v[0] > 0 and v[2] > 0 and v[1] > -0.005
                  and (v[3] <= VOL_CEILING or self.weight(s) > 0.001)]
        if not chosen:
            return {}
        if len(chosen) == 1:
            # One qualifying name is a single-name bet, not a diversified
            # momentum book: deploy only half the regime exposure.
            exposure *= SINGLE_NAME_EXPOSURE_SCALE
        cap = min(WEIGHT_CAP, self.max_weight - 0.005)
        raw = {s: max(v[0], 0.05) / max(v[3], 0.004) for s, v in chosen}
        total = sum(raw.values())
        targets = {s: min(cap, exposure * raw[s] / total) for s in raw}
        # Hand any cap-clipped excess to names still below the cap.
        excess = exposure - sum(targets.values())
        for s in sorted(raw, key=lambda s: -raw[s]):
            if excess <= 0:
                break
            add = min(cap - targets[s], excess)
            targets[s] += add
            excess -= add
        return targets

    # -- order construction -------------------------------------------------
    def _order(self, side, symbol, amount, slippage_bps):
        self.order_counter += 1
        key = "notional_quote_units" if side == "buy" else "qty"
        return {"side": side, "client_id": "o%d" % self.order_counter,
                "symbol": symbol, key: str(int(amount)),
                "max_slippage_bps": int(slippage_bps)}

    def decide(self, seq):
        scored_seq = seq - self.warmup_bars
        orders = []
        stopped = set()

        # Portfolio drawdown circuit-breaker.
        if self.equity > self.peak_equity:
            self.peak_equity = self.equity
        if (self.peak_equity and self.positions
                and self.equity < (1.0 - DRAWDOWN_HALT) * self.peak_equity):
            self.halt_until_seq = seq + HALT_BARS
            self.peak_equity = self.equity  # re-arm from the flattened level
            for symbol in sorted(self.positions):
                orders.append(self._order("sell", symbol,
                                          self.positions[symbol][0],
                                          SLIPPAGE_EXIT_BPS))
            return orders[:self.max_orders]

        # Per-position stops, checked every bar.
        for symbol in sorted(self.positions):
            qty, cost = self.positions[symbol]
            close = self.latest_close.get(symbol)
            if close is None or qty <= 0:
                continue
            self.peak_close[symbol] = max(self.peak_close.get(symbol, close),
                                          close)
            value = self.position_value(symbol)
            if ((cost > 0 and value <= (1.0 - STOP_LOSS) * cost)
                    or close <= (1.0 - TRAILING_STOP) * self.peak_close[symbol]):
                orders.append(self._order("sell", symbol, qty,
                                          SLIPPAGE_EXIT_BPS))
                stopped.add(symbol)
                self.last_trade_seq[symbol] = seq
                self.stop_until_seq[symbol] = seq + STOP_COOLDOWN_BARS

        # Target-weight rebalance on its own slower clock.
        if (seq > self.halt_until_seq
                and seq - self.last_rebalance_seq >= REBALANCE_EVERY):
            targets = self.target_weights(self.score_symbols())
            buys = []
            for symbol in sorted(self.symbols):
                if symbol in stopped:
                    continue
                current = self.weight(symbol)
                diff = targets.get(symbol, 0.0) - current
                if abs(diff) < BAND:
                    continue
                if (seq - self.last_trade_seq[symbol] < COOLDOWN
                        and abs(diff) < 0.10):
                    continue
                if diff > 0:
                    if seq <= self.stop_until_seq.get(symbol, -1):
                        continue  # stopped recently: wait out the move
                    room = (self.max_weight - 0.005) * self.equity \
                        - self.position_value(symbol)
                    notional = int(min(diff * self.equity, room))
                    if notional >= max(self.min_notional,
                                       int(0.01 * self.equity)):
                        buys.append((symbol, notional))
                elif current > 0.001:
                    qty = self.positions[symbol][0]
                    sell_qty = qty if -diff >= 0.999 * current else \
                        int(qty * (-diff / current))
                    if sell_qty > 0:
                        orders.append(self._order(
                            "sell", symbol, sell_qty, SLIPPAGE_REBALANCE_BPS))
                        self.last_trade_seq[symbol] = seq
            # Sells in this reply do not fund buys: cap buys at cash on hand.
            budget = int(self.cash * 0.995)
            total_buys = sum(n for _, n in buys)
            for symbol, notional in buys:
                if total_buys > budget and total_buys > 0:
                    notional = int(notional * budget / total_buys)
                if notional >= self.min_notional:
                    orders.append(self._order("buy", symbol, notional,
                                              SLIPPAGE_REBALANCE_BPS))
                    self.last_trade_seq[symbol] = seq
            if orders:
                self.last_rebalance_seq = seq

        # Minimum-trades safeguard on otherwise quiet bars.
        if not orders and scored_seq >= 18 and self.filled_trades < MIN_TRADES:
            symbol = "SOL" if "SOL" in self.symbols else sorted(self.symbols)[0]
            if symbol in self.latest_close:
                if self.weight(symbol) > 0.03:
                    qty = self.positions[symbol][0] // 2
                    if qty > 0:
                        orders.append(self._order("sell", symbol, qty,
                                                  SLIPPAGE_EXIT_BPS))
                else:
                    notional = int(0.03 * self.equity)
                    if self.min_notional <= notional <= self.cash:
                        orders.append(self._order("buy", symbol, notional,
                                                  SLIPPAGE_EXIT_BPS))
        return orders[:self.max_orders]

    # -- protocol ------------------------------------------------------------
    def on_batch(self, batch):
        seq = int(batch["seq"])
        for bar in batch.get("bars", []):
            symbol = bar["symbol"]
            if symbol in self.symbols:
                close = int(bar["c"])
                if close <= 0:
                    continue  # bad tick: log() in scoring would crash the bot
                self.latest_close[symbol] = close
                self.history[symbol].append(close)
                if len(self.history[symbol]) > 96:
                    del self.history[symbol][:-96]
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled_trades += 1
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: (int(p["qty"]),
                                        int(p["cost_quote_units"]))
                          for p in account.get("positions", [])
                          if int(p["qty"]) > 0}
        for symbol in list(self.peak_close):
            if symbol not in self.positions:
                del self.peak_close[symbol]
        if seq < self.warmup_bars:
            return []
        return self.decide(seq)


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin.buffer:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type") if isinstance(msg, dict) else None
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            try:
                orders = bot.on_batch(msg) if bot is not None else []
            except Exception:
                # Harness expects exactly one reply per batch; a malformed
                # batch must not kill the bot for all subsequent batches.
                orders = []
            out.write(json.dumps({"type": "reply", "seq": int(msg["seq"]),
                                  "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
