import os
import requests
import yfinance as yf
import pandas as pd
from datetime import datetime, timezone

# --- CONFIGURATION ---
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

SYMBOLS = ["EURUSD=X", "GC=F", "USDJPY=X"]  # EURUSD, Gold (XAUUSD), USDJPY
TIMEFRAME = "15m"
PERIOD = "5d"
MIN_CONFLUENCE_SCORE = 75  # Only alert setups scoring 75% or higher

def is_market_open():
    """Checks if global forex/commodity markets are currently open (UTC)."""
    now = datetime.now(timezone.utc)
    weekday = now.weekday()  # 0 = Mon, 4 = Fri, 5 = Sat, 6 = Sun
    hour = now.hour

    # Saturday is fully closed
    if weekday == 5:
        return False
    # Friday after 21:00 UTC is closed
    if weekday == 4 and hour >= 21:
        return False
    # Sunday before 21:00 UTC is closed
    if weekday == 6 and hour < 21:
        return False
    
    return True

def send_telegram_alert(message):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram credentials missing!")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "Markdown"}
    try:
        requests.post(url, json=payload)
    except Exception as e:
        print(f"Failed to send Telegram message: {e}")

def analyze_symbol(symbol):
    print(f"Scanning {symbol}...")
    df = yf.download(tickers=symbol, period=PERIOD, interval=TIMEFRAME, progress=False)
    
    if df.empty or len(df) < 20:
        return None

    # Handle MultiIndex columns if returned by yfinance
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)

    # 1. Native Volatility Filter: Calculate 14-period ATR using pure pandas
    high_low = df['High'] - df['Low']
    high_close = abs(df['High'] - df['Close'].shift())
    low_close = abs(df['Low'] - df['Close'].shift())
    true_range = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
    df['ATR'] = true_range.rolling(window=14).mean()
    
    # Grab last completed candles (c1: last closed, c2: middle, c3: left)
    c1 = df.iloc[-2]
    c2 = df.iloc[-3]
    c3 = df.iloc[-4]
    
    atr = c1['ATR']
    if pd.isna(atr) or atr == 0:
        return None

    setup_type = None
    fvg_size = 0.0
    fvg_top = 0.0
    fvg_bottom = 0.0
    
    # 2. Bullish FVG Detection: Low of c1 > High of c3
    if c1['Low'] > c3['High']:
        fvg_size = c1['Low'] - c3['High']
        if fvg_size >= (1.0 * atr):  # ATR Volatility Filter
            setup_type = "BULLISH FVG"
            fvg_top = c1['Low']
            fvg_bottom = c3['High']

    # 3. Bearish FVG Detection: High of c1 < Low of c3
    elif c1['High'] < c3['Low']:
        fvg_size = c3['Low'] - c1['High']
        if fvg_size >= (1.0 * atr):  # ATR Volatility Filter
            setup_type = "BEARISH FVG"
            fvg_top = c3['Low']
            fvg_bottom = c1['High']

    if not setup_type:
        return None  # No high-volatility FVG found

    # 4. Institutional Confluence Scoring System (0 - 100%)
    score = 50  # Base score for passing ATR threshold
    
    # Displacement Factor: Large displacement candle (c2) adds confidence
    c2_body = abs(c2['Close'] - c2['Open'])
    if c2_body > (1.2 * atr):
        score += 25
        
    # Liquidity Sweep Factor: Check if c3 swept the prior 5-candle extreme
    prior_high = df['High'].iloc[-9:-4].max()
    prior_low = df['Low'].iloc[-9:-4].min()
    
    if setup_type == "BULLISH FVG" and c3['Low'] < prior_low:
        score += 25  # Swept sell-side liquidity before displacement
    elif setup_type == "BEARISH FVG" and c3['High'] > prior_high:
        score += 25  # Swept buy-side liquidity before displacement

    # Filter out low-probability trades
    if score < MIN_CONFLUENCE_SCORE:
        print(f"Setup found for {symbol} but score ({score}%) was below threshold.")
        return None

    # Calculate Institutional Risk Parameters
    close_price = c1['Close']
    if setup_type == "BULLISH FVG":
        sl = fvg_bottom - (0.5 * atr)
        tp = close_price + (2.0 * abs(close_price - sl))
    else:
        sl = fvg_top + (0.5 * atr)
        tp = close_price - (2.0 * abs(close_price - sl))

    alert_msg = (
        f"⚡ *PHASE ENGINE AI: HIGH-PROBABILITY SIGNAL* ⚡\n\n"
        f"📌 *Asset:* `{symbol}`\n"
        f"🎯 *Setup:* `{setup_type}`\n"
        f"📊 *Confluence Score:* `{score}%`\n"
        f"⏱ *Timeframe:* `M15`\n\n"
        f"💵 *Current Price:* `{close_price:.5f}`\n"
        f"🛡 *Stop Loss (SL):* `{sl:.5f}`\n"
        f"📈 *Take Profit (TP):* `{tp:.5f}`\n"
        f"📏 *FVG Zone:* `{fvg_bottom:.5f} - {fvg_top:.5f}`\n\n"
        f"🔥 _Setup verified with ATR Volatility & Liquidity Sweep filters._"
    )
    return alert_msg

def main():
    if not is_market_open():
        print("Markets are closed for the weekend. Scanner in standby mode.")
        return

    print("Starting Phase Engine Scanner...")
    for symbol in SYMBOLS:
        try:
            alert = analyze_symbol(symbol)
            if alert:
                send_telegram_alert(alert)
                print(f"Alert sent for {symbol}!")
        except Exception as e:
            print(f"Error scanning {symbol}: {e}")

if __name__ == "__main__":
    main()
        
