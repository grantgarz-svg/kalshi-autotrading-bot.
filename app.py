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
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, ROUND_CEILING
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
    "last_auth_fingerprint": None,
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


def sanitize_key_id(raw_key_id):
    if not raw_key_id:
        return ""
    return raw_key_id.strip().strip('"').strip("'").strip()


def is_valid_key_id(cleaned_key_id):
    if not cleaned_key_id:
        return False
    try:
        uuid.UUID(cleaned_key_id)
        return True
    except ValueError:
        return False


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
    cleaned = text.strip().replace("\\n", "\n")
    return serialization.load_pem_private_key(
        cleaned.encode("utf-8"),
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
        "KALSHI-ACCESS-KEY": sanitize_key_id(key_id),
        "KALSHI-ACCESS-SIGNATURE": signature,
        "KALSHI-ACCESS-TIMESTAMP": timestamp,
        "Content-Type": "application/json",
    }


class KalshiClient:
    def __init__(self, key_id, private_key_text, demo=False):
        self.key_id = sanitize_key_id(key_id)
        if not is_valid_key_id(self.key_id):
            raise ValueError("Invalid Kalshi API Key ID format (expected UUID like a952bcbe-ec3b-4b5b-b8f9-11dae589608c).")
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
    cleaned_key = sanitize_key_id(key_id)

    while not ws_state.stop_event.is_set():
        try:
            timestamp = str(int(time.time() * 1000))
            signature = create_signature(private_key_obj, timestamp, "GET", "/trade-api/ws/v2")
            headers = {
                "KALSHI-ACCESS-KEY": cleaned_key,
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
            best = 0
            for lvl in levels:
                if isinstance(lvl, (list, tuple)) and len(lvl) > 0:
                    c = dollars_to_cents(lvl[0])
                elif isinstance(lvl, dict):
                    c = dollars_to_cents(lvl.get("price", 0))
                else:
                    c = 0
                if c > best:
                    best = c
            return best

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

        if target_outcome == "NO":
            raw_price = fill.get("no_price_dollars") or fill.get("no_price")
            if raw_price is None:
                yes_raw = fill.get("yes_price_dollars") or fill.get("yes_price") or fill.get("price_dollars") or fill.get("price")
                if yes_raw is not None:
                    yp = D(yes_raw)
                    if yp > 1:
                        yp = yp / D(100)
                    price = D(1) - yp
                else:
                    price = ZERO
            else:
                price = D(raw_price)
                if price > 1:
                    price = price / D(100)
        else:
            raw_price = fill.get("yes_price_dollars") or fill.get("yes_price") or fill.get("price_dollars") or fill.get("price") or 0
            price = D(raw_price)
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

    total_qty = sum((l[0] for l in lots), ZERO)
    if total_qty <= 0:
        return None
    total_cost = sum((l[0] * l[1] for l in lots), ZERO)
    return total_cost / total_qty


def utc_day_start_timestamp():
    today = now_utc().replace(hour=0, minute=0, second=0, microsecond=0)
    return int(today.timestamp())


def calculate_daily_spend(client):
    fills_response = client.get_fills(min_ts=utc_day_start_timestamp())
    fills = fills_response.get("fills", [])
    total = ZERO
    for fill in fills:
        if str(fill.get("action", "")).lower() != "buy":
            continue
        qty = D(fill.get("count_fp") or fill.get("count") or 0)
        side = str(fill.get("side", fill.get("outcome", ""))).upper()
        if side == "NO":
            raw_p = fill.get("no_price_dollars") or fill.get("no_price") or fill.get("price_dollars") or fill.get("price") or 0
        else:
            raw_p = fill.get("yes_price_dollars") or fill.get("yes_price") or fill.get("price_dollars") or fill.get("price") or 0
        price = D(raw_p)
        if price > 1:
            price = price / D(100)
        fee = D(fill.get("fee_cost", 0))
        total += (qty * price) + fee
    return total


def make_client_order_id():
    return f"vortex-{uuid.uuid4().hex}"


def calculate_contracts(max_dollars, price_cents, remaining_daily):
    if price_cents <= 0:
        return 0
    price = D(price_cents) / D(100)
    allowed = min(D(max_dollars), D(remaining_daily))
    if allowed <= 0:
        return 0
    return int(allowed / price)


def submit_trade(client, mode, ticker, outcome, action, contracts, outcome_cents, reduce_only=False):
    book_side = outcome_to_book_side(outcome, action)
    book_price = outcome_price_to_book_price(outcome, action, outcome_cents)
    estimated_cost = D(contracts) * (D(outcome_cents) / D(100))
    client_order_id = make_client_order_id()

    st.session_state.last_client_order_id = client_order_id
    pos_key = f"{ticker}_{outcome}"

    if mode == "PAPER TRADING":
        contracts_d = D(contracts)
        price_d = D(outcome_cents) / D(100)
        if pos_key not in st.session_state.paper_positions:
            st.session_state.paper_positions[pos_key] = {
                "contracts": ZERO,
                "avg_cost": ZERO,
                "ticker": ticker,
                "outcome": outcome,
            }
        pos = st.session_state.paper_positions[pos_key]
        if action == "BUY":
            total_current_cost = pos["contracts"] * pos["avg_cost"]
            pos["contracts"] += contracts_d
            pos["avg_cost"] = (total_current_cost + (contracts_d * price_d)) / pos["contracts"]
        elif action == "SELL":
            st.session_state.paper_realized_pnl += (price_d - pos["avg_cost"]) * contracts_d
            pos["contracts"] -= contracts_d
            if pos["contracts"] <= 0:
                pos["contracts"] = ZERO
                pos["avg_cost"] = ZERO
        st.session_state.paper_positions[pos_key] = pos
        log(f"📝 PAPER {action} {contracts} {outcome} {ticker} @ {outcome_cents}¢")
        trade_entry = {
            "Time": now_utc().strftime("%H:%M:%S"),
            "Mode": mode,
            "Action": action,
            "Outcome": outcome,
            "Ticker": ticker,
            "Contracts": contracts,
            "Price": f"{outcome_cents}¢",
            "Cost/Value": f"${estimated_cost:.2f}",
            "Status": "Filled",
        }
        st.session_state.trade_logs.append(trade_entry)
        st.session_state.paper_trades.append(trade_entry)
        return {
            "order_id": "PAPER",
            "client_order_id": client_order_id,
            "fill_count": D(contracts),
            "remaining_count": ZERO,
            "status": "paper_fill",
        }

    try:
        response = client.create_v2_order(
            ticker=ticker,
            client_order_id=client_order_id,
            book_side=book_side,
            contracts=contracts,
            price_dollars=book_price,
            reduce_only=reduce_only,
        )
        order = response.get("order", response)
        order_id = order.get("order_id")
        fill_count_value = D(order.get("fill_count") or order.get("fill_count_fp") or 0)
        remaining = D(order.get("remaining_count") or order.get("remaining_count_fp") or 0)
        status = order.get("status", "submitted")

        st.session_state.last_order_id = order_id
        st.session_state.last_fill_count = fill_count_value
        st.session_state.force_account_refresh = True

        if action == "BUY" and fill_count_value > 0:
            avg_fill = order.get("average_fill_price")
            if avg_fill is not None:
                avg_fill_d = D(avg_fill)
                if avg_fill_d > 1:
                    avg_fill_d = avg_fill_d / D(100)
                # V2 book prices are YES-denominated; convert for NO positions
                if outcome == "NO":
                    avg_fill_d = D(1) - avg_fill_d
                st.session_state.live_entry_prices[pos_key] = avg_fill_d
            else:
                st.session_state.live_entry_prices[pos_key] = D(outcome_cents) / D(100)
        elif action == "SELL" and fill_count_value > 0 and remaining == 0:
            st.session_state.live_entry_prices.pop(pos_key, None)

        append_order_log({
            "timestamp": now_utc().isoformat(),
            "mode": mode,
            "ticker": ticker,
            "outcome": outcome,
            "action": action,
            "book_side": book_side,
            "contracts": contracts,
            "price": f"{book_price:.4f}",
            "estimated_cost": f"{estimated_cost:.4f}",
            "order_id": order_id or "",
            "client_order_id": client_order_id,
            "fill_count": f"{fill_count_value:.2f}",
            "remaining_count": f"{remaining:.2f}",
            "status": status,
            "error": "",
        })
        log(f"🟢 LIVE ORDER {action}: {fill_count_value}/{contracts} {outcome} {ticker} @ {outcome_cents}¢ ({status})")

        st.session_state.trade_logs.append({
            "Time": now_utc().strftime("%H:%M:%S"),
            "Mode": mode,
            "Action": action,
            "Outcome": outcome,
            "Ticker": ticker,
            "Contracts": int(fill_count_value),
            "Price": f"{outcome_cents}¢",
            "Cost/Value": f"${estimated_cost:.2f}",
            "Status": status,
        })

        return {
            "order_id": order_id,
            "client_order_id": client_order_id,
            "fill_count": fill_count_value,
            "remaining_count": remaining,
            "status": status,
        }
    except Exception as error:
        log(f"❌ LIVE ORDER FAILED: {error}")
        raise


def manage_position(client, mode, position, avg_entry, take_profit_pct, stop_loss_pct, enable_panic, panic_mins):
    if position["contracts"] <= 0:
        return False

    ticker = position["ticker"]
    outcome = position["outcome"]
    contracts = int(position["contracts"])
    if outcome not in ("YES", "NO"):
        return False

    try:
        market_data = client.get_market(ticker)
        market = market_data.get("market", market_data)
        mins_left = market_minutes_remaining(market)

        prices = get_both_prices(client, ticker)
        if not prices:
            log(f"⚠️ Warning: Could not fetch prices for {ticker} during exit check.")
            return False
        current_bid = prices[outcome]["bid"]
        if current_bid <= 0:
            log_once(f"nobid_{ticker}", f"⏳ Holding {ticker} {outcome}: Current order book bid is 0¢ (no active buyers yet).")
            return False
    except Exception as e:
        log(f"⚠️ Exit check API error for {ticker}: {e}")
        return False

    current = D(current_bid) / D(100)
    pos_key = f"{ticker}_{outcome}"

    if mode == "LIVE TRADING":
        if pos_key in st.session_state.live_entry_prices:
            avg_entry = st.session_state.live_entry_prices[pos_key]
        elif avg_entry is None or avg_entry <= 0:
            log_once(f"nocache_{ticker}", f"⚠️ Holding {ticker}: Live entry price cache missing.")
            return False

    if avg_entry is None or avg_entry <= 0:
        log_once(f"badentry_{ticker}", f"⚠️ Holding {ticker}: Average entry cost is invalid (${avg_entry}).")
        return False

    roi_pct = ((current - avg_entry) / avg_entry) * D(100)
    tp_target_cents = int((avg_entry * (D(1) + D(take_profit_pct) / D(100)) * D(100)).to_integral_value(rounding=ROUND_CEILING))
    tp_target_cents = min(99, max(1, tp_target_cents))

    reason = None
    sell_price_cents = current_bid

    if take_profit_pct > 0 and (roi_pct >= D(take_profit_pct) or current_bid >= tp_target_cents):
        reason = f"TAKE PROFIT (+{roi_pct:.2f}%)"
        # In live mode, submit at TP floor so Kalshi fills at best bid with price improvement even if bid dips 1c in transit
        sell_price_cents = current_bid if mode == "PAPER TRADING" else max(1, min(current_bid, tp_target_cents))
    elif stop_loss_pct > 0 and roi_pct <= -D(stop_loss_pct):
        reason = f"STOP LOSS ({roi_pct:.2f}%)"
        # In live mode, cross 2c below bid so IOC stop-loss doesn't miss on a fast drop
        sell_price_cents = current_bid if mode == "PAPER TRADING" else max(1, current_bid - 2)
    elif enable_panic and mins_left is not None and mins_left <= panic_mins and current < avg_entry:
        reason = f"TIME PANIC EXIT ({roi_pct:.2f}%)"
        sell_price_cents = current_bid if mode == "PAPER TRADING" else max(1, current_bid - 2)

    if reason is None:
        log_once(
            f"holding_{ticker}_{current_bid}",
            f"📊 Holding {ticker} {outcome} | Entry: ${avg_entry:.2f} | Bid: {current_bid}¢ | TP Target: {tp_target_cents}¢ | ROI: {roi_pct:+.2f}%",
        )
        return False

    log(f"🌪️ VORTEX {reason}: {ticker} {outcome} entry=${avg_entry:.4f}, bid={current_bid}¢, limit={sell_price_cents}¢")
    res = submit_trade(
        client=client,
        mode=mode,
        ticker=ticker,
        outcome=outcome,
        action="SELL",
        contracts=contracts,
        outcome_cents=sell_price_cents,
        reduce_only=True,
    )

    if res["fill_count"] > 0 and res["remaining_count"] == 0:
        st.session_state.blacklisted_tickers.add(pos_key)
        st.session_state.live_entry_prices.pop(pos_key, None)
        st.session_state["last_status_log"] = None
        return True

    log(f"⚠️ Exit order for {ticker} did not fully fill ({res['fill_count']}/{contracts}). Will retry next tick.")
    return False


# ============================================================
# SIDEBAR CONTROLS
# ============================================================

with st.sidebar:
    st.header("🔑 Account")
    trading_mode = st.radio("Trading mode", ["PAPER TRADING", "LIVE TRADING"], index=0)
    demo_mode = st.checkbox("Use Kalshi Demo API", value=False)

    key_id_default = st.secrets.get("KALSHI_API_KEY_ID", "") if "KALSHI_API_KEY_ID" in st.secrets else ""
    private_key_default = st.secrets.get("KALSHI_PRIVATE_KEY", "") if "KALSHI_PRIVATE_KEY" in st.secrets else ""

    raw_key_id = st.text_input("Kalshi API Key ID", value=key_id_default, type="password")
    key_id = sanitize_key_id(raw_key_id)
    if key_id and not is_valid_key_id(key_id):
        st.error("API Key ID must be a UUID (e.g., a952bcbe-ec3b-4b5b-b8f9-11dae589608c).")

    private_key_text = st.text_area("Private Key PEM", value=private_key_default, height=180)

    auth_fingerprint = (key_id, bool(private_key_text.strip()), demo_mode)
    if st.session_state.last_auth_fingerprint != auth_fingerprint:
        st.session_state.last_auth_fingerprint = auth_fingerprint
        st.session_state.force_account_refresh = True
        st.session_state.last_status_log = None
        st.session_state.starting_live_balance = None

    st.divider()
    st.header("📊 Market & WebSocket Memory")
    series_ticker = st.text_input("Market Series", value="KXBTC15M")
    display_outcome = st.selectbox("Entry outcome", ["UP", "DOWN", "BOTH (UP & DOWN)"])
    if display_outcome == "UP":
        outcome_mode = "YES"
    elif display_outcome == "DOWN":
        outcome_mode = "NO"
    else:
        outcome_mode = "BOTH"

    use_memory_filter = st.checkbox("🧠 Enable Historical Memory Filter", value=True)

    st.divider()
    st.header("💰 Risk & Panic Exit")
    max_dollars_trade = st.number_input("Maximum dollars per trade", min_value=0.01, max_value=10000.00, value=5.00, step=0.50)
    daily_cap = st.number_input("Daily spending cap", min_value=0.01, max_value=100000.00, value=15.00, step=1.00)

    min_entry_up, max_entry_up = 15, 65
    min_entry_down, max_entry_down = 15, 65

    if display_outcome in ["UP", "BOTH (UP & DOWN)"]:
        st.subheader("🟢 UP (YES) Entry Limits")
        c1, c2 = st.columns(2)
        with c1:
            min_entry_up = st.slider("Min UP", 1, 99, 15, format="%d¢", key="min_up")
        with c2:
            max_entry_up = st.slider("Max UP", 1, 99, 65, format="%d¢", key="max_up")

    if display_outcome in ["DOWN", "BOTH (UP & DOWN)"]:
        st.subheader("🔴 DOWN (NO) Entry Limits")
        c3, c4 = st.columns(2)
        with c3:
            min_entry_down = st.slider("Min DOWN", 1, 99, 15, format="%d¢", key="min_down")
        with c4:
            max_entry_down = st.slider("Max DOWN", 1, 99, 65, format="%d¢", key="max_down")

    max_spread = st.slider("Max Bid/Ask Spread", min_value=1, max_value=50, value=5, format="%d¢")
    cooldown = st.slider("Cooldown between entries", min_value=10, max_value=1800, value=45, step=5, format="%d seconds")
    min_minutes_to_expiry = st.number_input("Do not enter if expiration is closer than", min_value=0.0, max_value=120.0, value=2.0, step=0.5)

    take_profit_pct = st.number_input("Take profit % (ROI)", min_value=0.0, max_value=500.0, value=8.0, step=1.0)
    stop_loss_pct = st.number_input("Stop loss % (ROI)", min_value=0.0, max_value=99.0, value=15.0, step=1.0)

    st.divider()
    st.subheader("🚨 Time-Based Panic Exit")
    enable_panic_exit = st.checkbox("Enable Panic Exit before expiry", value=True)
    panic_minutes_threshold = st.number_input("Panic exit if minutes left <=", min_value=0.5, max_value=5.0, value=2.0, step=0.5)

    st.divider()
    st.header("🕐 Trading Hours")
    c1, c2 = st.columns(2)
    with c1:
        start_time = st.time_input("Start", dt.time(0, 0))
    with c2:
        end_time = st.time_input("End", dt.time(23, 59))


# ============================================================
# SAFETY GATE
# ============================================================

live_confirmed = False
if trading_mode == "LIVE TRADING":
    if demo_mode:
        st.info("ℹ️ LIVE TRADING is pointed at the Kalshi Demo API (simulated funds).")
    else:
        st.warning("⚠️ LIVE TRADING ON PRODUCTION CAN PLACE REAL MONEY ORDERS.")
    confirmation = st.text_input("Type LIVE I UNDERSTAND to enable live orders", type="password")
    live_confirmed = (confirmation.strip() == "LIVE I UNDERSTAND")
    if not live_confirmed:
        st.error("Live orders are locked until confirmation phrase is entered.")


# ============================================================
# START / STOP ACTIONS
# ============================================================

c1, c2, c3 = st.columns(3)
with c1:
    if st.button("▶ START VORTEX", type="primary", use_container_width=True):
        if not is_valid_key_id(key_id):
            st.error("Enter a valid Kalshi API Key ID (UUID format).")
        elif not private_key_text:
            st.error("Provide the private key.")
        elif trading_mode == "LIVE TRADING" and not live_confirmed:
            st.error("Live confirmation required.")
        else:
            if trading_mode == "LIVE TRADING":
                try:
                    auto_client = KalshiClient(key_id, private_key_text, demo_mode)
                    bal_data = auto_client.get_balance()
                    total_cents = int(bal_data.get("balance", 0))
                    st.session_state.starting_live_balance = D(total_cents) / D(100)

                    if not demo_mode and ("KXBTC" in series_ticker.upper() or "CRYPTO" in series_ticker.upper()):
                        target_shard = 2
                        if total_cents > 0:
                            auto_client.intra_exchange_transfer(amount_cents=total_cents, source_shard=0, dest_shard=target_shard)
                            log(f"🌪️ Transferred {total_cents} cents to Crypto Shard {target_shard}!")
                    time.sleep(0.5)
                except Exception as e:
                    log(f"⚠️ Startup balance/shard check note: {e}")

            st.session_state.running = True
            st.session_state.emergency_stop = False
            st.session_state.force_account_refresh = True

            try:
                pk_obj = load_private_key(private_key_text)
                start_websocket_thread(st.session_state.ws_state, key_id, pk_obj, demo_mode, series_ticker)
            except Exception as ws_err:
                log(f"⚠️ Failed to start WebSocket thread: {ws_err}")

            log(f"Vortex Scalper Pro started ({trading_mode}) with WebSocket streaming.")
            st.rerun()

with c2:
    if st.button("⏹ STOP", use_container_width=True):
        st.session_state.running = False
        stop_websocket_thread(st.session_state.ws_state)
        log("Vortex stopped.")
        st.rerun()

with c3:
    if st.button("🛑 EMERGENCY STOP", type="secondary", use_container_width=True):
        st.session_state.running = False
        st.session_state.emergency_stop = True
        stop_websocket_thread(st.session_state.ws_state)
        log("🛑 EMERGENCY STOP ACTIVATED.")
        st.rerun()

if st.session_state.emergency_stop:
    st.error("🛑 EMERGENCY STOP IS ACTIVE.")


# ============================================================
# BOT ENGINE LOOP (FAIL-CLOSED + UNIVERSAL STOP-LOSS)
# ============================================================

def run_bot_cycle(client, daily_spent):
    if st.session_state.emergency_stop:
        st.session_state.running = False
        stop_websocket_thread(st.session_state.ws_state)
        st.rerun()
        return

    current_time = dt.datetime.now().time()
    if not (start_time <= current_time <= end_time):
        return

    if daily_spent is None:
        log_once("unverified_spend", "⚠️ Daily spend unverified (API error) — pausing new entries.")
        return

    if daily_spent >= D(daily_cap):
        log(f"🛑 Daily spending cap reached (${daily_spent:.2f} / ${daily_cap:.2f}). Stopping.")
        st.session_state.running = False
        stop_websocket_thread(st.session_state.ws_state)
        st.rerun()
        return

    # 1. GUARANTEED POSITION CHECK (FAIL CLOSED ON API ERROR)
    try:
        if trading_mode == "LIVE TRADING":
            pos_res = client.get_positions()
            active_positions = extract_all_positions(pos_res)
        else:
            active_positions = [p for p in st.session_state.paper_positions.values() if p["contracts"] > 0]
    except Exception as e:
        log(f"⚠️ Position check failed ({e}) — skipping entries this tick (fail-closed).")
        return

    for pos in active_positions:
        pos_key = f"{pos['ticker']}_{pos['outcome']}"
        if trading_mode == "PAPER TRADING":
            avg_entry = pos.get("avg_cost")
        else:
            avg_entry = st.session_state.live_entry_prices.get(pos_key)
            if not avg_entry:
                try:
                    fills_res = client.get_fills(ticker=pos["ticker"])
                    avg_entry = reconstruct_average_entry(fills_res.get("fills", []), pos["ticker"], pos["outcome"])
                    if avg_entry:
                        st.session_state.live_entry_prices[pos_key] = avg_entry
                except Exception:
                    pass

        exited = manage_position(
            client=client,
            mode=trading_mode,
            position=pos,
            avg_entry=avg_entry,
            take_profit_pct=take_profit_pct,
            stop_loss_pct=stop_loss_pct,
            enable_panic=enable_panic_exit,
            panic_mins=panic_minutes_threshold,
        )
        if exited:
            st.session_state.last_trade_time = now_utc()
            return

    if active_positions:
        return
    if trading_mode == "LIVE TRADING" and st.session_state.live_entry_prices:
        st.session_state.live_entry_prices.clear()

    # 2. ENTRY SCANNER
    try:
        market, found_outcome, entry_price = find_active_market_with_liquidity(
            client,
            series_ticker,
            min_expiry_mins=float(min_minutes_to_expiry),
            outcome_mode=outcome_mode,
            min_up=min_entry_up,
            max_up=max_entry_up,
            min_down=min_entry_down,
            max_down=max_entry_down,
            use_memory_filter=use_memory_filter,
        )

        if not market or entry_price <= 0 or entry_price >= 100:
            return

        ticker = market.get("ticker")
    except Exception:
        return

    pos_key = f"{ticker}_{found_outcome}"
    if pos_key in st.session_state.blacklisted_tickers:
        return

    prices = get_both_prices(client, ticker)
    if not prices:
        return
    live_bid = prices[found_outcome]["bid"]
    spread = entry_price - live_bid

    cur_min = min_entry_up if found_outcome == "YES" else min_entry_down
    cur_max = max_entry_up if found_outcome == "YES" else max_entry_down

    signal = True
    if not (cur_min <= entry_price <= cur_max):
        signal = False
    elif spread > max_spread:
        signal = False
    elif live_bid <= (entry_price * (1 - stop_loss_pct / 100)):
        signal = False
    elif st.session_state.last_trade_time:
        elapsed = (now_utc() - st.session_state.last_trade_time).total_seconds()
        if elapsed < cooldown:
            signal = False

    if signal:
        st.session_state["last_status_log"] = None
        remaining_daily = D(daily_cap) - daily_spent
        contracts = calculate_contracts(D(max_dollars_trade), entry_price, remaining_daily)
        if contracts <= 0:
            return

        estimated_cost = D(contracts) * (D(entry_price) / D(100))
        if estimated_cost > D(max_dollars_trade) or estimated_cost > remaining_daily:
            log(f"🛑 Blocked oversized order: ${estimated_cost:.2f} > max ${max_dollars_trade:.2f} / rem ${remaining_daily:.2f}")
            return

        log(f"🌪️ VORTEX SIGNAL: BUY {contracts} {found_outcome} {ticker} @ {entry_price}¢ (${estimated_cost:.2f})")
        try:
            res = submit_trade(
                client=client,
                mode=trading_mode,
                ticker=ticker,
                outcome=found_outcome,
                action="BUY",
                contracts=contracts,
                outcome_cents=entry_price,
                reduce_only=False,
            )
            if res["fill_count"] > 0:
                st.session_state.last_trade_time = now_utc()
        except Exception:
            pass


# ============================================================
# 1-SECOND MONITORING LOOP (WITH CACHED ACCOUNT POLLS)
# ============================================================

@st.fragment(run_every=1)
def render_dashboard_and_tick():
    for ws_log in st.session_state.ws_state.drain_logs():
        st.session_state.logs.append(ws_log)
    st.session_state.logs = st.session_state.logs[-40:]

    ws_snap = st.session_state.ws_state.snapshot()
    if ws_snap["active_ticker"]:
        st.session_state.active_ticker = ws_snap["active_ticker"]
        st.session_state.up_ask_display = ws_snap["up_ask_display"]
        st.session_state.down_ask_display = ws_snap["down_ask_display"]
        for t, hist in ws_snap["price_history"].items():
            st.session_state.price_history[t] = hist

    st.subheader("🌪️ Vortex Dashboard & Daily Spend Tracker")

    client = None
    if is_valid_key_id(key_id) and private_key_text:
        try:
            client = KalshiClient(key_id=key_id, private_key_text=private_key_text, demo=demo_mode)
        except Exception as error:
            if st.session_state.running:
                st.error(f"Auth/key error: {error}")
                st.session_state.running = False
                stop_websocket_thread(st.session_state.ws_state)
                st.rerun()

    now_mono = time.monotonic()
    should_refresh_account = (
        st.session_state.force_account_refresh
        or (now_mono - st.session_state.last_account_refresh) >= ACCOUNT_REFRESH_SECONDS
    )

    if client and should_refresh_account:
        st.session_state.last_account_refresh = now_mono
        st.session_state.force_account_refresh = False
        try:
            bal_data = client.get_balance()
            live_bal = D(bal_data.get("balance", 0)) / D(100)
            st.session_state.cached_live_balance = live_bal
            if st.session_state.starting_live_balance is None:
                st.session_state.starting_live_balance = live_bal
        except Exception as e:
            log_once("bal_err", f"⚠️ Balance fetch failed: {e}")

        if trading_mode == "LIVE TRADING":
            try:
                st.session_state.cached_daily_spent = calculate_daily_spend(client)
            except Exception as e:
                log_once("spend_err", f"⚠️ Daily spend fetch failed: {e}")
                st.session_state.cached_daily_spent = None

    live_bal = st.session_state.cached_live_balance
    live_pnl = (live_bal - st.session_state.starting_live_balance) if st.session_state.starting_live_balance is not None else ZERO

    if trading_mode == "LIVE TRADING":
        daily_spent = st.session_state.cached_daily_spent
    else:
        daily_spent = sum(
            (D(str(row.get("Cost/Value", row.get("Cost", "0"))).replace("$", "")) for row in st.session_state.paper_trades if row.get("Action") == "BUY"),
            ZERO,
        )

    paper_unrealized = ZERO
    paper_bid_cache = {}
    if client and trading_mode == "PAPER TRADING":
        for pk, p_data in st.session_state.paper_positions.items():
            if p_data["contracts"] > 0:
                prices = get_both_prices(client, p_data["ticker"])
                if prices:
                    current_bid_cents = prices[p_data["outcome"]]["bid"]
                    paper_bid_cache[pk] = current_bid_cents
                    if current_bid_cents > 0:
                        current_val = D(current_bid_cents) / D(100)
                        paper_unrealized += (current_val - p_data["avg_cost"]) * p_data["contracts"]

    c_dash1, c_dash2, c_dash3, c_dash4, c_dash5, c_dash6, c_dash7 = st.columns(7)
    with c_dash1:
        st.metric("Mode", trading_mode)
    with c_dash2:
        if trading_mode == "PAPER TRADING":
            st.metric("Realized P/L", f"${st.session_state.paper_realized_pnl:.2f}")
        else:
            st.metric("Live P/L", f"${live_pnl:.2f}")
    with c_dash3:
        if trading_mode == "PAPER TRADING":
            st.metric("Unrealized P/L", f"${paper_unrealized:.2f}")
        else:
            st.metric("Live Balance", f"${live_bal:.2f}")
    with c_dash4:
        spent_str = f"${daily_spent:.2f}" if daily_spent is not None else "ERR"
        st.metric("Daily Spent", f"{spent_str} / ${daily_cap:.2f}")
    with c_dash5:
        st.metric("Active Market", st.session_state.active_ticker or "--")
    with c_dash6:
        st.metric("🟢 UP Ask", st.session_state.up_ask_display)
    with c_dash7:
        st.metric("🔴 DOWN Ask", st.session_state.down_ask_display)

    if st.session_state.running and client:
        run_bot_cycle(client, daily_spent)
    elif not st.session_state.running:
        st.info("Vortex is stopped. Choose your settings and press 'START VORTEX'.")

    active_hist = st.session_state.price_history.get(st.session_state.active_ticker, [])
    if len(active_hist) > 1:
        st.subheader(f"📈 100-Tick Historical Price Momentum ({st.session_state.active_ticker})")
        st.line_chart(active_hist, height=200)

    if trading_mode == "PAPER TRADING" and any(p["contracts"] > 0 for p in st.session_state.paper_positions.values()):
        st.subheader("💼 Active Paper Positions")
        active_pos_list = []
        for pk, p_data in st.session_state.paper_positions.items():
            if p_data["contracts"] > 0:
                bid_c = paper_bid_cache.get(pk, 0)
                tp_c = int((p_data["avg_cost"] * (D(1) + D(take_profit_pct) / D(100)) * D(100)).to_integral_value(rounding=ROUND_CEILING))
                roi = (((D(bid_c) / D(100)) - p_data["avg_cost"]) / p_data["avg_cost"] * D(100)) if (bid_c > 0 and p_data["avg_cost"] > 0) else ZERO
                active_pos_list.append({
                    "Ticker": p_data["ticker"],
                    "Outcome": p_data["outcome"],
                    "Contracts": p_data["contracts"],
                    "Avg Entry": f"${p_data['avg_cost']:.2f}",
                    "Current Bid": f"{bid_c}¢" if bid_c > 0 else "--",
                    "TP Target": f"{min(99, max(1, tp_c))}¢",
                    "Live ROI": f"{roi:+.2f}%",
                    "Total Cost": f"${(p_data['contracts'] * p_data['avg_cost']):.2f}",
                })
        st.dataframe(active_pos_list, use_container_width=True, hide_index=True)

    st.subheader("🛒 Execution Log")
    if st.session_state.trade_logs:
        st.dataframe(st.session_state.trade_logs[-10:], use_container_width=True, hide_index=True)
    else:
        st.info("No trades executed yet.")

    st.subheader("📜 Vortex Log")
    if st.session_state.logs:
        st.code("\n".join(st.session_state.logs[-15:]))
    else:
        st.info("Waiting for Vortex activity...")


render_dashboard_and_tick()
