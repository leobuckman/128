"""
Weather dip buying strategy logic with price stability verification.
"""

import logging
import time
from datetime import datetime
from typing import Dict, List, Optional, Set
from zoneinfo import ZoneInfo

from api import KalshiAPI
from notifications import notify_trigger, notify_buy_order, notify_fill, notify_trigger_expired
from config import (
    BUY_PRICE,
    SELL_TARGET,
    MAX_HIGH_THRESHOLD,
    MAX_HIGH_THRESHOLD_LOW,
    MAX_HIGH_THRESHOLD_HIGH,
    MAX_TRADE_COST,
    CITY_TIMEZONES,
    TRIGGER_PRICE,
    CONFIRM_THRESHOLD,
    CANDLE_WAIT_COUNT,
    CANDLE_DURATION_SECONDS,
)
from models import ContractState, OpenOrder

logger = logging.getLogger(__name__)

# Wait period: 10 candles (~10-15 minutes)
WAIT_SECONDS = CANDLE_WAIT_COUNT * CANDLE_DURATION_SECONDS


class DipStrategy:
    """Weather dip buying strategy with price stability verification."""

    def __init__(self, api: KalshiAPI):
        self.api = api

        # State tracking
        self.contract_states: Dict[str, ContractState] = {}  # ticker -> state
        self.tickers_to_monitor: Set[str] = set()  # qualified tickers

        # Pending buy signals: ticker -> (trigger_time, trigger_price)
        self.pending_signals: Dict[str, tuple] = {}

        # Order tracking
        self.sell_orders: Dict[str, OpenOrder] = {}  # ticker -> open sell order
        self.order_id_to_ticker: Dict[str, str] = {}  # order_id -> ticker

        # Positions we've bought (waiting for sell order placement)
        self.positions: Dict[str, dict] = {}  # ticker -> {city, size, entry_price}

        # Tickers currently being processed (prevents duplicate order placement)
        self._processing: Set[str] = set()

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

    def on_orderbook_update(self, ticker: str, yes_ask: int) -> Optional[str]:
        """
        Handle orderbook update. Returns action taken if any.

        Called when orderbook updates via WebSocket.
        New strategy:
        1. TRIGGER: Price hits 50-55c after running max was 90-95c
        2. WAIT: 10 candles (~10-15 minutes)
        3. CONFIRM: Price still >= 35c? → Enter at limit buy order at 55c
        4. EXIT: Immediately place sell limit at 90c
        """
        if ticker not in self.tickers_to_monitor:
            return None

        # Skip if we already have a position, sell order, or are currently processing
        if ticker in self.positions or ticker in self.sell_orders or ticker in self._processing:
            return None

        state = self.contract_states.get(ticker)
        if not state:
            return None

        now = time.time()
        # Trigger when price is under 55c
        price_qualifies = yes_ask < TRIGGER_PRICE

        if price_qualifies:
            if ticker not in self.pending_signals:
                # Start the candle wait timer
                self.pending_signals[ticker] = (now, yes_ask)
                wait_minutes = WAIT_SECONDS / 60
                logger.info(
                    f"TRIGGER: {ticker} hit {yes_ask}c (under {TRIGGER_PRICE}c) - "
                    f"waiting {CANDLE_WAIT_COUNT} candles (~{wait_minutes:.0f} min)"
                )
                # Send notification
                hist_max = state.max_price_after_9am or 0
                notify_trigger(ticker, state.city, yes_ask, hist_max)
                return "signal_started"

        # Check if we have a pending signal that's ready for confirmation
        if ticker in self.pending_signals:
            trigger_time, trigger_price = self.pending_signals[ticker]
            elapsed = now - trigger_time

            if elapsed >= WAIT_SECONDS:
                # Candle wait complete - check confirmation
                if yes_ask >= CONFIRM_THRESHOLD:
                    # Price confirmed >= 35c - execute limit buy at trigger price
                    logger.info(
                        f"CONFIRMED: {ticker} at {yes_ask}c >= {CONFIRM_THRESHOLD}c after "
                        f"{elapsed/60:.1f} min - placing limit buy at {BUY_PRICE}c"
                    )
                    # Mark as processing BEFORE removing from pending to prevent race
                    self._processing.add(ticker)
                    try:
                        notify_trigger_expired(ticker, state.city, "confirmed", yes_ask, CONFIRM_THRESHOLD)
                        del self.pending_signals[ticker]
                        self.execute_buy(ticker, state.city, BUY_PRICE)
                    finally:
                        self._processing.discard(ticker)
                    return "buy_executed"
                else:
                    # Price dropped below confirmation threshold - cancel
                    logger.info(
                        f"REJECTED: {ticker} price {yes_ask}c < {CONFIRM_THRESHOLD}c - signal cancelled"
                    )
                    notify_trigger_expired(ticker, state.city, "rejected", yes_ask, CONFIRM_THRESHOLD)
                    del self.pending_signals[ticker]
                    return "signal_cancelled"

        return None

    def execute_buy(self, ticker: str, city: str, limit_price: int) -> bool:
        """
        Place a GTC limit buy order at the specified price.
        Sell order is placed later when the buy fills (in handle_fill).
        """
        # Check if we already hold a position
        try:
            positions = self.api.get_positions()
            for pos in positions:
                if pos.get("ticker") == ticker and pos.get("position", 0) > 0:
                    logger.info(f"Already holding position in {ticker}, skipping buy")
                    return False
        except Exception as e:
            logger.warning(f"Failed to check positions for {ticker}: {e}")

        size = self.calculate_position_size(limit_price)
        price_dollars = limit_price / 100.0

        try:
            # Place GTC limit buy order at trigger price
            order_id = self.api.place_gtc_order(ticker, "YES", price_dollars, size)
            if order_id:
                logger.info(
                    f"BUY ORDER PLACED: {ticker} | {size} @ ${price_dollars:.2f} | order_id: {order_id}"
                )
                # Send email notification
                notify_buy_order(ticker, size, price_dollars, order_id)
                # Track the pending buy order (sell order placed after fill)
                self.positions[ticker] = {
                    "city": city,
                    "size": size,
                    "entry_price": limit_price,
                    "buy_order_id": order_id,
                }
                return True
            else:
                logger.warning(f"BUY ORDER FAILED: {ticker} - no order_id returned")
                return False
        except Exception as e:
            logger.error(f"Failed to place buy order for {ticker}: {e}")
            return False

    def place_sell_order(self, ticker: str, city: str, size: int) -> Optional[OpenOrder]:
        """Place a GTC sell order."""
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
                    f"SELL ORDER PLACED: {ticker} | {size} @ ${price_dollars:.2f} | order_id: {order_id}"
                )
                return order
        except Exception as e:
            logger.error(f"Failed to place sell order for {ticker}: {e}")

        return None

    def handle_fill(self, fill_data: dict) -> None:
        """Handle a fill notification from WebSocket."""
        # Log the raw fill data for debugging
        logger.info(f"FILL RAW DATA: {fill_data}")

        order_id = fill_data.get("order_id")
        ticker = fill_data.get("ticker")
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
            # Place sell order now that the buy has filled
            position = self.positions.get(ticker)
            if position and ticker not in self.sell_orders:
                city = position.get("city", "")
                self.place_sell_order(ticker, city, fill_count)

        # If this was a sell fill, we're done with this position
        if action == "sell" and ticker in self.sell_orders:
            sell_order = self.sell_orders[ticker]

            # Calculate profit
            position = self.positions.get(ticker, {})
            buy_price_cents = position.get("entry_price", BUY_PRICE)
            profit_cents = (yes_price - buy_price_cents) * fill_count
            profit_dollars = profit_cents / 100.0

            logger.info(
                f"POSITION CLOSED: {ticker} | profit: ${profit_dollars:.2f}"
            )
            # Send email notification
            notify_fill(ticker, action, fill_count, yes_price, profit_dollars)

            # Remove tracking
            del self.sell_orders[ticker]
            if order_id in self.order_id_to_ticker:
                del self.order_id_to_ticker[order_id]
            if ticker in self.positions:
                del self.positions[ticker]

    def check_pending_signals(self) -> List[str]:
        """Check and process any pending signals that have waited long enough."""
        actions = []
        now = time.time()

        for ticker in list(self.pending_signals.keys()):
            trigger_time, trigger_price = self.pending_signals[ticker]
            elapsed = now - trigger_time

            if elapsed >= WAIT_SECONDS:
                # Need to fetch current price for confirmation check
                try:
                    market = self.api.get_market(ticker)
                    yes_ask = market.get("market", {}).get("yes_ask", 0)

                    if yes_ask > 0:
                        result = self.on_orderbook_update(ticker, yes_ask)
                        if result:
                            actions.append(f"{ticker}: {result}")
                except Exception as e:
                    logger.error(f"Failed to check price for {ticker}: {e}")

        return actions

    def get_pending_signal_status(self) -> Dict[str, float]:
        """Get time remaining for each pending signal."""
        now = time.time()
        status = {}
        for ticker, (trigger_time, _) in self.pending_signals.items():
            remaining = WAIT_SECONDS - (now - trigger_time)
            status[ticker] = max(0, remaining)
        return status

    def cancel_all_orders(self) -> None:
        """Cancel all open orders (for shutdown)."""
        for ticker, order in list(self.sell_orders.items()):
            try:
                self.api.cancel_order(order.order_id)
                del self.sell_orders[ticker]
            except Exception as e:
                logger.error(f"Failed to cancel sell order {order.order_id}: {e}")

        self.order_id_to_ticker.clear()
        self.pending_signals.clear()
        self._processing.clear()
