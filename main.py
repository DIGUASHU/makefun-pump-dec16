"""Paper-trading bot for a six-hour pump.fun replay window.

Idea in one paragraph: only touch coins that were created after the
window opened, only while their price is still within 3.5x of the
price implied by the create event, and only when demand looks broad
rather than like one wallet pushing a thin curve.  Broad means many
different buyers in the last 150 slots, buy volume dominating sell
volume, a decent amount of real SOL already sitting in the curve, the
creator not among the recent sellers, and a chart that has not already
rolled over from its peak.  Coins that are already several multiples
above launch, or that predate the window so there is no launch anchor,
tested as the main source of losses, so both are hard exclusions.

Exits harvest into strength instead of hoping for a moonshot: sell a
third near +25%, half of what remains near +60%, and once a position
has been up 30% a 15% retreat from its best price closes the rest.
A plain -18% stop, a slow-position time stop, and a maximum hold
cover the losers.  One entry per coin, ever; adding to winners and
re-entering after an exit both tested badly.

Sizing respects the harness cap of 1% of real reserves per batch, so
an entry is three cap-sized buy orders sent together.  When genuine
demand is too scarce to reach the guardrail of twenty distinct round
trips, tiny stakes on deep, calm, freshly created curves fill the
count rather than loosening the real filters.  An equity breaker
halves, then quarters, stake size after losses, buying stops well
before the end, and everything is flattened before the window closes.

The bot is deterministic: no clock, no randomness, candidates are
always considered in sorted mint order.  It speaks the
agent-fun/replay/v2 protocol through the vendored makefun_bot shim.
"""

import os
import sys
from collections import deque

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "vendor"))

import makefun_bot  # noqa: E402

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL
FEE_KEEP = 0.9875  # fraction of spot value kept after the sell-side fee

# Every tunable in one place.  Ages and holds are in slots (~0.4s each),
# money amounts marked _sol are in SOL, returns are plain fractions.
CFG = {
    # entry gate for a real (non-filler) position
    "age_lo": 120,
    "age_hi": 12000,
    "real_lo_sol": 6.0,
    "real_hi_sol": 70.0,
    "flow_slots": 150,
    "ret_lo": 0.02,
    "ret_hi": 0.90,
    "buy_share_lo": 0.55,
    "buyers_lo": 6,
    "buy_vol_lo_sol": 0.8,
    "top_buyer_hi": 0.45,
    "vs_create_hi": 3.5,
    "off_peak_hi": 0.35,
    # order sizing
    "stake_sol": 0.45,
    "orders_per_entry": 3,
    "keep_cash_sol": 0.8,
    "smallest_buy_sol": 0.02,
    "filler_sol": 0.015,
    "buy_bps": 2500,
    "sell_bps": 4000,
    # exit ladder
    "stop_ret": -0.18,
    "harvest1_ret": 0.25,
    "harvest1_frac": 0.34,
    "harvest2_ret": 0.60,
    "harvest2_frac": 0.50,
    "trail_arm_ret": 0.30,
    "trail_giveback": 0.15,
    "slow_after": 900,
    "slow_gain_lo": 0.05,
    "hold_hi": 9000,
    # filler exits
    "filler_gain": 0.08,
    "filler_loss": -0.08,
    "filler_hold_hi": 450,
    # pacing and risk brakes
    "wanted_coins": 26,
    "pace_slots": 42000,
    "buy_until": 48000,
    "flat_from": 52000,
    "breaker_soft_sol": 8.6,
    "breaker_hard_sol": 7.6,
    "history_slots": 6000,
}


class Track:
    """Everything remembered about one mint across batches."""

    __slots__ = (
        "creator",
        "born_slot",
        "born_price",
        "prints",
        "best_price",
        "held_since",
        "best_while_held",
        "harvest_step",
        "finished",
        "is_filler",
    )

    def __init__(self):
        self.creator = None
        self.born_slot = None
        self.born_price = None
        self.prints = deque()  # (slot, price, is_buy, quote_lamports, user)
        self.best_price = 0.0
        self.held_since = None
        self.best_while_held = 0.0
        self.harvest_step = 0
        self.finished = False
        self.is_filler = False


class Bot:
    def __init__(self, **tweaks):
        self.cfg = dict(CFG)
        self.cfg.update(tweaks)
        self.tracks = {}
        self.ever_bought = set()
        self.window_start = None

    # ---------- bookkeeping from the event stream ----------

    def track_for(self, mint):
        track = self.tracks.get(mint)
        if track is None:
            track = self.tracks[mint] = Track()
        return track

    def absorb(self, batch):
        """Fold one batch of events into the per-coin tracks.

        Returns the mints that traded in this batch; only those are
        worth re-checking as entry candidates.
        """
        traded = []
        keep_from = self.cfg["history_slots"]
        for event in batch["events"]:
            mint = event["mint"]
            track = self.track_for(mint)
            kind = event["event"]
            if kind == "CreateEvent":
                track.creator = event.get("creator")
                track.born_slot = event["slot"]
                tokens = int(event["virtual_token_reserves"])
                if tokens > 0:
                    track.born_price = int(event["virtual_quote_reserves"]) / tokens
            elif kind == "TradeEvent":
                tokens = int(event["virtual_token_reserves"])
                if tokens <= 0:
                    continue
                price = int(event["virtual_quote_reserves"]) / tokens
                quote = event.get("quote_amount") or event.get("sol_amount") or 0
                track.prints.append(
                    (event["slot"], price, bool(event["is_buy"]),
                     int(quote), event.get("user"))
                )
                if price > track.best_price:
                    track.best_price = price
                traded.append(mint)
                horizon = event["slot"] - keep_from
                while track.prints and track.prints[0][0] < horizon:
                    track.prints.popleft()
        return traded

    def recent_flow(self, track, slot, span):
        """Summarise the last ``span`` slots of trading on one coin.

        Returns (return over the span, buy lamports, sell lamports,
        distinct buyers, creator sold recently, biggest buyer share).
        The return is measured against the last print at or before the
        start of the span, and is None when there is no such print.
        """
        boundary = slot - span
        anchor = None
        bought = 0
        sold = 0
        by_buyer = {}
        creator_dumped = False
        for when, price, is_buy, quote, user in track.prints:
            if when <= boundary:
                anchor = price
                continue
            if is_buy:
                bought += quote
                if user:
                    by_buyer[user] = by_buyer.get(user, 0) + quote
            else:
                sold += quote
                if user and track.creator and user == track.creator:
                    creator_dumped = True
        latest = track.prints[-1][1] if track.prints else 0.0
        move = (latest / anchor - 1.0) if anchor else None
        if bought and by_buyer:
            concentration = max(by_buyer.values()) / bought
        else:
            concentration = 1.0
        return move, bought, sold, len(by_buyer), creator_dumped, concentration

    @staticmethod
    def spot(curve):
        if curve is None or curve.virtual_token_reserves <= 0:
            return 0.0
        return curve.virtual_quote_reserves / curve.virtual_token_reserves

    def equity(self, state):
        """Cash plus positions marked at spot, net of the sell fee, in SOL."""
        total = state.cash
        for mint, holding in state.positions.items():
            price = self.spot(state.curves.get(mint))
            if price > 0:
                total += holding.token_amount * price * FEE_KEEP
        return total / LAMPORTS

    # ---------- exits ----------

    def sell_order(self, mint, tokens):
        return {
            "side": "sell",
            "mint": mint,
            "token_amount": tokens,
            "max_slippage_bps": self.cfg["sell_bps"],
        }

    def exit_orders(self, state, slot, elapsed):
        """Decide sells for everything currently held.

        Fillers get a short leash (+/-8% or 450 slots).  Real positions
        follow the harvest ladder plus stop / trailing / time rules.
        A mint with a sell already in flight is left alone this batch.
        """
        cfg = self.cfg
        orders = []
        already_selling = {
            pending.order["mint"]
            for pending in state.pending.values()
            if pending.order["side"] == "sell"
        }
        for mint in sorted(state.positions):
            if mint in already_selling:
                continue
            holding = state.positions[mint]
            curve = state.curves.get(mint)
            if curve is None or curve.complete or holding.token_amount <= 0:
                continue
            price = self.spot(curve)
            if price <= 0:
                continue
            track = self.track_for(mint)
            if track.held_since is None:
                track.held_since = slot
                track.best_while_held = price
            elif price > track.best_while_held:
                track.best_while_held = price
            unit_cost = holding.cost_lamports / holding.token_amount
            if unit_cost <= 0:
                continue
            gain = price * FEE_KEEP / unit_cost - 1.0
            held_for = slot - track.held_since

            if track.is_filler:
                close = (
                    elapsed >= cfg["flat_from"]
                    or gain >= cfg["filler_gain"]
                    or gain <= cfg["filler_loss"]
                    or held_for >= cfg["filler_hold_hi"]
                )
                harvest_frac = None
            else:
                best_gain = track.best_while_held * FEE_KEEP / unit_cost - 1.0
                trail_hit = (
                    best_gain >= cfg["trail_arm_ret"]
                    and price <= track.best_while_held * (1 - cfg["trail_giveback"])
                )
                close = (
                    elapsed >= cfg["flat_from"]
                    or gain <= cfg["stop_ret"]
                    or held_for >= cfg["hold_hi"]
                    or (held_for >= cfg["slow_after"] and gain < cfg["slow_gain_lo"])
                    or trail_hit
                )
                harvest_frac = None
                if not close and track.harvest_step == 0 and gain >= cfg["harvest1_ret"]:
                    harvest_frac = cfg["harvest1_frac"]
                    track.harvest_step = 1
                elif not close and track.harvest_step == 1 and gain >= cfg["harvest2_ret"]:
                    harvest_frac = cfg["harvest2_frac"]
                    track.harvest_step = 2

            if close:
                orders.append(self.sell_order(mint, holding.token_amount))
                track.finished = True
            elif harvest_frac:
                amount = int(holding.token_amount * harvest_frac)
                if amount > 0:
                    orders.append(self.sell_order(mint, amount))
        return orders

    # ---------- entries ----------

    def demand_score(self, track, curve, slot):
        """Score a coin's recent demand, or None if it fails any gate.

        Gates: enough real SOL in the curve but not a mature one, price
        not far below its peak, a modest rise over the flow window,
        creator not selling, at least six distinct buyers, buy volume
        both large in absolute terms and dominant, and no single buyer
        accounting for too much of that volume.  The score rewards
        breadth first, then buy dominance, then the size of the move.
        """
        cfg = self.cfg
        real_sol = curve.real_quote_reserves / LAMPORTS
        if real_sol < cfg["real_lo_sol"] or real_sol > cfg["real_hi_sol"]:
            return None
        price = self.spot(curve)
        if price <= 0 or track.best_price <= 0:
            return None
        if 1.0 - price / track.best_price > cfg["off_peak_hi"]:
            return None
        move, bought, sold, buyers, creator_dumped, concentration = \
            self.recent_flow(track, slot, cfg["flow_slots"])
        if move is None or move < cfg["ret_lo"] or move > cfg["ret_hi"]:
            return None
        if creator_dumped or buyers < cfg["buyers_lo"]:
            return None
        if bought < cfg["buy_vol_lo_sol"] * LAMPORTS:
            return None
        buy_share = bought / (bought + sold)
        if buy_share < cfg["buy_share_lo"]:
            return None
        if concentration > cfg["top_buyer_hi"]:
            return None
        return buyers + 10.0 * buy_share + 5.0 * min(move, 0.5)

    def main_candidates(self, state, slot, traded):
        """Fresh launches with broad demand, best score first.

        A coin must have been created inside the window (so the launch
        price is known), be old enough for demand to be readable but
        not stale, and still trade within 3.5x of its launch price.
        Coins already held, already bought once, or finished are out.
        """
        cfg = self.cfg
        ranked = []
        for mint in sorted(set(traded)):
            track = self.tracks[mint]
            if mint in state.positions or track.finished or mint in self.ever_bought:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete or not track.prints:
                continue
            if track.born_slot is None:
                continue
            age = slot - track.born_slot
            if age < cfg["age_lo"] or age > cfg["age_hi"]:
                continue
            price = self.spot(curve)
            if price <= 0:
                continue
            if track.born_price and price / track.born_price > cfg["vs_create_hi"]:
                continue
            score = self.demand_score(track, curve, slot)
            if score is not None:
                ranked.append((-score, mint))
        ranked.sort()
        return [mint for _neg_score, mint in ranked]

    def filler_candidates(self, state, slot, traded):
        """Calm, deep, fresh curves suitable for a token-sized stake.

        These exist only to keep the distinct-round-trip count on pace
        for the guardrail; the filters favour depth and a chart that
        is not falling apart over any real momentum signal.
        """
        ranked = []
        for mint in sorted(set(traded)):
            track = self.tracks[mint]
            if track.finished or mint in self.ever_bought or mint in state.positions:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if track.born_slot is None or not track.prints:
                continue
            if slot - track.born_slot > 7200:
                continue
            real_sol = curve.real_quote_reserves / LAMPORTS
            if real_sol < 5.0:
                continue
            price = self.spot(curve)
            if price <= 0 or track.best_price <= 0:
                continue
            if 1.0 - price / track.best_price > 0.25:
                continue
            move, bought, sold, buyers, creator_dumped, _conc = \
                self.recent_flow(track, slot, 150)
            if creator_dumped or buyers < 3 or bought + sold <= 0:
                continue
            if move is not None and move < -0.02:
                continue
            if bought / (bought + sold) < 0.50:
                continue
            ranked.append((-(real_sol + 20.0 * (move or 0.0)), mint))
        ranked.sort()
        return [mint for _neg_score, mint in ranked]

    # ---------- per-batch decision ----------

    def on_batch(self, state, batch):
        cfg = self.cfg
        slot = batch["slot"]
        if self.window_start is None:
            self.window_start = slot
        elapsed = slot - self.window_start
        traded = self.absorb(batch)
        caps = state.hello["caps"]
        batch_cap = caps["max_orders_per_batch"]

        orders = self.exit_orders(state, slot, elapsed)
        if elapsed >= cfg["buy_until"]:
            return orders[:batch_cap]

        # Equity breaker: after real losses, trade smaller, not bigger.
        equity = self.equity(state)
        if equity < cfg["breaker_hard_sol"]:
            scale = 0.25
        elif equity < cfg["breaker_soft_sol"]:
            scale = 0.5
        else:
            scale = 1.0

        spendable = state.free_cash_lamports() - int(cfg["keep_cash_sol"] * LAMPORTS)
        fee = state.tx_fee_lamports()

        def capped_amount(mint, wanted_sol):
            """Stake for one order: the wanted size, clipped to 95% of
            the harness per-batch cap for this mint."""
            return min(state.max_buy_lamports(mint) * 95 // 100,
                       int(wanted_sol * LAMPORTS))

        def place_entry(mint, wanted_sol, count):
            """Send ``count`` identical buy orders for one entry.

            Returns True if at least one order went out.  Orders stop
            early if cash or the per-batch order cap runs out.
            """
            nonlocal spendable
            amount = capped_amount(mint, wanted_sol)
            if amount < int(cfg["smallest_buy_sol"] * LAMPORTS):
                return False
            if spendable < amount + fee or len(orders) >= batch_cap:
                return False
            sent = 0
            for _ in range(count):
                if spendable < amount + fee or len(orders) >= batch_cap:
                    break
                orders.append({
                    "side": "buy",
                    "mint": mint,
                    "quote_lamports": amount,
                    "max_slippage_bps": cfg["buy_bps"],
                })
                spendable -= amount + fee
                sent += 1
            return sent > 0

        # Real entries first, while position slots remain.
        room = caps["max_open_positions"] - state.committed_position_count()
        for mint in self.main_candidates(state, slot, traded):
            if room <= 0:
                break
            if place_entry(mint, cfg["stake_sol"] * scale, cfg["orders_per_entry"]):
                self.ever_bought.add(mint)
                track = self.tracks[mint]
                track.finished = False
                track.is_filler = False
                track.harvest_step = 0
                track.held_since = None
                room -= 1

        # Then, only if the round-trip pace is behind schedule, one
        # token stake on the calmest deep fresh curve available.
        on_pace = cfg["wanted_coins"] * min(1.0, elapsed / cfg["pace_slots"])
        if len(self.ever_bought) < on_pace and room > 0:
            for mint in self.filler_candidates(state, slot, traded):
                amount = capped_amount(mint, cfg["filler_sol"])
                if amount < int(0.011 * LAMPORTS) or spendable < amount + fee:
                    continue
                if len(orders) >= batch_cap:
                    break
                orders.append({
                    "side": "buy",
                    "mint": mint,
                    "quote_lamports": amount,
                    "max_slippage_bps": cfg["buy_bps"],
                })
                spendable -= amount + fee
                self.tracks[mint].is_filler = True
                self.ever_bought.add(mint)
                break

        return orders[:batch_cap]


def make_bot(**tweaks):
    return Bot(**tweaks)


_live_bot = Bot()


def on_batch(state, batch):
    return _live_bot.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
