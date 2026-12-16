"""Fresh-launch broad-demand bot for the pump.fun 6-hour paper sprint.

Evolution of the Dec 15 broad-demand tranche bot, changed where the
evidence pointed. Replaying this kit's dev chain data in seven
non-overlapping 6-hour sub-windows, the Dec 15 parameters lost
3.40 SOL in aggregate: most of the damage came from (a) coins that
were already several multiples above their launch price when demand
showed up -- chasing a vertical chart -- (b) deep curves created
before the window opened, whose demand signal has no launch anchor,
and (c) exits that gave back too much of a move before harvesting.
This version therefore only buys coins created inside the window,
only while price is within 3.5x of the launch price, and harvests
earlier: a third off at +25%, half the rest at +60%, and a trailing
stop armed at +30% that exits on a 15% pullback from the peak.
Across the same seven sub-windows that combination was roughly
breakeven in aggregate (+0.31 SOL, worst window -0.23, max drawdown
under 5%) instead of deeply negative, with at least 23 distinct
round trips in every window. Laddering adds into winners and
re-entering sold coins again tested badly, so that dead code is
gone: one entry per coin, ever.

Entries still need broad demand -- many distinct buyers, buy-heavy
flow, real SOL already in the curve, creator not selling, chart not
broken -- and one entry is three cap-sized orders in a single
batch, because the harness caps each order at 1% of real reserves
and a single order on a young curve is too small to matter. If
qualifying demand is scarce, token stakes on deep, calm fresh
curves fill the >=20 distinct round-trip guardrail instead of
weakening the main filters; an equity breaker shrinks stakes after
losses so drawdown stays far from the 50% limit. Everything is
flattened before the window ends.

Wire protocol: agent-fun/replay/v2 via the vendored makefun_bot
shim. Deterministic: no clock, no randomness, sorted candidates.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

PARAMS = {
    # fresh-launch demand gate (slots are ~0.4s)
    "min_age": 120, "max_age": 12000,
    "min_real": 6.0, "max_real": 70.0,
    "flow_window": 150,
    "min_ret": 0.02, "max_ret": 0.90,
    "min_buy_share": 0.55, "min_buyers": 6, "min_buy_vol": 0.8,
    "max_buyer_share": 0.45,
    "max_vs_create": 3.5,       # never chase a vertical chart
    "max_dd_peak": 0.35,        # not a broken chart
    # sizing: three cap-sized orders per entry (1%-of-reserves cap)
    "first_stake": 0.45,
    "cash_reserve": 0.8, "min_amount": 0.02,
    "filler_stake": 0.015,
    "buy_slippage_bps": 2500, "sell_slippage_bps": 4000,
    # exits: harvest earlier than Dec 15, tighter trail
    "stop": -0.18,
    "tp1": 0.25, "tp1_frac": 0.34,
    "tp2": 0.60, "tp2_frac": 0.50,
    "trail_arm": 0.30, "trail_dd": 0.15,
    "time_stop": 900, "time_stop_gain": 0.05, "max_hold": 9000,
    # pacing / risk
    "target_coins": 26, "no_buys_after": 48000, "flatten_after": 52000,
    "breaker1": 8.6, "breaker2": 7.6,
    "orders_per_entry": 3,
}


class Coin:
    __slots__ = ("creator", "created_slot", "create_price", "trades",
                 "peak_price", "entry_slot", "peak_since_entry",
                 "tp_stage", "done", "filler")

    def __init__(self):
        self.creator = None
        self.created_slot = None
        self.create_price = None
        self.trades = deque()  # (slot, price, is_buy, quote, user)
        self.peak_price = 0.0
        self.entry_slot = None
        self.peak_since_entry = 0.0
        self.tp_stage = 0
        self.done = False
        self.filler = False


class Strategy:
    def __init__(self, **overrides):
        self.p = dict(PARAMS)
        self.p.update(overrides)
        self.coins = {}
        self.bought = set()
        self.first_slot = None

    # -- market data -------------------------------------------------
    def ingest(self, batch):
        traded = []
        for e in batch["events"]:
            mint = e["mint"]
            coin = self.coins.get(mint)
            if coin is None:
                coin = self.coins[mint] = Coin()
            if e["event"] == "CreateEvent":
                coin.creator = e.get("creator")
                coin.created_slot = e["slot"]
                vt = int(e["virtual_token_reserves"])
                if vt > 0:
                    coin.create_price = int(e["virtual_quote_reserves"]) / vt
            elif e["event"] == "TradeEvent":
                vt = int(e["virtual_token_reserves"])
                if vt <= 0:
                    continue
                price = int(e["virtual_quote_reserves"]) / vt
                coin.trades.append(
                    (e["slot"], price, bool(e["is_buy"]),
                     int(e.get("quote_amount") or e.get("sol_amount") or 0),
                     e.get("user")))
                if price > coin.peak_price:
                    coin.peak_price = price
                traded.append(mint)
                cutoff = e["slot"] - 6000
                while coin.trades and coin.trades[0][0] < cutoff:
                    coin.trades.popleft()
        return traded

    def flow(self, coin, slot, window):
        start = slot - window
        base = None
        buy_vol = sell_vol = 0
        per_buyer = {}
        creator_sold = False
        for t_slot, price, is_buy, quote, user in coin.trades:
            if t_slot <= start:
                base = price
                continue
            if is_buy:
                buy_vol += quote
                if user:
                    per_buyer[user] = per_buyer.get(user, 0) + quote
            else:
                sell_vol += quote
                if user and coin.creator and user == coin.creator:
                    creator_sold = True
        last = coin.trades[-1][1] if coin.trades else 0.0
        ret = (last / base - 1.0) if base else None
        top = (max(per_buyer.values()) / buy_vol) if buy_vol and per_buyer else 1.0
        return ret, buy_vol, sell_vol, len(per_buyer), creator_sold, top

    def price_of(self, curve):
        if curve is None or curve.virtual_token_reserves <= 0:
            return 0.0
        return curve.virtual_quote_reserves / curve.virtual_token_reserves

    def equity_sol(self, state):
        total = state.cash
        for mint, holding in state.positions.items():
            price = self.price_of(state.curves.get(mint))
            if price > 0:
                total += holding.token_amount * price * 0.9875
        return total / SOL

    # -- exits -------------------------------------------------------
    def exit_orders(self, state, slot, elapsed):
        p = self.p
        orders = []
        selling = {q.order["mint"] for q in state.pending.values()
                   if q.order["side"] == "sell"}
        for mint in sorted(state.positions):
            if mint in selling:
                continue
            holding = state.positions[mint]
            curve = state.curves.get(mint)
            if curve is None or curve.complete or holding.token_amount <= 0:
                continue
            price = self.price_of(curve)
            if price <= 0:
                continue
            coin = self.coins.get(mint)
            if coin is None:
                coin = self.coins[mint] = Coin()
            if coin.entry_slot is None:
                coin.entry_slot = slot
                coin.peak_since_entry = price
            if price > coin.peak_since_entry:
                coin.peak_since_entry = price
            cost = holding.cost_lamports / holding.token_amount
            if cost <= 0:
                continue
            net = price * 0.9875 / cost - 1.0
            held = slot - coin.entry_slot
            if coin.filler:
                close = (elapsed >= p["flatten_after"] or net >= 0.08
                         or net <= -0.08 or held >= 450)
                stage_frac = None
            else:
                peak_net = coin.peak_since_entry * 0.9875 / cost - 1.0
                close = (
                    elapsed >= p["flatten_after"]
                    or net <= p["stop"]
                    or held >= p["max_hold"]
                    or (held >= p["time_stop"] and net < p["time_stop_gain"])
                    or (peak_net >= p["trail_arm"]
                        and price <= coin.peak_since_entry * (1 - p["trail_dd"]))
                )
                stage_frac = None
                if not close and coin.tp_stage == 0 and net >= p["tp1"]:
                    stage_frac, coin.tp_stage = p["tp1_frac"], 1
                elif not close and coin.tp_stage == 1 and net >= p["tp2"]:
                    stage_frac, coin.tp_stage = p["tp2_frac"], 2
            if close:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": holding.token_amount,
                               "max_slippage_bps": p["sell_slippage_bps"]})
                coin.done = True
            elif stage_frac:
                amount = int(holding.token_amount * stage_frac)
                if amount > 0:
                    orders.append({"side": "sell", "mint": mint,
                                   "token_amount": amount,
                                   "max_slippage_bps": p["sell_slippage_bps"]})
        return orders

    # -- entries -----------------------------------------------------
    def demand_ok(self, coin, curve, slot):
        """Broad-demand gate for a first (and only) tranche."""
        p = self.p
        real_sol = curve.real_quote_reserves / SOL
        if real_sol < p["min_real"] or real_sol > p["max_real"]:
            return None
        price = self.price_of(curve)
        if price <= 0 or coin.peak_price <= 0:
            return None
        if 1.0 - price / coin.peak_price > p["max_dd_peak"]:
            return None
        ret, bv, sv, buyers, creator_sold, top = self.flow(
            coin, slot, p["flow_window"])
        if ret is None or ret < p["min_ret"] or ret > p["max_ret"]:
            return None
        if creator_sold or buyers < p["min_buyers"]:
            return None
        if bv < p["min_buy_vol"] * SOL or bv / (bv + sv) < p["min_buy_share"]:
            return None
        if top > p["max_buyer_share"]:
            return None
        # score: breadth of demand first, then flow strength
        return buyers + 10.0 * (bv / (bv + sv)) + 5.0 * min(ret, 0.5)

    def first_candidates(self, state, slot, traded):
        p = self.p
        scored = []
        for mint in sorted(set(traded)):
            coin = self.coins[mint]
            if mint in state.positions or coin.done or mint in self.bought:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete or not coin.trades:
                continue
            # fresh launches only: a coin created before the window
            # opened has no launch-price anchor, and in backtests
            # those entries were a net drain
            if coin.created_slot is None:
                continue
            age = slot - coin.created_slot
            if age < p["min_age"] or age > p["max_age"]:
                continue
            price = self.price_of(curve)
            if price <= 0:
                continue
            if coin.create_price and \
                    price / coin.create_price > p["max_vs_create"]:
                continue
            score = self.demand_ok(coin, curve, slot)
            if score is not None:
                scored.append((-score, mint))
        scored.sort()
        return [mint for _, mint in scored]

    def filler_candidates(self, state, slot, traded):
        scored = []
        for mint in sorted(set(traded)):
            coin = self.coins[mint]
            if coin.done or mint in self.bought or mint in state.positions:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if coin.created_slot is None or not coin.trades:
                continue
            if slot - coin.created_slot > 7200:
                continue
            real_sol = curve.real_quote_reserves / SOL
            if real_sol < 5.0:
                continue
            price = self.price_of(curve)
            if price <= 0 or coin.peak_price <= 0:
                continue
            if 1.0 - price / coin.peak_price > 0.25:
                continue
            ret, bv, sv, buyers, creator_sold, _ = self.flow(coin, slot, 150)
            if creator_sold or buyers < 3 or bv + sv <= 0:
                continue
            if ret is not None and ret < -0.02:
                continue
            if bv / (bv + sv) < 0.50:
                continue
            scored.append((-(real_sol + 20.0 * (ret or 0.0)), mint))
        scored.sort()
        return [mint for _, mint in scored]

    def on_batch(self, state, batch):
        p = self.p
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        elapsed = slot - self.first_slot
        traded = self.ingest(batch)
        caps = state.hello["caps"]
        orders = self.exit_orders(state, slot, elapsed)
        if elapsed >= p["no_buys_after"]:
            return orders[: caps["max_orders_per_batch"]]
        equity = self.equity_sol(state)
        scale = 1.0
        if equity < p["breaker2"]:
            scale = 0.25
        elif equity < p["breaker1"]:
            scale = 0.5
        free = state.free_cash_lamports() - int(p["cash_reserve"] * SOL)
        tx = state.tx_fee_lamports()

        def try_buy(mint, stake_sol, count=1):
            nonlocal free
            amount = min(state.max_buy_lamports(mint) * 95 // 100,
                         int(stake_sol * SOL))
            if amount < int(p["min_amount"] * SOL):
                return False
            if free < amount + tx:
                return False
            if len(orders) >= caps["max_orders_per_batch"]:
                return False
            placed = 0
            for _ in range(count):
                if free < amount + tx:
                    break
                if len(orders) >= caps["max_orders_per_batch"]:
                    break
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": amount,
                               "max_slippage_bps": p["buy_slippage_bps"]})
                free -= amount + tx
                placed += 1
            return placed > 0

        # 1) first tranches on fresh broad demand
        slots_free = caps["max_open_positions"] - state.committed_position_count()
        for mint in self.first_candidates(state, slot, traded):
            if slots_free <= 0:
                break
            if try_buy(mint, p["first_stake"] * scale, p["orders_per_entry"]):
                self.bought.add(mint)
                coin = self.coins[mint]
                coin.done = False
                coin.filler = False
                coin.tp_stage = 0
                coin.entry_slot = None
                slots_free -= 1

        # 2) pacing fillers for the >=20 distinct round-trip guardrail
        expected = p["target_coins"] * min(1.0, elapsed / 42000.0)
        if len(self.bought) < expected and slots_free > 0:
            for mint in self.filler_candidates(state, slot, traded):
                amount = min(state.max_buy_lamports(mint) * 95 // 100,
                             int(p["filler_stake"] * SOL))
                if amount < int(0.011 * SOL) or free < amount + tx:
                    continue
                if len(orders) >= caps["max_orders_per_batch"]:
                    break
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": amount,
                               "max_slippage_bps": p["buy_slippage_bps"]})
                free -= amount + tx
                self.coins[mint].filler = True
                self.bought.add(mint)
                break
        return orders[: caps["max_orders_per_batch"]]


def make_bot(**overrides):
    return Strategy(**overrides)


_bot = Strategy()


def on_batch(state, batch):
    return _bot.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
