import json
import os
from datetime import datetime, timezone
import pandas as pd
import requests
import yfinance as yf

# --- CONFIGURATION ---
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

SYMBOLS = ["EURUSD=X", "GC=F", "USDJPY=X"]
TIMEFRAME = "15m"
PERIOD = "5d"
MIN_CONFLUENCE_SCORE = 75
COOLDOWN_MINUTES = 60
STATE_FILE = "alert_state.json"

# GMT / UTC session windows (toggleable)
USE_SESSION_FILTER = True
SESSIONS_UTC = [
    (7, 0, 10, 0),     # London open
    (12, 30, 16, 0),   # NY open / overlap
]


def is_market_open(now: datetime | None = None) -> tuple[bool, str]:
    dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    weekday = dt.weekday()
    hour = dt.hour
    minutes = hour * 60 + dt.minute

    if weekday == 5:
        return False, "WEEKEND_SAT"
    if weekday == 4 and hour >= 21:
        return False, "WEEKEND_FRI_CLOSE"
    if weekday == 6 and hour < 21:
        return False, "WEEKEND_SUN_PREOPEN"

    if not USE_SESSION_FILTER:
        return True, "ALL_HOURS"

    for sh, sm, eh, em in SESSIONS_UTC:
        if (sh * 60 + sm) <= minutes <= (eh * 60 + em):
            return True, f"SESSION_{sh:02d}{sm:02d}_{eh:02d}{em:02d}_UTC"

    return False, "OFF_SESSION"


def load_state() -> dict:
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state: dict) -> None:
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except Exception as e:
        print(f"Failed to save state: {e}")


def send_telegram_alert(message: str) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram credentials missing!")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "Markdown"}
    try:
        resp = requests.post(url, json=payload, timeout=15)
        resp.raise_for_status()
    except Exception as e:
        print(f"Failed to send Telegram message: {e}")


def normalize_df(df: pd.DataFrame) -> pd.DataFrame:
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    return df.dropna(subset=["Open", "High", "Low", "Close"]).copy()


def get_htf_bias(symbol: str) -> str:
    """H1 EMA(50) vs EMA(200) bias to reduce counter-trend flip-flops."""
    df_h1 = yf.download(tickers=symbol, period="1mo", interval="1h", progress=False)
    if df_h1.empty or len(df_h1) < 205:
        return "NEUTRAL"
    df_h1 = normalize_df(df_h1)
    ema50 = df_h1["Close"].ewm(span=50, adjust=False).mean().iloc[-1]
    ema200 = df_h1["Close"].ewm(span=200, adjust=False).mean().iloc[-1]
    close_h1 = df_h1["Close"].iloc[-1]
    if ema50 > ema200 and close_h1 > ema200:
        return "BULLISH"
    if ema50 < ema200 and close_h1 < ema200:
        return "BEARISH"
    return "NEUTRAL"


def price_decimals(symbol: str) -> int:
    if "GC=F" in symbol or "XAU" in symbol:
        return 2
    if "JPY" in symbol:
        return 3
    return 5


def analyze_symbol(symbol: str, session_tag: str, state: dict) -> str | None:
    print(f"Scanning {symbol}...")
    raw = yf.download(tickers=symbol, period=PERIOD, interval=TIMEFRAME, progress=False)
    if raw.empty or len(raw) < 25:
        return None

    df = normalize_df(raw)
    tr = pd.concat(
        [
            df["High"] - df["Low"],
            (df["High"] - df["Close"].shift()).abs(),
            (df["Low"] - df["Close"].shift()).abs(),
        ],
        axis=1,
    ).max(axis=1)
    df["ATR"] = tr.rolling(window=14).mean()

    c1 = df.iloc[-2]  # last completed candle
    c2 = df.iloc[-3]
    c3 = df.iloc[-4]
    candle_ts = str(df.index[-2])

    atr = float(c1["ATR"])
    if pd.isna(atr) or atr <= 0:
        return None

    # Deduplicate same bar & enforce cooldown
    sym_state = state.get(symbol, {})
    if sym_state.get("last_bar") == candle_ts:
        return None

    now_ts = datetime.now(timezone.utc).timestamp()
    last_alert_ts = sym_state.get("last_alert_ts", 0)
    if (now_ts - last_alert_ts) < COOLDOWN_MINUTES * 60:
        return None

    setup_type = None
    fvg_top = fvg_bottom = 0.0

    # Bullish FVG + reclaim check
    if c1["Low"] > c3["High"] and (c1["Low"] - c3["High"]) >= (1.0 * atr):
        setup_type = "BULLISH FVG"
        fvg_bottom, fvg_top = float(c3["High"]), float(c1["Low"])
    # Bearish FVG + reclaim check
    elif c1["High"] < c3["Low"] and (c3["Low"] - c1["High"]) >= (1.0 * atr):
        setup_type = "BEARISH FVG"
        fvg_bottom, fvg_top = float(c1["High"]), float(c3["Low"])

    if not setup_type:
        return None

    htf_bias = get_htf_bias(symbol)
    close_price = float(c1["Close"])

    # Anti-chase guard: reject if price already stretched outside the FVG by > 1 ATR
    if setup_type == "BULLISH FVG" and (close_price - fvg_top) > atr:
        return None
    if setup_type == "BEARISH FVG" and (fvg_bottom - close_price) > atr:
        return None

    # Weighted confluence breakdown (no hardcoded 75% lock)
    prior_high = float(df["High"].iloc[-9:-4].max())
    prior_low = float(df["Low"].iloc[-9:-4].min())
    c2_body = abs(float(c2["Close"]) - float(c2["Open"]))

    checks = {
        "htf_trend": (setup_type == "BULLISH FVG" and htf_bias == "BULLISH")
        or (setup_type == "BEARISH FVG" and htf_bias == "BEARISH"),
        "displacement": c2_body >= (1.2 * atr),
        "liquidity_sweep": (setup_type == "BULLISH FVG" and float(c3["Low"]) < prior_low)
        or (setup_type == "BEARISH FVG" and float(c3["High"]) > prior_high),
        "in_zone_or_retest": (fvg_bottom <= close_price <= fvg_top)
        or abs(close_price - (fvg_top if setup_type == "BULLISH FVG" else fvg_bottom)) <= 0.5 * atr,
    }
    weights = {
        "htf_trend": 35,
        "displacement": 25,
        "liquidity_sweep": 25,
        "in_zone_or_retest": 15,
    }
    score = sum(w for k, w in weights.items() if checks[k])

    if not checks["htf_trend"] or score < MIN_CONFLUENCE_SCORE:
        print(f"Skipped {symbol}: score={score}%, checks={checks}")
        return None

    if setup_type == "BULLISH FVG":
        sl = fvg_bottom - (0.5 * atr)
        tp = close_price + (2.0 * abs(close_price - sl))
    else:
        sl = fvg_top + (0.5 * atr)
        tp = close_price - (2.0 * abs(close_price - sl))

    # Avoid flip-flopping directly against a very recent opposite alert
    if sym_state.get("last_side") and sym_state["last_side"] != setup_type:
        if (now_ts - last_alert_ts) < (COOLDOWN_MINUTES * 2) * 60:
            print(f"Skipped {symbol}: flip-flop guard active.")
            return None

    state[symbol] = {
        "last_bar": candle_ts,
        "last_alert_ts": now_ts,
        "last_side": setup_type,
    }

    dec = price_decimals(symbol)
    fmt = f"{{:.{dec}f}}"
    passed = [k for k, ok in checks.items() if ok]

    return (
        f"⚡ *PHASE ENGINE AI: SIGNAL* ⚡\n\n"
        f"📌 *Asset:* `{symbol}` ({session_tag})\n"
        f"🧭 *H1 Bias:* `{htf_bias}`\n"
        f"🎯 *Setup:* `{setup_type}`\n"
        f"📊 *Score:* `{score}%` ({', '.join(passed)})\n"
        f"⏱ *Timeframe:* `M15`\n\n"
        f"💵 *Entry:* `{fmt.format(close_price)}`\n"
        f"🛡 *SL:* `{fmt.format(sl)}`\n"
        f"📈 *TP:* `{fmt.format(tp)}`\n"
        f"📏 *FVG Zone:* `{fmt.format(fvg_bottom)} - {fmt.format(fvg_top)}`"
    )


def main() -> None:
    open_ok, reason = is_market_open()
    if not open_ok:
        print(f"Scanner standby ({reason}).")
        return

    state = load_state()
    changed = False

    print(f"Starting Phase Engine Scanner ({reason})...")
    for symbol in SYMBOLS:
        try:
            alert = analyze_symbol(symbol, reason, state)
            if alert:
                send_telegram_alert(alert)
                changed = True
                print(f"Alert sent for {symbol}!")
        except Exception as e:
            print(f"Error scanning {symbol}: {e}")

    if changed:
        save_state(state)


if __name__ == "__main__":
    main()
    
