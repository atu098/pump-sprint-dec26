"""Pump.fun 6H Paper Sprint (Dec 25) entry: young-coin momentum with hard exits.

Idea in one breath: most pump.fun coins die in minutes, so this bot only buys a
coin while it is still young AND already proving demand -- price well above its
birth price, several distinct buyers, net buy flow in the last minute, and the
creator not dumping into the first pump. It then leaves fast: a fixed take
profit, a fixed stop, a trailing stop once the trade is working, and a time
stop so no position can rot into the end-of-window flatten. Every position is
sold by the bot itself, which is what makes the round trips the guardrails
count (>= 0.01 SOL on >= 20 coins, drawdown <= 50%).

Sizing respects the harness caps instead of fighting them: an order may spend
at most 1% of a curve's real SOL reserve, so a meaningful stake only exists
once a coin has attracted a few SOL. The stake is a slice of the 10 SOL
bankroll, clipped by that cap, and at most five positions are ever open.

Everything is deterministic: no clock, no randomness, no environment reads.
Iteration follows insertion order and candidates are sorted by score then mint,
so the two graded executions emit byte-identical action logs.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters (slots are ~0.4s, so 150 slots is about a minute) ---
# Tuned on the kit's dev window with a local replay: the first version of
# these numbers (buy any +45% pop, bank +55%, cut -20%) lost about 1.47 SOL
# over 94 trades. What actually separated winners was patience plus proof of
# a crowd: waiting out the first sniper burst, demanding many distinct
# buyers, and refusing coins where sellers already make up much of the recent
# flow. The exits below are deliberately quick, because in the dev window
# trades that reached +30% usually gave it back if held for +55%.
MAX_AGE_SLOTS = 4000          # coins up to ~25 minutes old can still qualify
MIN_AGE_SLOTS = 50            # let the first sniper burst settle first
MIN_REAL_SOL = 2.0            # curve must hold this much real SOL (cap >= 0.02)
MAX_REAL_SOL = 70.0           # beyond this the easy multiple is gone
MIN_RISE = 0.45               # price at least +45% over the birth price
MAX_RISE = 6.0                # but not already up 7x: that is exit liquidity
MIN_BUYERS = 25               # distinct buyers seen so far: a crowd, not a wallet
MIN_NET_FLOW_SOL = 0.8        # net buy flow over the lookback window
FLOW_WINDOW_SLOTS = 225       # ~90 seconds of flow
MAX_SELL_SHARE = 0.20         # sells may be at most this share of window flow
STAKE_LAMPORTS = SOL // 4     # 0.25 SOL target stake, clipped by the size cap
MIN_STAKE_LAMPORTS = SOL // 40  # 0.025 SOL: below this fees eat the trade
BUY_SLIPPAGE_BPS = 900
SELL_SLIPPAGE_BPS = 1800

# --- exit rules, all relative to the average entry price ---
TAKE_PROFIT = 0.30            # bank +30%
STOP_LOSS = -0.08             # cut at -8%: a young coin that dips is usually done
TRAIL_ARM = 0.22              # trailing stop arms once up +22%
TRAIL_GIVEBACK = 0.10         # then sell on a 10% fall from the peak
MAX_HOLD_SLOTS = 2250         # ~15 minutes, then leave whatever the price
STALL_SLOTS = 300             # ~2 minutes without a new peak while red: leave

# Per-mint memory. Only young coins and held coins are tracked in detail;
# anything older that we do not hold is forgotten to keep the state small.
coins = {}
# mint -> {"entry_slot": int, "peak": float} for positions we opened.
held_meta = {}
# Mints we have already bought once: one shot per coin, no revenge re-entry.
traded = set()


def price_of(curve):
    """Spot price in lamports per token unit from the virtual reserves."""
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def new_coin(slot, creator, price):
    return {
        "created": slot,
        "creator": creator,
        "birth_price": price,
        "peak": price,
        "buyers": set(),
        "flow": deque(),       # (slot, signed lamports, is_creator_sell)
        "creator_sold": 0,
        "trades": 0,
    }


def observe(state, batch):
    """Fold this batch's events into the per-mint memory."""
    slot = batch["slot"]
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        curve = state.curves.get(mint)
        price = price_of(curve)
        if kind == "CreateEvent":
            if mint not in coins:
                coins[mint] = new_coin(e["slot"], e.get("creator"), price)
            continue
        coin = coins.get(mint)
        if coin is None:
            # First seen mid-life (no CreateEvent in window): age unknown,
            # so it can never pass the youth filter; track only if held.
            if mint in state.positions:
                coins[mint] = new_coin(slot, e.get("creator"), price)
                coin = coins[mint]
            else:
                continue
        if price > coin["peak"]:
            coin["peak"] = price
        if kind == "TradeEvent":
            coin["trades"] += 1
            amount = int(e.get("sol_amount") or 0)
            if e.get("is_buy"):
                coin["buyers"].add(e.get("user"))
                coin["flow"].append((e["slot"], amount))
            else:
                coin["flow"].append((e["slot"], -amount))
                if e.get("user") and e.get("user") == coin["creator"]:
                    coin["creator_sold"] += amount
        # Trim flow outside the lookback window.
        cutoff = slot - FLOW_WINDOW_SLOTS
        flow = coin["flow"]
        while flow and flow[0][0] < cutoff:
            flow.popleft()
    # Forget stale coins we neither hold nor can still buy.
    if batch["seq"] % 200 == 0:
        stale = [m for m, c in coins.items()
                 if slot - c["created"] > MAX_AGE_SLOTS and m not in state.positions]
        for m in stale:
            del coins[m]


def window_flow(coin):
    """(net lamports, sell share) over the trimmed flow window."""
    buy = 0
    sell = 0
    for _, signed in coin["flow"]:
        if signed >= 0:
            buy += signed
        else:
            sell -= signed
    total = buy + sell
    share = (sell / total) if total > 0 else 1.0
    return buy - sell, share


def pending_mints(state, side):
    return {p.order["mint"] for p in state.pending.values() if p.order["side"] == side}


def exit_orders(state, batch, budget):
    """Sell any held position that trips an exit rule. Returns (orders, used)."""
    orders = []
    slot = batch["slot"]
    selling = pending_mints(state, "sell")
    for mint, holding in state.positions.items():
        if len(orders) >= budget:
            break
        if mint in selling:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue  # the harness closes completed curves itself
        price = price_of(curve)
        if price <= 0 or holding.token_amount <= 0:
            continue
        meta = held_meta.setdefault(mint, {"entry_slot": slot, "peak": price, "peak_slot": slot})
        if price > meta["peak"]:
            meta["peak"] = price
            meta["peak_slot"] = slot
        entry_price = holding.cost_lamports / holding.token_amount
        gain = price / entry_price - 1.0 if entry_price > 0 else 0.0
        peak_gain = meta["peak"] / entry_price - 1.0 if entry_price > 0 else 0.0
        age = slot - meta["entry_slot"]
        reason = None
        if gain >= TAKE_PROFIT:
            reason = "take_profit"
        elif gain <= STOP_LOSS:
            reason = "stop_loss"
        elif peak_gain >= TRAIL_ARM and price <= meta["peak"] * (1.0 - TRAIL_GIVEBACK):
            reason = "trailing_stop"
        elif age >= MAX_HOLD_SLOTS:
            reason = "time_stop"
        elif gain < 0 and slot - meta["peak_slot"] >= STALL_SLOTS and age >= STALL_SLOTS:
            reason = "stall"
        if reason:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
    return orders


def entry_candidates(state, batch):
    """Score young coins that pass every filter; best first, mint as tie-break."""
    slot = batch["slot"]
    scored = []
    for mint, coin in coins.items():
        if mint in traded or mint in state.positions:
            continue
        age = slot - coin["created"]
        if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        real_sol = curve.real_quote_reserves / SOL
        if real_sol < MIN_REAL_SOL or real_sol > MAX_REAL_SOL:
            continue
        price = price_of(curve)
        if price <= 0 or coin["birth_price"] <= 0:
            continue
        rise = price / coin["birth_price"] - 1.0
        if rise < MIN_RISE or rise > MAX_RISE:
            continue
        # Do not buy the top of a spike that is already rolling over.
        if price < coin["peak"] * 0.82:
            continue
        if len(coin["buyers"]) < MIN_BUYERS:
            continue
        if coin["creator_sold"] > SOL // 2:
            continue  # creator already dumped half a SOL or more
        net, sell_share = window_flow(coin)
        if net < MIN_NET_FLOW_SOL * SOL or sell_share > MAX_SELL_SHARE:
            continue
        cap = state.max_buy_lamports(mint)
        # Stay 10% under the cap: the order fills two slots later, and a
        # small dip in the curve's real reserve would otherwise shrink the
        # cap below our stake and get the whole order rejected.
        stake = min(STAKE_LAMPORTS, cap * 9 // 10)
        if stake < MIN_STAKE_LAMPORTS:
            continue
        # Prefer strong fresh flow per SOL already in the curve, then youth.
        score = (net / SOL) / (1.0 + real_sol * 0.15) + len(coin["buyers"]) * 0.01
        scored.append((-score, mint, stake))
    scored.sort()
    return scored


def on_batch(state, batch):
    observe(state, batch)
    # Remember when each position first appeared so exits can age it.
    for mint in state.positions:
        if mint not in held_meta:
            held_meta[mint] = {
                "entry_slot": batch["slot"],
                "peak": price_of(state.curves.get(mint)),
                "peak_slot": batch["slot"],
            }
    for mint in list(held_meta):
        if mint not in state.positions and mint not in pending_mints(state, "buy"):
            del held_meta[mint]

    caps = state.hello["caps"]
    budget = caps["max_orders_per_batch"]
    orders = exit_orders(state, batch, budget)

    slots_free = caps["max_open_positions"] - state.committed_position_count()
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    buying = pending_mints(state, "buy")
    for _, mint, stake in entry_candidates(state, batch):
        if len(orders) >= budget or slots_free <= 0:
            break
        if mint in buying:
            continue
        if free < stake + tx:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": stake,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        traded.add(mint)
        free -= stake + tx
        slots_free -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
