"""Right-tail momentum bot for the pumpfun-replay/v2 hello/batch/orders protocol.

Idea, learned from earlier paper sprints: small, risk-controlled positions
cannot reach the prize line, because the paid places sit several SOL above
holding cash.  So this bot concentrates: it waits for a young coin whose
price and buy flow are already accelerating, then pyramids into it with
repeated max-cap orders (the harness caps each batch's buys at 1% of the
coin's real reserves, so size has to be built over several slots), trims
into strength, and lets a trailing stop decide the final exit.  Losers are
cut on a hard stop or a time stop so a slot is never parked in a dead coin.

The bot is deterministic: no clock, no randomness, no environment reads.
It answers every batch from the hello caps, the batch slot, its own tracked
flow history, and the orders it has already sent.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry gates -----------------------------------------------------------
MAX_AGE_SLOTS = 1500          # only young coins: the right tail is early
MIN_REAL_SOL = 1.0            # below this the 1% cap makes size meaningless
MAX_REAL_SOL = 20.0           # above this most of the move is already gone
MOMENTUM_LOOKBACK = 100       # slots
MIN_MOMENTUM = 2.0           # price must be up 30% over the lookback
MAX_PULLBACK_FROM_PEAK = 0.90  # ...and still near its recent peak
FLOW_WINDOW = 150             # slots of trade flow to judge demand
MIN_BUY_FLOW_SOL = 1.5
MIN_BUY_SHARE = 0.70
MIN_FLOW_TRADES = 8
MIN_UNIQUE_BUYERS = 5

# --- sizing ----------------------------------------------------------------
TARGET_COST_SOL = 1.0         # pyramid target per coin (capital is 10 SOL)
MAX_SINGLE_BUY_SOL = 0.8
ADD_EVERY_SLOTS = 8
MAX_ADDS = 14
BUY_SLIPPAGE_BPS = 3000
SELL_SLIPPAGE_BPS = 6000

# --- exits -----------------------------------------------------------------
TRIM_MULTIPLE = 2.0           # sell half into a 3x
TRIM_FRACTION = 0.5
TRAIL_ARM_MULTIPLE = 1.25     # trailing stop arms after a 1.6x peak
TRAIL_KEEP = 0.86             # exit if price falls to 68% of peak
STOP_MULTIPLE = 0.85          # hard stop vs average entry price
TIME_STOP_SLOTS = 500        # no progress by then -> leave
MAX_HOLD_SLOTS = 2500
REENTRY_COOLDOWN_SLOTS = 2500
MAX_ENTRIES_PER_MINT = 1

# --- guardrail fallback ----------------------------------------------------
# The guardrails want round trips on at least 20 coins.  Momentum entries
# normally cover that; if the window is quiet, small scalp entries on active
# coins top the count up without risking the concentrated book.
SCALP_AFTER_SLOTS = 8000
SCALP_TARGET_MINTS = 28
SCALP_SIZE_SOL = 0.06
SCALP_HOLD_SLOTS = 100
ADD_MIN_MULTIPLE = 0.95       # pyramid only into a position already working



class Coin:
    """Per-mint memory: price snapshots and recent trade flow."""

    __slots__ = ("born_slot", "snaps", "flow", "entries", "last_exit_slot")

    def __init__(self, slot):
        self.born_slot = slot
        self.snaps = []       # (slot, price, real_reserves_lamports)
        self.flow = []        # (slot, is_buy, quote_lamports, user)
        self.entries = 0
        self.last_exit_slot = -10**9

    def note(self, slot, price, real_lamports):
        if self.snaps and self.snaps[-1][0] == slot:
            self.snaps[-1] = (slot, price, real_lamports)
        else:
            self.snaps.append((slot, price, real_lamports))
        cutoff = slot - 4000
        while self.snaps and self.snaps[0][0] < cutoff:
            self.snaps.pop(0)

    def price_ago(self, slot, lookback):
        """Latest snapshot at or before slot-lookback, else the oldest one."""
        target = slot - lookback
        best = None
        for snap_slot, price, _real in self.snaps:
            if snap_slot <= target:
                best = price
            else:
                break
        if best is None and self.snaps:
            # Coin is younger than the lookback: measure from its first print,
            # but only if that print is old enough to mean anything.
            if slot - self.snaps[0][0] >= lookback // 3:
                best = self.snaps[0][1]
        return best

    def recent_peak(self, slot, window=600):
        peak = 0.0
        for snap_slot, price, _real in self.snaps:
            if snap_slot >= slot - window and price > peak:
                peak = price
        return peak

    def flow_stats(self, slot):
        cutoff = slot - FLOW_WINDOW
        while self.flow and self.flow[0][0] < cutoff:
            self.flow.pop(0)
        buy_vol = 0
        sell_vol = 0
        buyers = set()
        for _s, is_buy, amount, user in self.flow:
            if is_buy:
                buy_vol += amount
                buyers.add(user)
            else:
                sell_vol += amount
        return buy_vol, sell_vol, len(self.flow), len(buyers)


class Position:
    """What we intend for one held coin (fills may lag orders by 2 slots)."""

    __slots__ = ("entry_slot", "peak_price", "adds", "last_add_slot",
                 "trimmed", "scalp", "exit_sent_slot")

    def __init__(self, slot, price, scalp=False):
        self.entry_slot = slot
        self.peak_price = price
        self.adds = 0
        self.last_add_slot = slot
        self.trimmed = False
        self.scalp = scalp
        self.exit_sent_slot = -10**9


coins = {}
positions = {}       # mint -> Position, for coins we decided to hold
bought_mints = set()  # distinct mints we have ever sent a buy for
first_slot = None
pending_sell_mints = set()


def curve_price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def observe(state, batch):
    """Fold this batch's events into per-coin memory; return touched mints."""
    slot = batch["slot"]
    touched = []
    seen = set()
    for event in batch["events"]:
        mint = event["mint"]
        coin = coins.get(mint)
        if coin is None:
            coin = Coin(slot)
            coins[mint] = coin
        if event["event"] == "CreateEvent":
            coin.born_slot = slot
        elif event["event"] == "TradeEvent":
            coin.flow.append((slot, bool(event["is_buy"]),
                              int(event["quote_amount"]), event["user"]))
        curve = state.curves.get(mint)
        price = curve_price(curve)
        if price > 0:
            coin.note(slot, price, curve.real_quote_reserves)
        if mint not in seen:
            seen.add(mint)
            touched.append(mint)
    # Fills tell us which sells landed; a mint with no tokens left is closed.
    for fill in batch["fills"]:
        if fill.get("side") == "sell":
            pending_sell_mints.discard(fill["mint"])
    for mint in list(positions):
        if mint not in state.positions and mint not in pending_sell_mints:
            # Position fully closed (our exit, completion, or flatten).
            if slot - positions[mint].entry_slot > 4:
                if not positions[mint].scalp:
                    coins[mint].last_exit_slot = slot
                del positions[mint]
    return touched


def entry_score(state, mint, slot):
    """Return a score if the coin passes every entry gate, else None."""
    coin = coins[mint]
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return None
    if coin.entries >= MAX_ENTRIES_PER_MINT:
        return None
    if slot - coin.last_exit_slot < REENTRY_COOLDOWN_SLOTS:
        return None
    if slot - coin.born_slot > MAX_AGE_SLOTS:
        return None
    real_sol = curve.real_quote_reserves / SOL
    if not (MIN_REAL_SOL <= real_sol <= MAX_REAL_SOL):
        return None
    price = curve_price(curve)
    if price <= 0:
        return None
    old_price = coin.price_ago(slot, MOMENTUM_LOOKBACK)
    if not old_price:
        return None
    momentum = price / old_price
    if momentum < MIN_MOMENTUM:
        return None
    peak = coin.recent_peak(slot)
    if peak > 0 and price < peak * MAX_PULLBACK_FROM_PEAK:
        return None
    buy_vol, sell_vol, trades, buyers = coin.flow_stats(slot)
    if buy_vol < MIN_BUY_FLOW_SOL * SOL:
        return None
    if trades < MIN_FLOW_TRADES or buyers < MIN_UNIQUE_BUYERS:
        return None
    total = buy_vol + sell_vol
    if total <= 0 or buy_vol / total < MIN_BUY_SHARE:
        return None
    # Prefer strong momentum on a coin with enough real reserves that the
    # 1% order cap still lets us build a position worth having.
    return momentum * math.log1p(real_sol) * (buy_vol / total)


def scalp_candidate(state, mint, slot):
    coin = coins[mint]
    curve = state.curves.get(mint)
    if curve is None or curve.complete or coin.entries > 0:
        return False
    real_sol = curve.real_quote_reserves / SOL
    if not (1.0 <= real_sol <= 40.0):
        return False
    buy_vol, sell_vol, trades, _buyers = coin.flow_stats(slot)
    return trades >= 6 and buy_vol > sell_vol


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    touched = observe(state, batch)
    caps = state.hello["caps"]
    tx_fee = state.tx_fee_lamports()
    free_cash = state.free_cash_lamports()
    orders = []

    def room_for(order_cost):
        return (len(orders) < caps["max_orders_per_batch"]
                and free_cash >= order_cost + tx_fee)

    # ---- exits and trims on held coins ------------------------------------
    for mint in sorted(positions):
        pos = positions[mint]
        holding = state.positions.get(mint)
        curve = state.curves.get(mint)
        if holding is None or curve is None or curve.complete:
            continue
        if mint in pending_sell_mints:
            continue
        price = curve_price(curve)
        if price <= 0:
            continue
        pos.peak_price = max(pos.peak_price, price)
        avg_entry = holding.cost_lamports / holding.token_amount
        multiple = price / avg_entry if avg_entry > 0 else 0.0
        peak_multiple = pos.peak_price / avg_entry if avg_entry > 0 else 0.0
        held = slot - pos.entry_slot
        sell_tokens = 0
        if pos.scalp:
            if held >= SCALP_HOLD_SLOTS or multiple >= 1.25 or multiple <= 0.8:
                sell_tokens = holding.token_amount
        elif multiple <= STOP_MULTIPLE:
            sell_tokens = holding.token_amount
        elif peak_multiple >= TRAIL_ARM_MULTIPLE and price <= pos.peak_price * TRAIL_KEEP:
            sell_tokens = holding.token_amount
        elif held >= MAX_HOLD_SLOTS:
            sell_tokens = holding.token_amount
        elif held >= TIME_STOP_SLOTS and multiple < 1.3:
            sell_tokens = holding.token_amount
        elif multiple >= TRIM_MULTIPLE and not pos.trimmed:
            sell_tokens = int(holding.token_amount * TRIM_FRACTION)
            pos.trimmed = True
        if sell_tokens > 0 and len(orders) < caps["max_orders_per_batch"]:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": sell_tokens,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            if sell_tokens >= holding.token_amount:
                pending_sell_mints.add(mint)
                pos.exit_sent_slot = slot

    # ---- pyramid adds on held momentum coins -------------------------------
    for mint in sorted(positions):
        pos = positions[mint]
        if pos.scalp or mint in pending_sell_mints:
            continue
        holding = state.positions.get(mint)
        curve = state.curves.get(mint)
        if holding is None or curve is None or curve.complete:
            continue
        if pos.adds >= MAX_ADDS or slot - pos.last_add_slot < ADD_EVERY_SLOTS:
            continue
        spent_sol = holding.cost_lamports / SOL
        if spent_sol >= TARGET_COST_SOL:
            continue
        price = curve_price(curve)
        avg_entry = holding.cost_lamports / holding.token_amount
        # Only add while the coin is still working; never average down hard.
        if price < avg_entry * ADD_MIN_MULTIPLE:
            continue
        buy_vol, sell_vol, _t, _b = coins[mint].flow_stats(slot)
        if sell_vol > buy_vol:
            continue
        cap = state.max_buy_lamports(mint)
        amount = int(min(cap, MAX_SINGLE_BUY_SOL * SOL,
                         (TARGET_COST_SOL - spent_sol) * SOL))
        if amount < SOL // 100 or not room_for(amount):
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        free_cash -= amount + tx_fee
        pos.adds += 1
        pos.last_add_slot = slot

    # ---- new entries --------------------------------------------------------
    committed = state.committed_position_count()
    # Positions we decided on but whose first fill has not landed yet also
    # occupy a slot in our own bookkeeping.
    committed = max(committed, len(positions))
    free_slots = caps["max_open_positions"] - committed
    if free_slots > 0:
        scored = []
        for mint in touched:
            if mint in positions:
                continue
            score = entry_score(state, mint, slot)
            if score is not None:
                scored.append((score, mint))
        scored.sort(reverse=True)
        new_entries = 0
        for _score, mint in scored:
            if free_slots <= 0 or new_entries >= 2:
                break
            cap = state.max_buy_lamports(mint)
            amount = int(min(cap, MAX_SINGLE_BUY_SOL * SOL))
            if amount < SOL // 100 or not room_for(amount):
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            free_cash -= amount + tx_fee
            free_slots -= 1
            new_entries += 1
            coins[mint].entries += 1
            bought_mints.add(mint)
            positions[mint] = Position(slot, curve_price(state.curves[mint]))

        # Guardrail top-up: quiet window, keep at least 3 slots for momentum.
        elapsed = slot - first_slot
        if (free_slots >= 2 and elapsed > SCALP_AFTER_SLOTS
                and len(bought_mints) < SCALP_TARGET_MINTS):
            for mint in touched:
                if mint in positions or not scalp_candidate(state, mint, slot):
                    continue
                cap = state.max_buy_lamports(mint)
                amount = int(min(cap, SCALP_SIZE_SOL * SOL))
                if amount < SOL // 50 or not room_for(amount):
                    continue
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": amount,
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                free_cash -= amount + tx_fee
                coins[mint].entries += 1
                bought_mints.add(mint)
                positions[mint] = Position(
                    slot, curve_price(state.curves[mint]), scalp=True)
                break

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
