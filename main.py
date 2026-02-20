"""
Weather Dip Trading System - Main Entry Point

Monitors Kalshi temperature markets for dip buying opportunities:
1. TRIGGER: Price hits 50-55c after running max was 90-95c
2. WAIT: 10 candles (~10-15 minutes)
3. CONFIRM: Price still >= 35c? → Place limit buy at 55c
4. EXIT: Immediately place sell limit at 90c
"""

import asyncio
import logging
import signal
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from api import KalshiAPI
from config import (
    CITIES, HISTORY_REFRESH_INTERVAL, MAX_HIGH_THRESHOLD, BUY_PRICE, SELL_TARGET,
    TRIGGER_PRICE_LOW, TRIGGER_PRICE_HIGH, CONFIRM_THRESHOLD, CANDLE_WAIT_COUNT
)
from models import ContractState
from orderbook_manager import OrderBookManager
from strategy import DipStrategy
from websocket_client import KalshiWebSocket

logging.basicConfig(
    level=logging.INFO,
    format="%(message)s",
)
logger = logging.getLogger(__name__)


class WeatherDipTrader:
    """Main trading system orchestrator."""

    def __init__(self):
        self.api = KalshiAPI()
        self.ws_client = KalshiWebSocket(
            on_snapshot=self._on_snapshot,
            on_delta=self._on_delta,
            on_fill=self._on_fill,
            on_connect=self._on_ws_connect,
            on_disconnect=self._on_ws_disconnect,
        )
        self.ob_manager = OrderBookManager(
            self.ws_client,
            on_update=self._on_orderbook_update,
        )
        self.strategy = DipStrategy(self.api)

        self._running = False
        self._ws_connected = False
        self._last_history_scan = 0.0
        self._city_markets: dict = {}

    def _on_ws_connect(self):
        logger.info("WebSocket connected")
        self._ws_connected = True

    def _on_ws_disconnect(self):
        logger.warning("WebSocket disconnected")
        self._ws_connected = False

    def _on_snapshot(self, ticker: str, data: dict):
        """Handle orderbook snapshot."""
        self.ob_manager.handle_snapshot(ticker, data)

    def _on_delta(self, ticker: str, data: dict):
        """Handle orderbook delta."""
        self.ob_manager.handle_delta(ticker, data)

    def _on_fill(self, fill_data: dict):
        """Handle fill notification from WebSocket."""
        self.strategy.handle_fill(fill_data)

    def _on_orderbook_update(self, ticker: str):
        """Called when orderbook updates - check for entry signals."""
        book = self.ob_manager.get_book(ticker)
        if not book:
            return

        yes_ask = book.get_best_yes_ask()
        if yes_ask is None:
            return

        price_cents, _ = yes_ask
        self.strategy.on_orderbook_update(ticker, price_cents)

    def _ticker_to_city(self, ticker: str) -> str:
        """Extract city from ticker by matching series prefix."""
        for city, series in CITIES.items():
            if ticker.startswith(series):
                return city
        return None

    def _ticker_to_bucket(self, ticker: str) -> str:
        """Extract temperature bucket from ticker (e.g., 'T42' from 'KXHIGHCHI-25FEB20-T42')."""
        parts = ticker.split("-")
        if len(parts) >= 3:
            return parts[-1]
        return "?"

    def discover_markets(self) -> dict:
        """Fetch all active temperature markets for today."""
        logger.info("Discovering markets for %d cities...", len(CITIES))
        today_suffix = datetime.now(ZoneInfo("America/New_York")).strftime("%y%b%d").upper()

        city_markets = {}
        for city, series in CITIES.items():
            try:
                markets = self.api.get_markets_for_series(series)
                today_markets = [
                    m for m in markets
                    if today_suffix in m.get("event_ticker", "")
                ]
                if today_markets:
                    city_markets[city] = today_markets
                    logger.info(f"  {city}: {len(today_markets)} contracts")
                time.sleep(0.2)  # rate limit
            except Exception as e:
                logger.error(f"Failed to fetch markets for {city}: {e}")

        total = sum(len(m) for m in city_markets.values())
        logger.info(f"Found {total} total contracts across {len(city_markets)} cities")
        return city_markets

    def analyze_historical_prices(self, city_markets: dict, full_refresh: bool = False):
        """
        Analyze each contract's historical max price after 9 AM.
        """
        if full_refresh:
            logger.info("Fetching full historical data...")
        else:
            logger.info("Updating historical data (incremental)...")

        newly_qualified = []
        for city, markets in city_markets.items():
            for market in markets:
                ticker = market.get("ticker")
                event_ticker = market.get("event_ticker")

                try:
                    max_price = self.strategy.analyze_contract_history(
                        ticker, city, full_refresh=full_refresh
                    )
                    qualifies = max_price >= MAX_HIGH_THRESHOLD
                    was_qualified = ticker in self.strategy.tickers_to_monitor

                    state = ContractState(
                        ticker=ticker,
                        city=city,
                        event_ticker=event_ticker,
                        max_price_after_9am=max_price,
                        qualifies=qualifies,
                        last_history_fetch=time.time(),
                    )
                    self.strategy.contract_states[ticker] = state

                    if qualifies and not was_qualified:
                        self.strategy.tickers_to_monitor.add(ticker)
                        newly_qualified.append((ticker, city, max_price))
                        logger.info(f"  QUALIFIED: {ticker} (max: {max_price:.0f}c)")

                    time.sleep(0.1)  # rate limit

                except Exception as e:
                    logger.error(f"History analysis failed for {ticker}: {e}")

        return newly_qualified

    async def run(self):
        """Main trading loop."""
        self._running = True

        logger.info("=" * 60)
        logger.info("Weather Dip Trading System Starting")
        logger.info(f"Strategy: Trigger {TRIGGER_PRICE_LOW}-{TRIGGER_PRICE_HIGH}c → "
                    f"Wait {CANDLE_WAIT_COUNT} candles → Confirm >= {CONFIRM_THRESHOLD}c → "
                    f"Buy @ {BUY_PRICE}c, Sell @ {SELL_TARGET}c")
        logger.info("=" * 60)

        # Show balance
        try:
            balance = self.api.get_balance()
            logger.info(f"Account balance: ${balance:.2f}")
        except Exception as e:
            logger.error(f"Failed to get balance: {e}")

        # 1. Discover markets
        self._city_markets = self.discover_markets()
        if not self._city_markets:
            logger.error("No markets found. Exiting.")
            return

        # 2. Analyze historical prices (full refresh at startup)
        self.analyze_historical_prices(self._city_markets, full_refresh=True)

        qualified_count = len(self.strategy.tickers_to_monitor)
        logger.info(f"Monitoring {qualified_count} qualified contracts")

        if not self.strategy.tickers_to_monitor:
            logger.warning("No contracts qualify yet. Will check periodically.")

        # 3. Start WebSocket
        ws_task = asyncio.create_task(self.ws_client.run())

        # Wait for connection
        for _ in range(10):
            if self._ws_connected:
                break
            await asyncio.sleep(0.5)

        # Subscribe to orderbook updates and fill notifications
        if self._ws_connected:
            await self.ws_client.subscribe_to_fills()
            if self.strategy.tickers_to_monitor:
                await self.ws_client.subscribe(list(self.strategy.tickers_to_monitor))

        # 4. Main monitoring loop
        logger.info("Entering main monitoring loop...")
        self._last_history_scan = time.time()

        try:
            while self._running:
                now = time.time()

                # Incremental history update
                if now - self._last_history_scan > HISTORY_REFRESH_INTERVAL:
                    self._last_history_scan = now

                    # Incremental update (only fetch new trades)
                    newly_qualified = self.analyze_historical_prices(
                        self._city_markets, full_refresh=False
                    )

                    # Subscribe to new qualified tickers
                    if newly_qualified and self._ws_connected:
                        new_tickers = [t for t, _, _ in newly_qualified]
                        await self.ws_client.subscribe(new_tickers)

                # Check pending signals that might be ready
                self.strategy.check_pending_signals()

                # Get pending signal statuses
                pending_status = self.strategy.get_pending_signal_status()

                # Log status for each monitored contract
                logger.info("-" * 50)
                for ticker in sorted(self.strategy.tickers_to_monitor):
                    city = self._ticker_to_city(ticker) or "?"
                    bucket = self._ticker_to_bucket(ticker)

                    # Get current ask price from orderbook or API
                    current_ask = None
                    book = self.ob_manager.get_book(ticker)
                    if book:
                        yes_ask = book.get_best_yes_ask()
                        if yes_ask:
                            current_ask = yes_ask[0]

                    if current_ask is None:
                        try:
                            market = self.api.get_market(ticker)
                            current_ask = market.get("market", {}).get("yes_ask", 0)
                        except Exception:
                            current_ask = 0

                    # Determine status
                    if ticker in self.strategy.sell_orders:
                        status = "waiting to sell"
                    elif ticker in pending_status:
                        remaining = pending_status[ticker]
                        remaining_min = remaining / 60
                        status = f"pending ({remaining_min:.1f}m)"
                    else:
                        status = "monitoring"

                    logger.info(
                        f"{city:<12} | {bucket:<6} | ask: {current_ask:>3}c | {status}"
                    )

                await asyncio.sleep(10)

        except asyncio.CancelledError:
            logger.info("Shutdown requested")
        finally:
            # Cancel all open orders on shutdown
            logger.info("Cancelling open orders...")
            self.strategy.cancel_all_orders()

            await self.ws_client.disconnect()
            ws_task.cancel()
            try:
                await ws_task
            except asyncio.CancelledError:
                pass

    def stop(self):
        """Signal graceful shutdown."""
        self._running = False


def main():
    trader = WeatherDipTrader()

    def handle_signal(sig, frame):
        logger.info("Received shutdown signal")
        trader.stop()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    asyncio.run(trader.run())


if __name__ == "__main__":
    main()
