import os
import json
import time
import asyncio
import requests

from datetime import datetime, timezone
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

# =====================================
# SETTINGS
# =====================================

API = "https://api.ourbit.com/api/v3"
SYMBOLS = ["BTCUSDT", "ETHUSDT"]

# Keep the original paper account size so old results remain comparable.
START_BALANCE = 100.0
RISK_PER_TRADE = 0.02
MAX_DAILY_LOSS = 0.06
MAX_POSITION_SIZE = 40.0
MAX_OPEN_TRADES = 3

FEE_RATE = 0.002          # Assumed fee per side; verify your actual Ourbit fee.
MIN_TRADE_SIZE = 5.0
SCAN_INTERVAL = 60

STATE_FILE = "paper_state.json"

# Real orders are deliberately not implemented/enabled.
REAL_ORDERS_ENABLED = False


# =====================================
# STATE
# =====================================

def new_state():
    return {
        "cash": START_BALANCE,
        "paper_enabled": False,
        "open_trades": [],
        "history": [],
        "closed_trades": 0,
        "wins": 0,
        "losses": 0,
        "total_realized_pnl": 0.0,
        "peak_equity": START_BALANCE,
        "max_drawdown": 0.0,
        "daily_date": datetime.now(timezone.utc).date().isoformat(),
        "daily_start_equity": START_BALANCE,
        "last_entry_candle": {}
    }


def load_state():
    default = new_state()

    if not os.path.exists(STATE_FILE):
        return default

    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)

        if not isinstance(saved, dict):
            print("State file is not a JSON object; using defaults.")
            return default

        # Add new keys without deleting or resetting existing trade data.
        for key, value in default.items():
            if key not in saved:
                saved[key] = value

        if not isinstance(saved.get("open_trades"), list):
            saved["open_trades"] = []
        if not isinstance(saved.get("history"), list):
            saved["history"] = []
        if not isinstance(saved.get("last_entry_candle"), dict):
            saved["last_entry_candle"] = {}

        return saved

    except Exception as error:
        # Do not overwrite a potentially recoverable state file automatically.
        print("State load error:", error)
        raise RuntimeError(
            "paper_state.json could not be read. Stop the deployment and "
            "restore/check the state file before continuing."
        ) from error


def save_state(state):
    temp_file = STATE_FILE + ".tmp"

    with open(temp_file, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)

    os.replace(temp_file, STATE_FILE)


# =====================================
# MARKET DATA
# =====================================

def get_json(path, params=None):
    response = requests.get(
        API + path,
        params=params,
        timeout=15
    )
    response.raise_for_status()
    return response.json()


def get_klines(symbol, interval, limit=100):
    data = get_json(
        "/klines",
        {
            "symbol": symbol,
            "interval": interval,
            "limit": limit
        }
    )

    now_ms = int(time.time() * 1000)
    candles = []

    for item in data:
        try:
            candle = {
                "time": int(item[0]),
                "open": float(item[1]),
                "high": float(item[2]),
                "low": float(item[3]),
                "close": float(item[4]),
                "volume": float(item[5]),
                "close_time": int(item[6])
            }

            # Use closed candles only.
            if candle["close_time"] < now_ms:
                candles.append(candle)

        except (ValueError, TypeError, IndexError):
            continue

    candles.sort(key=lambda item: item["time"])
    return candles


def get_price(symbol):
    data = get_json("/ticker/price", {"symbol": symbol})
    return float(data["price"])


def get_snapshot(symbol):
    candles5 = get_klines(symbol, "5m", 100)
    candles15 = get_klines(symbol, "15m", 100)
    price = get_price(symbol)

    if len(candles5) < 55 or len(candles15) < 55:
        raise ValueError("Not enough closed candles")

    return {
        "price": price,
        "candles5": candles5,
        "candles15": candles15
    }


# =====================================
# INDICATORS
# =====================================

def ema(values, period):
    if len(values) < period:
        return []

    result = []
    current = sum(values[:period]) / period
    result.append(current)
    multiplier = 2 / (period + 1)

    for value in values[period:]:
        current = value * multiplier + current * (1 - multiplier)
        result.append(current)

    return result


def calculate_rsi(values, period=14):
    """Wilder RSI using the standard smoothed average gain/loss."""
    if len(values) < period + 1:
        return None

    changes = [
        values[i] - values[i - 1]
        for i in range(1, len(values))
    ]

    gains = [max(change, 0.0) for change in changes]
    losses = [max(-change, 0.0) for change in changes]

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    for i in range(period, len(changes)):
        avg_gain = ((avg_gain * (period - 1)) + gains[i]) / period
        avg_loss = ((avg_loss * (period - 1)) + losses[i]) / period

    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0

    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def calculate_atr(candles, period=14):
    if len(candles) < period + 1:
        return None

    true_ranges = []

    for i in range(1, len(candles)):
        current = candles[i]
        previous = candles[i - 1]

        true_range = max(
            current["high"] - current["low"],
            abs(current["high"] - previous["close"]),
            abs(current["low"] - previous["close"])
        )
        true_ranges.append(true_range)

    # Wilder smoothing for ATR.
    atr_value = sum(true_ranges[:period]) / period
    for value in true_ranges[period:]:
        atr_value = ((atr_value * (period - 1)) + value) / period

    return atr_value


# =====================================
# TRADING SIGNAL
# =====================================

def analyze(snapshot):
    candles5 = snapshot["candles5"]
    candles15 = snapshot["candles15"]
    price = snapshot["price"]

    closes5 = [c["close"] for c in candles5]
    closes15 = [c["close"] for c in candles15]

    ema20_15 = ema(closes15, 20)
    ema50_15 = ema(closes15, 50)
    ema9_5 = ema(closes5, 9)
    ema21_5 = ema(closes5, 21)

    rsi = calculate_rsi(closes5)
    atr = calculate_atr(candles5)

    if not ema20_15 or not ema50_15 or not ema9_5 or not ema21_5:
        return None
    if rsi is None or atr is None or atr <= 0:
        return None

    # Require both trend direction and a rising short-term EMA structure.
    trend_up = (
        ema20_15[-1] > ema50_15[-1]
        and closes15[-1] > ema20_15[-1]
    )

    entry_confirmed = (
        ema9_5[-1] > ema21_5[-1]
        and closes5[-1] > ema9_5[-1]
        and closes5[-1] > closes5[-2]
        and 50 <= rsi <= 65
    )

    if not trend_up or not entry_confirmed:
        return None

    stop_distance = max(atr * 1.5, price * 0.005)

    if stop_distance / price > 0.03:
        return None

    return {
        "price": price,
        "stop": price - stop_distance,
        "rsi": rsi,
        "atr": atr,
        "candle_time": candles5[-1]["time"]
    }


# =====================================
# ACCOUNT / PERFORMANCE
# =====================================

def equity_value(state, prices):
    equity = float(state["cash"])

    for trade in state["open_trades"]:
        price = prices.get(trade["symbol"], trade["entry"])
        equity += trade["remaining_qty"] * price

    return equity


def floating_pnl(state, prices):
    total = 0.0

    for trade in state["open_trades"]:
        price = prices.get(trade["symbol"], trade["entry"])
        total += (
            trade["remaining_qty"] * price
            - trade["remaining_cost"]
        )

    return total


def update_daily(state, prices):
    today = datetime.now(timezone.utc).date().isoformat()
    equity = equity_value(state, prices)

    if state["daily_date"] != today:
        state["daily_date"] = today
        state["daily_start_equity"] = equity

    peak = max(float(state["peak_equity"]), equity)
    state["peak_equity"] = peak

    if peak > 0:
        drawdown = (peak - equity) / peak
        state["max_drawdown"] = max(
            float(state["max_drawdown"]),
            drawdown
        )

    daily_loss = float(state["daily_start_equity"]) - equity
    save_state(state)

    return daily_loss >= (
        float(state["daily_start_equity"]) * MAX_DAILY_LOSS
    )


# =====================================
# OPEN PAPER TRADE
# =====================================

def open_trade(state, symbol, signal):
    if len(state["open_trades"]) >= MAX_OPEN_TRADES:
        return False

    if any(t["symbol"] == symbol for t in state["open_trades"]):
        return False

    candle_time = signal["candle_time"]
    previous_entry = state["last_entry_candle"].get(symbol, 0)

    if candle_time <= previous_entry:
        return False

    entry = float(signal["price"])
    stop = float(signal["stop"])
    stop_percent = (entry - stop) / entry

    if stop_percent <= 0:
        return False

    # Risk is based on current account equity, not the original balance.
    current_equity = equity_value(state, {})
    risk_money = current_equity * RISK_PER_TRADE

    # Approximate round-trip fees in the risk sizing calculation.
    notional = min(
        MAX_POSITION_SIZE,
        risk_money / (stop_percent + (2 * FEE_RATE))
    )

    notional = min(
        notional,
        float(state["cash"]) / (1 + FEE_RATE)
    )

    if notional < MIN_TRADE_SIZE:
        return False

    quantity = notional / entry
    entry_fee = notional * FEE_RATE

    state["cash"] -= notional + entry_fee

    risk_distance = entry - stop
    trade = {
        "symbol": symbol,
        "entry": entry,
        "stop": stop,
        "initial_stop": stop,
        "original_qty": quantity,
        "remaining_qty": quantity,
        "remaining_cost": notional + entry_fee,
        "target1": entry + risk_distance,
        "target2": entry + (2 * risk_distance),
        "target3": entry + (3 * risk_distance),
        "targets_hit": [],
        "realized_pnl": 0.0,
        "opened_at": datetime.now(timezone.utc).isoformat(),
        "last_managed_candle": candle_time
    }

    state["open_trades"].append(trade)
    state["last_entry_candle"][symbol] = candle_time
    save_state(state)
    return True


# =====================================
# CLOSE PART OF A TRADE
# =====================================

def close_quantity(state, trade, quantity, price, reason):
    quantity = min(float(quantity), float(trade["remaining_qty"]))
    if quantity <= 0:
        return

    old_remaining_qty = float(trade["remaining_qty"])
    fraction = quantity / old_remaining_qty
    allocated_cost = float(trade["remaining_cost"]) * fraction

    proceeds = quantity * float(price)
    exit_fee = proceeds * FEE_RATE
    pnl = proceeds - exit_fee - allocated_cost

    state["cash"] += proceeds - exit_fee
    state["total_realized_pnl"] += pnl

    trade["remaining_qty"] = max(0.0, old_remaining_qty - quantity)
    trade["remaining_cost"] = max(
        0.0,
        float(trade["remaining_cost"]) - allocated_cost
    )
    trade["realized_pnl"] += pnl

    state["history"].append({
        "symbol": trade["symbol"],
        "entry": trade["entry"],
        "reason": reason,
        "quantity": quantity,
        "price": float(price),
        "pnl": pnl,
        "time": datetime.now(timezone.utc).isoformat()
    })

    # Keep the file bounded while retaining recent exit events.
    state["history"] = state["history"][-500:]

    if trade["remaining_qty"] <= trade["original_qty"] * 0.000001:
        trade["remaining_qty"] = 0.0
        state["closed_trades"] += 1

        if trade["realized_pnl"] > 0:
            state["wins"] += 1
        else:
            state["losses"] += 1

        state["open_trades"].remove(trade)

    save_state(state)


# =====================================
# MANAGE OPEN TRADES
# =====================================

def manage_trade(state, trade, snapshot):
    candle = snapshot["candles5"][-1]

    # Do not evaluate the candle in which the trade was opened.
    if candle["time"] <= trade.get("last_managed_candle", 0):
        return

    trade["last_managed_candle"] = candle["time"]
    low = candle["low"]
    high = candle["high"]

    # Conservative rule: if stop and any target are both inside the
    # same candle range, assume the stop happened first.
    if low <= trade["stop"]:
        close_quantity(
            state,
            trade,
            trade["remaining_qty"],
            trade["stop"],
            "STOP LOSS"
        )
        return

    targets = [
        ("TP1", trade["target1"]),
        ("TP2", trade["target2"]),
        ("TP3", trade["target3"])
    ]

    # At most ONE target can be credited per candle. OHLC candles do not
    # reveal the order in which multiple targets were touched.
    for name, target in targets:
        if name in trade["targets_hit"]:
            continue

        if high >= target:
            if name == "TP3":
                quantity = trade["remaining_qty"]
            else:
                quantity = min(
                    trade["original_qty"] / 3,
                    trade["remaining_qty"]
                )

            close_quantity(state, trade, quantity, target, name)

            if trade in state["open_trades"]:
                trade["targets_hit"].append(name)

                if name == "TP1":
                    # Move the stop above entry enough to cover the
                    # remaining position's allocated cost and exit fee.
                    qty_left = float(trade["remaining_qty"])
                    cost_left = float(trade["remaining_cost"])

                    if qty_left > 0 and 0 <= FEE_RATE < 1:
                        fee_adjusted_break_even = (
                            cost_left / (qty_left * (1 - FEE_RATE))
                        )
                        trade["stop"] = max(
                            float(trade["stop"]),
                            fee_adjusted_break_even
                        )

                elif name == "TP2":
                    trade["stop"] = max(
                        trade["stop"],
                        trade["target1"]
                    )

                save_state(state)

            return

    # Persist the candle marker even if no stop/target was touched.
    save_state(state)


# =====================================
# BACKGROUND PAPER ENGINE
# =====================================

async def paper_engine(app):
    print("Paper engine started")

    while True:
        try:
            snapshots = {}
            prices = {}

            for symbol in SYMBOLS:
                try:
                    snapshot = await asyncio.to_thread(get_snapshot, symbol)
                    snapshots[symbol] = snapshot
                    prices[symbol] = snapshot["price"]
                except Exception as error:
                    print(symbol, "market error:", error)

            state = load_state()

            for trade in state["open_trades"][:]:
                snapshot = snapshots.get(trade["symbol"])
                if snapshot:
                    manage_trade(state, trade, snapshot)

            daily_limit_reached = update_daily(state, prices)

            if state["paper_enabled"] and not daily_limit_reached:
                for symbol, snapshot in snapshots.items():
                    signal = analyze(snapshot)
                    if signal:
                        opened = open_trade(state, symbol, signal)
                        if opened:
                            print(
                                "Paper trade opened:",
                                symbol,
                                signal["price"],
                                "RSI:",
                                round(signal["rsi"], 2)
                            )

            save_state(state)

        except Exception as error:
            print("Paper engine error:", error)

        await asyncio.sleep(SCAN_INTERVAL)


# =====================================
# TELEGRAM COMMANDS
# =====================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "سلام! 🤖\n"
        "Majed Crypto Trader آماده است.\n\n"
        "حالت: Paper Trading\n"
        "بازار: Spot | صرافی: Ourbit\n\n"
        "/status - وضعیت\n"
        "/balance - موجودی و ارزش حساب\n"
        "/risk - تنظیمات ریسک\n"
        "/scan - بررسی بازار\n"
        "/paper_on - شروع معاملات آزمایشی\n"
        "/paper_off - توقف ورودهای جدید\n"
        "/trades - معاملات باز\n"
        "/report - گزارش عملکرد\n"
        "/history - آخرین خروج‌ها\n"
        "/help - راهنما\n\n"
        "سفارش واقعی غیرفعال است."
    )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = load_state()
    mode = "روشن ✅" if state["paper_enabled"] else "خاموش ⏸"

    await update.message.reply_text(
        f"وضعیت ربات: فعال ✅\n"
        f"موتور آزمایشی: {mode}\n"
        f"صرافی: Ourbit\n"
        f"بازار: Spot\n"
        f"ارزها: BTC و ETH\n"
        f"سفارش واقعی: غیرفعال 🔒"
    )


async def balance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = load_state()
    prices = {}

    for trade in state["open_trades"]:
        try:
            prices[trade["symbol"]] = await asyncio.to_thread(
                get_price, trade["symbol"]
            )
        except Exception:
            prices[trade["symbol"]] = trade["entry"]

    equity = equity_value(state, prices)
    unrealized = floating_pnl(state, prices)

    await update.message.reply_text(
        f"موجودی نقدی: {state['cash']:.2f} USDT\n"
        f"ارزش کل حساب: {equity:.2f} USDT\n"
        f"سود و زیان تحقق‌یافته: "
        f"{state['total_realized_pnl']:+.2f} USDT\n"
        f"سود و زیان شناور: {unrealized:+.2f} USDT\n"
        f"سفارش واقعی: غیرفعال"
    )


async def risk(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "تنظیمات Paper Trading\n\n"
        f"ریسک هر معامله: {RISK_PER_TRADE * 100:.1f}% از ارزش فعلی حساب\n"
        f"حداکثر ضرر روزانه: {MAX_DAILY_LOSS * 100:.1f}%\n"
        f"حداکثر حجم هر معامله: {MAX_POSITION_SIZE:.2f} USDT\n"
        f"حداقل حجم معامله: {MIN_TRADE_SIZE:.2f} USDT\n"
        f"حداکثر معاملات هم‌زمان: {MAX_OPEN_TRADES}\n"
        f"کارمزد فرضی هر سمت: {FEE_RATE * 100:.2f}%\n"
        "اهرم: صفر\n"
        "سفارش واقعی: غیرفعال"
    )


async def scan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = await update.message.reply_text("🔎 در حال بررسی بازار...")

    try:
        result = "📊 بازار Ourbit\n\n"
        for symbol in SYMBOLS:
            price = await asyncio.to_thread(get_price, symbol)
            result += f"{symbol}: {price:.8g} USDT\n"

        await message.edit_text(result)
    except Exception as error:
        print("Scan error:", error)
        await message.edit_text("خطا در دریافت قیمت بازار.")


async def paper_on(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = load_state()
    state["paper_enabled"] = True
    save_state(state)

    await update.message.reply_text(
        "🚀 موتور معاملات آزمایشی روشن شد.\n"
        "ربات بازار BTC و ETH را بررسی می‌کند.\n"
        "فقط معاملات شبیه‌سازی می‌شوند."
    )


async def paper_off(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = load_state()
    state["paper_enabled"] = False
    save_state(state)

    await update.message.reply_text(
        "⏸ ورود به معاملات جدید متوقف شد.\n"
        "معاملات باز همچنان مدیریت می‌شوند.\n"
        "هیچ سفارش واقعی ارسال نمی‌شود."
    )


async def trades(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = load_state()

    if not state["open_trades"]:
        await update.message.reply_text(
            "در حال حاضر معامله آزمایشی بازی وجود ندارد."
        )
        return

    result = "📈 معاملات باز آزمایشی\n\n"

    for trade in state["open_trades"]:
        result += (
            f"{trade['symbol']}\n"
            f"ورود: {trade['entry']:.8g}\n"
            f"حد ضرر فعلی: {trade['stop']:.8g}\n"
            f"هدف اول: {trade['target1']:.8g}\n"
            f"هدف دوم: {trade['target2']:.8g}\n"
            f"هدف سوم: {trade['target3']:.8g}\n"
            f"اهداف ثبت‌شده: "
            f"{', '.join(trade.get('targets_hit', [])) or 'هیچ‌کدام'}\n"
            f"حجم باقی‌مانده: {trade['remaining_qty']:.8g}\n"
            f"سود و زیان تحقق‌یافته این معامله: "
            f"{trade.get('realized_pnl', 0.0):+.4f} USDT\n\n"
        )

    await update.message.reply_text(result)


async def report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = load_state()
    prices = {}

    for trade in state["open_trades"]:
        try:
            prices[trade["symbol"]] = await asyncio.to_thread(
                get_price, trade["symbol"]
            )
        except Exception:
            prices[trade["symbol"]] = trade["entry"]

    closed = int(state["closed_trades"])
    wins = int(state["wins"])
    win_rate = wins / closed * 100 if closed else 0.0
    equity = equity_value(state, prices)
    unrealized = floating_pnl(state, prices)

    await update.message.reply_text(
        "📊 گزارش عملکرد آزمایشی\n\n"
        f"معاملات بسته‌شده: {closed}\n"
        f"معاملات سودده: {wins}\n"
        f"معاملات زیان‌ده: {state['losses']}\n"
        f"درصد برد معاملات بسته‌شده: {win_rate:.1f}%\n"
        f"سود و زیان تحقق‌یافته: "
        f"{state['total_realized_pnl']:+.2f} USDT\n"
        f"سود و زیان شناور: {unrealized:+.2f} USDT\n"
        f"ارزش فعلی حساب: {equity:.2f} USDT\n"
        f"بیشترین افت سرمایه ثبت‌شده: "
        f"{state['max_drawdown'] * 100:.2f}%\n"
        f"معاملات باز: {len(state['open_trades'])}\n"
        "سفارش واقعی: غیرفعال"
    )


async def history(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = load_state()
    events = state.get("history", [])[-10:]

    if not events:
        await update.message.reply_text("هنوز رویداد خروجی در تاریخچه ثبت نشده است.")
        return

    result = "🧾 آخرین خروج‌های ثبت‌شده\n\n"

    for item in reversed(events):
        result += (
            f"{item.get('symbol', '?')} | {item.get('reason', '?')}\n"
            f"قیمت خروج: {float(item.get('price', 0)):.8g}\n"
            f"حجم: {float(item.get('quantity', 0)):.8g}\n"
            f"سود/زیان: {float(item.get('pnl', 0)):+.4f} USDT\n"
            f"زمان: {item.get('time', '-')}\n\n"
        )

    await update.message.reply_text(result)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "/start - شروع\n"
        "/status - وضعیت\n"
        "/balance - موجودی\n"
        "/risk - تنظیمات ریسک\n"
        "/scan - بررسی قیمت\n"
        "/paper_on - شروع معاملات آزمایشی\n"
        "/paper_off - توقف ورود جدید\n"
        "/trades - معاملات باز\n"
        "/report - گزارش عملکرد\n"
        "/history - آخرین خروج‌ها"
    )


# =====================================
# STARTUP
# =====================================

async def post_init(app):
    app.create_task(paper_engine(app))


def main():
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing")

    app = (
        Application.builder()
        .token(token)
        .post_init(post_init)
        .build()
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("balance", balance))
    app.add_handler(CommandHandler("risk", risk))
    app.add_handler(CommandHandler("scan", scan))
    app.add_handler(CommandHandler("paper_on", paper_on))
    app.add_handler(CommandHandler("paper_off", paper_off))
    app.add_handler(CommandHandler("trades", trades))
    app.add_handler(CommandHandler("report", report))
    app.add_handler(CommandHandler("history", history))
    app.add_handler(CommandHandler("help", help_command))

    print("Majed Crypto Trader started")
    app.run_polling()


if __name__ == "__main__":
    main()
