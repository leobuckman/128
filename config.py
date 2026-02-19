"""
Configuration for Kalshi weather dip trading strategy.
"""

import math

# Strategy parameters
BUY_RANGE_MIN = 10      # cents (inclusive) - buy when YES ask >= this
BUY_RANGE_MAX = 15      # cents (exclusive) - buy when YES ask < this
SELL_TARGET = 80        # cents - sell when YES bid hits this
MAX_HIGH_THRESHOLD = 90 # cents - historical max YES price required to qualify
MAX_TRADE_COST = 5.0    # dollars - max spend per trade
HISTORY_REFRESH_INTERVAL = 60   # seconds between incremental history updates

# WebSocket settings
WS_URL = "wss://api.elections.kalshi.com/trade-api/ws/v2"
WS_RECONNECT_DELAY = 1.0
WS_MAX_RECONNECT_DELAY = 60.0

# Orderbook cache settings
ORDERBOOK_STALE_THRESHOLD = 30.0
REST_RESYNC_INTERVAL = 30.0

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
