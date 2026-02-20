"""
Configuration for Kalshi weather dip trading strategy.
"""

import math
import os

from dotenv import load_dotenv

load_dotenv()

# Strategy parameters
# Trigger: price hits 50-55c after running max was 90-95c
TRIGGER_PRICE_LOW = 50   # cents - lower bound of trigger range
TRIGGER_PRICE_HIGH = 55  # cents - upper bound of trigger range (limit order price)
BUY_PRICE = 55           # cents - limit buy order price (same as trigger high)
SELL_TARGET = 90         # cents - GTC sell order price

# Qualification: running max must be in this range
MAX_HIGH_THRESHOLD_LOW = 90   # cents - min historical max to qualify
MAX_HIGH_THRESHOLD_HIGH = 99  # cents - max historical max to qualify
MAX_HIGH_THRESHOLD = 90       # cents - kept for compatibility (uses low bound)

# Confirmation: price must be >= this after waiting
CONFIRM_THRESHOLD = 35   # cents - minimum price to confirm entry

# Wait period: 10 candles (~10-15 minutes)
CANDLE_WAIT_COUNT = 10   # number of candles to wait before confirmation
CANDLE_DURATION_SECONDS = 60  # approximate seconds per candle (1 minute candles)

MAX_TRADE_COST = 5.0    # dollars - max spend per trade
HISTORY_REFRESH_INTERVAL = 60   # seconds between incremental history updates

# WebSocket settings
WS_URL = "wss://api.elections.kalshi.com/trade-api/ws/v2"
WS_RECONNECT_DELAY = 1.0
WS_MAX_RECONNECT_DELAY = 60.0

# Orderbook cache settings
ORDERBOOK_STALE_THRESHOLD = 30.0
REST_RESYNC_INTERVAL = 30.0

# Email notifications (Gmail SMTP)
GMAIL_ADDRESS = os.getenv("GMAIL_ADDRESS", "")
GMAIL_APP_PASSWORD = os.getenv("GMAIL_APP_PASSWORD", "")
NOTIFICATION_EMAIL = "leo.s.buckman@gmail.com"

# City to series ticker mapping
CITIES = {
    "chicago": "KXHIGHCHI",
    "miami": "KXHIGHMIA",
    "nyc": "KXHIGHNY",
    "la": "KXHIGHLAX",
    "houston": "KXHIGHTHOU",
    "phoenix": "KXHIGHTPHX",
    "denver": "KXHIGHDEN",
    "atlanta": "KXHIGHTATL",
    "dallas": "KXHIGHTDAL",
    "boston": "KXHIGHTBOS",
    "dc": "KXHIGHTDC",
    "seattle": "KXHIGHTSEA",
    "vegas": "KXHIGHTLV",
    "austin": "KXHIGHAUS",
    "sanfran": "KXHIGHTSFO",
    "philly": "KXHIGHPHIL",
    "sanantonio": "KXHIGHTSATX",
    "nola": "KXHIGHTNOLA",
    "minny": "KXHIGHTMIN",
    "okc": "KXHIGHTOKC",
}

# City to IANA timezone mapping
CITY_TIMEZONES = {
    "chicago": "America/Chicago",
    "miami": "America/New_York",
    "nyc": "America/New_York",
    "la": "America/Los_Angeles",
    "houston": "America/Chicago",
    "phoenix": "America/Phoenix",
    "denver": "America/Denver",
    "atlanta": "America/New_York",
    "dallas": "America/Chicago",
    "boston": "America/New_York",
    "dc": "America/New_York",
    "seattle": "America/Los_Angeles",
    "vegas": "America/Los_Angeles",
    "austin": "America/Chicago",
    "sanfran": "America/Los_Angeles",
    "philly": "America/New_York",
    "sanantonio": "America/Chicago",
    "nola": "America/Chicago",
    "minny": "America/Chicago",
    "okc": "America/Chicago",
}


def calculate_fee(price: float, contracts: int) -> float:
    """
    Calculate Kalshi taker fee using official formula.
    fee = ceil(0.07 * C * P * (1 - P))
    """
    raw_fee = 0.07 * contracts * price * (1 - price)
    return math.ceil(raw_fee * 100) / 100
