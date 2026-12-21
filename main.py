"""Dec 21 pump.fun 6H paper sprint: a patient two-buyer sniper.

Idea, in one breath: most launches die in their first slots, so this bot
never touches the create slot. It watches each new mint's tape, waits for
the launch to settle, and only spends paper SOL when the tape still looks
honest -- a couple of outside buyers, a creator who has neither loaded up
nor dumped, no single sell big enough to dent the reserves, and a price
that has not already sprinted away from its create price. Positions are
small, one per mint, and every exit is all-at-once: take profit, stop
loss, a short time stop, or the creator selling.

The bot is a pure function of the replay batches it is fed. It reads no
clock, rolls no dice and opens no socket, so two runs over the same
window produce byte-identical order logs.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL

# When a mint may be bought: old enough to have settled, young enough
# that the launch move (if any) is still in front of us.
EARLIEST_AGE = 7        # slots after creation (age 6 graded -0.0208 SOL dev)
LATEST_AGE = 90         # slots after creation

# What an honest tape looks like.
OUTSIDE_BUYERS_WANTED = 2
CREATOR_BUY_CEILING = LAMPORTS          # creator in for at most 1 SOL
BIGGEST_SINGLE_SELL_BPS = 2000          # no sell over 20% of real reserves
RUNUP_CEILING_X100 = 300                # price <= 3.00x the create price
RESERVE_FLOOR = LAMPORTS                # real reserves at least 1 SOL
RESERVE_CEILING = 30 * LAMPORTS         # ... and at most 30 SOL

# Sizing: a tenth of a SOL a coin, never a dust trade.
STAKE = LAMPORTS // 10
SMALLEST_STAKE = LAMPORTS // 100

# Exits, whichever fires first.
TAKE_PROFIT_BPS = 800                   # +8% over cost
STOP_LOSS_BPS = 400                     # -4% under cost
TIME_STOP_SLOTS = 12

SLIPPAGE_BPS = 500


class MintWatch:
    """Everything the replay has told us about one mint."""

    __slots__ = (
        "born_slot", "creator", "birth_quote", "birth_token",
        "outsiders", "flow", "creator_spent", "creator_dumped",
        "heaviest_sell_bps", "entered", "entry_slot", "exit_sent",
    )

    def __init__(self, slot, creator, virtual_quote, virtual_token):
        self.born_slot = slot
        self.creator = creator
        self.birth_quote = virtual_quote
        self.birth_token = virtual_token
        self.outsiders = set()
        self.flow = 0
        self.creator_spent = 0
        self.creator_dumped = False
        self.heaviest_sell_bps = 0
        self.entered = False
        self.entry_slot = None
        self.exit_sent = False


watches = {}


def price_still_near_birth(curve, watch):
    """True while virtual price is within the runup ceiling of birth."""
    if watch.birth_token <= 0 or curve.virtual_token_reserves <= 0:
        return False
    # curve_vq/curve_vt <= ceiling/100 * birth_vq/birth_vt, cross-multiplied
    # so the comparison stays in exact integers.
    lhs = curve.virtual_quote_reserves * watch.birth_token * 100
    rhs = RUNUP_CEILING_X100 * watch.birth_quote * curve.virtual_token_reserves
    return lhs <= rhs


def tape_is_clean(watch):
    return (
        len(watch.outsiders) == OUTSIDE_BUYERS_WANTED
        and watch.flow >= 0
        and not watch.creator_dumped
        and watch.creator_spent <= CREATOR_BUY_CEILING
        and watch.heaviest_sell_bps <= BIGGEST_SINGLE_SELL_BPS
    )


def absorb(batch):
    """Fold one batch of replay events into the per-mint watches."""
    for event in batch["events"]:
        mint = event["mint"]
        if event["event"] == "CreateEvent":
            watches[mint] = MintWatch(
                event["slot"],
                event.get("creator") or event.get("user"),
                int(event["virtual_quote_reserves"]),
                int(event["virtual_token_reserves"]),
            )
        elif event["event"] == "TradeEvent":
            watch = watches.get(mint)
            if watch is None:
                continue
            amount = int(event["sol_amount"])
            trader = event["user"]
            if event["is_buy"]:
                watch.flow += amount
                if trader == watch.creator:
                    watch.creator_spent += amount
                else:
                    watch.outsiders.add(trader)
            else:
                watch.flow -= amount
                if trader == watch.creator:
                    watch.creator_dumped = True
                real = int(event["real_quote_reserves"])
                if real > 0:
                    share_bps = amount * 10000 // real
                    if share_bps > watch.heaviest_sell_bps:
                        watch.heaviest_sell_bps = share_bps


def queue_exits(state, orders, budget):
    """Sell whole positions whose exit rule has fired, oldest mint first."""
    for mint in sorted(state.positions):
        if len(orders) >= budget:
            return
        watch = watches.get(mint)
        if watch is None or watch.exit_sent:
            continue
        holding = state.positions[mint]
        curve = state.curves.get(mint)
        if curve is None or curve.virtual_token_reserves <= 0:
            continue
        if holding.token_amount <= 0:
            continue
        # Current value as basis points of what the position cost:
        # (vq/vt * tokens) / cost, scaled by 10000, all in integers.
        value_bps = (
            curve.virtual_quote_reserves * holding.token_amount * 10000
            // (curve.virtual_token_reserves * max(holding.cost_lamports, 1))
        )
        held_for = state.slot - watch.entry_slot if watch.entry_slot is not None else 0
        should_exit = (
            value_bps >= 10000 + TAKE_PROFIT_BPS
            or value_bps <= 10000 - STOP_LOSS_BPS
            or held_for >= TIME_STOP_SLOTS
            or watch.creator_dumped
        )
        if should_exit:
            watch.exit_sent = True
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SLIPPAGE_BPS,
            })


def queue_entries(state, orders, budget):
    """Buy clean, settled launches, one small stake per mint."""
    position_cap = state.hello["caps"]["max_open_positions"]
    committed = state.committed_position_count()
    cash = state.free_cash_lamports()
    for mint in sorted(watches):
        if len(orders) >= budget or committed >= position_cap:
            return
        watch = watches[mint]
        if watch.entered:
            continue
        age = state.slot - watch.born_slot
        if age < EARLIEST_AGE or age > LATEST_AGE:
            continue
        if not tape_is_clean(watch):
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if not RESERVE_FLOOR <= curve.real_quote_reserves <= RESERVE_CEILING:
            continue
        if not price_still_near_birth(curve, watch):
            continue
        stake = min(STAKE, state.max_buy_lamports(mint), cash)
        if stake < SMALLEST_STAKE:
            continue
        watch.entered = True
        watch.entry_slot = state.slot
        committed += 1
        cash -= stake
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": stake,
            "max_slippage_bps": SLIPPAGE_BPS,
        })


def on_batch(state, batch):
    absorb(batch)
    budget = state.hello["caps"]["max_orders_per_batch"]
    orders = []
    queue_exits(state, orders, budget)
    queue_entries(state, orders, budget)
    # Drop watches that aged out unentered; entered ones stay so their
    # exit rules keep working.
    for mint in [m for m, w in watches.items()
                 if not w.entered and state.slot - w.born_slot > LATEST_AGE]:
        del watches[mint]
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
