import json
import os
from datetime import datetime, timezone
import pandas as pd
import requests
import yfinance as yf

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

SYMBOLS = ["EURUSD=X", "GC=F", "USDJPY=X"]
TIMEFRAME = "15m"
PERIOD = "5d"

# Set True for 24/5 scanning (still tagged by session); False for London+NY only
USE_24H_SCAN = True
MIN_CONFLUENCE_SCORE = 60
FVG_ATR_MIN = 0.75
COOLDOWN_MINUTES = 45
FLIP_FLOP_MINUTES = 120
STATE_FILE = "alert_state.json"


def session_info(now: datetime | None = None) -> tuple[bool, str]:
    dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    wd, hr, mins = dt.weekday(), dt.hour, dt.hour * 60 + dt.minute

    if wd == 5 or (wd == 4 and hr >= 21) or (wd == 6 and hr < 21):
        return False, "MARKET_CLOSED"

    if 7 * 60 <= mins <= 10 * 60:
        tag = "LONDON"
    elif 12 * 60 + 30 <= mins <= 16 * 60:
        tag = "NY_OVERLAP"
    elif 16 * 60 < mins <= 21 * 60:
        tag = "NY_LATE"
    else:
        tag = "ASIA_THIN"

    if not USE_24H_SCAN and tag == "ASIA_THIN":
        return False, "SKIP_ASIA_THIN"
    return True, tag


def load_state() -> dict:
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state: dict) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def send_telegram(text: str) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID")
        return
    r = requests.post(
        f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
        json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "Markdown"},
        timeout=15,
    )
    r.raise_for_status()


def normalize_df(df: pd.DataFrame) -> pd.DataFrame:
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    return df.dropna(subset=["Open", "High", "Low", "Close"]).copy()


def get_htf_bias(symbol: str) -> str:
    df = yf.download(tickers=symbol, period="1mo", interval="1h", progress=False)
    if df.empty or len(df) < 60:
        return "NEUTRAL"
    df = normalize_df(df)
    ema_fast = float(df["Close"].ewm(span=21, adjust=False).mean().iloc[-1])
    ema_slow = float(df["Close"].ewm(span=55, adjust=False).mean().iloc[-1])
    close = float(df["Close"].iloc[-1])
    if ema_fast > ema_slow and close >= ema_slow:
        return "BULLISH"
    if ema_fast < ema_slow and close <= ema_slow:
        return "BEARISH"
    return "NEUTRAL"


def decimals_for(symbol: str) -> int:
    if "GC=F" in symbol or "XAU" in symbol:
        return 2
    return 3 if "JPY" in symbol else 5


def scan_symbol(symbol: str, session_tag: str, state: dict) -> str | None:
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
    df["ATR"] = tr.rolling(14).mean()

    c1, c2, c3 = df.iloc[-2], df.iloc[-3], df.iloc[-4]
    bar_id = str(df.index[-2])
    atr = float(c1["ATR"])
    if pd.isna(atr) or atr <= 0:
        return None

    sym = state.get(symbol, {})
    now_ts = datetime.now(timezone.utc).timestamp()
    if sym.get("last_bar") == bar_id:
        return None
    if (now_ts - sym.get("last_alert_ts", 0)) < COOLDOWN_MINUTES * 60:
        return None

    setup = None
    low_z = high_z = 0.0
    if c1["Low"] > c3["High"] and (c1["Low"] - c3["High"]) >= FVG_ATR_MIN * atr:
        setup, low_z, high_z = "LONG_FVG", float(c3["High"]), float(c1["Low"])
    elif c1["High"] < c3["Low"] and (c3["Low"] - c1["High"]) >= FVG_ATR_MIN * atr:
        setup, low_z, high_z = "SHORT_FVG", float(c1["High"]), float(c3["Low"])
    if not setup:
        return None

    bias = get_htf_bias(symbol)
    if (setup == "LONG_FVG" and bias == "BEARISH") or (setup == "SHORT_FVG" and bias == "BULLISH"):
        return None

    if sym.get("last_side") and sym["last_side"] != setup:
        if (now_ts - sym.get("last_alert_ts", 0)) < FLIP_FLOP_MINUTES * 60:
            return None

    close_px = float(c1["Close"])
    prior_hi = float(df["High"].iloc[-9:-4].max())
    prior_lo = float(df["Low"].iloc[-9:-4].min())
    c2_body = abs(float(c2["Close"]) - float(c2["Open"]))

    checks = {
        "session_prime": session_tag in ("LONDON", "NY_OVERLAP", "NY_LATE"),
        "htf_aligned": (setup == "LONG_FVG" and bias == "BULLISH")
        or (setup == "SHORT_FVG" and bias == "BEARISH"),
        "displacement": c2_body >= 1.0 * atr,
        "sweep": (setup == "LONG_FVG" and float(c3["Low"]) < prior_lo)
        or (setup == "SHORT_FVG" and float(c3["High"]) > prior_hi),
    }
    weights = {"session_prime": 25, "htf_aligned": 30, "displacement": 25, "sweep": 20}
    score = sum(w for k, w in weights.items() if checks[k])
    if score < MIN_CONFLUENCE_SCORE:
        return None

    if setup == "LONG_FVG":
        sl = low_z - 0.5 * atr
        tp = close_px + 2.0 * abs(close_px - sl)
    else:
        sl = high_z + 0.5 * atr
        tp = close_px - 2.0 * abs(close_px - sl)

    state[symbol] = {"last_bar": bar_id, "last_alert_ts": now_ts, "last_side": setup}

    d = decimals_for(symbol)
    f = f"{{:.{d}f}}"
    tags = ", ".join(k for k, v in checks.items() if v)
    return (
        f"⚡ *PHASE ENGINE AI* | `{setup}`\n"
        f"📌 `{symbol}` | Session: `{session_tag}` | H1: `{bias}`\n"
        f"📊 Score: `{score}%` ({tags})\n"
        f"💵 Entry `{f.format(close_px)}` | SL `{f.format(sl)}` | TP `{f.format(tp)}`\n"
        f"📏 Zone `{f.format(low_z)} - {f.format(high_z)}`"
    )


def main() -> None:
    ok, tag = session_info()
    if not ok:
        print(f"Standby: {tag}")
        return

    state = load_state()
    changed = False
    for symbol in SYMBOLS:
        try:
            msg = scan_symbol(symbol, tag, state)
            if msg:
                send_telegram(msg)
                changed = True
        except Exception as e:
            print(f"{symbol} error: {e}")

    if changed or not os.path.exists(STATE_FILE):
        save_state(state)


if __name__ == "__main__":
    main()
    
