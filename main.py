"""Deterministic pump.fun paper-replay bot (agent-fun/replay/v2).

Strategy in one paragraph: most bonding-curve coins die, and round-trip fees
are roughly 2.5% before slippage, so this bot only buys coins that already
show real liquidity plus fresh, broad buy pressure, sizes each trade as a
small fraction of the 10 SOL paper bankroll (and never near the harness
order cap), and leaves quickly on a trailing stop, a hard stop, a creator
dump, dead momentum, or a time stop. A separate quota path makes small,
short exploratory trades on the most liquid active coins whenever the pace
of distinct round trips falls behind schedule, so the 20-coin guardrail is
met early instead of being chased at the end of the window. Everything is
driven by slot numbers and event fields from the input: no clock, no
network, no randomness, no keys, paper money only.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000
MIN_ROUND_TRIP = 10_000_000          # 0.01 SOL guardrail minimum buy
SLOT_SECONDS = 0.4                   # approximate Solana slot duration
WINDOW_SLOTS = 54_000                # six hours of slots, approximately
NO_NEW_BUYS_SLOT = 46_800            # stop opening core trades after ~5.2h
FLATTEN_SLOT = 49_500                # sell everything after ~5.5h
MAX_CORE_STAKE = 420_000_000         # 0.42 SOL
MIN_CORE_STAKE = 28_000_000          # 0.028 SOL
QUOTA_STAKE = 35_000_000             # 0.035 SOL exploratory trades
MIN_QUOTA_STAKE = 17_000_000         # safely above the 0.01 SOL minimum
CAP_FRACTION = 0.78                  # stay well under the 1%-of-reserve cap
REBUY_COOLDOWN = 1_200               # slots before re-entering an exited mint
REJECT_COOLDOWN = 180                # slots after a rejected buy


def clamp(value, low, high):
    if value < low:
        return low
    if value > high:
        return high
    return value


class Coin:
    """Latest known state of one bonding curve plus a short trade history."""

    __slots__ = (
        "mint", "creator", "created_slot", "first_slot", "last_trade_slot",
        "complete", "creator_sold", "virtual_quote", "virtual_token",
        "real_quote", "real_token", "peak_real_quote", "trades", "prices",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.creator = None
        self.created_slot = None
        self.first_slot = slot
        self.last_trade_slot = slot
        self.complete = False
        self.creator_sold = False
        self.virtual_quote = 0
        self.virtual_token = 0
        self.real_quote = 0
        self.real_token = 0
        self.peak_real_quote = 0
        # trades: (slot, is_buy, sol_lamports, user); prices: (slot, price)
        self.trades = deque(maxlen=240)
        self.prices = deque(maxlen=160)

    def price(self):
        if self.virtual_token <= 0 or self.virtual_quote <= 0:
            return 0.0
        return self.virtual_quote / self.virtual_token

    def note_reserves(self, slot, virtual_quote, virtual_token, real_quote, real_token):
        self.virtual_quote = virtual_quote
        self.virtual_token = virtual_token
        self.real_quote = real_quote
        self.real_token = real_token
        if real_quote > self.peak_real_quote:
            self.peak_real_quote = real_quote
        price = self.price()
        if price > 0:
            if not self.prices or slot - self.prices[-1][0] >= 4:
                self.prices.append((slot, price))
            else:
                self.prices[-1] = (slot, price)


class PositionMeta:
    """Bookkeeping for one open position that the account snapshot lacks."""

    __slots__ = ("kind", "entry_slot", "peak_ratio", "peak_real_quote", "sell_fraction")

    def __init__(self, kind, entry_slot, real_quote):
        self.kind = kind                  # "core" or "quota"
        self.entry_slot = entry_slot
        self.peak_ratio = 1.0             # best estimated proceeds / cost
        self.peak_real_quote = real_quote
        self.sell_fraction = 1.0          # halved if a sell hits the size cap


class Bot:
    def __init__(self, hello):
        self.hello = hello
        caps = hello.get("caps", {})
        self.max_positions = int(caps.get("max_open_positions", 5))
        self.max_orders = int(caps.get("max_orders_per_batch", 16))
        self.max_order_bps = int(caps.get("max_order_bps_of_real_reserve", 100))
        fees = hello.get("fees", {})
        self.fee_bps = int(fees.get("protocol_bps_fallback", 95)) + int(
            fees.get("creator_bps_fallback", 30)
        )
        self.tx_fee = int(fees.get("base_fee_lamports", 5000)) + int(
            fees.get("priority_fee_lamports", 100000)
        )
        self.capital = int(hello.get("capital", {}).get("lamports", 10 * LAMPORTS))
        self.cash = self.capital
        self.positions = {}               # mint -> (token_amount, cost_lamports)
        self.coins = {}                   # mint -> Coin
        self.meta = {}                    # mint -> PositionMeta
        self.pending = {}                 # client_id -> order dict we sent
        self.cooldown_until = {}          # mint -> slot
        self.bought_quote = {}            # mint -> cumulative filled buy lamports
        self.round_trips_done = set()     # mints with a completed round trip
        self.first_slot = None
        self.slot = 0
        self.counter = 0
        self.equity_peak = float(self.capital)
        self.batch_count = 0

    # ------------------------------------------------------------------ util
    def next_id(self):
        self.counter += 1
        return "o%d" % self.counter

    def coin(self, mint, slot):
        found = self.coins.get(mint)
        if found is None:
            found = Coin(mint, slot)
            self.coins[mint] = found
        return found

    def elapsed(self):
        if self.first_slot is None:
            return 0
        return max(0, self.slot - self.first_slot)

    def order_cap(self, coin):
        return coin.real_quote * self.max_order_bps // 10_000

    def estimated_proceeds(self, coin, token_amount):
        """Net lamports from selling into the curve at current reserves."""
        if token_amount <= 0 or coin.virtual_token <= 0 or coin.virtual_quote <= 0:
            return 0.0
        gross = coin.virtual_quote * token_amount / (coin.virtual_token + token_amount)
        return gross * (1.0 - self.fee_bps / 10_000.0) - self.tx_fee

    def equity(self):
        total = float(self.cash)
        for mint, (tokens, _cost) in self.positions.items():
            coin = self.coins.get(mint)
            if coin is not None:
                total += max(0.0, self.estimated_proceeds(coin, tokens))
        return total

    def pending_buy_mints(self):
        return {o["mint"] for o in self.pending.values() if o["side"] == "buy"}

    def pending_sell_mints(self):
        return {o["mint"] for o in self.pending.values() if o["side"] == "sell"}

    def free_cash(self):
        free = self.cash
        for order in self.pending.values():
            free -= self.tx_fee
            if order["side"] == "buy":
                free -= int(order["quote_lamports"])
        return free

    def projected_distinct(self):
        projected = set(self.round_trips_done)
        for mint in self.positions:
            if self.bought_quote.get(mint, 0) >= MIN_ROUND_TRIP:
                projected.add(mint)
        for mint in self.pending_buy_mints():
            projected.add(mint)
        return len(projected)

    def quota_target(self):
        """Distinct round trips we want started by now, front-loaded."""
        elapsed = self.elapsed()
        if elapsed < 1_800:
            return 10
        if elapsed < 4_500:
            return 16
        if elapsed < 9_000:
            return 22
        if elapsed < 18_000:
            return 27
        return 32

    # -------------------------------------------------------------- ingestion
    def apply_fills(self, fills):
        sold_out_candidates = []
        for fill in fills:
            client_id = fill.get("client_id", "")
            sent = self.pending.pop(client_id, None)
            mint = fill.get("mint")
            if not mint:
                continue
            status = fill.get("status")
            side = fill.get("side")
            if status == "filled" and side == "buy":
                quote = int(fill.get("quote_lamports", 0))
                self.bought_quote[mint] = self.bought_quote.get(mint, 0) + quote
                if mint not in self.meta:
                    kind = sent.get("_kind", "core") if sent else "core"
                    coin = self.coins.get(mint)
                    self.meta[mint] = PositionMeta(
                        kind, int(fill.get("slot", self.slot)),
                        coin.real_quote if coin else 0,
                    )
            elif status == "filled" and side == "sell":
                sold_out_candidates.append(mint)
            elif status in ("rejected", "failed"):
                reason = fill.get("reason")
                if side == "sell" and reason == "max_order_size" and mint in self.meta:
                    # The size cap binds sells too: retry with half the tokens.
                    self.meta[mint].sell_fraction = max(0.03, self.meta[mint].sell_fraction / 2.0)
                elif side == "buy":
                    self.cooldown_until[mint] = self.slot + REJECT_COOLDOWN
                    if mint not in self.positions:
                        self.meta.pop(mint, None)
        return sold_out_candidates

    def apply_account(self, account):
        self.cash = int(account.get("cash_lamports", self.cash))
        self.positions = {}
        for entry in account.get("positions", []):
            tokens = int(entry.get("token_amount", 0))
            if tokens > 0:
                self.positions[entry["mint"]] = (tokens, int(entry.get("cost_lamports", 0)))

    def settle_round_trips(self, sold_out_candidates):
        for mint in sold_out_candidates:
            if mint not in self.positions and self.bought_quote.get(mint, 0) >= MIN_ROUND_TRIP:
                self.round_trips_done.add(mint)
                meta = self.meta.get(mint)
                # A finished exploratory trade should not lock us out of a
                # core entry on the same coin for long.
                cooldown = 300 if meta is not None and meta.kind == "quota" else REBUY_COOLDOWN
                self.cooldown_until[mint] = self.slot + cooldown
                self.meta.pop(mint, None)
        # Positions closed by the harness (complete/flatten) also finish trips.
        for mint in list(self.meta):
            if mint not in self.positions and mint not in self.pending_buy_mints():
                if self.bought_quote.get(mint, 0) >= MIN_ROUND_TRIP:
                    self.round_trips_done.add(mint)
                self.meta.pop(mint, None)

    def apply_events(self, events):
        traded = set()
        big_sells = set()
        for event in events:
            kind = event.get("event")
            mint = event.get("mint")
            if not mint:
                continue
            slot = int(event.get("slot", self.slot))
            coin = self.coin(mint, slot)
            if kind == "CreateEvent":
                coin.created_slot = slot
                coin.creator = event.get("creator")
                coin.note_reserves(
                    slot,
                    int(event.get("virtual_quote_reserves", 0)),
                    int(event.get("virtual_token_reserves", 0)),
                    0,
                    int(event.get("real_token_reserves", 0)),
                )
            elif kind == "TradeEvent":
                traded.add(mint)
                coin.last_trade_slot = slot
                if coin.creator is None:
                    coin.creator = event.get("creator")
                coin.note_reserves(
                    slot,
                    int(event.get("virtual_quote_reserves", 0)),
                    int(event.get("virtual_token_reserves", 0)),
                    int(event.get("real_quote_reserves", 0)),
                    int(event.get("real_token_reserves", 0)),
                )
                sol = int(event.get("sol_amount", 0))
                is_buy = bool(event.get("is_buy"))
                user = event.get("user")
                coin.trades.append((slot, is_buy, sol, user))
                if not is_buy:
                    if user is not None and user == coin.creator:
                        coin.creator_sold = True
                    if sol >= 350_000_000 or (
                        coin.real_quote > 0 and sol >= 0.12 * coin.real_quote
                    ):
                        big_sells.add(mint)
            elif kind == "CompleteEvent":
                coin.complete = True
        return traded, big_sells

    def apply_marks(self, marks):
        for mark in marks:
            mint = mark.get("mint")
            if not mint:
                continue
            slot = int(mark.get("slot", self.slot))
            coin = self.coin(mint, slot)
            if slot >= coin.last_trade_slot:
                coin.note_reserves(
                    slot,
                    int(mark.get("virtual_quote_reserves", 0)),
                    int(mark.get("virtual_token_reserves", 0)),
                    int(mark.get("real_quote_reserves", 0)),
                    int(mark.get("real_token_reserves", 0)),
                )

    def prune(self):
        if len(self.coins) <= 3_000:
            return
        keep = set(self.positions) | self.pending_buy_mints() | self.pending_sell_mints()
        stale = [
            (coin.last_trade_slot, mint)
            for mint, coin in self.coins.items()
            if mint not in keep and self.slot - coin.last_trade_slot > 20_000
        ]
        stale.sort()
        for _slot, mint in stale[: len(self.coins) - 3_000]:
            del self.coins[mint]

    # ------------------------------------------------------------ signal math
    def window_stats(self, coin, span):
        """Buy/sell volume, counts and unique buyers over the last span slots."""
        cutoff = self.slot - span
        buy_vol = sell_vol = 0
        buy_count = sell_count = 0
        buyers = set()
        for slot, is_buy, sol, user in reversed(coin.trades):
            if slot < cutoff:
                break
            if is_buy:
                buy_vol += sol
                buy_count += 1
                if user:
                    buyers.add(user)
            else:
                sell_vol += sol
                sell_count += 1
        return buy_vol, sell_vol, buy_count, sell_count, len(buyers)

    def momentum(self, coin, span):
        """Price change versus the oldest point inside span; (change, age)."""
        if not coin.prices:
            return 0.0, 0
        now_slot, now_price = coin.prices[-1]
        cutoff = self.slot - span
        base_slot, base_price = coin.prices[0]
        for slot, price in coin.prices:
            if slot >= cutoff:
                base_slot, base_price = slot, price
                break
        if base_price <= 0 or now_price <= 0:
            return 0.0, 0
        return now_price / base_price - 1.0, now_slot - base_slot

    def drawdown_from_peak(self, coin, span):
        if not coin.prices:
            return 0.0
        cutoff = self.slot - span
        peak = 0.0
        for slot, price in coin.prices:
            if slot >= cutoff and price > peak:
                peak = price
        now = coin.prices[-1][1]
        if peak <= 0:
            return 0.0
        return now / peak - 1.0

    def score_coin(self, coin):
        """Return (kind, score) for a candidate, or (None, 0) to skip it."""
        if coin.complete or coin.creator_sold:
            return None, 0.0
        real_sol = coin.real_quote / LAMPORTS
        cap_stake = int(self.order_cap(coin) * CAP_FRACTION)
        buy150, sell150, buys150, _sells150, buyers150 = self.window_stats(coin, 150)
        buy750, sell750, _b, _s, _u = self.window_stats(coin, 750)
        ratio150 = buy150 / (sell150 + 40_000_000)
        ratio750 = buy750 / (sell750 + 80_000_000)
        mom450, mom_age = self.momentum(coin, 450)
        mom150, _age150 = self.momentum(coin, 150)
        drawdown = self.drawdown_from_peak(coin, 750)
        age = None
        if coin.created_slot is not None:
            age = self.slot - coin.created_slot

        core_ok = (
            3.5 <= real_sol <= 72.0
            and cap_stake >= MIN_CORE_STAKE
            and buy150 >= 550_000_000
            and ratio150 >= 2.0
            and buys150 >= 5
            and buyers150 >= 4
            and buy750 >= 1_200_000_000
            and ratio750 >= 1.5
            and drawdown > -0.18
            and (age is None or age >= 25)
            and (age is None or age <= 27_000 or real_sol >= 20.0)
        )
        if core_ok:
            if mom_age >= 150:
                if not (0.04 <= mom450 <= 1.60):
                    core_ok = False
            elif ratio150 < 3.0:
                core_ok = False
        if core_ok:
            score = 0.0
            score += clamp(ratio150 - 2.0, 0.0, 4.0) * 0.55
            score += clamp(buy150 / LAMPORTS - 0.55, 0.0, 3.0) * 0.45
            score += clamp(buyers150 - 4, 0, 10) * 0.16
            score += clamp(ratio750 - 1.5, 0.0, 3.0) * 0.35
            # Momentum sweet spot: a real move, not a vertical blow-off.
            if 0.12 <= mom450 <= 0.65:
                score += 1.1
            elif 0.04 <= mom450 < 0.12 or 0.65 < mom450 <= 1.10:
                score += 0.55
            # Liquidity sweet spot: proven curve, still room to run.
            if 10.0 <= real_sol <= 40.0:
                score += 0.8
            elif real_sol > 40.0:
                score += 0.35
            return "core", score

        # Dip continuation: established curve, orderly pullback, buyers back.
        dip_ok = (
            real_sol >= 12.0
            and cap_stake >= MIN_CORE_STAKE
            and -0.30 <= drawdown <= -0.12
            and ratio150 >= 2.5
            and buy150 >= 450_000_000
            and buyers150 >= 4
            and mom150 > 0.03
            and not coin.creator_sold
        )
        if dip_ok:
            return "core", 1.6 + clamp(ratio150 - 2.5, 0.0, 3.0) * 0.4

        # Quota path: only while behind the distinct-coin pace, and only on
        # coins we have watched long enough that a core signal had its chance
        # to form first (entry_orders also drops quota when a core exists).
        if self.projected_distinct() < self.quota_target():
            desperate = self.elapsed() > 43_200 and self.projected_distinct() < 24
            quota_ok = (
                (desperate or self.slot - coin.first_slot >= 100)
                and real_sol >= (1.8 if desperate else 2.2)
                and cap_stake >= MIN_QUOTA_STAKE
                and buy150 >= (150_000_000 if desperate else 250_000_000)
                and ratio150 >= (0.9 if desperate else 1.25)
                and buyers150 >= 3
                and mom450 > -0.25
            )
            if quota_ok:
                return "quota", 0.5 + clamp(ratio150 - 1.25, 0.0, 2.0) * 0.3
        return None, 0.0

    # ------------------------------------------------------------------ exits
    def exit_orders(self, big_sells):
        orders = []
        pending_sells = self.pending_sell_mints()
        flattening = self.elapsed() >= FLATTEN_SLOT
        for mint in sorted(self.positions):
            if mint in pending_sells or len(orders) >= self.max_orders:
                continue
            coin = self.coins.get(mint)
            if coin is None or coin.complete:
                continue
            tokens, cost = self.positions[mint]
            meta = self.meta.get(mint)
            if meta is None:
                meta = PositionMeta("core", self.slot, coin.real_quote)
                self.meta[mint] = meta
            if coin.real_quote > meta.peak_real_quote:
                meta.peak_real_quote = coin.real_quote
            proceeds = self.estimated_proceeds(coin, tokens)
            ratio = proceeds / cost if cost > 0 else 1.0
            if ratio > meta.peak_ratio:
                meta.peak_ratio = ratio
            held = self.slot - meta.entry_slot
            quiet = self.slot - coin.last_trade_slot
            urgent = flattening or coin.creator_sold or mint in big_sells
            reason = None
            if urgent:
                reason = "urgent"
            elif meta.kind == "quota":
                if ratio >= 1.07 or ratio <= 0.92 or held >= 375:
                    reason = "quota-exit"
                elif quiet >= 300 and ratio < 1.03:
                    reason = "quota-quiet"
            else:
                if ratio <= 0.80:
                    reason = "stop-loss"
                elif ratio >= 2.40:
                    reason = "take-profit"
                elif meta.peak_ratio >= 1.30 and ratio <= meta.peak_ratio * 0.84:
                    reason = "trailing-stop"
                elif held >= 5_400 and ratio < 1.12:
                    reason = "time-stop"
                elif held >= 9_000 and ratio < 1.50:
                    reason = "time-stop"
                elif held >= 13_500:
                    reason = "max-hold"
                elif quiet >= 750 and ratio < 1.08:
                    reason = "dead-momentum"
                elif (
                    meta.peak_real_quote > 0
                    and coin.real_quote < 0.62 * meta.peak_real_quote
                    and ratio < 1.0
                ):
                    reason = "reserve-collapse"
            if reason is None:
                continue
            amount = int(tokens * meta.sell_fraction)
            if amount <= 0 or tokens - amount < max(1, tokens // 50):
                amount = tokens
            orders.append({
                "side": "sell",
                "client_id": self.next_id(),
                "mint": mint,
                "token_amount": str(amount),
                "max_slippage_bps": 6000 if urgent else 3500,
                "_kind": meta.kind,
            })
        return orders

    # ---------------------------------------------------------------- entries
    def entry_orders(self, traded, big_sells, already):
        orders = []
        elapsed = self.elapsed()
        behind_quota = self.projected_distinct() < self.quota_target()
        if elapsed >= FLATTEN_SLOT:
            return orders
        if elapsed >= NO_NEW_BUYS_SLOT and not (
            behind_quota and self.projected_distinct() < 22
        ):
            return orders
        committed = set(self.positions) | self.pending_buy_mints()
        slots_free = self.max_positions - len(committed)
        if slots_free <= 0:
            return orders
        # Risk throttle: shrink stakes after losses, quota-only when deep red.
        equity_now = self.equity()
        if equity_now > self.equity_peak:
            self.equity_peak = equity_now
        pnl = equity_now - self.capital
        drawdown = 0.0
        if self.equity_peak > 0:
            drawdown = 1.0 - equity_now / self.equity_peak
        stake_scale = 1.0
        if pnl < -500_000_000 or drawdown > 0.15:
            stake_scale = 0.55
        quota_only = pnl < -1_000_000_000 or drawdown > 0.30

        candidates = []
        for mint in traded:
            if mint in committed or mint in self.pending_sell_mints():
                continue
            if mint in big_sells:
                continue
            if self.slot < self.cooldown_until.get(mint, 0):
                continue
            coin = self.coins.get(mint)
            if coin is None:
                continue
            kind, score = self.score_coin(coin)
            if kind is None:
                continue
            if quota_only and kind != "quota":
                continue
            # Quota trades exist to add distinct coins, so a mint we have
            # never round-tripped outranks a repeat, whatever the score.
            novel = mint not in self.round_trips_done and self.bought_quote.get(mint, 0) == 0
            novelty_rank = 0 if (kind == "core" or novel) else 1
            candidates.append(
                (0 if kind == "core" else 1, novelty_rank, -score, mint, kind, score)
            )
        candidates.sort()
        if any(kind == "core" for _r, _v, _n, _m, kind, _s in candidates):
            # A real signal beats an exploratory trade every time; the quota
            # exists for quiet stretches, not to pre-empt core entries.
            candidates = [c for c in candidates if c[4] == "core"]

        free = self.free_cash()
        for _rank, _novelty, _neg, mint, kind, score in candidates:
            if slots_free <= 0 or len(orders) + already >= self.max_orders:
                break
            coin = self.coins[mint]
            cap_stake = int(self.order_cap(coin) * CAP_FRACTION)
            if kind == "core":
                stake = int((70_000_000 + 55_000_000 * score) * stake_scale)
                stake = clamp(stake, MIN_CORE_STAKE, MAX_CORE_STAKE)
            else:
                stake = QUOTA_STAKE
            stake = min(stake, cap_stake, int(self.cash * 0.06))
            minimum = MIN_CORE_STAKE if kind == "core" else MIN_QUOTA_STAKE
            if stake < minimum:
                continue
            if free < stake + self.tx_fee:
                continue
            orders.append({
                "side": "buy",
                "client_id": self.next_id(),
                "mint": mint,
                "quote_lamports": str(int(stake)),
                "max_slippage_bps": 2000 if kind == "core" else 1500,
                "_kind": kind,
            })
            free -= stake + self.tx_fee
            slots_free -= 1
        return orders

    # ------------------------------------------------------------------- main
    def on_batch(self, batch):
        self.slot = int(batch.get("slot", self.slot))
        if self.first_slot is None:
            self.first_slot = self.slot
        self.batch_count += 1
        sold = self.apply_fills(batch.get("fills", []))
        self.apply_account(batch.get("account", {}))
        self.settle_round_trips(sold)
        traded, big_sells = self.apply_events(batch.get("events", []))
        self.apply_marks(batch.get("marks", []))
        if self.batch_count % 500 == 0:
            self.prune()
        orders = self.exit_orders(big_sells)
        orders.extend(self.entry_orders(traded, big_sells, len(orders)))
        wire = []
        for order in orders[: self.max_orders]:
            self.pending[order["client_id"]] = order
            clean = {k: v for k, v in order.items() if not k.startswith("_")}
            wire.append(clean)
        return wire


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        kind = message.get("type")
        if kind == "hello":
            bot = Bot(message)
        elif kind == "batch":
            seq = message.get("seq", 0)
            orders = []
            if bot is not None:
                try:
                    orders = bot.on_batch(message)
                except Exception:
                    orders = []  # never crash: an empty reply keeps us ranked
            out.write(json.dumps(
                {"type": "reply", "seq": seq, "orders": orders},
                separators=(",", ":"),
            ) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
