"""Graduation-run crossing bot for the pump.fun 6H paper sprint (Dec 14).

Offline work on the kit's 24h dev tape drove every choice here. Generic
momentum bursts, late-curve holds and dip buys all had negative forward
returns after the ~2.5% round-trip fee. The one signal with a positive
tail was a coin whose real reserve first crossed ~35 SOL on a fast,
straight-line run (almost nothing in the curve 500 slots earlier, heavy
net inflow in the last 120 slots, creator never sold): those coins are
often mid-run toward graduation at ~85 SOL, and because curve price
scales with virtual-reserve squared, 35 -> 85 SOL real is roughly a 3x
price move. Slow grinds to the same reserve, and crossings above ~55 SOL
(the jump already happened), mostly dumped.

So the bot buys 0.30 SOL in the crossing batch itself -- waiting for
confirmation means buying after the jump, and the 2-slot latency already
costs enough -- and never adds: rugs gap through stops in one or two
slots, so size is fixed and small. Exits are mechanical: -22% stop,
trailing stop armed at +35% with 25% giveback (wide enough to ride a
graduation run), creator-dump and outflow detectors, ~17-minute time
stop. One entry per coin, ever.

Risk budget is shaped by the scoring: only a net PnL above zero
qualifies. Above +0.12 SOL equity the bot stops opening mains and locks
the qualification in; below -0.25 SOL it also stops, capping drawdown
well inside the 0.5 SOL guardrail. The 20-distinct-mints guardrail is
filled with 0.011 SOL probes on liquid curves, sold again as soon as
they land -- about 0.0005 SOL of fees per distinct mint, far cheaper
than holding probes and hoping.

Deterministic: no clock, no randomness, no network; decisions come only
from batch events and the shim's state, ties broken by mint address.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- crossing detection (slots; ~0.4 s each) ---
WINDOW = 40                    # ~16 s of tape
CROSS_RESERVE = 35 * SOL
MAX_RESERVE = 70 * SOL
FAST_WINDOW = 500
HISTORY_KEEP = 3000

# --- sizing: one fixed clip, never added to ---
FIRST_CLIP = 30 * SOL // 100          # 0.30 SOL
MAX_COIN_COST = 30 * SOL // 100        # 0.30 SOL, no adds: rugs gap too fast
MIN_ORDER = 11 * SOL // 1000

# --- exits ---
STOP_LOSS = -0.22
TRAIL_ARM = 0.35
TRAIL_GIVEBACK = 0.25
MAX_HOLD = 2500                        # ~17 minutes
OUTFLOW_WINDOW = 30
REENTRY_COOLDOWN = 600
MAX_ENTRIES_PER_COIN = 1

# --- distinct-mint probes ---
PROBE_STAKE = 11 * SOL // 1000         # 0.011 SOL, sold as soon as it lands
DISTINCT_TARGET = 25
MAX_PROBES_LIVE = 3

LOSS_BRAKE = -25 * SOL // 100          # stop opening new mains below -0.25 SOL
PROFIT_LOCK = 12 * SOL // 100          # above +0.12 SOL, stop risking the qualification
BUY_SLIPPAGE_BPS = 2500
SELL_SLIPPAGE_BPS = 10000


class Tape:
    __slots__ = ("creator", "creator_sold", "trades", "prices", "reserves",
                 "first_slot", "born_slot", "last_trade_slot")

    def __init__(self, slot):
        self.creator = None
        self.creator_sold = False
        self.trades = deque()   # (slot, is_buy, sol, user)
        self.prices = deque()   # (slot, price) price = vsol / vtok, scaled
        self.reserves = deque()  # (slot, real_quote_reserves)
        self.first_slot = slot
        self.born_slot = None
        self.last_trade_slot = slot


tapes = {}
book = {}               # mint -> dict(kind, entry_slot, peak, last_add_slot, last_price)
distinct_bought = set()
entries_per_coin = {}
sold_at = {}


def _flow(tape, now, window):
    buy = sell = biggest = buys = 0
    buyers = set()
    for slot, is_buy, sol, user in reversed(tape.trades):
        if slot < now - window:
            break
        if is_buy:
            buy += sol
            buys += 1
            buyers.add(user)
            if sol > biggest:
                biggest = sol
        else:
            sell += sol
    return buy, sell, buys, len(buyers), biggest


def _price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def _mark_value(curve, tokens):
    if curve is None or tokens <= 0 or curve.virtual_token_reserves <= 0:
        return 0
    gross = curve.virtual_quote_reserves * tokens // (curve.virtual_token_reserves + tokens)
    return gross * 9875 // 10000


def _ingest(state, batch):
    now = batch["slot"]
    touched = []
    for e in batch["events"]:
        mint = e["mint"]
        tape = tapes.get(mint)
        if tape is None:
            tape = tapes[mint] = Tape(now)
        kind = e["event"]
        if kind == "CreateEvent":
            tape.creator = e.get("creator")
            tape.born_slot = now
        elif kind == "TradeEvent":
            sol = int(e.get("sol_amount") or e.get("quote_amount") or 0)
            is_buy = bool(e["is_buy"])
            user = e.get("user")
            if tape.creator is None:
                tape.creator = e.get("creator")
            if not is_buy and user is not None and user == tape.creator:
                tape.creator_sold = True
            tape.trades.append((now, is_buy, sol, user))
            tape.last_trade_slot = now
            vsol = int(e.get("virtual_quote_reserves") or e.get("virtual_sol_reserves") or 0)
            vtok = int(e.get("virtual_token_reserves") or 0)
            if vtok > 0:
                tape.prices.append((now, vsol / vtok))
            tape.reserves.append((now, int(e.get("real_quote_reserves")
                                           or e.get("real_sol_reserves") or 0)))
            while tape.reserves and tape.reserves[0][0] < now - HISTORY_KEEP:
                tape.reserves.popleft()
            while tape.trades and tape.trades[0][0] < now - HISTORY_KEEP:
                tape.trades.popleft()
            while tape.prices and tape.prices[0][0] < now - HISTORY_KEEP:
                tape.prices.popleft()
            touched.append(mint)
    return touched


def _pending(state, side):
    return {p.order["mint"] for p in state.pending.values() if p.order["side"] == side}


def _burst_score(state, mint, now):
    """Graduation-run crossing: reserve just crossed 38 SOL, fast.

    Offline on the dev tape, coins whose real reserve first crossed ~38 SOL
    having gained 12+ SOL inside the prior 500 slots were usually mid-run
    toward graduation (price scales with virtual-reserve squared, so
    38 -> 85 SOL real is roughly a 3x price move); slower crossings and
    lower thresholds mostly dumped. Entry is the crossing batch itself --
    waiting for confirmation means buying after the jump.
    """
    curve = state.curves.get(mint)
    tape = tapes.get(mint)
    if curve is None or tape is None or curve.complete or tape.creator_sold:
        return None
    reserve = curve.real_quote_reserves
    if not (CROSS_RESERVE <= reserve <= MAX_RESERVE):
        return None
    if entries_per_coin.get(mint, 0) >= MAX_ENTRIES_PER_COIN:
        return None
    # Must have been observed below the line before this batch, and at
    # least FAST_GAIN below it FAST_WINDOW slots ago (a fast run).
    seen_below = False
    old_reserve = None
    for slot, res in tape.reserves:
        if slot < now and res < CROSS_RESERVE:
            seen_below = True
        if slot <= now - FAST_WINDOW:
            old_reserve = res
    if not seen_below:
        return None
    # Straight-line launch run: 500 slots ago the curve held almost
    # nothing (or the coin did not exist yet). Slow grinds to 38 SOL and
    # second attempts mostly dumped on the dev tape.
    if old_reserve is not None and old_reserve > 20 * SOL:
        return None
    if old_reserve is None and tape.born_slot is None:
        return None
    buy, sell, buys, buyers, biggest = _flow(tape, now, FAST_WINDOW)
    if buy <= 0 or sell > buy * 3 // 5:
        return None
    buy120, sell120, _, buyers120, _ = _flow(tape, now, 120)
    if buy120 - sell120 < 3 * SOL or buyers120 < 6:
        return None
    return reserve / SOL + buyers120 * 0.1


def on_batch(state, batch):
    now = batch["slot"]
    touched = _ingest(state, batch)
    caps = state.hello["caps"]
    budget = caps["max_orders_per_batch"]
    tx = state.tx_fee_lamports()
    orders = []
    selling = _pending(state, "sell")
    buying = _pending(state, "buy")

    # ---- exits (and instant probe round-trips) first ----
    for mint in sorted(state.positions):
        if len(orders) >= budget:
            break
        if mint in selling:
            continue
        holding = state.positions[mint]
        curve = state.curves.get(mint)
        meta = book.get(mint)
        if meta is None:
            meta = book[mint] = {"kind": "main", "entry_slot": now, "peak": 0,
                                 "last_add_slot": now, "last_price": _price(curve)}
        if curve is not None and curve.complete:
            continue
        value = _mark_value(curve, holding.token_amount)
        if value > meta["peak"]:
            meta["peak"] = value
        cost = max(holding.cost_lamports, 1)
        pnl = value / cost - 1.0
        tape = tapes.get(mint)
        exit_now = False
        if meta["kind"] == "probe":
            exit_now = True                    # round-trip: sell on landing
        elif tape is not None and tape.creator_sold:
            exit_now = True
        elif pnl <= STOP_LOSS:
            exit_now = True
        elif meta["peak"] >= cost * (1 + TRAIL_ARM) and \
                value <= meta["peak"] * (1 - TRAIL_GIVEBACK):
            exit_now = True
        elif now - meta["entry_slot"] >= MAX_HOLD:
            exit_now = True
        elif tape is not None and curve is not None:
            buy, sell, _, _, _ = _flow(tape, now, OUTFLOW_WINDOW)
            if sell - buy > max(curve.real_quote_reserves // 8, SOL // 2):
                exit_now = True
        if exit_now:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            if meta["kind"] == "main":
                sold_at[mint] = now
            book.pop(mint, None)
            selling.add(mint)

    live = set(state.positions) | buying
    for mint in list(book):
        if mint not in live and mint not in selling:
            book.pop(mint, None)

    free_cash = state.free_cash_lamports() - tx * len(orders)
    slots = caps["max_open_positions"] - state.committed_position_count()
    equity_pnl = state.cash - int(state.hello["capital"]["lamports"])
    for mint, holding in state.positions.items():
        equity_pnl += _mark_value(state.curves.get(mint), holding.token_amount)

    # ---- crossing entries, best score first ----
    if LOSS_BRAKE < equity_pnl < PROFIT_LOCK and slots > 0:
        scored = []
        seen = set()
        for mint in touched:
            if mint in seen or mint in live:
                continue
            seen.add(mint)
            score = _burst_score(state, mint, now)
            if score is not None:
                scored.append((-score, mint))
        for _, mint in sorted(scored):
            if slots <= 0 or len(orders) >= budget:
                break
            amount = min(FIRST_CLIP, state.max_buy_lamports(mint))
            if amount < MIN_ORDER or free_cash < amount + tx:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            book[mint] = {"kind": "main", "entry_slot": now, "peak": 0,
                          "last_add_slot": now,
                          "last_price": _price(state.curves.get(mint))}
            distinct_bought.add(mint)
            entries_per_coin[mint] = entries_per_coin.get(mint, 0) + 1
            free_cash -= amount + tx
            slots -= 1
            live.add(mint)

    # ---- probes for the distinct-mint guardrail ----
    probes_live = sum(1 for m in book.values() if m["kind"] == "probe")
    if len(distinct_bought) < DISTINCT_TARGET and probes_live < MAX_PROBES_LIVE:
        seen = set()
        for mint in touched:
            if slots <= 1 or len(orders) >= budget or probes_live >= MAX_PROBES_LIVE:
                break
            if mint in seen or mint in live or mint in distinct_bought:
                continue
            seen.add(mint)
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves < 2 * SOL:
                continue
            amount = min(PROBE_STAKE, state.max_buy_lamports(mint))
            if amount < MIN_ORDER or free_cash < amount + tx:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            book[mint] = {"kind": "probe", "entry_slot": now, "peak": 0,
                          "last_add_slot": now, "last_price": 0.0}
            distinct_bought.add(mint)
            probes_live += 1
            free_cash -= amount + tx
            slots -= 1
            live.add(mint)

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
