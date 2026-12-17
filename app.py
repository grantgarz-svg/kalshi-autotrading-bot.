import streamlit as st
import requests
import time
import datetime as dt
import uuid
import base64
import json
import csv
import inspect
import threading
import asyncio
import websockets
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from urllib.parse import urlparse
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


# ============================================================
# PAGE CONFIGURATION
# ============================================================

st.set_page_config(
    page_title="Vortex Scalper Pro",
    page_icon="🌪️",
    layout="wide",
)

st.title("🌪️ Vortex Scalper Pro - WebSocket Streaming Engine")
st.caption("High-frequency Kalshi trading dashboard with live WebSocket ticks, fail-closed risk caps, and universal position stop-losses")


# ============================================================
# CONSTANTS
# ============================================================

PROD_BASE_URL = "https://external-api.kalshi.com/trade-api/v2"
DEMO_BASE_URL = "https://external-api.demo.kalshi.co/trade-api/v2"

PROD_WS_URL = "wss://external-api-ws.kalshi.com/trade-api/ws/v2"
DEMO_WS_URL = "wss://external-api-ws.demo.kalshi.co/trade-api/ws/v2"

LOG_FILE = Path("kalshi_orders.csv")
ZERO = Decimal("0")
ACCOUNT_REFRESH_SECONDS = 5.0


# ============================================================
# THREAD-SAFE WEBSOCKET STATE
# ============================================================

class SharedWSState:
    def __init__(self):
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None
        self.active_ticker = None
        self.up_ask_display = "--"
        self.down_ask_display = "--"
        self.price_history = {}  # {ticker: [cents, ...]}
        self.pending_logs = []

    def push_log(self, message):
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%H:%M:%S")
        with self.lock:
            self.pending_logs.append(f"[{stamp}] {message}")
            self.pending_logs = self.pending_logs[-50:]

    def drain_logs(self):
        with self.lock:
            logs = list(self.pending_logs)
            self.pending_logs.clear()
            return logs

    def update_tick(self, ticker, yes_ask_cents, no_ask_cents):
        with self.lock:
            self.active_ticker = ticker
            self.up_ask_display = f"{yes_ask_cents}¢" if yes_ask_cents > 0 else "--"
            self.down_ask_display = f"{no_ask_cents}¢" if no_ask_cents > 0 else "--"
            hist = self.price_history.setdefault(ticker, [])
            hist.append(yes_ask_cents)
            self.price_history[ticker] = hist[-100:]

    def snapshot(self):
        with self.lock:
            return {
                "active_ticker": self.active_ticker,
                "up_ask_display": self.up_ask_display,
                "down_ask_display": self.down_ask_display,
                "price_history": {k: list(v) for k, v in self.price_history.items()},
            }


# ============================================================
# SESSION STATE INITIALIZATION
# ============================================================

DEFAULTS = {
    "running": False,
    "emergency_stop": False,
    "logs": [],
    "trade_logs": [],
    "paper_trades": [],
    "paper_positions": {},
    "paper_realized_pnl": ZERO,
    "live_entry_prices": {},
    "starting_live_balance": None,
    "cached_live_balance": ZERO,
    "cached_daily_spent": None,
    "last_account_refresh": 0.0,
    "force_account_refresh": True,
    "last_trade_time": None,
    "active_ticker": None,
    "up_ask_display": "--",
    "down_ask_display": "--",
    "last_order_id": None,
    "last_client_order_id": None,
    "last_fill_count": ZERO,
    "blacklisted_tickers": set(),
    "last_status_log": None,
    "price_history": {},  # {ticker: [cents, ...]}
}

for key, value in DEFAULTS.items():
    if key not in st.session_state:
        st.session_state[key] = value

if "ws_state" not in st.session_state:
    st.session_state.ws_state = SharedWSState()


# ============================================================
# HELPERS
# ============================================================

def D(value, default="0"):
    try:
        if value is None or value == "":
            return Decimal(default)
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(default)


def dollars_to_cents(value):
    d = D(value, "0")
    if d <= 0:
        return 0
    if d > 1:
        return int(d.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return int((d * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def log(message):
    stamp = now_utc().strftime("%H:%M:%S")
    line = f"[{stamp}] {message}"
    st.session_state.logs.append(line)
    st.session_state.logs = st.session_state.logs[-40:]


def log_once(msg_key, message):
    if st.session_state.get("last_status_log") != msg_key:
        log(message)
        st.session_state["last_status_log"] = msg_key


def append_order_log(row):
    fields = [
        "timestamp", "mode", "ticker", "outcome", "action", "book_side",
        "contracts", "price", "estimated_cost", "order_id", "client_order_id",
        "fill_count", "remaining_count", "status", "error",
    ]
    exists = LOG_FILE.exists()
    try:
        with LOG_FILE.open("a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fields)
            if not exists:
                writer.writeheader()
            writer.writerow({k: row.get(k, "") for k in fields})
    except Exception:
        pass


def load_private_key(text):
    return serialization.load_pem_private_key(
        text.encode("utf-8"),
        password=None,
    )


# ============================================================
# AUTHENTICATION & CLIENT
# ============================================================

def create_signature(private_key, timestamp, method, path):
    message = f"{timestamp}{method.upper()}{path}".encode("utf-8")
    if isinstance(private_key, Ed25519PrivateKey):
        signature = private_key.sign(message)
    else:
        signature = private_key.sign(
            message,
            padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()),
                salt_length=hashes.SHA256().digest_size,
            ),
            hashes.SHA256(),
        )
    return base64.b64encode(signature).decode("utf-8")


def create_headers(key_id, private_key, method, url):
    timestamp = str(int(time.time() * 1000))
    path = urlparse(url).path
    signature = create_signature(private_key, timestamp, method, path)
    return {
        "KALSHI-ACCESS-KEY": key_id,
        "KALSHI-ACCESS-SIGNATURE": signature,
        "KALSHI-ACCESS-TIMESTAMP": timestamp,
        "Content-Type": "application/json",
    }


class KalshiClient:
    def __init__(self, key_id, private_key_text, demo=False):
        self.key_id = key_id.strip()
        self.private_key = load_private_key(private_key_text)
        self.base_url = DEMO_BASE_URL if demo else PROD_BASE_URL

    def request(self, method, endpoint, params=None, body=None):
        url = self.base_url + endpoint
        headers = create_headers(self.key_id, self.private_key, method, url)

        response = requests.request(
            method=method,
            url=url,
            headers=headers,
            params=params,
            json=body,
            timeout=10,
        )

        if not response.ok:
            try:
                detail = response.json()
            except Exception:
                detail = response.text
            raise RuntimeError(f"Kalshi API {response.status_code}: {detail}")

        if not response.content:
            return {}

        return response.json()

    def get_markets(self, series_ticker=None, limit=50):
        params = {"status": "open", "limit": limit}
        if series_ticker:
            params["series_ticker"] = series_ticker
        return self.request("GET", "/markets", params=params)

    def get_market(self, ticker):
        return self.request("GET", f"/markets/{ticker}")

    def get_orderbook(self, ticker):
        return self.request("GET", f"/markets/{ticker}/orderbook")

    def get_balance(self):
        return self.request("GET", "/portfolio/balance")

    def intra_exchange_transfer(self, amount_cents, source_shard=0, dest_shard=2):
        body = {
            "amount": int(amount_cents),
            "source_exchange_shard": int(source_shard),
            "destination_exchange_shard": int(dest_shard),
            "source_subaccount": 0,
            "destination_subaccount": 0,
        }
        return self.request("POST", "/portfolio/intra_exchange_instance_transfer", body=body)

    def get_positions(self, ticker=None):
        params = {"limit": 1000}
        if ticker:
            params["ticker"] = ticker
        return self.request("GET", "/portfolio/positions", params=params)

    def get_fills(self, ticker=None, min_ts=None):
        params = {"limit": 500}
        if ticker:
            params["ticker"] = ticker
        if min_ts is not None:
            params["min_ts"] = int(min_ts)
        return self.request("GET", "/portfolio/fills", params=params)

    def get_order(self, order_id):
        return self.request("GET", f"/portfolio/orders/{order_id}")

    def create_v2_order(self, ticker, client_order_id, book_side, contracts, price_dollars, reduce_only=False):
        formatted_price = f"{D(price_dollars):.4f}"
        body = {
            "ticker": ticker,
            "client_order_id": client_order_id,
            "side": book_side,
            "count": str(int(contracts)),
            "price": formatted_price,
            "time_in_force": "immediate_or_cancel",
            "self_trade_prevention_type": "taker_at_cross",
            "reduce_only": bool(reduce_only),
        }
        return self.request("POST", "/portfolio/events/orders", body=body)


# ============================================================
# WEBSOCKET BACKGROUND STREAMING ENGINE (THREAD-SAFE)
# ============================================================

async def ws_listener(ws_state, key_id, private_key_obj, demo, series_prefix):
    ws_url = DEMO_WS_URL if demo else PROD_WS_URL
    connect_params = inspect.signature(websockets.connect).parameters
    header_kwarg = "additional_headers" if "additional_headers" in connect_params else "extra_headers"

    while not ws_state.stop_event.is_set():
        try:
            timestamp = str(int(time.time() * 1000))
            signature = create_signature(private_key_obj, timestamp, "GET", "/trade-api/ws/v2")
            headers = {
                "KALSHI-ACCESS-KEY": key_id.strip(),
                "KALSHI-ACCESS-SIGNATURE": signature,
                "KALSHI-ACCESS-TIMESTAMP": timestamp,
            }

            async with websockets.connect(ws_url, **{header_kwarg: headers}) as websocket:
                sub_msg = {
                    "id": 1,
                    "cmd": "subscribe",
                    "params": {
                        "channels": ["ticker"]
                    },
                }
                await websocket.send(json.dumps(sub_msg))
                ws_state.push_log("⚡ WebSocket connected: Streaming live ticks!")

                while not ws_state.stop_event.is_set():
                    try:
                        message = await asyncio.wait_for(websocket.recv(), timeout=1.0)
                    except asyncio.TimeoutError:
                        continue

                    data = json.loads(message)
                    if data.get("type") == "ticker":
                        msg_body = data.get("msg", {})
                        t = msg_body.get("market_ticker")
                        if not t:
                            continue
                        if series_prefix and not t.upper().startswith(series_prefix.upper()):
                            continue

                        yes_ask = dollars_to_cents(msg_body.get("yes_ask_dollars") or msg_body.get("yes_ask"))
                        no_ask = dollars_to_cents(msg_body.get("no_ask_dollars") or msg_body.get("no_ask"))
                        if yes_ask > 0:
                            ws_state.update_tick(t, yes_ask, no_ask)

        except Exception as e:
            if ws_state.stop_event.is_set():
                break
            ws_state.push_log(f"⚠️ WebSocket dropped: {e}. Reconnecting in 3s...")
            await asyncio.sleep(3)


def start_websocket_thread(ws_state, key_id, private_key_obj, demo, series_prefix):
    if ws_state.thread and ws_state.thread.is_alive():
        return

    ws_state.stop_event.clear()

    def run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(ws_listener(ws_state, key_id, private_key_obj, demo, series_prefix))
        finally:
            loop.close()

    t = threading.Thread(target=run, daemon=True)
    ws_state.thread = t
    t.start()


def stop_websocket_thread(ws_state):
    ws_state.stop_event.set()


# ============================================================
# MARKET & MEMORY HELPERS
# ============================================================

def parse_time(value):
    if not value:
        return None
    if isinstance(value, (int, float)):
        return dt.datetime.fromtimestamp(float(value), tz=dt.timezone.utc)
    text = str(value)
    try:
        return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(dt.timezone.utc)
    except Exception:
        return None


def market_minutes_remaining(market):
    close = parse_time(market.get("close_time")) or parse_time(market.get("expiration_time"))
    if close is None:
        return None
    return (close - now_utc()).total_seconds() / 60


def get_both_prices(client, ticker):
    try:
        res = client.get_orderbook(ticker)
        ob = res.get("orderbook_fp") or res.get("orderbook") or res
        yes_levels = ob.get("yes_dollars") or ob.get("yes") or []
        no_levels = ob.get("no_dollars") or ob.get("no") or []

        def extract_best_bid(levels):
            if not levels:
                return 0
            lvl = levels[-1]
            if isinstance(lvl, (list, tuple)):
                return dollars_to_cents(lvl[0])
            if isinstance(lvl, dict):
                return dollars_to_cents(lvl.get("price", 0))
            return 0

        yes_bid = extract_best_bid(yes_levels)
        no_bid = extract_best_bid(no_levels)

        yes_ask = (100 - no_bid) if no_bid > 0 else 0
        no_ask = (100 - yes_bid) if yes_bid > 0 else 0

        return {"YES": {"ask": yes_ask, "bid": yes_bid}, "NO": {"ask": no_ask, "bid": no_bid}}
    except Exception:
        return None


def evaluate_historical_memory(price_history_list, intended_outcome):
    if len(price_history_list) < 5:
        return True
    recent = price_history_list[-20:]
    momentum = recent[-1] - recent[0]
    if intended_outcome == "YES":
        return momentum >= -3
    return momentum <= 3


def find_active_market_with_liquidity(
    client,
    series_ticker,
    min_expiry_mins=0,
    outcome_mode="YES",
    min_up=15,
    max_up=65,
    min_down=15,
    max_down=65,
    use_memory_filter=True,
):
    try:
        res = client.get_markets(series_ticker=series_ticker, limit=30)
        markets = res.get("markets", [])
    except Exception:
        return None, None, 0

    open_markets = [m for m in markets if str(m.get("status", "")).lower() not in ("closed", "settled", "finalized")]
    valid_markets = [
        m for m in open_markets
        if market_minutes_remaining(m) is not None and market_minutes_remaining(m) > min_expiry_mins
    ]

    if not valid_markets:
        valid_markets = [
            m for m in open_markets
            if market_minutes_remaining(m) is not None and market_minutes_remaining(m) > 0
        ]

    if not valid_markets:
        return None, None, 0

    for m in valid_markets:
        t = m.get("ticker")
        prices = get_both_prices(client, t)
        if not prices:
            continue

        ask_up = prices["YES"]["ask"]
        ask_down = prices["NO"]["ask"]

        st.session_state.active_ticker = t
        st.session_state.up_ask_display = f"{ask_up}¢" if ask_up > 0 else "--"
        st.session_state.down_ask_display = f"{ask_down}¢" if ask_down > 0 else "--"

        hist = st.session_state.price_history.setdefault(t, [])
        if ask_up > 0:
            hist.append(ask_up)
            st.session_state.price_history[t] = hist[-100:]

        if outcome_mode in ["YES", "BOTH"]:
            if min_up <= ask_up <= max_up:
                if not use_memory_filter or evaluate_historical_memory(st.session_state.price_history[t], "YES"):
                    return m, "YES", ask_up

        if outcome_mode in ["NO", "BOTH"]:
            if min_down <= ask_down <= max_down:
                if not use_memory_filter or evaluate_historical_memory(st.session_state.price_history[t], "NO"):
                    return m, "NO", ask_down

        time.sleep(0.02)

    return None, None, 0


def outcome_to_book_side(outcome, action):
    if outcome == "YES":
        return "bid" if action == "BUY" else "ask"
    return "ask" if action == "BUY" else "bid"


def outcome_price_to_book_price(outcome, action, outcome_cents):
    p = D(outcome_cents) / D(100)
    if outcome == "YES":
        return p
    return D(1) - p


def extract_all_positions(positions_response):
    active_positions = []
    rows = positions_response.get("market_positions", []) or positions_response.get("positions", []) or []
    for row in rows:
        row_ticker = row.get("ticker") or row.get("market_ticker") or row.get("event_ticker")
        raw = row.get("position_fp") if row.get("position_fp") is not None else row.get("position")
        if raw is None:
            raw = row.get("count") or row.get("balance") or 0
        position = D(raw)
        row_outcome = str(row.get("outcome", row.get("side", ""))).upper()

        if position > 0:
            oc = "YES" if row_outcome not in ("NO", "DOWN") else "NO"
            active_positions.append({"ticker": row_ticker, "outcome": oc, "contracts": position})
        elif position < 0:
            oc = "NO" if row_outcome not in ("YES", "UP") else "YES"
            active_positions.append({"ticker": row_ticker, "outcome": oc, "contracts": abs(position)})
    return active_positions


def reconstruct_average_entry(fills, ticker, outcome):
    relevant = []
    target_outcome = outcome.upper()
    for fill in fills:
        if fill.get("ticker") and fill.get("ticker") != ticker:
            continue
        fill_side = str(fill.get("side", fill.get("outcome", ""))).upper()
        if fill_side in ("YES", "NO") and fill_side != target_outcome:
            continue
        action = str(fill.get("action", "")).upper()
        if action not in ("BUY", "SELL"):
            continue
        qty = D(fill.get("count_fp") or fill.get("count") or 0)
        price = D(fill.get("price_dollars") or fill.get("price") or 0)
        if price > 1:
            price = price / D(100)
        if qty <= 0 or price <= 0:
            continue
        relevant.append((str(fill.get("created_time", "")), action, qty, price))

    relevant.sort(key=lambda x: x[0])
    lots = []
    for _, action, qty, price in relevant:
        if action == "BUY":
            lots.append([qty, price])
        else:
            remaining = qty
            while remaining > 0 and lots:
                l_qty, _ = lots[0]
                take = min(remaining, l_qty)
                lots[0][0] -= take
                remaining -= take
                if lots[0][0] <= 0:
                    lots.pop(0)

    total_qty = sum((l[0] for l in lots),
