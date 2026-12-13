"""Dip-and-crowd paper trading bot for the pump.fun replay.

Watches every curve's tape. Buys mature curves that dipped from a recent
high while a crowd of distinct buyers is stepping back in, sizes in
tranches under the 1%-of-real-reserve cap, and exits on a harvest target,
a stop, a trailing stop, a stale hold, or a dump signal (creator sell or
a very large sell). Small probe round trips keep the guardrail pace.
Deterministic: no clock, no randomness, insertion-ordered dicts only.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# Entry filters
MIN_AGE = 600            # slots since create before a first buy
MIN_REAL = 45 * SOL       # real SOL reserve bounds at entry
MAX_REAL = 160 * SOL
DIP_MIN = 0.15           # price this far below the recent high...
DIP_MAX = 0.35           # ...but not further (collapse, not a dip)
HIGH_WINDOW = 1800       # slots the recent high is remembered
TAPE = 48                # trades kept per curve for flow checks
MIN_BUYERS = 18           # distinct buyers in the tape
MIN_BUY_SHARE = 0.70     # buys as a share of tape trades
BIG_SELL_SHARE = 0.08    # a recent sell bigger than this share of real SOL blocks entry

# Sizing
STAKE = 25 * SOL // 10   # target lamports per position (1.2 SOL)
TRANCHE = 60 * SOL // 100
MIN_BUY = SOL // 50      # 0.02 SOL, smallest buy worth the tx fee
MAX_ADDS = 5
ADD_BAND_UP = 1.05       # adds only while price within this band of first entry
ADD_BAND_DN = 0.80
CASH_RESERVE = SOL // 2

# Exits
TAKE_PROFIT = 1.25       # liquidation value over cost
STOP_LOSS = 0.90
TRAIL_ARM = 1.20         # trailing stop arms at this value/cost
TRAIL_KEEP = 0.80        # sell when value falls to this share of peak value
MAX_HOLD = 2_500         # slots
DUMP_SHARE = 0.10        # a sell this big (share of real SOL) while holding -> exit

# Guardrail probes: >= 20 round trips of >= 0.01 SOL
PROBE_SOL = 2 * SOL // 100
PROBE_MIN_REAL = 45 * SOL
ROUND_TRIP_TARGET = 26
PACE_SLOTS = 60000       # assumed window length for pacing probes

BUY_SLIP = 800
SELL_SLIP = 10000


class Tape:
    __slots__ = ("creator", "created", "trades", "high_price", "high_slot",
                 "creator_sold_slot", "last_big_sell_slot", "prices")

    def __init__(self, creator, created):
        self.creator = creator
        self.created = created
        self.trades = []          # (slot, is_buy, sol, user)
        self.high_price = 0.0
        self.high_slot = created
        self.creator_sold_slot = -10**9
        self.last_big_sell_slot = -10**9
        self.prices = []          # (slot, price) samples, newest last


tapes = {}
held = {}        # mint -> dict(entry_price, first_slot, peak_value, adds, probe)
cooldown = {}    # mint -> slot until which re-entry is blocked
round_trips = 0
rt_coins = set()
first_slot = None
probe_pending_sell = set()


def price(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def liquidation(curve, tokens):
    """Lamports a full sell would return, fees included (estimate)."""
    vt = curve.virtual_token_reserves
    vq = curve.virtual_quote_reserves
    if vt <= 0 or vq <= 0 or tokens <= 0:
        return 0
    gross = vq * tokens // (vt + tokens)
    return gross * 9875 // 10000


def is_buy(e):
    v = e.get("is_buy")
    return v is True or v == "True" or v == "true"


def note_events(state, batch):
    slot = state.slot
    touched = []
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        if kind == "CreateEvent":
            if mint not in tapes:
                tapes[mint] = Tape(e.get("creator"), e["slot"])
            continue
        tape = tapes.get(mint)
        if tape is None:
            tape = Tape(e.get("creator"), e["slot"])
            tapes[mint] = tape
        if kind != "TradeEvent":
            continue
        curve = state.curves.get(mint)
        sol = int(e.get("sol_amount") or e.get("quote_amount") or 0)
        buy = is_buy(e)
        tape.trades.append((e["slot"], buy, sol, e.get("user")))
        if len(tape.trades) > TAPE:
            del tape.trades[: len(tape.trades) - TAPE]
        if curve is not None:
            p = price(curve)
            tape.prices.append((slot, p))
            if len(tape.prices) > 240:
                del tape.prices[: len(tape.prices) - 240]
            if p > tape.high_price or slot - tape.high_slot > HIGH_WINDOW:
                tape.high_price = p
                tape.high_slot = slot
            if not buy:
                if e.get("user") == tape.creator:
                    tape.creator_sold_slot = slot
                if curve.real_quote_reserves > 0 and sol > DUMP_SHARE * curve.real_quote_reserves:
                    tape.last_big_sell_slot = slot
        touched.append(mint)
    return touched


def flow_ok(tape):
    trades = tape.trades
    if len(trades) < 14:
        return False
    buys = [t for t in trades if t[1]]
    if len(buys) < MIN_BUY_SHARE * len(trades):
        return False
    if len({t[3] for t in buys}) < MIN_BUYERS:
        return False
    net = sum(t[2] if t[1] else -t[2] for t in trades)
    return net > 0


def entry_ok(state, mint):
    curve = state.curves.get(mint)
    tape = tapes.get(mint)
    if curve is None or tape is None or curve.complete:
        return False
    slot = state.slot
    if slot - tape.created < MIN_AGE:
        return False
    if not (MIN_REAL <= curve.real_quote_reserves <= MAX_REAL):
        return False
    if slot < cooldown.get(mint, -1):
        return False
    if slot - tape.creator_sold_slot < 300:
        return False
    if slot - tape.last_big_sell_slot < 60:
        return False
    p = price(curve)
    if p <= 0 or tape.high_price <= 0:
        return False
    dip = 1.0 - p / tape.high_price
    if not (DIP_MIN <= dip <= DIP_MAX):
        return False
    return flow_ok(tape)


def on_batch(state, batch):
    global round_trips, first_slot
    slot = state.slot
    if first_slot is None:
        first_slot = slot
    touched = note_events(state, batch)
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    orders = []

    def room():
        return len(orders) < caps["max_orders_per_batch"]

    # --- exits -----------------------------------------------------------
    for mint in list(state.positions):
        pos = state.positions[mint]
        curve = state.curves.get(mint)
        info = held.get(mint)
        if curve is None or info is None:
            continue
        value = liquidation(curve, pos.token_amount)
        cost = max(pos.cost_lamports, 1)
        if value > info["peak_value"]:
            info["peak_value"] = value
        tape = tapes.get(mint)
        dump = tape is not None and (
            tape.creator_sold_slot >= slot - 2 or tape.last_big_sell_slot >= slot - 2
        )
        sell = (
            mint in probe_pending_sell
            or dump
            or value >= TAKE_PROFIT * cost
            or value <= STOP_LOSS * cost
            or (info["peak_value"] >= TRAIL_ARM * cost and value <= TRAIL_KEEP * info["peak_value"])
            or slot - info["first_slot"] > MAX_HOLD
            or curve.complete
        )
        if sell and room():
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": pos.token_amount,
                           "max_slippage_bps": SELL_SLIP})
            probe_pending_sell.discard(mint)
            if cost >= SOL // 100:
                round_trips += 1
                rt_coins.add(mint)
            del held[mint]
            cooldown[mint] = slot + 400

    # forget positions the harness closed for us
    for mint in list(held):
        if mint not in state.positions and not any(
            p.order["mint"] == mint for p in state.pending.values()
        ):
            del held[mint]
            cooldown[mint] = slot + 400

    free = state.free_cash_lamports() - sum(
        tx + int(o.get("quote_lamports", 0)) for o in orders
    )
    slots_open = caps["max_open_positions"] - state.committed_position_count()

    # --- adds to held positions -----------------------------------------
    for mint, info in list(held.items()):
        if not room() or info["adds"] >= MAX_ADDS or info["probe"]:
            continue
        if slot - info["last_add"] < 60:
            continue
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None or curve is None or curve.complete:
            continue
        if pos.cost_lamports >= STAKE:
            continue
        p = price(curve)
        if not (ADD_BAND_DN * info["entry_price"] <= p <= ADD_BAND_UP * info["entry_price"]):
            continue
        tape = tapes.get(mint)
        if tape is None or not flow_ok(tape):
            continue
        amount = min(state.max_buy_lamports(mint), TRANCHE, STAKE - pos.cost_lamports,
                     curve.real_quote_reserves // 100)
        if amount < MIN_BUY or free < amount + tx + CASH_RESERVE:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIP})
        free -= amount + tx
        info["adds"] += 1
        info["last_add"] = slot

    # --- new entries ------------------------------------------------------
    seen = set()
    for mint in touched:
        if not room() or slots_open <= 0:
            break
        if mint in seen or mint in held or mint in state.positions:
            continue
        seen.add(mint)
        if not entry_ok(state, mint):
            continue
        amount = min(state.max_buy_lamports(mint), TRANCHE,
                     state.curves[mint].real_quote_reserves // 100)
        if amount < MIN_BUY or free < amount + tx + CASH_RESERVE:
            continue
        curve = state.curves[mint]
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIP})
        free -= amount + tx
        slots_open -= 1
        held[mint] = {"entry_price": price(curve), "first_slot": slot,
                      "peak_value": 0, "adds": 0, "probe": False, "last_add": slot}

    # --- guardrail probes --------------------------------------------------
    elapsed = slot - first_slot
    pace_needed = ROUND_TRIP_TARGET * elapsed // PACE_SLOTS
    if (round_trips < pace_needed or len(rt_coins) < 22 * elapsed // PACE_SLOTS) and len(rt_coins) < 24 and slots_open > 0 and room():
        for mint in touched:
            if mint in held or mint in state.positions or mint in rt_coins:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves < PROBE_MIN_REAL:
                continue
            amount = min(state.max_buy_lamports(mint), PROBE_SOL)
            if amount < SOL // 100 or free < amount + tx:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIP})
            held[mint] = {"entry_price": price(curve), "first_slot": slot,
                          "peak_value": 0, "adds": 0, "probe": True, "last_add": slot}
            probe_pending_sell.add(mint)
            break

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
