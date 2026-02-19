"""
Weather dip buying strategy logic with price stability verification.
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

# Price stability settings
STABILITY_WAIT_SECONDS = 15
PRICE_TOLERANCE_PERCENT = 0.10  # 10%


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

        max_yes_price = max(t.get("yes_price", 0) for t in cached_trades)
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
        Implements the 15-second stability check before buying.
        """
        if ticker not in self.tickers_to_monitor:
            return None

        # Skip if we already have a position or sell order
        if ticker in self.positions or ticker in self.sell_orders:
            return None

        # Check if we already hold a position
        state = self.contract_states.get(ticker)
        if not state:
            return None

        now = time.time()
        price_in_range = yes_ask <= BUY_PRICE

        if price_in_range:
            if ticker not in self.pending_signals:
                # Start the stability timer
                self.pending_signals[ticker] = (now, yes_ask)
                logger.info(
                    f"SIGNAL: {ticker} hit {yes_ask}c (target: {BUY_PRICE}c) - "
                    f"waiting {STABILITY_WAIT_SECONDS}s for stability"
                )
                return "signal_started"
            else:
                # Check if enough time has passed
                trigger_time, trigger_price = self.pending_signals[ticker]
                elapsed = now - trigger_time

                if elapsed >= STABILITY_WAIT_SECONDS:
                    # Check if price is still within tolerance
                    lower_bound = BUY_PRICE * (1 - PRICE_TOLERANCE_PERCENT)
                    upper_bound = BUY_PRICE * (1 + PRICE_TOLERANCE_PERCENT)

                    if lower_bound <= yes_ask <= upper_bound:
                        # Price is stable - execute buy
                        logger.info(
                            f"STABLE: {ticker} at {yes_ask}c after {elapsed:.1f}s - executing buy"
                        )
                        del self.pending_signals[ticker]
                        self.execute_buy(ticker, state.city, yes_ask)
                        return "buy_executed"
                    else:
                        # Price moved too much - reset timer
                        logger.info(
                            f"UNSTABLE: {ticker} price {yes_ask}c outside tolerance "
                            f"[{lower_bound:.0f}c-{upper_bound:.0f}c] - resetting"
                        )
                        del self.pending_signals[ticker]
                        return "signal_reset"
        else:
            # Price moved out of range - cancel pending signal
            if ticker in self.pending_signals:
                logger.info(f"CANCELLED: {ticker} price {yes_ask}c above target {BUY_PRICE}c")
                del self.pending_signals[ticker]
                return "signal_cancelled"

        return None

    def execute_buy(self, ticker: str, city: str, current_price: int) -> bool:
        """Execute an IOC buy order at the current price."""
        # Check if we already hold a position
        try:
            positions = self.api.get_positions()
            for pos in positions:
                if pos.get("ticker") == ticker and pos.get("position", 0) > 0:
                    logger.info(f"Already holding position in {ticker}, skipping buy")
                    return False
        except Exception as e:
            logger.warning(f"Failed to check positions for {ticker}: {e}")

        size = self.calculate_position_size(current_price)
        price_dollars = current_price / 100.0

        try:
            result = self.api.place_ioc_order(ticker, "YES", price_dollars, size)
            if result.fill_count > 0:
                logger.info(
                    f"BUY FILLED: {ticker} | {result.fill_count} @ ${price_dollars:.2f} | "
                    f"cost: ${result.total_cost:.2f} | fees: ${result.fees:.2f}"
                )
                # Track position and immediately place sell order
                self.positions[ticker] = {
                    "city": city,
                    "size": result.fill_count,
                    "entry_price": current_price,
                }
                # Place sell order immediately
                self.place_sell_order(ticker, city, result.fill_count)
                return True
            else:
                logger.warning(f"BUY NOT FILLED: {ticker} - order did not fill")
                return False
        except Exception as e:
            logger.error(f"Failed to execute buy for {ticker}: {e}")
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

            if elapsed >= STABILITY_WAIT_SECONDS:
                # Need to fetch current price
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
            remaining = STABILITY_WAIT_SECONDS - (now - trigger_time)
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
