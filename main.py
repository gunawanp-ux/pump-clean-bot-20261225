#!/usr/bin/env python3
"""Clean, conservative pump.fun paper bot (agent-fun/replay/v2).

Philosophy: survival first. Only coins that already hold several SOL
of real reserve, trade often, attract many distinct buyers and show
one-sided recent flow are bought, in small size, and profits are
banked early with a tight trailing stop. The 20-coin round-trip
guardrail is tracked against elapsed window time; filters relax in
steps (with smaller size) only if the pace falls behind.
Deterministic NDJSON in/out, no network, no randomness.
"""
import json
import math
import sys

SOL = 1_000_000_000
WINDOW = 54_000            # slots in ~6 hours
MAX_POSITIONS = 4
TX_COST = 105_000          # lamports per transaction
ROUND_FEE = 0.0125         # protocol + creator fee fraction, approx


def new_coin(slot):
    return {
        "creator": None, "born": None, "seen": slot, "last": slot,
        "price": 0.0, "first_price": 0.0, "peak": 0.0,
        "ema_a": 0.0, "ema_b": 0.0, "trades": 0,
        "buy_vol": 0, "sell_vol": 0, "buyers": set(),
        "creator_sold": False, "real": 0,
        "flow_buy": 0.0, "flow_sell": 0.0, "flow_at": slot,
        "whale_sell_at": -10**9, "complete": False,
    }


class CleanBot:
    def __init__(self):
        self.coins = {}
        self.held = {}        # mint -> [entry_slot, stage, peak_ratio]
        self.positions = {}   # mint -> (tokens, cost)
        self.pending = {}     # client_id -> (side, mint)
        self.busy = set()     # mints with a pending order
        self.tried = set()
        self.bought = set()
        self.cash = 10 * SOL
        self.start_slot = None
        self.seq_counter = 0
        self.shortlist = {}

    def get(self, mint, slot):
        coin = self.coins.get(mint)
        if coin is None:
            coin = new_coin(slot)
            self.coins[mint] = coin
        return coin

    @staticmethod
    def quote_price(coin, virt_sol, virt_tok, real_sol):
        if virt_sol > 0 and virt_tok > 0:
            coin["price"] = virt_sol / virt_tok
            if not coin["first_price"]:
                coin["first_price"] = coin["price"]
                coin["ema_a"] = coin["ema_b"] = coin["price"]
            coin["peak"] = max(coin["peak"], coin["price"])
        if real_sol:
            coin["real"] = real_sol

    # ---------------- inbound state ----------------
    def apply_account(self, account):
        self.cash = int(account.get("cash_lamports", self.cash))
        self.positions = {
            p["mint"]: (int(p["token_amount"]), int(p["cost_lamports"]))
            for p in account.get("positions", [])
        }
        for mint in list(self.held):
            if mint not in self.positions and mint not in self.busy:
                del self.held[mint]

    def apply_fills(self, fills, slot):
        for fill in fills:
            pend = self.pending.pop(fill.get("client_id", ""), None)
            if pend:
                self.busy.discard(pend[1])
            mint = fill.get("mint")
            if fill.get("status") == "filled" and fill.get("side") == "buy":
                self.bought.add(mint)
                self.held.setdefault(mint, [slot, 0, 1.0])
            elif fill.get("side") == "buy":
                self.tried.add(mint)   # failed buys cost fees; move on

    # ---------------- market events ----------------
    def on_event(self, ev, batch_slot):
        mint = ev.get("mint")
        if not mint:
            return
        slot = int(ev.get("slot") or batch_slot)
        coin = self.get(mint, slot)
        coin["last"] = slot
        kind = ev.get("event")
        if kind == "CreateEvent":
            coin["creator"] = ev.get("creator") or ev.get("user")
            coin["born"] = slot
            self.quote_price(
                coin,
                int(ev.get("virtual_quote_reserves")
                    or ev.get("virtual_sol_reserves") or 0),
                int(ev.get("virtual_token_reserves") or 0), 0)
        elif kind == "CompleteEvent":
            coin["complete"] = True
        elif kind == "TradeEvent":
            if coin["creator"] is None:
                coin["creator"] = ev.get("creator")
            self.quote_price(
                coin,
                int(ev.get("virtual_quote_reserves")
                    or ev.get("virtual_sol_reserves") or 0),
                int(ev.get("virtual_token_reserves") or 0),
                int(ev.get("real_quote_reserves")
                    or ev.get("real_sol_reserves") or 0))
            if coin["price"] > 0:
                coin["ema_a"] += 0.12 * (coin["price"] - coin["ema_a"])
                coin["ema_b"] += 0.03 * (coin["price"] - coin["ema_b"])
            amount = int(ev.get("quote_amount")
                         or ev.get("sol_amount") or 0)
            decay = 0.5 ** (max(0, slot - coin["flow_at"]) / 900.0)
            coin["flow_buy"] *= decay
            coin["flow_sell"] *= decay
            coin["flow_at"] = slot
            coin["trades"] += 1
            if ev.get("is_buy"):
                coin["buy_vol"] += amount
                coin["flow_buy"] += amount
                if len(coin["buyers"]) < 200:
                    coin["buyers"].add(ev.get("user"))
            else:
                coin["sell_vol"] += amount
                coin["flow_sell"] += amount
                if ev.get("user") and ev.get("user") == coin["creator"]:
                    coin["creator_sold"] = True
                if coin["real"] and amount > 0.10 * coin["real"]:
                    coin["whale_sell_at"] = slot
            self.screen(mint, coin, slot)

    def on_mark(self, mark):
        coin = self.get(mark["mint"], int(mark.get("slot") or 0))
        self.quote_price(coin,
                         int(mark.get("virtual_quote_reserves") or 0),
                         int(mark.get("virtual_token_reserves") or 0),
                         int(mark.get("real_quote_reserves") or 0))

    # ---------------- entry screen ----------------
    def looseness(self, slot):
        if self.start_slot is None:
            return 0
        frac = (slot - self.start_slot) / WINDOW
        done = len(self.bought)
        if frac > 0.70 and done < 22:
            return 2
        if frac > 0.45 and done < 10:
            return 2
        if frac > 0.25 and done < 6:
            return 1
        return 0

    def screen(self, mint, coin, slot):
        if (mint in self.tried or mint in self.held or mint in self.busy
                or coin["complete"] or coin["creator_sold"]
                or coin["price"] <= 0):
            return
        pending_buys = sum(1 for s, _ in self.pending.values()
                           if s == "buy")
        if len(self.held) + pending_buys >= MAX_POSITIONS:
            return
        level = self.looseness(slot)
        real_sol = coin["real"] / SOL
        vol = coin["buy_vol"] + coin["sell_vol"]
        flow = coin["flow_buy"] + coin["flow_sell"]
        if vol <= 0 or flow <= 0:
            return
        buy_share = coin["buy_vol"] / vol
        flow_share = coin["flow_buy"] / flow
        extension = coin["price"] / coin["first_price"]
        age = slot - (coin["born"] if coin["born"] is not None
                      else coin["seen"])
        if level == 0:
            ok = (6.0 <= real_sol <= 60 and coin["trades"] >= 20
                  and len(coin["buyers"]) >= 10 and buy_share >= 0.62
                  and flow_share >= 0.66
                  and coin["flow_buy"] >= 0.7 * SOL
                  and 1.20 <= extension <= 3.2
                  and coin["ema_a"] > coin["ema_b"] * 1.03
                  and coin["price"] >= 0.85 * coin["peak"]
                  and coin["price"] <= 1.25 * coin["ema_a"]
                  and slot - coin["whale_sell_at"] > 900 and age >= 300)
        elif level == 1:
            ok = (3.0 <= real_sol <= 66 and coin["trades"] >= 14
                  and len(coin["buyers"]) >= 7 and buy_share >= 0.58
                  and flow_share >= 0.62
                  and coin["flow_buy"] >= 0.4 * SOL
                  and 1.10 <= extension <= 4.0
                  and coin["ema_a"] > coin["ema_b"] * 1.01
                  and coin["price"] >= 0.78 * coin["peak"]
                  and slot - coin["whale_sell_at"] > 450)
        else:
            ok = (1.5 <= real_sol <= 72 and coin["trades"] >= 9
                  and len(coin["buyers"]) >= 5 and buy_share >= 0.54
                  and flow_share >= 0.57 and extension >= 1.05
                  and coin["price"] >= 0.70 * coin["peak"])
        if not ok:
            return
        score = (1.3 * math.log(max(extension, 1.01))
                 + 2.6 * (flow_share - 0.5)
                 + 1.4 * (buy_share - 0.5)
                 + 0.30 * math.log1p(len(coin["buyers"]))
                 + 0.30 * math.log1p(real_sol)
                 - 0.8 * max(0.0, extension - 2.2))
        self.shortlist[mint] = (score, level)

    def entries(self, slot):
        orders = []
        pending_buys = sum(1 for s, _ in self.pending.values()
                           if s == "buy")
        room = MAX_POSITIONS - len(self.held) - pending_buys
        for mint, (score, level) in sorted(
                self.shortlist.items(), key=lambda kv: (-kv[1][0], kv[0])):
            if room <= 0:
                break
            coin = self.coins[mint]
            base = (0.20, 0.12, 0.06)[level]
            # Circuit breaker: after real losses, trade half size.
            equity = self.cash + sum(cost for _, cost
                                     in self.positions.values())
            if equity < 8.5 * SOL:
                base *= 0.5
            size_sol = base * min(1.2, max(0.65, 0.8 + 0.3 * score))
            size_sol = min(size_sol, 0.006 * coin["real"] / SOL,
                           self.cash / SOL * 0.25)
            lamports = int(size_sol * SOL)
            if lamports < 30_000_000:
                continue
            self.seq_counter += 1
            cid = "c%d" % self.seq_counter
            orders.append({"side": "buy", "client_id": cid, "mint": mint,
                           "quote_lamports": str(lamports),
                           "max_slippage_bps": 700})
            self.pending[cid] = ("buy", mint)
            self.busy.add(mint)
            self.tried.add(mint)
            self.cash -= lamports + TX_COST
            room -= 1
        return orders

    # ---------------- exits ----------------
    def exits(self, slot):
        orders = []
        elapsed = slot - self.start_slot if self.start_slot else 0
        for mint, meta in list(self.held.items()):
            if mint in self.busy or mint not in self.positions:
                continue
            tokens, cost = self.positions[mint]
            coin = self.coins.get(mint)
            if tokens <= 0 or cost <= 0:
                continue
            sell_frac = None
            slip = 1200
            if coin is None or coin["price"] <= 0:
                if elapsed > WINDOW - 2500:
                    sell_frac = 1.0
                else:
                    continue
            else:
                ratio = (tokens * coin["price"] * (1 - ROUND_FEE)
                         - TX_COST) / cost
                meta[2] = max(meta[2], ratio)
                held_for = slot - meta[0]
                if coin["complete"] or coin["creator_sold"]:
                    sell_frac, slip = 1.0, 3000
                elif ratio <= 0.82:
                    sell_frac, slip = 1.0, 2200
                elif meta[2] >= 1.30 and ratio <= meta[2] * 0.75:
                    sell_frac = 1.0
                elif ratio >= 2.5:
                    sell_frac = 1.0
                elif ratio >= 1.6 and meta[1] == 0:
                    sell_frac = 0.5
                elif slot - coin["last"] > 1800:
                    sell_frac = 1.0
                elif held_for > 6000 and ratio < 1.35:
                    sell_frac = 1.0
                elif held_for > 3000 and ratio < 1.08:
                    sell_frac = 1.0
                elif elapsed > WINDOW - 2500:
                    sell_frac = 1.0
            if sell_frac is None:
                continue
            amount = int(tokens * sell_frac)
            if amount <= 0:
                continue
            if sell_frac < 1.0:
                meta[1] = 1
            self.seq_counter += 1
            cid = "x%d" % self.seq_counter
            orders.append({"side": "sell", "client_id": cid, "mint": mint,
                           "token_amount": str(amount),
                           "max_slippage_bps": slip})
            self.pending[cid] = ("sell", mint)
            self.busy.add(mint)
        return orders

    def run(self):
        out = sys.stdout
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            kind = msg.get("type")
            if kind == "hello":
                capital = msg.get("capital", {}).get("lamports")
                if capital:
                    self.cash = int(capital)
                continue
            if kind == "done":
                break
            if kind != "batch":
                continue
            slot = int(msg.get("slot") or 0)
            if self.start_slot is None:
                self.start_slot = slot
            self.apply_account(msg.get("account", {}))
            self.apply_fills(msg.get("fills", []), slot)
            self.shortlist = {}
            for ev in msg.get("events", []):
                self.on_event(ev, slot)
            for mark in msg.get("marks", []):
                self.on_mark(mark)
            orders = (self.exits(slot) + self.entries(slot))[:16]
            if len(self.coins) > 7000:
                for mint in list(self.coins):
                    if (mint not in self.held
                            and slot - self.coins[mint]["last"] > 9000):
                        del self.coins[mint]
            out.write(json.dumps({"type": "reply",
                                  "seq": msg.get("seq", 0),
                                  "orders": orders}) + "\n")
            out.flush()


if __name__ == "__main__":
    CleanBot().run()
