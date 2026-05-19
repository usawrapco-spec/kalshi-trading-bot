"""
Cross-venue arbitrage EXECUTOR — Kalshi ↔ Polymarket.

Strategy:
  When (Kalshi YES ask + Polymarket NO ask) < $0.97, or
       (Kalshi NO ask  + Polymarket YES ask) < $0.97,
  buy both sides simultaneously to lock in a guaranteed $1.00 payout.

  One platform pays $1.00 at settlement. Total cost < $0.97. Profit > $0.03.
  Neither leg carries directional risk — this is pure price-gap arbitrage.

Env vars required:
  DATABASE_URL
  KALSHI_API_HOST         (default: https://api.elections.kalshi.com)
  KALSHI_API_KEY_ID
  KALSHI_PRIVATE_KEY
  POLYMARKET_PRIVATE_KEY  (Ethereum EOA private key, 0x-prefixed)
  ENABLE_TRADING          (set to '1' to go live — default paper mode)

Optional:
  MIN_PROFIT_CENTS        (default: 3)
  MAX_CONTRACTS           (default: 1)
  CROSS_ARB_PORT          (default: 8084)

Run:  python cross_arb.py
Deps: pip install py-clob-client
"""

import os
import time
import logging
import traceback
import math
from datetime import datetime, timezone
from threading import Thread
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from flask import Flask, jsonify, render_template_string
import psycopg2
from psycopg2.extras import RealDictCursor

from kalshi_auth import KalshiAuth
from polymarket_client import fetch_crypto_universe

try:
    from py_clob_client.client import ClobClient
    from py_clob_client.clob_types import OrderArgs, OrderType, BUY
    POLY_SDK_AVAILABLE = True
except ImportError:
    POLY_SDK_AVAILABLE = False

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

# ── Config ────────────────────────────────────────────────────────────────────
KALSHI_HOST    = os.environ.get("KALSHI_API_HOST", "https://api.elections.kalshi.com")
DATABASE_URL   = os.environ.get("DATABASE_URL", "postgresql://kalshi:kalshi@localhost:5432/kalshi")
PORT           = int(os.environ.get("CROSS_ARB_PORT", 8084))
ENABLE_TRADING = os.environ.get("ENABLE_TRADING", "").lower() in ("1", "true", "yes")
POLY_KEY       = os.environ.get("POLYMARKET_PRIVATE_KEY", "")

MIN_PROFIT        = float(os.environ.get("MIN_PROFIT_CENTS", "3")) / 100.0
MAX_CONTRACTS     = int(os.environ.get("MAX_CONTRACTS", "1"))
CYCLE_SECONDS     = 15
ORDER_TIMEOUT_SEC = 20

SETTLEMENT_WINDOW_MINUTES = 360
STRIKE_TOLERANCE_PCT      = 2.0

KALSHI_SERIES   = ["KXBTCD", "KXETHD", "KXSOLD", "KXXRPD"]
SERIES_TO_ASSET = {"KXBTCD": "BTC", "KXETHD": "ETH", "KXSOLD": "SOL", "KXXRPD": "XRP"}

KALSHI_TAKER_RATE = 0.07
KALSHI_FEE_CAP    = 0.02

auth = KalshiAuth()
app  = Flask(__name__)

# ── Live state (shared with dashboard) ───────────────────────────────────────
_live_state: dict = {
    "last_scan_at":   None,
    "cycle_count":    0,
    "opps_found":     0,
    "strikes_scanned": 0,
    "kalshi_prices":  {},   # asset -> list of strike dicts
    "poly_prices":    {},   # asset -> list of strike dicts
    "last_opps":      [],   # most recent raw opportunities (all, not just acted on)
}

# ── Polymarket client ─────────────────────────────────────────────────────────
_poly_client = None

def get_poly_client():
    global _poly_client
    if _poly_client is not None:
        return _poly_client
    if not POLY_SDK_AVAILABLE or not POLY_KEY:
        return None
    try:
        client = ClobClient(host="https://clob.polymarket.com", chain_id=137,
                            key=POLY_KEY, signature_type=0)
        client.set_api_creds(client.create_or_derive_api_creds())
        _poly_client = client
        logger.info("Polymarket CLOB client initialized")
        return _poly_client
    except Exception as e:
        logger.error("Polymarket client init: %s", e)
        return None


# ── Kalshi HTTP ───────────────────────────────────────────────────────────────
def _make_session():
    s = requests.Session()
    s.mount("https://", HTTPAdapter(max_retries=Retry(total=3, backoff_factor=0.5,
                                                       status_forcelist=[500,502,503,504])))
    return s

_ksession = _make_session()

def kalshi_get(path):
    url = f"{KALSHI_HOST}/trade-api/v2{path}"
    r = _ksession.get(url, headers=auth.get_headers("GET", f"/trade-api/v2{path}"), timeout=10)
    r.raise_for_status()
    return r.json()

def kalshi_post(path, data):
    url = f"{KALSHI_HOST}/trade-api/v2{path}"
    hdrs = auth.get_headers("POST", f"/trade-api/v2{path}")
    hdrs["Content-Type"] = "application/json"
    r = _ksession.post(url, headers=hdrs, json=data, timeout=10)
    r.raise_for_status()
    return r.json()

def kalshi_delete(path):
    url = f"{KALSHI_HOST}/trade-api/v2{path}"
    r = _ksession.delete(url, headers=auth.get_headers("DELETE", f"/trade-api/v2{path}"), timeout=10)
    r.raise_for_status()
    return r.json()

def kalshi_fee(price, count=1):
    return min(math.ceil(KALSHI_TAKER_RATE * count * price * (1-price) * 100) / 100,
               KALSHI_FEE_CAP * count)


# ── Database ──────────────────────────────────────────────────────────────────
def get_db():
    conn = psycopg2.connect(DATABASE_URL)
    conn.autocommit = True
    return conn

def init_db():
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS cross_arb_pairs (
                    id SERIAL PRIMARY KEY,
                    created_at       TIMESTAMPTZ DEFAULT NOW(),
                    asset            TEXT,
                    direction        TEXT,
                    kalshi_ticker    TEXT,
                    kalshi_side      TEXT,
                    kalshi_price     NUMERIC,
                    kalshi_order_id  TEXT,
                    kalshi_filled    BOOLEAN DEFAULT FALSE,
                    kalshi_close_time TIMESTAMPTZ,
                    poly_market_id   TEXT,
                    poly_token_id    TEXT,
                    poly_side        TEXT,
                    poly_price       NUMERIC,
                    poly_order_id    TEXT,
                    poly_filled      BOOLEAN DEFAULT FALSE,
                    poly_close_time  TIMESTAMPTZ,
                    contracts        INTEGER DEFAULT 1,
                    kalshi_fee       NUMERIC,
                    total_cost       NUMERIC,
                    expected_profit  NUMERIC,
                    settled          BOOLEAN DEFAULT FALSE,
                    actual_profit    NUMERIC,
                    status           TEXT DEFAULT 'pending',
                    notes            TEXT
                )
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS xarb_status_idx ON cross_arb_pairs (status)")
    finally:
        conn.close()

def save_pair(conn, data):
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO cross_arb_pairs (
                asset,direction,kalshi_ticker,kalshi_side,kalshi_price,kalshi_order_id,kalshi_close_time,
                poly_market_id,poly_token_id,poly_side,poly_price,poly_order_id,poly_close_time,
                contracts,kalshi_fee,total_cost,expected_profit,status
            ) VALUES (
                %(asset)s,%(direction)s,%(kalshi_ticker)s,%(kalshi_side)s,%(kalshi_price)s,
                %(kalshi_order_id)s,%(kalshi_close_time)s,%(poly_market_id)s,%(poly_token_id)s,
                %(poly_side)s,%(poly_price)s,%(poly_order_id)s,%(poly_close_time)s,
                %(contracts)s,%(kalshi_fee)s,%(total_cost)s,%(expected_profit)s,%(status)s
            ) RETURNING id
        """, data)
        return cur.fetchone()[0]

def update_pair(conn, pair_id, **fields):
    if not fields:
        return
    sets = ", ".join(f"{k} = %({k})s" for k in fields)
    fields["id"] = pair_id
    with conn.cursor() as cur:
        cur.execute(f"UPDATE cross_arb_pairs SET {sets} WHERE id = %(id)s", fields)


# ── Kalshi scanner ────────────────────────────────────────────────────────────
def parse_kalshi_strike(ticker):
    tail = ticker.rsplit("-", 1)[-1]
    if tail and tail[0] in ("T", "B"):
        try:
            return float(tail[1:])
        except Exception:
            return None
    return None

def fetch_kalshi_crypto_events():
    events_out = []
    for series in KALSHI_SERIES:
        try:
            evs = kalshi_get(f"/events?series_ticker={series}&status=open&limit=20").get("events", [])
        except Exception as e:
            logger.error("kalshi events %s: %s", series, e)
            continue
        for ev in evs:
            et = ev.get("event_ticker", "")
            if not et:
                continue
            cursor, strikes, end_time = None, [], None
            while True:
                path = f"/markets?event_ticker={et}&status=open&limit=200"
                if cursor:
                    path += f"&cursor={cursor}"
                try:
                    resp = kalshi_get(path)
                except Exception as e:
                    logger.error("kalshi markets %s: %s", et, e)
                    break
                for m in resp.get("markets", []):
                    strike = parse_kalshi_strike(m.get("ticker", ""))
                    if strike is None:
                        continue
                    try:
                        yes_ask = float(m.get("yes_ask_dollars") or 0)
                        no_ask  = float(m.get("no_ask_dollars")  or 0)
                        yes_bid = float(m.get("yes_bid_dollars") or 0)
                        no_bid  = float(m.get("no_bid_dollars")  or 0)
                    except Exception:
                        continue
                    if yes_ask <= 0 or no_ask <= 0:
                        continue
                    ct = m.get("close_time")
                    if ct and end_time is None:
                        try:
                            end_time = datetime.fromisoformat(ct.replace("Z", "+00:00"))
                        except Exception:
                            pass
                    strikes.append({
                        "ticker": m.get("ticker"),
                        "strike": strike,
                        "yes_ask": yes_ask, "no_ask": no_ask,
                        "yes_bid": yes_bid, "no_bid": no_bid,
                        "close_time": end_time,
                    })
                cursor = resp.get("cursor")
                if not cursor:
                    break
            strikes.sort(key=lambda s: s["strike"])
            if strikes:
                events_out.append({
                    "event_ticker": et,
                    "asset": SERIES_TO_ASSET.get(series),
                    "end_time": end_time,
                    "strikes": strikes,
                })
    return events_out


# ── Opportunity detection ─────────────────────────────────────────────────────
def pair_events(kalshi_events, poly_events):
    pairs = []
    for k in kalshi_events:
        if not k["end_time"]:
            continue
        for p in poly_events:
            if p["asset"] != k["asset"] or not p["end_time"]:
                continue
            delta = abs((k["end_time"] - p["end_time"]).total_seconds() / 60.0)
            if delta <= SETTLEMENT_WINDOW_MINUTES:
                pairs.append((k, p, delta))
    return pairs

def match_strikes(k_strikes, p_strikes):
    matches = []
    for ks in k_strikes:
        best, best_diff = None, None
        for ps in p_strikes:
            diff = abs(ps["strike"] - ks["strike"]) / ks["strike"] * 100
            if best_diff is None or diff < best_diff:
                best_diff, best = diff, ps
        if best and best_diff <= STRIKE_TOLERANCE_PCT:
            matches.append((ks, best, best_diff))
    return matches

def find_opportunities(kalshi_events, poly_events):
    opps = []
    pairs = pair_events(kalshi_events, poly_events)
    for k_ev, p_ev, _ in pairs:
        for ks, ps, _ in match_strikes(k_ev["strikes"], p_ev["strikes"]):
            k_fee = kalshi_fee(min(ks["yes_ask"], ks["no_ask"]), MAX_CONTRACTS)
            for direction, k_price, p_price, k_side, p_side, p_token in [
                ("kalshi_yes+poly_no",  ks["yes_ask"], ps["no_ask"],  "yes", "no",  ps.get("no_token_id")),
                ("kalshi_no+poly_yes",  ks["no_ask"],  ps["yes_ask"], "no",  "yes", ps.get("yes_token_id")),
            ]:
                total_cost = k_price + p_price
                profit     = 1.00 - total_cost - k_fee
                if profit < MIN_PROFIT or not p_token:
                    continue
                opps.append({
                    "asset": k_ev["asset"], "direction": direction,
                    "kalshi_ticker": ks["ticker"], "kalshi_side": k_side,
                    "kalshi_price": k_price, "kalshi_strike": ks["strike"],
                    "kalshi_close_time": ks.get("close_time") or k_ev["end_time"],
                    "poly_market_id": ps.get("market_id"),
                    "poly_token_id": p_token, "poly_side": p_side,
                    "poly_price": p_price, "poly_close_time": p_ev["end_time"],
                    "kalshi_fee": k_fee, "total_cost": total_cost,
                    "expected_profit": profit, "contracts": MAX_CONTRACTS,
                })
    opps.sort(key=lambda o: o["expected_profit"], reverse=True)
    return opps


# ── Kalshi order execution ────────────────────────────────────────────────────
def place_kalshi_order(ticker, side, price, count):
    price_cents = int(round(price * 100))
    payload = {"ticker": ticker, "action": "buy", "side": side,
               "type": "limit", "count": count,
               f"{'yes' if side=='yes' else 'no'}_price": price_cents}
    if not ENABLE_TRADING:
        fake_id = f"paper-kalshi-{ticker}-{side}-{int(time.time())}"
        logger.info("PAPER Kalshi BUY %s %s x%d @ $%.3f → %s", ticker, side, count, price, fake_id)
        return fake_id
    try:
        resp = kalshi_post("/portfolio/orders", payload)
        order = resp.get("order", {})
        oid = order.get("order_id", "")
        logger.info("Kalshi ORDER %s %s x%d @ $%.3f id=%s", ticker, side, count, price, oid)
        return oid or None
    except Exception as e:
        logger.error("Kalshi order failed: %s", e)
        return None

def cancel_kalshi_order(order_id):
    if not ENABLE_TRADING or order_id.startswith("paper-"):
        return
    try:
        kalshi_delete(f"/portfolio/orders/{order_id}")
    except Exception as e:
        logger.warning("Kalshi cancel %s: %s", order_id, e)

def check_kalshi_fill(order_id):
    if order_id.startswith("paper-"):
        return True
    try:
        resp = kalshi_get(f"/portfolio/orders/{order_id}")
        o = resp.get("order", {})
        placed, remaining = o.get("place_count", 0), o.get("remaining_count", 0)
        filled = placed - remaining
        if filled <= 0 and o.get("status") in ("executed", "filled"):
            filled = placed
        return filled > 0
    except Exception as e:
        logger.warning("Kalshi fill check %s: %s", order_id, e)
        return False


# ── Polymarket order execution ────────────────────────────────────────────────
def place_poly_order(token_id, side, price, count):
    if not ENABLE_TRADING:
        fake_id = f"paper-poly-{token_id[:8]}-{side}-{int(time.time())}"
        logger.info("PAPER Poly BUY %s %s x%d @ $%.3f → %s", token_id[:12], side, count, price, fake_id)
        return fake_id
    client = get_poly_client()
    if client is None:
        fake_id = f"paper-poly-noclient-{int(time.time())}"
        logger.info("PAPER Poly (no client) BUY %s %s x%d @ $%.3f", token_id[:12], side, count, price)
        return fake_id
    try:
        signed = client.create_order(OrderArgs(token_id=token_id, price=price,
                                               size=float(count), side=BUY))
        resp = client.post_order(signed, OrderType.GTC)
        oid = resp.get("orderID") or resp.get("order_id") or resp.get("id") or ""
        logger.info("Poly ORDER token=%s side=%s x%d @ $%.3f id=%s", token_id[:12], side, count, price, oid)
        return oid or None
    except Exception as e:
        logger.error("Poly order failed: %s", e)
        return None

def cancel_poly_order(order_id):
    if not ENABLE_TRADING or order_id.startswith("paper-"):
        return
    client = get_poly_client()
    if client:
        try:
            client.cancel(order_id=order_id)
        except Exception as e:
            logger.warning("Poly cancel %s: %s", order_id, e)

def check_poly_fill(order_id):
    if order_id.startswith("paper-"):
        return True
    client = get_poly_client()
    if client is None:
        return False
    try:
        resp = client.get_order(order_id=order_id)
        return resp.get("status") in ("MATCHED", "PARTIALLY_MATCHED") or float(resp.get("size_matched", 0) or 0) > 0
    except Exception as e:
        logger.warning("Poly fill check %s: %s", order_id, e)
        return False


# ── Pair execution ────────────────────────────────────────────────────────────
_already_traded: set[str] = set()

def execute_pair(opp):
    dedup_key = f"{opp['kalshi_ticker']}|{opp['poly_token_id']}"
    if dedup_key in _already_traded:
        return False
    _already_traded.add(dedup_key)

    logger.warning("EXECUTING ARB: %s %s | K:%s %s $%.3f | P:%s %s $%.3f | profit=$%.4f",
                   opp["asset"], opp["direction"],
                   opp["kalshi_ticker"], opp["kalshi_side"], opp["kalshi_price"],
                   opp["poly_token_id"][:12], opp["poly_side"], opp["poly_price"],
                   opp["expected_profit"])

    conn = get_db()
    pair_id = save_pair(conn, {**opp, "kalshi_order_id": None, "poly_order_id": None, "status": "pending"})

    kalshi_oid = poly_oid = None
    with ThreadPoolExecutor(max_workers=2) as ex:
        kf = ex.submit(place_kalshi_order, opp["kalshi_ticker"], opp["kalshi_side"],
                       opp["kalshi_price"], opp["contracts"])
        pf = ex.submit(place_poly_order,   opp["poly_token_id"], opp["poly_side"],
                       opp["poly_price"],  opp["contracts"])
        try:
            kalshi_oid = kf.result(timeout=ORDER_TIMEOUT_SEC)
        except FuturesTimeout:
            logger.error("Kalshi order timed out")
        try:
            poly_oid = pf.result(timeout=ORDER_TIMEOUT_SEC)
        except FuturesTimeout:
            logger.error("Poly order timed out")

    if kalshi_oid and not poly_oid:
        cancel_kalshi_order(kalshi_oid)
        update_pair(conn, pair_id, status="failed", notes="poly_leg_failed", kalshi_order_id=kalshi_oid)
        conn.close()
        return False
    if poly_oid and not kalshi_oid:
        cancel_poly_order(poly_oid)
        update_pair(conn, pair_id, status="failed", notes="kalshi_leg_failed", poly_order_id=poly_oid)
        conn.close()
        return False
    if not kalshi_oid and not poly_oid:
        update_pair(conn, pair_id, status="failed", notes="both_legs_failed")
        conn.close()
        return False

    update_pair(conn, pair_id, kalshi_order_id=kalshi_oid, poly_order_id=poly_oid, status="active")
    conn.close()
    logger.warning("PAIR #%d ACTIVE — K=%s P=%s | locked=$%.4f", pair_id, kalshi_oid, poly_oid, opp["expected_profit"])
    return True


# ── Fill monitor ──────────────────────────────────────────────────────────────
def monitor_fills():
    conn = get_db()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM cross_arb_pairs WHERE status='active' AND settled=FALSE")
            pairs = cur.fetchall()
    except Exception as e:
        logger.error("monitor_fills: %s", e)
        conn.close()
        return
    now = datetime.now(timezone.utc)
    for p in pairs:
        k_filled = p["kalshi_filled"] or check_kalshi_fill(p["kalshi_order_id"])
        p_filled = p["poly_filled"]   or check_poly_fill(p["poly_order_id"])
        update_pair(conn, p["id"], kalshi_filled=k_filled, poly_filled=p_filled)
        k_close, p_close = p["kalshi_close_time"], p["poly_close_time"]
        later = max(k_close, p_close) if (k_close and p_close) else (k_close or p_close)
        if later and now > later:
            if k_filled and p_filled:
                update_pair(conn, p["id"], status="complete", settled=True,
                            actual_profit=float(p["expected_profit"]), notes="settled_both_filled")
                logger.warning("PAIR #%d SETTLED profit=$%.4f", p["id"], float(p["expected_profit"]))
            else:
                update_pair(conn, p["id"], status="failed", settled=True, actual_profit=0,
                            notes=f"settled_partial k={k_filled} p={p_filled}")
    conn.close()


# ── Main loop ─────────────────────────────────────────────────────────────────
_cycle_traded: set[str] = set()

def run_cycle():
    global _cycle_traded, _live_state
    _cycle_traded = set()

    logger.info("cycle %d: scanning...", _live_state["cycle_count"] + 1)
    try:
        kalshi_events = fetch_kalshi_crypto_events()
        poly_events   = fetch_crypto_universe()
    except Exception as e:
        logger.error("fetch error: %s", e)
        return

    # Store for dashboard
    _live_state["kalshi_prices"] = {
        ev["asset"]: ev["strikes"] for ev in kalshi_events if ev.get("strikes")
    }
    _live_state["poly_prices"] = {
        ev["asset"]: ev["strikes"] for ev in poly_events if ev.get("strikes")
    }

    opps = find_opportunities(kalshi_events, poly_events)
    strikes_scanned = sum(
        len(match_strikes(k["strikes"], p["strikes"]))
        for k, p, _ in pair_events(kalshi_events, poly_events)
    )

    _live_state["last_scan_at"]    = datetime.now(timezone.utc).isoformat()
    _live_state["cycle_count"]    += 1
    _live_state["opps_found"]      = len(opps)
    _live_state["strikes_scanned"] = strikes_scanned
    _live_state["last_opps"]       = opps[:10]  # keep top 10 for display

    if opps:
        logger.warning("cycle: %d opps | top profit=$%.4f", len(opps), opps[0]["expected_profit"])

    for opp in opps:
        dkey = f"{opp['kalshi_ticker']}|{opp['poly_token_id']}"
        if dkey in _cycle_traded:
            continue
        _cycle_traded.add(dkey)
        try:
            execute_pair(opp)
        except Exception:
            logger.error(traceback.format_exc())

    try:
        monitor_fills()
    except Exception:
        logger.error(traceback.format_exc())


def bot_loop():
    mode = "LIVE" if ENABLE_TRADING else "PAPER"
    logger.warning("CROSS ARB EXECUTOR | mode=%s | min_profit=$%.2f | contracts=%d",
                   mode, MIN_PROFIT, MAX_CONTRACTS)
    while True:
        try:
            run_cycle()
        except Exception:
            logger.error(traceback.format_exc())
        time.sleep(CYCLE_SECONDS)


# ── Dashboard HTML ────────────────────────────────────────────────────────────
DASHBOARD = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="refresh" content="15">
<title>Cross-Arb Executor</title>
<style>
:root {
  --k-green:    #00c805;
  --k-dim:      #004a01;
  --k-bg:       #010d01;
  --p-purple:   #7c3aed;
  --p-bright:   #a78bfa;
  --p-dim:      #2e1065;
  --p-bg:       #050010;
  --profit:     #00ff88;
  --warn:       #ffcc00;
  --danger:     #ff4444;
  --fg:         #e0e0e0;
  --muted:      #555;
  --bg:         #080808;
  --card:       #111;
  --border:     #1f1f1f;
  --font:       'Courier New', 'Consolas', monospace;
}
*{box-sizing:border-box;margin:0;padding:0}
html,body{height:100%;background:var(--bg);color:var(--fg);font-family:var(--font);font-size:12px}
body{display:flex;flex-direction:column;min-height:100vh}

/* ── Header ── */
header{
  display:flex;align-items:center;justify-content:space-between;
  padding:10px 16px;
  background:#0a0a0a;border-bottom:1px solid #1a1a1a;
  flex-shrink:0;
}
.logo{font-size:15px;font-weight:bold;letter-spacing:2px;color:var(--profit)}
.logo span{color:#fff}
.mode-badge{
  font-size:11px;font-weight:bold;padding:4px 12px;border-radius:3px;letter-spacing:1px;
  background:{% if live %}#330000{% else %}#1a1400{% endif %};
  color:{% if live %}var(--danger){% else %}var(--warn){% endif %};
  border:1px solid {% if live %}var(--danger){% else %}var(--warn){% endif %};
  animation:{% if live %}blink 1.2s infinite{% else %}none{% endif %};
}
@keyframes blink{0%,100%{opacity:1}50%{opacity:.5}}

.header-stats{display:flex;gap:20px;align-items:center}
.hstat{text-align:center}
.hstat-label{color:var(--muted);font-size:10px;text-transform:uppercase;letter-spacing:1px}
.hstat-val{font-size:16px;font-weight:bold;color:var(--profit)}
.hstat-val.warn{color:var(--warn)}
.hstat-val.dim{color:var(--fg)}

/* ── Scan ticker ── */
.scan-ticker{
  background:#0a0a0a;border-bottom:1px solid #141414;
  padding:5px 16px;font-size:10px;color:var(--muted);
  display:flex;gap:24px;flex-shrink:0;
}
.scan-ticker .live{color:var(--profit);animation:pulse 2s infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.4}}

/* ── Three-column arena ── */
.arena{
  display:grid;grid-template-columns:1fr 320px 1fr;
  flex:1;min-height:0;overflow:hidden;
}

/* ── Platform panels ── */
.platform-panel{
  display:flex;flex-direction:column;overflow:hidden;
}
.platform-header{
  padding:10px 14px;font-size:11px;letter-spacing:2px;font-weight:bold;
  text-transform:uppercase;flex-shrink:0;
  display:flex;align-items:center;justify-content:space-between;
}
.kalshi-panel .platform-header{
  background:var(--k-bg);color:var(--k-green);
  border-bottom:1px solid var(--k-dim);border-right:1px solid #1a1a1a;
}
.poly-panel .platform-header{
  background:var(--p-bg);color:var(--p-bright);
  border-bottom:1px solid var(--p-dim);border-left:1px solid #1a1a1a;
}
.platform-url{font-size:9px;opacity:.5;letter-spacing:0}
.platform-logo{font-size:14px}

.price-book{
  flex:1;overflow-y:auto;padding:8px;
  scrollbar-width:thin;scrollbar-color:#222 transparent;
}
.kalshi-panel .price-book{background:var(--k-bg);border-right:1px solid #1a1a1a}
.poly-panel .price-book{background:var(--p-bg);border-left:1px solid #1a1a1a}

.asset-group{margin-bottom:12px}
.asset-label{
  font-size:10px;font-weight:bold;letter-spacing:2px;
  padding:3px 6px;margin-bottom:4px;border-radius:2px;
  display:inline-block;
}
.kalshi-panel .asset-label{background:var(--k-dim);color:var(--k-green)}
.poly-panel .asset-label{background:var(--p-dim);color:var(--p-bright)}

.strike-row{
  display:grid;grid-template-columns:1fr auto auto;
  gap:6px;padding:3px 6px;border-radius:2px;
  border-bottom:1px solid rgba(255,255,255,.04);
  font-size:11px;align-items:center;
}
.strike-row:hover{background:rgba(255,255,255,.03)}
.strike-val{color:#aaa}
.yes-price,.no-price{text-align:right;width:44px}
.kalshi-panel .yes-price{color:var(--k-green)}
.kalshi-panel .no-price{color:#1a7a1c}
.poly-panel .yes-price{color:var(--p-bright)}
.poly-panel .no-price{color:#6b21a8}
.price-labels{display:grid;grid-template-columns:1fr auto auto;
  gap:6px;padding:2px 6px;font-size:9px;color:var(--muted);margin-bottom:2px}

/* ── Center arb column ── */
.arb-center{
  display:flex;flex-direction:column;
  background:#060606;border-left:1px solid #1a1a1a;border-right:1px solid #1a1a1a;
  overflow:hidden;
}
.arb-header{
  padding:10px 12px;font-size:11px;font-weight:bold;letter-spacing:2px;
  color:var(--profit);border-bottom:1px solid #1a1a1a;flex-shrink:0;
  background:#050505;display:flex;align-items:center;gap:8px;
}
.arb-header .dot{
  width:8px;height:8px;border-radius:50%;
  background:var(--profit);animation:pulse 1.5s infinite;
}

.arb-scroll{flex:1;overflow-y:auto;padding:10px 8px;
  scrollbar-width:thin;scrollbar-color:#1a1a1a transparent}

/* ── Arb cards ── */
.arb-card{
  background:#0a0a0a;border:1px solid var(--profit);border-radius:4px;
  margin-bottom:10px;padding:10px;
  box-shadow:0 0 8px rgba(0,255,136,.12);
  animation:glow-card 3s ease-in-out infinite;
}
@keyframes glow-card{
  0%,100%{box-shadow:0 0 8px rgba(0,255,136,.12)}
  50%{box-shadow:0 0 18px rgba(0,255,136,.3),0 0 30px rgba(0,255,136,.08)}
}
.arb-card-header{
  display:flex;justify-content:space-between;align-items:center;
  margin-bottom:8px;
}
.arb-asset{font-size:12px;font-weight:bold;color:#fff}
.arb-profit{
  font-size:13px;font-weight:bold;color:var(--profit);
  background:rgba(0,255,136,.1);padding:2px 8px;border-radius:3px;
}
.arb-legs{
  display:flex;align-items:center;gap:6px;
  justify-content:space-between;margin:8px 0;
}
.leg{
  flex:1;padding:6px 8px;border-radius:3px;text-align:center;font-size:11px;
}
.leg-label{font-size:9px;letter-spacing:1px;opacity:.7;margin-bottom:2px}
.leg-price{font-size:14px;font-weight:bold}
.leg-side{font-size:9px;opacity:.6;margin-top:1px}
.leg.k-leg{background:rgba(0,200,5,.08);border:1px solid rgba(0,200,5,.3)}
.leg.k-leg .leg-label{color:var(--k-green)}
.leg.k-leg .leg-price{color:var(--k-green)}
.leg.p-leg{background:rgba(124,58,237,.1);border:1px solid rgba(124,58,237,.4)}
.leg.p-leg .leg-label{color:var(--p-bright)}
.leg.p-leg .leg-price{color:var(--p-bright)}

/* Animated flow arrows */
.flow-arrows{
  display:flex;flex-direction:column;align-items:center;gap:3px;
  width:32px;flex-shrink:0;
}
.flow-dot{
  width:5px;height:5px;border-radius:50%;background:var(--profit);
}
.flow-dot:nth-child(1){animation:flowpulse 1.4s .0s infinite}
.flow-dot:nth-child(2){animation:flowpulse 1.4s .35s infinite}
.flow-dot:nth-child(3){animation:flowpulse 1.4s .7s infinite}
.flow-dot:nth-child(4){animation:flowpulse 1.4s 1.05s infinite}
@keyframes flowpulse{
  0%{opacity:.1;transform:scale(.7)}
  50%{opacity:1;transform:scale(1.3)}
  100%{opacity:.1;transform:scale(.7)}
}
.flow-label{font-size:8px;color:var(--muted);text-align:center;letter-spacing:1px;margin-top:2px}

.arb-meta{
  display:flex;justify-content:space-between;
  font-size:9px;color:var(--muted);margin-top:6px;padding-top:6px;
  border-top:1px solid #1a1a1a;
}
.fill-status span{margin-right:4px}
.fill-ok{color:var(--profit)}
.fill-pending{color:var(--warn);animation:pulse 1s infinite}

/* ── Near-miss cards (scanner sees but can't trade) ── */
.near-card{
  background:#0a0a0a;border:1px solid #1f1f1f;border-radius:4px;
  margin-bottom:6px;padding:8px 10px;opacity:.7;
}
.near-card-header{display:flex;justify-content:space-between;margin-bottom:4px}
.near-asset{font-size:11px;color:#aaa}
.near-gap{font-size:11px;color:var(--muted)}
.near-legs{display:flex;gap:6px;align-items:center;font-size:10px}
.near-k{color:var(--k-dim)}
.near-p{color:var(--p-dim)}
.near-vs{color:#333}

/* Scanner idle state */
.scanner-idle{
  display:flex;flex-direction:column;align-items:center;
  justify-content:center;padding:30px 16px;color:var(--muted);text-align:center;gap:10px;
}
.scanner-spin{
  font-size:22px;animation:spin 3s linear infinite;
  color:#222;
}
@keyframes spin{from{transform:rotate(0deg)}to{transform:rotate(360deg)}}
.scanner-text{font-size:11px;letter-spacing:2px;color:#333}
.scanner-sub{font-size:10px;color:#2a2a2a}

/* ── Near-miss section label ── */
.section-divider{
  font-size:9px;letter-spacing:2px;color:#2a2a2a;
  text-align:center;padding:6px 0 4px;text-transform:uppercase;
}

/* ── History ── */
.history-section{
  flex-shrink:0;border-top:1px solid #1a1a1a;background:#060606;
  max-height:220px;overflow:hidden;display:flex;flex-direction:column;
}
.history-header{
  padding:6px 16px;font-size:10px;letter-spacing:2px;
  color:var(--muted);border-bottom:1px solid #111;flex-shrink:0;
  display:flex;justify-content:space-between;align-items:center;background:#050505;
}
.history-scroll{overflow-y:auto;flex:1;scrollbar-width:thin;scrollbar-color:#1a1a1a transparent}
table{width:100%;border-collapse:collapse}
th{
  padding:5px 10px;font-size:9px;letter-spacing:1px;text-transform:uppercase;
  color:var(--muted);text-align:left;border-bottom:1px solid #111;
  position:sticky;top:0;background:#060606;
}
td{padding:5px 10px;font-size:11px;border-bottom:1px solid #0d0d0d;vertical-align:middle}
tr:hover td{background:#0a0a0a}
.badge{
  display:inline-block;padding:1px 7px;border-radius:2px;
  font-size:9px;font-weight:bold;letter-spacing:1px;
}
.badge-active  {background:#003322;color:var(--profit);border:1px solid rgba(0,255,136,.3)}
.badge-complete{background:#001133;color:#4488ff;border:1px solid rgba(68,136,255,.3)}
.badge-failed  {background:#220000;color:var(--danger);border:1px solid rgba(255,68,68,.3)}
.badge-pending {background:#1a1400;color:var(--warn);border:1px solid rgba(255,204,0,.3)}
.badge-cancelled{background:#111;color:#555;border:1px solid #222}
.profit-cell{color:var(--profit);font-weight:bold}
.loss-cell{color:var(--danger)}
.ticker-k{color:var(--k-green);font-size:10px}
.ticker-p{color:var(--p-bright);font-size:10px}
</style>
</head>
<body>

<!-- ── Header ── -->
<header>
  <div class="logo">⚡ <span>CROSS-ARB</span> EXECUTOR</div>
  <div class="header-stats">
    <div class="hstat">
      <div class="hstat-label">Active Pairs</div>
      <div class="hstat-val warn">{{ stats.active }}</div>
    </div>
    <div class="hstat">
      <div class="hstat-label">Locked Profit</div>
      <div class="hstat-val">${{ "%.4f"|format(stats.locked) }}</div>
    </div>
    <div class="hstat">
      <div class="hstat-label">Realized PnL</div>
      <div class="hstat-val {% if stats.realized < 0 %}warn{% endif %}">${{ "%.4f"|format(stats.realized) }}</div>
    </div>
    <div class="hstat">
      <div class="hstat-label">Total Pairs</div>
      <div class="hstat-val dim">{{ stats.total }}</div>
    </div>
  </div>
  <div class="mode-badge">{% if live %}⚠ LIVE TRADING{% else %}◈ PAPER MODE{% endif %}</div>
</header>

<!-- ── Scan ticker ── -->
<div class="scan-ticker">
  <span class="live">● SCANNING</span>
  <span>cycle {{ cycle }}</span>
  <span>{{ strikes_scanned }} strikes matched</span>
  <span>{{ opps_count }} opps detected</span>
  <span>last scan {{ last_scan }}</span>
  <span style="margin-left:auto">refresh in 15s</span>
</div>

<!-- ── Three-column arena ── -->
<div class="arena">

  <!-- LEFT: Kalshi -->
  <div class="platform-panel kalshi-panel">
    <div class="platform-header">
      <span>
        <span class="platform-logo">▣</span>
        KALSHI
      </span>
      <span class="platform-url">elections.kalshi.com</span>
    </div>
    <div class="price-book">
      {% for asset, strikes in kalshi_prices.items() %}
      <div class="asset-group">
        <div class="asset-label">{{ asset }}</div>
        <div class="price-labels">
          <span>strike</span><span>YES ask</span><span>NO ask</span>
        </div>
        {% for s in strikes[:12] %}
        <div class="strike-row">
          <span class="strike-val">${{ "{:,.0f}".format(s.strike) }}</span>
          <span class="yes-price">{{ "%.2f"|format(s.yes_ask) }}</span>
          <span class="no-price">{{ "%.2f"|format(s.no_ask) }}</span>
        </div>
        {% endfor %}
        {% if strikes|length > 12 %}
        <div style="font-size:9px;color:#333;padding:3px 6px">+{{ strikes|length - 12 }} more strikes</div>
        {% endif %}
      </div>
      {% else %}
      <div style="color:#333;padding:20px;text-align:center;font-size:11px">
        waiting for data...
      </div>
      {% endfor %}
    </div>
  </div>

  <!-- CENTER: Arb pairs -->
  <div class="arb-center">
    <div class="arb-header">
      <div class="dot"></div>
      LIVE ARBITRAGE
    </div>
    <div class="arb-scroll">

      <!-- Active DB pairs -->
      {% for p in active_pairs %}
      <div class="arb-card">
        <div class="arb-card-header">
          <div class="arb-asset">
            {{ p.asset }} · ${{ "{:,.0f}".format(p.kalshi_price * 100) if p.kalshi_price else "—" }}
          </div>
          <div class="arb-profit">+${{ "%.4f"|format(p.expected_profit) }}</div>
        </div>
        <div class="arb-legs">
          <div class="leg k-leg">
            <div class="leg-label">KALSHI</div>
            <div class="leg-price">{{ "%.3f"|format(p.kalshi_price) }}</div>
            <div class="leg-side">{{ p.kalshi_side|upper }}</div>
          </div>
          <div class="flow-arrows">
            <div class="flow-dot"></div>
            <div class="flow-dot"></div>
            <div class="flow-dot"></div>
            <div class="flow-dot"></div>
            <div class="flow-label">$1.00</div>
          </div>
          <div class="leg p-leg">
            <div class="leg-label">POLYMARKET</div>
            <div class="leg-price">{{ "%.3f"|format(p.poly_price) }}</div>
            <div class="leg-side">{{ p.poly_side|upper }}</div>
          </div>
        </div>
        <div class="arb-meta">
          <div class="fill-status">
            <span>K:<span class="{{ 'fill-ok' if p.kalshi_filled else 'fill-pending' }}">
              {% if p.kalshi_filled %}✓{% else %}…{% endif %}
            </span></span>
            <span>P:<span class="{{ 'fill-ok' if p.poly_filled else 'fill-pending' }}">
              {% if p.poly_filled %}✓{% else %}…{% endif %}
            </span></span>
          </div>
          <div>cost ${{ "%.3f"|format(p.total_cost) }}</div>
          <div>closes {{ p.kalshi_close_time.strftime('%H:%M UTC') if p.kalshi_close_time else '—' }}</div>
        </div>
      </div>
      {% endfor %}

      <!-- Detected opps from last scan (not yet executed or below threshold) -->
      {% if scanner_opps %}
      <div class="section-divider">── detected near-misses ──</div>
      {% for o in scanner_opps %}
      <div class="near-card">
        <div class="near-card-header">
          <span class="near-asset">{{ o.asset }} ${{ "{:,.0f}".format(o.kalshi_strike) }}</span>
          <span class="near-gap profit-cell">+${{ "%.4f"|format(o.expected_profit) }}</span>
        </div>
        <div class="near-legs">
          <span class="near-k">K {{ o.kalshi_side|upper }} {{ "%.3f"|format(o.kalshi_price) }}</span>
          <span class="near-vs">⟷</span>
          <span class="near-p">P {{ o.poly_side|upper }} {{ "%.3f"|format(o.poly_price) }}</span>
          <span class="near-vs" style="margin-left:auto">cost ${{ "%.3f"|format(o.total_cost) }}</span>
        </div>
      </div>
      {% endfor %}
      {% endif %}

      {% if not active_pairs and not scanner_opps %}
      <div class="scanner-idle">
        <div class="scanner-spin">⟳</div>
        <div class="scanner-text">SCANNING MARKETS</div>
        <div class="scanner-sub">{{ strikes_scanned }} strike pairs checked last cycle</div>
        <div class="scanner-sub" style="margin-top:8px">
          minimum gap needed: ${{ "%.2f"|format(min_profit) }}
        </div>
      </div>
      {% endif %}

    </div>
  </div>

  <!-- RIGHT: Polymarket -->
  <div class="platform-panel poly-panel">
    <div class="platform-header">
      <span>
        <span class="platform-logo">◈</span>
        POLYMARKET
      </span>
      <span class="platform-url">clob.polymarket.com</span>
    </div>
    <div class="price-book">
      {% for asset, strikes in poly_prices.items() %}
      <div class="asset-group">
        <div class="asset-label">{{ asset }}</div>
        <div class="price-labels">
          <span>strike</span><span>YES ask</span><span>NO ask</span>
        </div>
        {% for s in strikes[:12] %}
        <div class="strike-row">
          <span class="strike-val">${{ "{:,.0f}".format(s.strike) }}</span>
          <span class="yes-price">{{ "%.2f"|format(s.yes_ask) }}</span>
          <span class="no-price">{{ "%.2f"|format(s.no_ask) }}</span>
        </div>
        {% endfor %}
        {% if strikes|length > 12 %}
        <div style="font-size:9px;color:#333;padding:3px 6px">+{{ strikes|length - 12 }} more strikes</div>
        {% endif %}
      </div>
      {% else %}
      <div style="color:#333;padding:20px;text-align:center;font-size:11px">
        waiting for data...
      </div>
      {% endfor %}
    </div>
  </div>

</div><!-- /arena -->

<!-- ── History ── -->
<div class="history-section">
  <div class="history-header">
    <span>PAIR HISTORY</span>
    <span>{{ stats.complete }} settled · {{ stats.failed }} failed</span>
  </div>
  <div class="history-scroll">
    <table>
      <thead>
        <tr>
          <th>#</th><th>Time</th><th>Asset</th>
          <th>Kalshi</th><th>Polymarket</th>
          <th>Cost</th><th>Expected</th><th>Actual</th><th>Status</th>
        </tr>
      </thead>
      <tbody>
        {% for p in history %}
        <tr>
          <td style="color:#444">{{ p.id }}</td>
          <td style="color:#444;font-size:10px">{{ p.created_at.strftime('%m/%d %H:%M') if p.created_at else '—' }}</td>
          <td>{{ p.asset }}</td>
          <td>
            <span class="ticker-k">{{ p.kalshi_ticker }}</span><br>
            <span style="color:#333;font-size:9px">{{ p.kalshi_side|upper }} @ ${{ "%.3f"|format(p.kalshi_price) }}</span>
          </td>
          <td>
            <span class="ticker-p">{{ (p.poly_token_id or '')[:12] }}…</span><br>
            <span style="color:#333;font-size:9px">{{ p.poly_side|upper }} @ ${{ "%.3f"|format(p.poly_price) }}</span>
          </td>
          <td>${{ "%.3f"|format(p.total_cost) }}</td>
          <td class="profit-cell">${{ "%.4f"|format(p.expected_profit) }}</td>
          <td class="{{ 'profit-cell' if (p.actual_profit or 0) > 0 else ('loss-cell' if (p.actual_profit or 0) < 0 else '') }}">
            {{ "$%.4f"|format(p.actual_profit) if p.actual_profit is not none else '—' }}
          </td>
          <td><span class="badge badge-{{ p.status }}">{{ p.status }}</span></td>
        </tr>
        {% else %}
        <tr><td colspan="9" style="color:#222;text-align:center;padding:16px">no history yet</td></tr>
        {% endfor %}
      </tbody>
    </table>
  </div>
</div>

</body>
</html>"""


# ── Flask routes ──────────────────────────────────────────────────────────────
@app.route("/")
def dashboard():
    conn = get_db()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT COUNT(*) n FROM cross_arb_pairs")
            total = cur.fetchone()["n"]
            cur.execute("SELECT COUNT(*) n FROM cross_arb_pairs WHERE status='active'")
            active_count = cur.fetchone()["n"]
            cur.execute("SELECT COUNT(*) n FROM cross_arb_pairs WHERE status='complete'")
            complete = cur.fetchone()["n"]
            cur.execute("SELECT COUNT(*) n FROM cross_arb_pairs WHERE status='failed'")
            failed = cur.fetchone()["n"]
            cur.execute("SELECT COALESCE(SUM(expected_profit),0) v FROM cross_arb_pairs WHERE status='active'")
            locked = float(cur.fetchone()["v"])
            cur.execute("SELECT COALESCE(SUM(actual_profit),0) v FROM cross_arb_pairs WHERE status='complete'")
            realized = float(cur.fetchone()["v"])
            cur.execute("SELECT * FROM cross_arb_pairs WHERE status='active' ORDER BY created_at DESC")
            active_pairs = [dict(r) for r in cur.fetchall()]
            cur.execute("SELECT * FROM cross_arb_pairs WHERE status!='active' ORDER BY created_at DESC LIMIT 60")
            history = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()

    last_scan_raw = _live_state.get("last_scan_at")
    if last_scan_raw:
        try:
            ts = datetime.fromisoformat(last_scan_raw)
            last_scan_fmt = ts.strftime("%H:%M:%S UTC")
        except Exception:
            last_scan_fmt = last_scan_raw
    else:
        last_scan_fmt = "never"

    return render_template_string(
        DASHBOARD,
        live=ENABLE_TRADING,
        stats={"total": total, "active": active_count, "complete": complete,
               "failed": failed, "locked": locked, "realized": realized},
        active_pairs=active_pairs,
        history=history,
        kalshi_prices=_live_state.get("kalshi_prices", {}),
        poly_prices=_live_state.get("poly_prices", {}),
        scanner_opps=_live_state.get("last_opps", []),
        cycle=_live_state.get("cycle_count", 0),
        strikes_scanned=_live_state.get("strikes_scanned", 0),
        opps_count=_live_state.get("opps_found", 0),
        last_scan=last_scan_fmt,
        min_profit=MIN_PROFIT,
    )


@app.route("/api/status")
def api_status():
    return jsonify({
        "mode": "live" if ENABLE_TRADING else "paper",
        "poly_sdk": POLY_SDK_AVAILABLE,
        "poly_client_ready": get_poly_client() is not None,
        "cycle": _live_state.get("cycle_count", 0),
        "last_scan": _live_state.get("last_scan_at"),
        "opps_found": _live_state.get("opps_found", 0),
        "strikes_scanned": _live_state.get("strikes_scanned", 0),
        "min_profit": MIN_PROFIT,
    })


# ── Entry point ───────────────────────────────────────────────────────────────
if __name__ == "__main__":
    init_db()
    Thread(target=bot_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=PORT, debug=False)
