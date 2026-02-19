"""
Weather dip buying strategy logic using GTC limit orders.
"""

import logging
import time
from datetime import datetime
from typing import Dict, List, Optional, Set
from zoneinfo import ZoneInfo

from api import KalshiAPI
from config import (
    BUY_PRICE,
    SELL_TARGET,
    MAX_HIGH_THRESHOLD,
    MAX_TRADE_COST,
    CITY_TIMEZONES,
)
from models import ContractState, OpenOrder

logger = logging.getLogger(__name__)


class DipStrategy:
    """Weather dip buying strategy using GTC limit orders."""

    def __init__(self, api: KalshiAPI):
        self.api = api

        # State tracking
        self.contract_states: Dict[str, ContractState] = {}  # ticker -> state
        self.tickers_to_monitor: Set[str] = set()  # qualified tickers

        # Order tracking
        self.buy_orders: Dict[str, OpenOrder] = {}  # ticker -> open buy order
        self.sell_orders: Dict[str, OpenOrder] = {}  # ticker -> open sell order
        self.order_id_to_ticker: Dict[str, str] = {}  # order_id -> ticker

        # Trade history cache: ticker -> list of trades
        self._trade_cache: Dict[str, List[dict]] = {}
        # Last fetch timestamp per ticker (for incremental updates)
        self._last_fetch_ts: Dict[str, int] = {}

    def get_9am_timestamp(self, city: str) -> int:
        """Get Unix timestamp for 9 AM local time today for a city."""
        tz_name = CITY_TIMEZONES.get(city)
        if not tz_name:
            logger.warning(f"No timezone for city {city}, using UTC")
            tz = ZoneInfo("UTC")
        else:
            tz = ZoneInfo(tz_name)

        today = datetime.now(tz).date()
        nine_am = datetime.combine(today, datetime.min.time().replace(hour=9))
        nine_am = nine_am.replace(tzinfo=tz)
        return int(nine_am.timestamp())

    def analyze_contract_history(self, ticker: str, city: str, full_refresh: bool = False) -> float:
        """
        Fetch trades and compute max YES price after 9 AM local.
        Uses cached trades and fetches only new ones incrementally.

        Args:
            ticker: Contract ticker
            city: City name for timezone
            full_refresh: If True, fetch all history (used at startup)

        Returns:
            Max YES price in cents after 9 AM, or 0 if no trades found.
        """
        nine_am_ts = self.get_9am_timestamp(city)

        if full_refresh or ticker not in self._trade_cache:
            # Initial fetch: get all trades after 9 AM
            trades = self.api.get_market_history(ticker, min_ts=nine_am_ts)
            self._trade_cache[ticker] = trades
            self._last_fetch_ts[ticker] = int(time.time())
        else:
            # Incremental fetch: get only new trades since last fetch
            last_ts = self._last_fetch_ts.get(ticker, nine_am_ts)
            new_trades = self.api.get_market_history(ticker, min_ts=last_ts)

            # Append new trades (avoid duplicates by checking trade_id)
            existing_ids = {t.get("trade_id") for t in self._trade_cache[ticker]}
            for trade in new_trades:
                if trade.get("trade_id") not in existing_ids:
                    self._trade_cache[ticker].append(trade)

            self._last_fetch_ts[ticker] = int(time.time())

        cached_trades = self._trade_cache.get(ticker, [])
        if not cached_trades:
            return 0.0

        # Compute max YES price from cached trades
        max_yes_price = max(t.get("yes_price", 0) for t in cached_trades)
        return float(max_yes_price)

    def calculate_position_size(self, price_cents: int) -> int:
        """Calculate max contracts we can buy with MAX_TRADE_COST budget."""
        price_dollars = price_cents / 100.0
        max_contracts = int(MAX_TRADE_COST / price_dollars)
        return max(1, max_contracts)

    def place_buy_order(self, ticker: str, city: str) -> Optional[OpenOrder]:
        """Place a GTC buy order for a qualified contract."""
        if ticker in self.buy_orders:
            logger.debug(f"Buy order already exists for {ticker}")
            return None

        size = self.calculate_position_size(BUY_PRICE)
        price_dollars = BUY_PRICE / 100.0

        try:
            order_id = self.api.place_gtc_order(ticker, "YES", price_dollars, size)
            if order_id:
                order = OpenOrder(
                    order_id=order_id,
                    ticker=ticker,
                    city=city,
                    side="YES",
                    action="buy",
                    price_cents=BUY_PRICE,
                    size=size,
                    placed_time=time.time(),
                )
                self.buy_orders[ticker] = order
                self.order_id_to_ticker[order_id] = ticker
                logger.info(
                    f"BUY ORDER: {ticker} | {size} @ ${price_dollars:.2f} | order_id: {order_id}"
                )
                return order
        except Exception as e:
            logger.error(f"Failed to place buy order for {ticker}: {e}")

        return None

    def place_sell_order(self, ticker: str, city: str, size: int) -> Optional[OpenOrder]:
        """Place a GTC sell order after a buy fills."""
        if ticker in self.sell_orders:
            logger.debug(f"Sell order already exists for {ticker}")
            return None

        price_dollars = SELL_TARGET / 100.0

        try:
            order_id = self.api.place_gtc_sell_order(ticker, "YES", price_dollars, size)
            if order_id:
                order = OpenOrder(
                    order_id=order_id,
                    ticker=ticker,
                    city=city,
                    side="YES",
                    action="sell",
                    price_cents=SELL_TARGET,
                    size=size,
                    placed_time=time.time(),
                )
                self.sell_orders[ticker] = order
                self.order_id_to_ticker[order_id] = ticker
                logger.info(
                    f"SELL ORDER: {ticker} | {size} @ ${price_dollars:.2f} | order_id: {order_id}"
                )
                return order
        except Exception as e:
            logger.error(f"Failed to place sell order for {ticker}: {e}")

        return None

    def handle_fill(self, fill_data: dict) -> None:
        """Handle a fill notification from WebSocket."""
        order_id = fill_data.get("order_id")
        ticker = fill_data.get("ticker")
        action = fill_data.get("action")  # "buy" or "sell"
        fill_count = fill_data.get("count", 0)
        yes_price = fill_data.get("yes_price", 0)

        logger.info(
            f"FILL: {action} {fill_count} {ticker} @ {yes_price}c | order_id: {order_id}"
        )

        # If this was a buy fill, place the sell order
        if action == "buy" and ticker in self.buy_orders:
            buy_order = self.buy_orders[ticker]
            city = buy_order.city

            # Remove the buy order tracking
            del self.buy_orders[ticker]
            if order_id in self.order_id_to_ticker:
                del self.order_id_to_ticker[order_id]

            # Place the sell order at target price
            self.place_sell_order(ticker, city, fill_count)

        # If this was a sell fill, we're done with this position
        elif action == "sell" and ticker in self.sell_orders:
            sell_order = self.sell_orders[ticker]

            # Calculate profit
            buy_price_cents = BUY_PRICE
            sell_price_cents = yes_price
            profit_cents = (sell_price_cents - buy_price_cents) * fill_count
            profit_dollars = profit_cents / 100.0

            logger.info(
                f"POSITION CLOSED: {ticker} | profit: ${profit_dollars:.2f}"
            )

            # Remove the sell order tracking
            del self.sell_orders[ticker]
            if order_id in self.order_id_to_ticker:
                del self.order_id_to_ticker[order_id]

    def cancel_all_orders(self) -> None:
        """Cancel all open orders (for shutdown)."""
        for ticker, order in list(self.buy_orders.items()):
            try:
                self.api.cancel_order(order.order_id)
                del self.buy_orders[ticker]
            except Exception as e:
                logger.error(f"Failed to cancel buy order {order.order_id}: {e}")

        for ticker, order in list(self.sell_orders.items()):
            try:
                self.api.cancel_order(order.order_id)
                del self.sell_orders[ticker]
            except Exception as e:
                logger.error(f"Failed to cancel sell order {order.order_id}: {e}")

        self.order_id_to_ticker.clear()
