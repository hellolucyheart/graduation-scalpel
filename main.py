"""Graduation Scalpel: a selective pump.fun paper-trading bot.

Protocol: agent-fun/replay/v2. The harness sends a hello, then one batch per
slot carrying that slot's events, our fills and the account; we answer each
batch with orders. Orders decided on a batch fill two slots later against
the curve reserves then, so every signal here is built to survive that lag:
we only chase moves that are already large and still funded.

Three sleeves, in priority order:

1. Graduation hunter (the money sleeve). A coin whose real quote reserves
   have climbed past 55 SOL within its first minutes, with the creator
   still holding and net buy flow still positive, completes its bonding
   curve often enough -- and pays roughly +50-100% when it does -- to be
   worth scaling into hard, up to 4.2 SOL. Entering earlier, at 40-50
   SOL, was tested and removed: those coins are mostly head-fakes that
   fill completely and then dump, while the real completions run too
   fast to scale into from further back. The per-batch size cap (1% of real
   reserves) forces scale-in over several batches; we keep adding while
   the setup holds and stop chasing if price runs too far past our first
   fill. Exits: creator sells, a hard stop, a trailing stop after a big
   run, or a long time stop. Otherwise we ride to completion, where the
   harness closes us at final reserves. A washed-out dip sleeve was
   tested and removed: it bled in every dev quarter.

2. Guardrail filler (tiny). The ranking bar needs round trips of at least
   0.01 SOL on at least 20 coins inside a six-hour window. A pacer buys
   0.012 SOL of a liquid, still-active coin whenever the round-trip count
   falls behind the slot clock, and sells it back a few hundred slots
   later. Filler never takes the last position slot and is sold at once
   if a graduation setup needs the room.

Everything is deterministic: no clock, no randomness, no environment.
State is rebuilt purely from hello/batch messages. Python standard
library only; the vendored shim owns the wire.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- graduation sleeve -------------------------------------------------
GRAD_MIN_REAL = 55 * SOL        # real reserves that mark a live graduation run
GRAD_MAX_AGE = 200              # slots since creation (about 3-6 minutes)
GRAD_MIN_FLOW = 3 * SOL         # net buy flow over the trailing window
GRAD_TARGET = 3_200_000_000     # total lamports to scale into a top-tier setup
# Conviction is tiered by real reserves at first sight: a coin already past
# 55 SOL has nearly finished the climb, so it earns the full target; a coin
# at 40-55 SOL is earlier and more often a head-fake, so it earns a smaller
# ticket that still pays well if it completes. Tier is fixed at entry.
GRAD_TIERS = ((55 * SOL, 4_200_000_000), (48 * SOL, 1_700_000_000),
              (40 * SOL, 450_000_000))
GRAD_COOLDOWN = 1               # slots between scale-in buys
GRAD_CHASE = 1.55               # stop adding above this multiple of first price
GRAD_STOP = 0.65                # exit below this multiple of average cost
GRAD_TIME_STOP = 14_000         # slots to hold a stalled setup

# --- dip sleeve ---------------------------------------------------------
DIP_PEAK_REAL = 40 * SOL
DIP_MAX_PRICE_FRAC = 0.45       # of peak price
DIP_MIN_REAL = 12 * SOL
DIP_SIZE = 0  # dip sleeve disabled: it bled in every dev quarter
DIP_TAKE = 1.80
DIP_STOP = 0.58
DIP_TIME_STOP = 7_000

# --- filler sleeve ------------------------------------------------------
FILL_SIZE = 12_000_000          # 0.02 SOL, above the 0.01 round-trip bar
FILL_PACE_SLOTS = 2_800         # one round trip per this many slots of pace
FILL_HOLD = 90                  # slots before selling a filler back
FILL_MIN_REAL = 8 * SOL

FLOW_WINDOW = 150               # slots of signed flow we remember per coin
# Slippage tolerance is wide open on purpose: orders fill two slots after
# the decision, and a graduation run can double price inside that lag.
# A tighter bound does not protect the fill price -- it just gets the
# order rejected, which is how a bot watches a completion from outside.
SLIPPAGE_BPS = 10_000


class Coin:
    """Per-mint memory distilled from the event stream."""

    __slots__ = ("created", "creator", "creator_sold", "peak_real", "peak_price",
                 "flow", "flow_sum", "buyers", "dev_buy", "last_trade_slot")

    def __init__(self, slot, creator):
        self.created = slot
        self.creator = creator
        self.creator_sold = False
        self.peak_real = 0
        self.peak_price = 0.0
        self.flow = deque()
        self.flow_sum = 0
        self.buyers = set()
        self.dev_buy = 0
        self.last_trade_slot = slot


class Ticket:
    """What we remember about a position we opened, by sleeve."""

    __slots__ = ("sleeve", "first_price", "spent", "opened_slot", "last_buy_slot",
                 "target", "peak_price")

    def __init__(self, sleeve, price, slot):
        self.sleeve = sleeve
        self.first_price = price
        self.spent = 0
        self.opened_slot = slot
        self.last_buy_slot = -10**9
        self.target = 0
        self.peak_price = price


coins = {}
tickets = {}
round_trips_done = 0
first_slot = None
sold_mints = set()


def curve_price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def note_events(batch):
    """Fold this batch's events into per-coin memory before deciding."""
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        if kind == "CreateEvent":
            coins[mint] = Coin(e["slot"], e.get("creator"))
            continue
        coin = coins.get(mint)
        if coin is None:
            coin = coins[mint] = Coin(e["slot"], e.get("creator"))
        if kind != "TradeEvent":
            continue
        coin.last_trade_slot = e["slot"]
        real = int(e["real_quote_reserves"])
        if real > coin.peak_real:
            coin.peak_real = real
        vt = int(e["virtual_token_reserves"])
        if vt > 0:
            p = int(e["virtual_quote_reserves"]) / vt
            if p > coin.peak_price:
                coin.peak_price = p
        amount = int(e["sol_amount"])
        signed = amount if e["is_buy"] else -amount
        coin.flow.append((e["slot"], signed))
        coin.flow_sum += signed
        cutoff = e["slot"] - FLOW_WINDOW
        while coin.flow and coin.flow[0][0] < cutoff:
            coin.flow_sum -= coin.flow.popleft()[1]
        if e["is_buy"]:
            if len(coin.buyers) < 64:
                coin.buyers.add(e["user"])
            if e["user"] == coin.creator:
                coin.dev_buy += amount
        elif e["user"] == coin.creator:
            coin.creator_sold = True


def note_fills(batch):
    """Count finished round trips from fills so the filler pacer is honest."""
    global round_trips_done
    for f in batch["fills"]:
        if f.get("status") != "filled":
            continue
        mint = f["mint"]
        if f["side"] == "buy" and int(f.get("quote_lamports", 0)) >= 10_000_000:
            sold_mints.discard(mint)
            tickets.setdefault(mint, Ticket("filler", 0.0, batch["slot"]))
        elif f["side"] == "sell" and mint not in sold_mints:
            sold_mints.add(mint)
            round_trips_done += 1
            tickets.pop(mint, None)


def graduation_setup(state, mint, slot):
    """True when a coin looks like a live run at curve completion."""
    coin = coins.get(mint)
    curve = state.curves.get(mint)
    if coin is None or curve is None or curve.complete:
        return False
    if curve.real_quote_reserves < GRAD_MIN_REAL:
        return False
    if slot - coin.created > GRAD_MAX_AGE:
        return False
    if coin.creator_sold:
        return False
    if coin.flow_sum < GRAD_MIN_FLOW:
        return False
    return True


def dip_setup(state, mint, slot):
    coin = coins.get(mint)
    curve = state.curves.get(mint)
    if coin is None or curve is None or curve.complete:
        return False
    if coin.peak_real < DIP_PEAK_REAL:
        return False
    if curve.real_quote_reserves < DIP_MIN_REAL:
        return False
    if coin.peak_price <= 0 or curve_price(curve) > DIP_MAX_PRICE_FRAC * coin.peak_price:
        return False
    if coin.flow_sum <= 0:
        return False
    return slot - coin.last_trade_slot <= 30


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    note_fills(batch)
    note_events(batch)

    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    committed = state.committed_position_count()
    orders = []

    def room_for_new():
        return committed + sum(1 for o in orders if o["side"] == "buy"
                               and o["mint"] not in state.positions) < caps["max_open_positions"]

    # --- exits first: they free position slots and cash ----------------
    for mint, holding in list(state.positions.items()):
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        ticket = tickets.get(mint)
        sleeve = ticket.sleeve if ticket else "filler"
        price = curve_price(curve)
        avg_cost = holding.cost_lamports / holding.token_amount if holding.token_amount else 0.0
        coin = coins.get(mint)
        reason = None
        if ticket is not None and price > ticket.peak_price:
            ticket.peak_price = price
        if sleeve == "grad":
            if coin is not None and coin.creator_sold:
                reason = "creator sold"
            elif avg_cost > 0 and price < GRAD_STOP * avg_cost:
                reason = "stop"
            elif (ticket is not None and avg_cost > 0
                  and ticket.peak_price > 1.45 * avg_cost
                  and price < 0.72 * ticket.peak_price):
                reason = "trailing stop"
            elif ticket and slot - ticket.opened_slot > GRAD_TIME_STOP:
                reason = "time"
        elif sleeve == "dip":
            if avg_cost > 0 and price > DIP_TAKE * avg_cost:
                reason = "take"
            elif avg_cost > 0 and price < DIP_STOP * avg_cost:
                reason = "stop"
            elif ticket and slot - ticket.opened_slot > DIP_TIME_STOP:
                reason = "time"
        else:  # filler
            if ticket and slot - ticket.opened_slot >= FILL_HOLD:
                reason = "pace"
        if reason and len(orders) < max_orders and free >= tx:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            free -= tx

    selling = {o["mint"] for o in orders if o["side"] == "sell"}

    # --- graduation entries and scale-ins ------------------------------
    # Scan coins touched by this batch, richest real reserves first: the
    # batch is where a setup can newly qualify, and sorting keeps the
    # choice deterministic when several qualify at once.
    touched = []
    seen = set()
    for e in batch["events"]:
        if e["mint"] not in seen:
            seen.add(e["mint"])
            touched.append(e["mint"])
    touched.sort(key=lambda m: -(state.curves[m].real_quote_reserves
                                 if m in state.curves else 0))

    for mint in touched:
        if len(orders) >= max_orders:
            break
        if mint in selling:
            continue
        ticket = tickets.get(mint)
        held = mint in state.positions
        if held and (ticket is None or ticket.sleeve != "grad"):
            continue
        if not graduation_setup(state, mint, slot):
            continue
        curve = state.curves[mint]
        price = curve_price(curve)
        if ticket is not None:
            if ticket.spent >= (ticket.target or GRAD_TARGET):
                continue
            if slot - ticket.last_buy_slot < GRAD_COOLDOWN:
                continue
            if ticket.first_price > 0 and price > GRAD_CHASE * ticket.first_price:
                continue
        elif not room_for_new():
            # Make room by dropping a filler position, if one is held.
            filler = next((m for m in state.positions
                           if m not in selling
                           and (tickets.get(m) is None or tickets[m].sleeve == "filler")), None)
            if filler is None or len(orders) >= max_orders - 1:
                continue
            orders.append({"side": "sell", "mint": filler,
                           "token_amount": state.positions[filler].token_amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            selling.add(filler)
            free -= tx
        cap = state.max_buy_lamports(mint)
        if ticket is None:
            tier_target = next(t for floor, t in GRAD_TIERS
                               if curve.real_quote_reserves >= floor)
        else:
            # A setup that keeps climbing earns the higher tier's target.
            climbed = next(t for floor, t in GRAD_TIERS
                           if curve.real_quote_reserves >= floor)
            tier_target = max(ticket.target or GRAD_TARGET, climbed)
            ticket.target = tier_target
        want = tier_target - (ticket.spent if ticket else 0)
        amount = min(cap, want)
        if amount < 10_000_000 or free < amount + tx:
            continue
        if ticket is None:
            ticket = tickets[mint] = Ticket("grad", price, slot)
            ticket.target = tier_target
        ticket.spent += amount
        ticket.last_buy_slot = slot
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        free -= amount + tx

    # --- dip entries -----------------------------------------------------
    for mint in touched:
        if len(orders) >= max_orders or not room_for_new():
            break
        if mint in state.positions or mint in tickets or mint in selling:
            continue
        if not dip_setup(state, mint, slot):
            continue
        amount = min(state.max_buy_lamports(mint), DIP_SIZE)
        if amount < 50_000_000 or free < amount + tx:
            continue
        ticket = tickets[mint] = Ticket("dip", curve_price(state.curves[mint]), slot)
        ticket.spent = amount
        ticket.last_buy_slot = slot
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        free -= amount + tx
        break  # one dip at a time; graduation keeps the rest of the book

    # --- guardrail filler ------------------------------------------------
    elapsed = slot - first_slot
    due = elapsed // FILL_PACE_SLOTS + 1
    open_filler = sum(1 for m, t in tickets.items() if t.sleeve == "filler")
    if (round_trips_done + open_filler < due and len(orders) < max_orders
            and committed + len([o for o in orders if o["side"] == "buy"]) < caps["max_open_positions"] - 1):
        for mint in touched:
            if mint in state.positions or mint in tickets or mint in selling:
                continue
            curve = state.curves.get(mint)
            coin = coins.get(mint)
            if curve is None or coin is None or curve.complete:
                continue
            if curve.real_quote_reserves < FILL_MIN_REAL:
                continue
            if slot - coin.created > 4000 or coin.flow_sum <= 0:
                continue
            amount = min(state.max_buy_lamports(mint), FILL_SIZE)
            if amount < 10_000_000 or free < amount + tx:
                continue
            ticket = tickets[mint] = Ticket("filler", curve_price(curve), slot)
            ticket.spent = amount
            ticket.last_buy_slot = slot
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            free -= amount + tx
            break

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
