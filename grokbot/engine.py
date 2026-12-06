#!/usr/bin/env python3
"""Grokbot — wide-open Kalshi PAPER trading engine, controlled by Grok.

Grok can trade manually; an optional auto strategy (strategy.json) also trades on its own.
Grok sends commands; this engine executes them against
LIVE Kalshi prices (public API, no key, no real money) and keeps score.

Commands (env CMD): refresh | buy | sell | close_all
  buy        TICKER SIDE(yes/no) CONTRACTS [MAX_PRICE] [NOTE]   -> fills at the live ask
  sell       TICKER [POSITION] [NOTE]                           -> sells at the live bid
  close_all  [NOTE]                                             -> sells every open position
Every run also settles positions whose markets have resolved and rebuilds:
  state.json, candidates.json, SCOREBOARD.md (read by Grok + the dashboard).
State is an append-only ledger of event files in ledger/, so runs never conflict.
"""
import glob, json, math, os, time, urllib.parse, urllib.request
from datetime import datetime, timezone

BASE = "https://api.elections.kalshi.com/trade-api/v2"
ROOT = os.path.dirname(os.path.abspath(__file__))
LEDGER = os.path.join(ROOT, "ledger")
BANKROLL = 100.0  # paper starting cash (tracked, not enforced)

ENV = lambda k, d="": (os.environ.get(k) or d).strip()
CMD = ENV("CMD", "refresh").lower()
TICKER = ENV("TICKER").upper()
SIDE = ENV("SIDE", "yes").lower()
NOTE = ENV("NOTE")[:300]
POSITION = ENV("POSITION")
RUN_ID = ENV("GITHUB_RUN_ID", str(int(time.time())))
try:
    CONTRACTS = max(1, int(float(ENV("CONTRACTS", "1"))))
except ValueError:
    CONTRACTS = 1
try:
    MAX_PRICE = float(ENV("MAX_PRICE", "0.99"))
except ValueError:
    MAX_PRICE = 0.99

def now():
    return datetime.now(timezone.utc)

def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")

def get(path):
    err = None
    for i in range(3):
        try:
            req = urllib.request.Request(BASE + path, headers={"User-Agent": "grokbot-paper/1.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.loads(r.read())
        except Exception as e:
            err = e
            time.sleep(1 + i)
    raise RuntimeError(f"GET {path} failed: {err}")

def market(ticker):
    d = get("/markets/" + urllib.parse.quote(ticker))
    return d.get("market", d)

def num(m, k):
    try:
        v = m.get(k)
        return float(v) if v not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0

def fee(price, contracts):
    """Kalshi taker fee: ceil(0.07 * C * P * (1-P)) cents."""
    return math.ceil(7 * contracts * price * (1 - price)) / 100.0 if 0 < price < 1 else 0.0

def minutes_left(m):
    ct = m.get("close_time")
    if not ct:
        return None
    return round((datetime.fromisoformat(ct.replace("Z", "+00:00")) - now()).total_seconds() / 60, 1)

def resolved(m):
    return m.get("result") in ("yes", "no")

# ── ledger ──────────────────────────────────────────────────────────────────
def load_ledger():
    events = []
    for p in sorted(glob.glob(os.path.join(LEDGER, "*.json"))):
        try:
            with open(p) as fh:
                events.append(json.load(fh))
        except Exception:
            pass
    return events

def write_event(name, ev):
    path = os.path.join(LEDGER, name + ".json")
    if os.path.exists(path):
        return False
    with open(path, "w") as fh:
        json.dump(ev, fh, indent=1, sort_keys=True)
    return True

def book():
    events = load_ledger()
    opens = {e["id"]: e for e in events if e.get("type") == "open"}
    closes = {e["position"]: e for e in events if e.get("type") == "close"}
    cmds = [e for e in events if e.get("type") == "cmd"]
    return opens, closes, cmds

def log_cmd(result, ok):
    write_event(f"cmd_{RUN_ID}", {"type": "cmd", "run_id": RUN_ID, "ts": iso(now()), "cmd": CMD,
                                  "ticker": TICKER, "side": SIDE, "contracts": CONTRACTS,
                                  "note": NOTE, "ok": ok, "result": result})
    print(("OK: " if ok else "REJECTED: ") + result)

# ── commands ────────────────────────────────────────────────────────────────
def do_buy():
    if not TICKER:
        return log_cmd("buy needs a ticker", False)
    if SIDE not in ("yes", "no"):
        return log_cmd("side must be yes or no", False)
    m = market(TICKER)
    if resolved(m) or (minutes_left(m) is not None and minutes_left(m) <= 0):
        return log_cmd(f"{TICKER} is closed", False)
    ask = num(m, f"{SIDE}_ask_dollars")
    if not 0 < ask < 1:
        return log_cmd(f"no {SIDE} offer to buy on {TICKER}", False)
    if ask > MAX_PRICE:
        return log_cmd(f"{SIDE} ask ${ask:.2f} is above your max ${MAX_PRICE:.2f}", False)
    f = fee(ask, CONTRACTS)
    write_event(f"open_{RUN_ID}", {"type": "open", "id": RUN_ID, "ts": iso(now()), "ticker": TICKER,
                                   "title": m.get("title", ""), "side": SIDE, "contracts": CONTRACTS,
                                   "price": ask, "fee": f, "close_time": m.get("close_time"), "note": NOTE,
                                   "source": "grok"})
    log_cmd(f"bought {CONTRACTS} {SIDE.upper()} {TICKER} @ ${ask:.2f} (fee ${f:.2f}) -> position {RUN_ID}", True)

def sell_position(pos, reason):
    m = market(pos["ticker"])
    if resolved(m):
        return f"{pos['id']}: market already resolved, will settle automatically"
    bid = num(m, f"{pos['side']}_bid_dollars")
    if not 0 < bid < 1:
        return f"{pos['id']}: no buyer (no {pos['side']} bid) right now"
    f = fee(bid, pos["contracts"])
    write_event(f"close_{pos['id']}", {"type": "close", "position": pos["id"], "ts": iso(now()), "price": bid,
                                       "fee": f, "reason": reason, "note": NOTE})
    pnl = (bid - pos["price"]) * pos["contracts"] - f - pos["fee"]
    return f"{pos['id']}: sold {pos['contracts']} {pos['side'].upper()} {pos['ticker']} @ ${bid:.2f} (P&L ${pnl:+.2f})"

def do_sell(all_positions=False):
    opens, closes, _ = book()
    live = [p for pid, p in opens.items() if pid not in closes]
    if not all_positions:
        if POSITION:
            live = [p for p in live if p["id"] == POSITION]
        elif TICKER:
            live = [p for p in live if p["ticker"] == TICKER]
        else:
            return log_cmd("sell needs a ticker or position id", False)
    if not live:
        return log_cmd("no matching open positions", False)
    results = [sell_position(p, "close_all" if all_positions else "sell") for p in live]
    log_cmd(" | ".join(results), True)


# ── auto strategy (settings in strategy.json) ───────────────────────────────
def load_strategy():
    try:
        with open(os.path.join(ROOT, "strategy.json")) as fh:
            return json.load(fh)
    except Exception:
        return {"enabled": False}

def run_auto():
    st = load_strategy()
    if not st.get("enabled"):
        return
    lo, hi = float(st.get("min_price", 0.03)), float(st.get("max_price", 0.20))
    min_left = float(st.get("min_minutes_left", 2))
    qty = max(1, int(st.get("contracts", 1)))
    cap = int(st.get("max_tranches_per_market_side", 20))
    opens, _, _ = book()
    counts = {}
    for p in opens.values():
        if p.get("source") == "auto":
            k = (p["ticker"], p["side"])
            counts[k] = counts.get(k, 0) + 1
    for series in st.get("series", ["KXBTC15M"]):
        try:
            ms = get(f"/markets?series_ticker={urllib.parse.quote(series)}&status=open&limit=200").get("markets", [])
        except Exception:
            continue
        for m in ms:
            ml = minutes_left(m)
            if ml is None or ml < min_left or resolved(m):
                continue
            for side in ("yes", "no"):
                ask = num(m, f"{side}_ask_dollars")
                if not lo <= ask <= hi:
                    continue
                k = (m["ticker"], side)
                n = counts.get(k, 0)
                if n >= cap:
                    continue
                pid = f"auto_{m['ticker']}_{side}_{n + 1}"
                f = fee(ask, qty)
                if write_event(f"open_{pid}", {"type": "open", "id": pid, "ts": iso(now()), "ticker": m["ticker"],
                                               "title": m.get("title", ""), "side": side, "contracts": qty,
                                               "price": ask, "fee": f, "close_time": m.get("close_time"),
                                               "note": f"auto tranche {n + 1}", "source": "auto"}):
                    counts[k] = n + 1
                    print(f"AUTO: bought {qty} {side.upper()} {m['ticker']} @ ${ask:.2f} (tranche {n + 1})")

# ── every run ───────────────────────────────────────────────────────────────
def settle_and_mark():
    opens, closes, _ = book()
    marks = {}
    for pid, p in opens.items():
        if pid in closes:
            continue
        try:
            m = market(p["ticker"])
        except Exception:
            continue
        if resolved(m):
            payout = 1.0 if m["result"] == p["side"] else 0.0
            write_event(f"close_{pid}", {"type": "close", "position": pid, "ts": m.get("close_time") or iso(now()),
                                         "price": payout, "fee": 0.0, "reason": "settled " + m["result"], "note": ""})
        else:
            marks[pid] = {"bid": num(m, f"{p['side']}_bid_dollars"), "ask": num(m, f"{p['side']}_ask_dollars"),
                          "minutes_left": minutes_left(m)}
    return marks

def load_watchlist():
    try:
        with open(os.path.join(ROOT, "watchlist.json")) as fh:
            return json.load(fh)
    except Exception:
        return {"series": ["KXBTC15M"]}

def build_candidates():
    wl = load_watchlist()
    out = []
    for s in wl.get("series", [])[:25]:
        try:
            ms = get(f"/markets?series_ticker={urllib.parse.quote(s)}&status=open&limit=200").get("markets", [])
        except Exception:
            continue
        for m in ms:
            out.append({"ticker": m.get("ticker"), "title": m.get("title", ""),
                        "yes_bid": num(m, "yes_bid_dollars"), "yes_ask": num(m, "yes_ask_dollars"),
                        "no_bid": num(m, "no_bid_dollars"), "no_ask": num(m, "no_ask_dollars"),
                        "volume": num(m, "volume_fp") or num(m, "volume"),
                        "close_time": m.get("close_time"), "minutes_left": minutes_left(m)})
    for t in wl.get("tickers", [])[:50]:
        try:
            m = market(t)
            out.append({"ticker": m.get("ticker"), "title": m.get("title", ""),
                        "yes_bid": num(m, "yes_bid_dollars"), "yes_ask": num(m, "yes_ask_dollars"),
                        "no_bid": num(m, "no_bid_dollars"), "no_ask": num(m, "no_ask_dollars"),
                        "close_time": m.get("close_time"), "minutes_left": minutes_left(m)})
        except Exception:
            continue
    out.sort(key=lambda c: (c["minutes_left"] is None, c["minutes_left"] or 0))
    return {"updated": iso(now()), "watchlist": wl, "count": len(out), "markets": out}

def build_state(marks):
    opens, closes, cmds = book()
    cash, realized, wins, losses = BANKROLL, 0.0, 0, 0
    by_src = {}
    def src_row(src):
        return by_src.setdefault(src, {"realized_pnl": 0.0, "wins": 0, "losses": 0, "open": 0, "open_value": 0.0, "cost_open": 0.0})
    open_rows, closed_rows = [], []
    for pid, p in sorted(opens.items(), key=lambda kv: kv[1]["ts"]):
        cost = p["price"] * p["contracts"] + p["fee"]
        cash -= cost
        c = closes.get(pid)
        if c:
            proceeds = c["price"] * p["contracts"] - c["fee"]
            cash += proceeds
            pnl = round(proceeds - cost, 2)
            realized += pnl
            wins += pnl > 0
            losses += pnl <= 0
            sr = src_row(p.get("source", "grok"))
            sr["realized_pnl"] = round(sr["realized_pnl"] + pnl, 2)
            sr["wins"] += pnl > 0
            sr["losses"] += pnl <= 0
            closed_rows.append({"id": pid, "ticker": p["ticker"], "side": p["side"], "contracts": p["contracts"],
                                "entry": p["price"], "exit": c["price"], "reason": c["reason"], "pnl": pnl,
                                "opened": p["ts"], "closed": c["ts"], "note": p.get("note", ""),
                                "source": p.get("source", "grok")})
        else:
            mk = marks.get(pid, {})
            value = mk.get("bid", 0) * p["contracts"]
            open_rows.append({"id": pid, "ticker": p["ticker"], "title": p.get("title", ""), "side": p["side"],
                              "contracts": p["contracts"], "entry": p["price"], "bid": mk.get("bid"),
                              "ask": mk.get("ask"), "minutes_left": mk.get("minutes_left"),
                              "unrealized": round(value - cost, 2), "opened": p["ts"], "note": p.get("note", ""),
                              "source": p.get("source", "grok")})
            sr = src_row(p.get("source", "grok"))
            sr["open"] += 1
            sr["open_value"] = round(sr["open_value"] + value, 2)
            sr["cost_open"] = round(sr["cost_open"] + cost, 2)
    open_value = sum((r["bid"] or 0) * r["contracts"] for r in open_rows)
    closed_rows.sort(key=lambda r: r["closed"], reverse=True)
    n = wins + losses
    return {"updated": iso(now()), "bankroll_start": BANKROLL, "cash": round(cash, 2),
            "open_value": round(open_value, 2), "equity": round(cash + open_value, 2),
            "realized_pnl": round(realized, 2), "trades_closed": n, "wins": wins, "losses": losses,
            "win_rate": round(wins / n * 100, 1) if n else None,
            "by_source": {k: dict(v, trades=v["wins"] + v["losses"],
                                  win_rate=round(v["wins"] / (v["wins"] + v["losses"]) * 100, 1) if v["wins"] + v["losses"] else None)
                          for k, v in by_src.items()},
            "strategy": load_strategy(),
            "open_positions": open_rows, "closed_positions": closed_rows[:200],
            "recent_commands": sorted(cmds, key=lambda c: c["ts"], reverse=True)[:25]}

def scoreboard(st):
    L = ["# Grokbot — Kalshi paper trading (Grok-controlled, wide open)", "",
         f"_Updated {st['updated']} · live Kalshi prices · paper money only_", "",
         "| Equity | Cash | Open value | Realized P&L | Closed trades | Win rate |",
         "|---|---|---|---|---|---|",
         f"| **${st['equity']:.2f}** | ${st['cash']:.2f} | ${st['open_value']:.2f} | ${st['realized_pnl']:+.2f} | "
         f"{st['trades_closed']} | {'' if st['win_rate'] is None else str(st['win_rate']) + '%'} |", "",
         "| Who | Closed trades | Win rate | Realized P&L | Open | Open value |", "|---|---|---|---|---|---|"] + [
         f"| {k.upper()} | {v['trades']} | {'' if v['win_rate'] is None else str(v['win_rate']) + '%'} | ${v['realized_pnl']:+.2f} | "
         f"{v['open']} | ${v['open_value']:.2f} |" for k, v in sorted(st.get('by_source', {}).items())] + ["",
         f"_Auto strategy: {'ON' if st.get('strategy', {}).get('enabled') else 'OFF'} — {st.get('strategy', {}).get('label', '')}_", "",
         f"## Open positions ({len(st['open_positions'])})", "",
         "| ID | Ticker | Side | Qty | Entry | Bid now | Unrealized | Min left | Note |", "|---|---|---|---|---|---|---|---|---|"]
    for r in st["open_positions"]:
        bid = "—" if not r["bid"] else f"${r['bid']:.2f}"
        L.append(f"| {r['id']} | {r['ticker']} | {r['side'].upper()} | {r['contracts']} | ${r['entry']:.2f} | {bid} | "
                 f"${r['unrealized']:+.2f} | {r['minutes_left'] if r['minutes_left'] is not None else ''} | {r['note']} |")
    L += ["", "## Recent closed trades", "", "| Ticker | Side | Qty | Entry | Exit | How | P&L | Note |", "|---|---|---|---|---|---|---|---|"]
    for r in st["closed_positions"][:25]:
        L.append(f"| {r['ticker']} | {r['side'].upper()} | {r['contracts']} | ${r['entry']:.2f} | ${r['exit']:.2f} | "
                 f"{r['reason']} | ${r['pnl']:+.2f} | {r['note']} |")
    L += ["", "## Recent commands", "", "| Time | Command | Result |", "|---|---|---|"]
    for c in st["recent_commands"][:15]:
        L.append(f"| {c['ts']} | {c['cmd']} | {'✅' if c['ok'] else '❌'} {c['result']} |")
    return "\n".join(L) + "\n"

def write_json(name, data):
    with open(os.path.join(ROOT, name), "w") as fh:
        json.dump(data, fh, indent=1)

def main():
    os.makedirs(LEDGER, exist_ok=True)
    try:
        if CMD == "buy":
            do_buy()
        elif CMD == "sell":
            do_sell()
        elif CMD == "close_all":
            do_sell(all_positions=True)
        elif CMD != "refresh":
            log_cmd(f"unknown command '{CMD}' (use buy, sell, close_all, refresh)", False)
    except Exception as e:
        log_cmd(f"error: {e}", False)
    try:
        run_auto()
    except Exception as e:
        print(f"auto strategy error: {e}")
    marks = settle_and_mark()
    state = build_state(marks)
    write_json("state.json", state)
    write_json("candidates.json", build_candidates())
    with open(os.path.join(ROOT, "SCOREBOARD.md"), "w", encoding="utf-8") as fh:
        fh.write(scoreboard(state))
    print(f"equity ${state['equity']:.2f} | realized ${state['realized_pnl']:+.2f} | open {len(state['open_positions'])}")

if __name__ == "__main__":
    main()
