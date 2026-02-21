"""
Weather dip buying strategy logic.

Simple strategy:
1. When a contract qualifies (historical max >= 90c), place a resting buy order at 55c
2. When the buy fills, place a resting sell order at 90c
"""

import logging
import time
from datetime import datetime
from typing import Dict, List, Optional, Set
from zoneinfo import ZoneInfo

from api import KalshiAPI
from notifications import notify_buy_order, notify_fill
from config import (
    BUY_PRICE,
    SELL_TARGET,
    MAX_TRADE_COST,
    CITY_TIMEZONES,
)
from models import ContractState, OpenOrder

logger = logging.getLogger(__name__)


class DipStrategy:
    """Weather dip buying strategy with resting orders."""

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
        """
        nine_am_ts = self.get_9am_timestamp(city)

        if full_refresh or ticker not in self._trade_cache:
            trades = self.api.get_market_history(ticker, min_ts=nine_am_ts)
            self._trade_cache[ticker] = trades
            self._last_fetch_ts[ticker] = int(time.time())
        else:
            last_ts = self._last_fetch_ts.get(ticker, nine_am_ts)
            new_trades = self.api.get_market_history(ticker, min_ts=last_ts)

            existing_ids = {t.get("trade_id") for t in self._trade_cache[ticker]}
            for trade in new_trades:
                if trade.get("trade_id") not in existing_ids:
                    self._trade_cache[ticker].append(trade)

            self._last_fetch_ts[ticker] = int(time.time())

        cached_trades = self._trade_cache.get(ticker, [])
        if not cached_trades:
            return 0.0

        # Filter out None/missing prices before computing max
        prices = [t.get("yes_price") for t in cached_trades if t.get("yes_price") is not None]
        if not prices:
            return 0.0

        max_yes_price = max(prices)
        return float(max_yes_price)

    def calculate_position_size(self, price_cents: int) -> int:
        """Calculate max contracts we can buy with MAX_TRADE_COST budget."""
        price_dollars = price_cents / 100.0
        max_contracts = int(MAX_TRADE_COST / price_dollars)
        return max(1, max_contracts)

    def place_buy_order_for_qualified(self, ticker: str, city: str) -> bool:
        """
        Place a resting GTC buy order at BUY_PRICE for a newly qualified ticker.
        Called when a contract first qualifies (historical max >= 90c).
        """
        # Skip if we already have a buy or sell order for this ticker (local tracking)
        if ticker in self.buy_orders or ticker in self.sell_orders:
            logger.debug(f"Already tracking order for {ticker}, skipping")
            return False

        # Check Kalshi for existing open orders on this ticker
        try:
            open_orders = self.api.get_open_orders(ticker)
            if open_orders:
                logger.info(f"Already have {len(open_orders)} open order(s) on Kalshi for {ticker}, skipping")
                # Add to local tracking so status displays correctly
                for order in open_orders:
                    order_id = order.get("order_id", "")
                    action = order.get("action", "")
                    if action == "buy" and ticker not in self.buy_orders:
                        self.buy_orders[ticker] = OpenOrder(
                            order_id=order_id,
                            ticker=ticker,
                            city=city,
                            side="YES",
                            action="buy",
                            price_cents=order.get("yes_price", BUY_PRICE),
                            size=order.get("remaining_count", 0),
                            placed_time=time.time(),
                        )
                        self.order_id_to_ticker[order_id] = ticker
                    elif action == "sell" and ticker not in self.sell_orders:
                        self.sell_orders[ticker] = OpenOrder(
                            order_id=order_id,
                            ticker=ticker,
                            city=city,
                            side="YES",
                            action="sell",
                            price_cents=order.get("yes_price", SELL_TARGET),
                            size=order.get("remaining_count", 0),
                            placed_time=time.time(),
                        )
                        self.order_id_to_ticker[order_id] = ticker
                return False
        except Exception as e:
            logger.warning(f"Failed to check open orders for {ticker}: {e}")

        # Check if we already hold a position
        try:
            positions = self.api.get_positions()
            for pos in positions:
                if pos.get("ticker") == ticker and pos.get("position", 0) > 0:
                    position_size = pos.get("position", 0)
                    logger.info(f"Already holding {position_size} contracts in {ticker}, placing sell order")
                    # Place sell order for existing position
                    self.place_sell_order(ticker, city, position_size)
                    return False
        except Exception as e:
            logger.warning(f"Failed to check positions for {ticker}: {e}")

        size = self.calculate_position_size(BUY_PRICE)
        price_dollars = BUY_PRICE / 100.0

        # Mark as pending BEFORE API call to prevent race conditions
        placeholder = OpenOrder(
            order_id="pending",
            ticker=ticker,
            city=city,
            side="YES",
            action="buy",
            price_cents=BUY_PRICE,
            size=size,
            placed_time=time.time(),
        )
        self.buy_orders[ticker] = placeholder

        try:
            order_id = self.api.place_gtc_order(ticker, "YES", price_dollars, size)
            if order_id:
                placeholder.order_id = order_id
                self.order_id_to_ticker[order_id] = ticker
                logger.info(
                    f"BUY ORDER PLACED: {ticker} | {size} @ ${price_dollars:.2f} | order_id: {order_id}"
                )
                notify_buy_order(ticker, size, price_dollars, order_id)
                return True
            else:
                # Remove placeholder on failure
                del self.buy_orders[ticker]
                logger.warning(f"BUY ORDER FAILED: {ticker} - no order_id returned")
                return False
        except Exception as e:
            # Remove placeholder on failure
            del self.buy_orders[ticker]
            logger.error(f"Failed to place buy order for {ticker}: {e}")
            return False

    def place_sell_order(self, ticker: str, city: str, size: int) -> Optional[OpenOrder]:
        """Place a GTC sell order at SELL_TARGET."""
        if ticker in self.sell_orders:
            logger.debug(f"Sell order already exists for {ticker}")
            return None

        # Check Kalshi for existing sell orders on this ticker
        try:
            open_orders = self.api.get_open_orders(ticker)
            sell_orders = [o for o in open_orders if o.get("action") == "sell"]
            if sell_orders:
                logger.info(f"Already have sell order on Kalshi for {ticker}, skipping")
                # Add to local tracking so status displays correctly
                order = sell_orders[0]
                order_id = order.get("order_id", "")
                self.sell_orders[ticker] = OpenOrder(
                    order_id=order_id,
                    ticker=ticker,
                    city=city,
                    side="YES",
                    action="sell",
                    price_cents=order.get("yes_price", SELL_TARGET),
                    size=order.get("remaining_count", 0),
                    placed_time=time.time(),
                )
                self.order_id_to_ticker[order_id] = ticker
                return None
        except Exception as e:
            logger.warning(f"Failed to check open orders for {ticker}: {e}")

        price_dollars = SELL_TARGET / 100.0

        # Mark as pending BEFORE API call to prevent race conditions
        placeholder = OpenOrder(
            order_id="pending",
            ticker=ticker,
            city=city,
            side="YES",
            action="sell",
            price_cents=SELL_TARGET,
            size=size,
            placed_time=time.time(),
        )
        self.sell_orders[ticker] = placeholder

        try:
            order_id = self.api.place_gtc_sell_order(ticker, "YES", price_dollars, size)
            if order_id:
                placeholder.order_id = order_id
                self.order_id_to_ticker[order_id] = ticker
                logger.info(
                    f"SELL ORDER PLACED: {ticker} | {size} @ ${price_dollars:.2f} | order_id: {order_id}"
                )
                return placeholder
            else:
                # Remove placeholder on failure
                del self.sell_orders[ticker]
                logger.warning(f"SELL ORDER FAILED: {ticker} - no order_id returned")
                return None
        except Exception as e:
            # Remove placeholder on failure
            del self.sell_orders[ticker]
            logger.error(f"Failed to place sell order for {ticker}: {e}")
            return None

    def handle_fill(self, fill_data: dict) -> None:
        """Handle a fill notification from WebSocket."""
        logger.info(f"FILL RAW DATA: {fill_data}")

        order_id = fill_data.get("order_id")
        ticker = fill_data.get("market_ticker") or fill_data.get("ticker")
        action = fill_data.get("action")
        fill_count = fill_data.get("count", 0)
        yes_price = fill_data.get("yes_price", 0)

        logger.info(
            f"FILL PARSED: action={action} ticker={ticker} count={fill_count} "
            f"price={yes_price}c order_id={order_id}"
        )

        # Handle buy fills - place sell order now that we hold the position
        if action == "buy" and ticker:
            notify_fill(ticker, action, fill_count, yes_price)

            # Get city from buy order
            buy_order = self.buy_orders.get(ticker)
            city = buy_order.city if buy_order else ""

            # Remove buy order tracking
            if ticker in self.buy_orders:
                del self.buy_orders[ticker]
            if order_id in self.order_id_to_ticker:
                del self.order_id_to_ticker[order_id]

            # Place sell order
            if ticker not in self.sell_orders:
                self.place_sell_order(ticker, city, fill_count)

        # Handle sell fills - position closed
        if action == "sell" and ticker in self.sell_orders:
            # Calculate profit
            profit_cents = (yes_price - BUY_PRICE) * fill_count
            profit_dollars = profit_cents / 100.0

            logger.info(
                f"POSITION CLOSED: {ticker} | profit: ${profit_dollars:.2f}"
            )
            notify_fill(ticker, action, fill_count, yes_price, profit_dollars)

            # Remove tracking
            del self.sell_orders[ticker]
            if order_id in self.order_id_to_ticker:
                del self.order_id_to_ticker[order_id]

    def cancel_all_orders(self) -> None:
        """Cancel all open orders (for shutdown)."""
        # Cancel buy orders
        for ticker, order in list(self.buy_orders.items()):
            try:
                self.api.cancel_order(order.order_id)
                del self.buy_orders[ticker]
            except Exception as e:
                logger.error(f"Failed to cancel buy order {order.order_id}: {e}")

        # Cancel sell orders
        for ticker, order in list(self.sell_orders.items()):
            try:
                self.api.cancel_order(order.order_id)
                del self.sell_orders[ticker]
            except Exception as e:
                logger.error(f"Failed to cancel sell order {order.order_id}: {e}")

        self.order_id_to_ticker.clear()
