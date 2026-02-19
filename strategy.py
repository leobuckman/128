"""
Weather dip buying strategy logic.
"""

import logging
import time
from datetime import datetime
from typing import Dict, List, Optional, Set
from zoneinfo import ZoneInfo

from api import KalshiAPI
from config import (
    BUY_RANGE_MIN,
    BUY_RANGE_MAX,
    SELL_TARGET,
    MAX_HIGH_THRESHOLD,
    MAX_TRADE_COST,
    CITY_TIMEZONES,
)
from models import ContractState, LocalOrderBook, Position
from orderbook_manager import OrderBookManager

logger = logging.getLogger(__name__)


class DipStrategy:
    """Weather dip buying strategy implementation."""

    def __init__(self, api: KalshiAPI, orderbook_manager: OrderBookManager):
        self.api = api
        self.ob_manager = orderbook_manager

        # State tracking
        self.contract_states: Dict[str, ContractState] = {}  # ticker -> state
        self.positions: Dict[str, Position] = {}  # ticker -> position
        self.tickers_to_monitor: Set[str] = set()  # qualified tickers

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

    def check_entry_signal(self, ticker: str, book: LocalOrderBook) -> bool:
        """
        Check if entry conditions are met:
        1. Contract qualifies (max historical >= 90 cents after 9am)
        2. Current YES ask is in [10, 15) cents
        3. No existing position
        """
        if ticker in self.positions:
            return False

        state = self.contract_states.get(ticker)
        if not state or not state.qualifies:
            return False

        yes_ask = book.get_best_yes_ask()
        if yes_ask is None:
            return False

        price_cents, size = yes_ask
        return BUY_RANGE_MIN <= price_cents < BUY_RANGE_MAX and size > 0

    def check_exit_signal(self, ticker: str, book: LocalOrderBook) -> bool:
        """
        Check if exit conditions are met:
        YES ask >= 80 cents
        """
        if ticker not in self.positions:
            return False

        yes_ask = book.get_best_yes_ask()
        if yes_ask is None:
            return False

        price_cents, _ = yes_ask
        return price_cents >= SELL_TARGET

    def calculate_position_size(self, price_cents: int) -> int:
        """Calculate max contracts we can buy with MAX_TRADE_COST budget."""
        price_dollars = price_cents / 100.0
        max_contracts = int(MAX_TRADE_COST / price_dollars)
        return max(1, max_contracts)

    def execute_entry(self, ticker: str, city: str) -> Optional[Position]:
        """Execute buy order and create position."""
        book = self.ob_manager.get_book(ticker)
        if not book:
            return None

        yes_ask = book.get_best_yes_ask()
        if yes_ask is None:
            return None

        price_cents, available_size = yes_ask
        price_dollars = price_cents / 100.0

        size = min(self.calculate_position_size(price_cents), available_size)

        try:
            result = self.api.place_ioc_order(ticker, "YES", price_dollars, size)
            if result.fill_count > 0:
                entry_price = result.total_cost / result.fill_count if result.fill_count else 0
                position = Position(
                    ticker=ticker,
                    city=city,
                    side="YES",
                    size=result.fill_count,
                    entry_price=entry_price,
                    entry_cost=result.total_cost + result.fees,
                    entry_time=time.time(),
                    max_historical_price=self.contract_states[ticker].max_price_after_9am or 0,
                )
                self.positions[ticker] = position
                logger.info(
                    f"ENTRY: {ticker} | bought {result.fill_count} @ ${price_dollars:.2f} | "
                    f"cost=${result.total_cost:.2f} fees=${result.fees:.2f}"
                )
                return position
        except Exception as e:
            logger.error(f"Entry order failed for {ticker}: {e}")

        return None

    def execute_exit(self, ticker: str) -> bool:
        """Execute sell order to exit position."""
        position = self.positions.get(ticker)
        if not position:
            return False

        book = self.ob_manager.get_book(ticker)
        if not book:
            return False

        yes_ask = book.get_best_yes_ask()
        if yes_ask is None:
            return False

        price_cents, _ = yes_ask
        price_dollars = price_cents / 100.0

        try:
            result = self.api.place_ioc_order_sell(
                ticker, "YES", price_dollars, position.size
            )
            if result.fill_count > 0:
                # Calculate profit
                sell_revenue = result.total_cost - result.fees
                profit = sell_revenue - position.entry_cost
                logger.info(
                    f"EXIT: {ticker} | sold {result.fill_count} @ ${price_dollars:.2f} | "
                    f"profit=${profit:.2f}"
                )
                if result.fill_count >= position.size:
                    del self.positions[ticker]
                else:
                    position.size -= result.fill_count
                return True
        except Exception as e:
            logger.error(f"Exit order failed for {ticker}: {e}")

        return False
