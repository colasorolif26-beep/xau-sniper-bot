"""
XAUUSD SNIPER — MT5 VPS TRADER
Runs on the Windows VPS next to the MetaTrader 5 terminal.

Polls the Render signal server every few seconds; when a NEW signal
appears it opens (or closes) the trade in MT5 with the TP/SL from
the TradingView alert.

Setup (on the VPS):
    pip install MetaTrader5 requests
    python vps_trader.py

Requirements on the VPS:
  - MT5 terminal installed, logged in to your broker account
  - The "Algo Trading" button in the MT5 toolbar must be ON (green),
    otherwise order_send fails with retcode 10027
"""
import os, json, time, logging
from datetime import datetime, timezone

import requests
import MetaTrader5 as mt5

# ── CONFIG ──────────────────────────────────────────────────────────
SERVER_URL      = os.getenv("SIGNAL_SERVER_URL", "https://xau-sniper-bot.onrender.com")
SECRET_KEY      = os.getenv("WEBHOOK_SECRET_KEY", "xau_sniper_rolif_2024")
LOT_SIZE        = float(os.getenv("LOT_SIZE", "0.01"))
POLL_SECONDS    = int(os.getenv("POLL_SECONDS", "3"))
MAX_SIGNAL_AGE  = int(os.getenv("MAX_SIGNAL_AGE", "180"))   # seconds; ignore older signals
MAGIC           = 20260709
DEVIATION       = 30                                        # max slippage in points
SYMBOL_CANDIDATES = ["XAUUSD", "GOLD", "XAUUSD.m", "XAUUSDm", "XAUUSD.raw", "XAUUSD.a", "GOLD.a"]
STATE_FILE      = os.path.join(os.path.dirname(os.path.abspath(__file__)), "last_signal_id.txt")

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("vps_trader")

# ── STATE (survives restarts so an old signal is never re-traded) ───
def load_last_id():
    try:
        with open(STATE_FILE) as f:
            return int(f.read().strip())
    except Exception:
        return 0

def save_last_id(sid):
    with open(STATE_FILE, "w") as f:
        f.write(str(sid))

# ── MT5 HELPERS ─────────────────────────────────────────────────────
def find_symbol():
    """Return the broker's name for gold and make sure it is visible."""
    for name in SYMBOL_CANDIDATES:
        info = mt5.symbol_info(name)
        if info is not None:
            if not info.visible and not mt5.symbol_select(name, True):
                continue
            return name
    # last resort: search everything containing XAU or GOLD
    for s in mt5.symbols_get() or []:
        if "XAU" in s.name.upper() or "GOLD" in s.name.upper():
            if mt5.symbol_select(s.name, True):
                return s.name
    return None

def filling_mode(symbol):
    info = mt5.symbol_info(symbol)
    if info.filling_mode & mt5.SYMBOL_FILLING_FOK:
        return mt5.ORDER_FILLING_FOK
    if info.filling_mode & mt5.SYMBOL_FILLING_IOC:
        return mt5.ORDER_FILLING_IOC
    return mt5.ORDER_FILLING_RETURN

def to_float(v):
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return 0.0

def open_trade(symbol, action, tp, sl):
    tick = mt5.symbol_info_tick(symbol)
    if tick is None:
        log.error("No tick data for %s", symbol)
        return False
    is_buy = action == "BUY"
    price  = tick.ask if is_buy else tick.bid
    request = {
        "action":       mt5.TRADE_ACTION_DEAL,
        "symbol":       symbol,
        "volume":       LOT_SIZE,
        "type":         mt5.ORDER_TYPE_BUY if is_buy else mt5.ORDER_TYPE_SELL,
        "price":        price,
        "deviation":    DEVIATION,
        "magic":        MAGIC,
        "comment":      "XAU Sniper TV",
        "type_time":    mt5.ORDER_TIME_GTC,
        "type_filling": filling_mode(symbol),
    }
    if sl > 0:
        request["sl"] = sl
    if tp > 0:
        request["tp"] = tp
    result = mt5.order_send(request)
    if result is None:
        log.error("order_send returned None: %s", mt5.last_error())
        return False
    if result.retcode != mt5.TRADE_RETCODE_DONE:
        log.error("Trade FAILED retcode=%s comment=%s", result.retcode, result.comment)
        if result.retcode == 10027:
            log.error(">>> Enable the 'Algo Trading' button in the MT5 terminal! <<<")
        return False
    log.info("%s %s %.2f lots @ %.2f  TP=%.2f SL=%.2f  (ticket %s)",
             action, symbol, LOT_SIZE, price, tp, sl, result.order)
    return True

def close_positions(symbol):
    positions = mt5.positions_get(symbol=symbol) or []
    closed = 0
    for pos in positions:
        if pos.magic != MAGIC:
            continue
        tick   = mt5.symbol_info_tick(symbol)
        is_buy = pos.type == mt5.POSITION_TYPE_BUY
        result = mt5.order_send({
            "action":       mt5.TRADE_ACTION_DEAL,
            "symbol":       symbol,
            "volume":       pos.volume,
            "type":         mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY,
            "position":     pos.ticket,
            "price":        tick.bid if is_buy else tick.ask,
            "deviation":    DEVIATION,
            "magic":        MAGIC,
            "comment":      "XAU Sniper close",
            "type_time":    mt5.ORDER_TIME_GTC,
            "type_filling": filling_mode(symbol),
        })
        if result and result.retcode == mt5.TRADE_RETCODE_DONE:
            log.info("Closed ticket %s (%.2f lots)", pos.ticket, pos.volume)
            closed += 1
        else:
            log.error("Close failed for ticket %s: %s", pos.ticket,
                      result.comment if result else mt5.last_error())
    return closed

def has_open_position(symbol):
    return any(p.magic == MAGIC for p in (mt5.positions_get(symbol=symbol) or []))

# ── SIGNAL POLLING ──────────────────────────────────────────────────
def fetch_signal():
    r = requests.get(f"{SERVER_URL}/signal/{SECRET_KEY}", timeout=10)
    r.raise_for_status()
    return r.json().get("signal")

def signal_age_seconds(sig):
    try:
        ts = datetime.fromisoformat(sig["ts"])
        return (datetime.now(timezone.utc) - ts).total_seconds()
    except Exception:
        return 0

def main():
    if not mt5.initialize():
        log.error("MT5 initialize failed: %s — is the terminal running?", mt5.last_error())
        return
    acct = mt5.account_info()
    log.info("Connected to MT5: account %s (%s), balance %.2f",
             acct.login, acct.server, acct.balance)

    symbol = find_symbol()
    if not symbol:
        log.error("Could not find a gold symbol. Add it in MT5 Market Watch.")
        return
    log.info("Trading symbol: %s | lot %.2f | polling %s every %ss",
             symbol, LOT_SIZE, SERVER_URL, POLL_SECONDS)

    last_id = load_last_id()
    log.info("Last processed signal id: %s", last_id)

    while True:
        try:
            sig = fetch_signal()
            if sig and sig["id"] > last_id:
                last_id = sig["id"]
                save_last_id(last_id)
                age = signal_age_seconds(sig)
                action = str(sig.get("action", "")).upper()
                log.info("NEW SIGNAL #%s: %s (age %.0fs) %s", sig["id"], action, age,
                         json.dumps({k: sig.get(k) for k in ("price", "tp", "sl")}))
                if age > MAX_SIGNAL_AGE:
                    log.warning("Signal too old (%.0fs > %ss) — skipped", age, MAX_SIGNAL_AGE)
                elif action in ("BUY", "SELL"):
                    if has_open_position(symbol):
                        log.info("Position already open — closing it before reversing")
                        close_positions(symbol)
                    open_trade(symbol, action, to_float(sig.get("tp")), to_float(sig.get("sl")))
                elif action == "CLOSE":
                    close_positions(symbol)
        except requests.RequestException as e:
            log.warning("Signal server unreachable: %s", e)
        except Exception as e:
            log.error("Loop error: %s", e)
        time.sleep(POLL_SECONDS)

if __name__ == "__main__":
    main()
