"""Liquidity-filtered dip-reclaim mean reversion for pump.fun replay.

The hello message opens the run; each batch carries one slot of events and
the orders decided on it fill a couple of slots later. This bot never chases
a fresh launch or a new high. It watches coins that first proved real
liquidity (a deep real reserve and many trades), waits for a pullback from
the peak, and only buys when the price reclaims part of that fall while
recent flow is buy-heavy and the coin still trades at a discount to its
peak. Two sleeves share that shape: a core sleeve for deep pullbacks on
proven liquidity, sized properly, and a small rotation sleeve for shallower
pullbacks that keeps the book turning over distinct coins without risking
much on any one of them. Exits are mechanical per sleeve: a modest
take-profit, a tighter stop, a trailing stop once the bounce is working,
and a short time stop, because a failed bounce on this tape usually keeps
falling. One entry per coin, and a portfolio drawdown guard stops new buys
(then liquidates) long before the guardrail drawdown could bind. Everything
is a pure function of the event stream: no clock, no randomness, no
environment reads, and ties break on the mint string.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- shared entry filters (liquidity first, then the dip, then the reclaim) ---
FLOW_WINDOW = 12              # recent trades weighed for buy flow
MAX_AGE_SLOTS = 6000          # the setup must form while the coin is young
MAX_TRADES_ENTRY = 240        # late, crowded tapes bounce worse
MIN_TROUGH_AGE = 3            # slots since the trough: no catching the knife

# --- core sleeve: deep pullback on proven liquidity ---
CORE_MIN_TRADES = 32
CORE_MIN_PEAK_REAL = 20 * SOL
CORE_DIP = 0.38               # trough at least this far under the peak
CORE_RECLAIM = 0.09           # bounce off the trough that triggers the buy
CORE_MAX_VS_PEAK = 0.90       # still at a discount to the peak when buying
CORE_MIN_VS_PEAK = 0.55       # a collapse far under the peak is not a dip
CORE_MIN_REAL = 7 * SOL
CORE_MIN_FLOW = 0.55
CORE_STAKE = 230_000_000      # 0.23 SOL target (the size cap may cut it)
CORE_MIN_STAKE = 70_000_000

# --- rotation sleeve: shallow pullback, small stake, fast turnover ---
ROT_MIN_TRADES = 24
ROT_MIN_PEAK_REAL = 11 * SOL
ROT_DIP = 0.20
ROT_RECLAIM = 0.045
ROT_MAX_VS_PEAK = 0.94
ROT_MIN_VS_PEAK = 0.68
ROT_MIN_REAL = 8 * SOL
ROT_MIN_FLOW = 0.60
ROT_STAKE = 40_000_000        # 0.04 SOL: above the round-trip floor, tiny risk
ROT_MIN_STAKE = 25_000_000
ROT_RESERVE_SLOTS = 2         # keep this many position slots free for core

# --- exits per sleeve: (take_profit, stop_loss, trail_arm, trail_gap, time_stop) ---
CORE_EXIT = (0.38, -0.10, 0.16, 0.13, 1400)
ROT_EXIT = (0.20, -0.07, 0.10, 0.07, 800)
STALE_SLOTS = 1600            # no trades for this long and underwater: leave

# --- portfolio guard ---
DD_STOP_BUYS = 0.16           # drawdown from peak equity: no new buys
DD_LIQUIDATE = 0.26           # drawdown from peak equity: sell everything

SLIPPAGE_BPS = 1200


class Coin:
    __slots__ = ("first_slot", "trades", "peak_price", "peak_real", "trough",
                 "trough_slot", "price", "real", "last_trade_slot", "flow",
                 "entered")

    def __init__(self, slot):
        self.first_slot = slot
        self.trades = 0
        self.peak_price = 0.0
        self.peak_real = 0
        self.trough = 0.0
        self.trough_slot = slot
        self.price = 0.0
        self.real = 0
        self.last_trade_slot = slot
        self.flow = []
        self.entered = False


coins = {}
entry_slot = {}
entry_peak = {}
exit_profile = {}
peak_equity = [0.0]


def _price(virtual_quote, virtual_token):
    if virtual_token <= 0:
        return 0.0
    return virtual_quote / virtual_token


def _buy_flow_share(coin):
    buy_flow = sum(a for a in coin.flow if a > 0)
    sell_flow = -sum(a for a in coin.flow if a < 0)
    if buy_flow + sell_flow <= 0:
        return 0.0
    return buy_flow / (buy_flow + sell_flow)


def _observe(batch):
    """Fold this batch's events into the per-coin trackers; return
    (core_fired, rotation_fired) mint lists for this batch."""
    core_fired, rot_fired = [], []
    slot = batch["slot"]
    for e in batch["events"]:
        mint = e["mint"]
        coin = coins.get(mint)
        if coin is None:
            coin = coins[mint] = Coin(slot)
        if e["event"] == "CreateEvent":
            coin.price = _price(int(e["virtual_quote_reserves"]),
                                int(e["virtual_token_reserves"]))
            coin.peak_price = max(coin.peak_price, coin.price)
            coin.trough = coin.price
            coin.trough_slot = slot
            continue
        if e["event"] != "TradeEvent":
            continue
        coin.trades += 1
        coin.last_trade_slot = slot
        coin.price = _price(int(e["virtual_quote_reserves"]),
                            int(e["virtual_token_reserves"]))
        coin.real = int(e["real_quote_reserves"])
        coin.peak_real = max(coin.peak_real, coin.real)
        amount = int(e["sol_amount"])
        coin.flow.append(amount if e["is_buy"] else -amount)
        if len(coin.flow) > FLOW_WINDOW:
            coin.flow.pop(0)
        if coin.price >= coin.peak_price:
            coin.peak_price = coin.price
            coin.trough = coin.price
            coin.trough_slot = slot
            continue
        if coin.trough <= 0 or coin.price < coin.trough:
            coin.trough = coin.price
            coin.trough_slot = slot
        if coin.entered or coin.peak_price <= 0 or coin.trough <= 0:
            continue
        if slot - coin.first_slot > MAX_AGE_SLOTS:
            continue
        if coin.trades > MAX_TRADES_ENTRY:
            continue
        if slot - coin.trough_slot < MIN_TROUGH_AGE:
            continue
        depth = 1.0 - coin.trough / coin.peak_price
        vs_peak = coin.price / coin.peak_price
        flow = _buy_flow_share(coin)
        if (coin.trades >= CORE_MIN_TRADES
                and coin.peak_real >= CORE_MIN_PEAK_REAL
                and depth >= CORE_DIP
                and coin.price >= coin.trough * (1.0 + CORE_RECLAIM)
                and CORE_MIN_VS_PEAK <= vs_peak <= CORE_MAX_VS_PEAK
                and coin.real >= CORE_MIN_REAL
                and flow >= CORE_MIN_FLOW):
            core_fired.append(mint)
        elif (coin.trades >= ROT_MIN_TRADES
                and coin.peak_real >= ROT_MIN_PEAK_REAL
                and depth >= ROT_DIP
                and coin.price >= coin.trough * (1.0 + ROT_RECLAIM)
                and ROT_MIN_VS_PEAK <= vs_peak <= ROT_MAX_VS_PEAK
                and coin.real >= ROT_MIN_REAL
                and flow >= ROT_MIN_FLOW):
            rot_fired.append(mint)
    return core_fired, rot_fired


def _equity(state):
    total = float(state.cash)
    for mint, holding in state.positions.items():
        coin = coins.get(mint)
        if coin is not None and coin.price > 0:
            total += holding.token_amount * coin.price
        else:
            total += holding.cost_lamports
    return total


def on_batch(state, batch):
    slot = batch["slot"]
    core_fired, rot_fired = _observe(batch)
    caps = state.hello["caps"]
    pending_sells = {p.order["mint"] for p in state.pending.values()
                     if p.order["side"] == "sell"}
    pending_buys = {p.order["mint"] for p in state.pending.values()
                    if p.order["side"] == "buy"}
    orders = []

    equity = _equity(state)
    peak_equity[0] = max(peak_equity[0], equity)
    drawdown = 0.0
    if peak_equity[0] > 0:
        drawdown = 1.0 - equity / peak_equity[0]

    # Exits first: they free position slots for this batch's entries.
    for mint in sorted(state.positions):
        if mint in pending_sells or len(orders) >= caps["max_orders_per_batch"]:
            continue
        holding = state.positions[mint]
        coin = coins.get(mint)
        if coin is None or coin.price <= 0 or holding.token_amount <= 0:
            continue
        take_profit, stop_loss, trail_arm, trail_gap, time_stop = \
            exit_profile.get(mint, CORE_EXIT)
        entry_price = holding.cost_lamports / holding.token_amount
        ret = coin.price / entry_price - 1.0 if entry_price > 0 else 0.0
        peak = max(entry_peak.get(mint, ret), ret)
        entry_peak[mint] = peak
        held = slot - entry_slot.get(mint, slot)
        leave = (
            drawdown >= DD_LIQUIDATE
            or ret >= take_profit
            or ret <= stop_loss
            or (peak >= trail_arm and ret <= peak - trail_gap)
            or held >= time_stop
            or (slot - coin.last_trade_slot >= STALE_SLOTS and ret < 0)
            or coin.real < CORE_MIN_REAL // 3
        )
        if leave:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SLIPPAGE_BPS})

    if drawdown >= DD_STOP_BUYS:
        return orders

    slots_free = caps["max_open_positions"] - state.committed_position_count()
    slots_free += sum(1 for o in orders if o["side"] == "sell")
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()

    def discount(mint):
        coin = coins[mint]
        return coin.price / coin.peak_price if coin.peak_price > 0 else 1.0

    def try_buy(mint, stake, min_stake, profile):
        nonlocal slots_free, free
        if mint in pending_buys or mint in state.positions:
            return False
        coin = coins[mint]
        if coin.entered:
            return False
        amount = min(stake, state.max_buy_lamports(mint))
        if amount < min_stake or free < amount + tx:
            return False
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        coin.entered = True
        entry_slot[mint] = slot
        entry_peak[mint] = 0.0
        exit_profile[mint] = profile
        free -= amount + tx
        slots_free -= 1
        return True

    # Core first, deepest remaining discount first; mint breaks ties.
    for mint in sorted(set(core_fired), key=lambda m: (discount(m), m)):
        if slots_free <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            break
        try_buy(mint, CORE_STAKE, CORE_MIN_STAKE, CORE_EXIT)
    # Rotation only while core still has room to enter later.
    for mint in sorted(set(rot_fired), key=lambda m: (discount(m), m)):
        if slots_free <= ROT_RESERVE_SLOTS:
            break
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        try_buy(mint, ROT_STAKE, ROT_MIN_STAKE, ROT_EXIT)
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
