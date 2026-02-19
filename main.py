"""
Weather Dip Trading System - Main Entry Point

Monitors Kalshi temperature markets for dip buying opportunities:
- Looks for contracts that hit 90+ cents YES price after 9 AM local time
- Buys when current YES ask drops to [10, 15) cents
- Sells when YES bid reaches 80 cents
"""

import asyncio
import logging
import signal
import time
from datetime import datetime

from api import KalshiAPI
from config import CITIES, HISTORY_REFRESH_INTERVAL, MAX_HIGH_THRESHOLD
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
            on_connect=self._on_ws_connect,
            on_disconnect=self._on_ws_disconnect,
        )
        self.ob_manager = OrderBookManager(
            self.ws_client,
            on_update=self._on_orderbook_update,
        )
        self.strategy = DipStrategy(self.api, self.ob_manager)

        self._running = False
        self._ws_connected = False
        self._last_history_scan = 0.0

    def _on_ws_connect(self):
        logger.info("WebSocket connected")
        self._ws_connected = True

    def _on_ws_disconnect(self):
        logger.warning("WebSocket disconnected")
        self._ws_connected = False

    def _on_orderbook_update(self, ticker: str):
        """Called when orderbook updates - check signals."""
        book = self.ob_manager.get_book(ticker)
        if not book:
            return

        # Check exit first (higher priority)
        if self.strategy.check_exit_signal(ticker, book):
            self.strategy.execute_exit(ticker)

        # Then check entry
        elif self.strategy.check_entry_signal(ticker, book):
            city = self._ticker_to_city(ticker)
            if city:
                self.strategy.execute_entry(ticker, city)

    def _ticker_to_city(self, ticker: str) -> str:
        """Extract city from ticker by matching series prefix."""
        for city, series in CITIES.items():
            if ticker.startswith(series):
                return city
        return None

    def discover_markets(self) -> dict:
        """Fetch all active temperature markets for today."""
        logger.info("Discovering markets for %d cities...", len(CITIES))
        today_suffix = datetime.now().strftime("%y%b%d").upper()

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

        Args:
            city_markets: Dict of city -> list of market dicts
            full_refresh: If True, fetch all history. If False, fetch incrementally.
        """
        if full_refresh:
            logger.info("Fetching full historical data...")
        else:
            logger.info("Updating historical data (incremental)...")

        newly_qualified = 0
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
                        newly_qualified += 1
                        logger.info(f"  QUALIFIED: {ticker} (max: {max_price:.0f}c)")

                    time.sleep(0.1)  # rate limit

                except Exception as e:
                    logger.error(f"History analysis failed for {ticker}: {e}")

        if newly_qualified > 0:
            logger.info(f"  {newly_qualified} new contracts qualified")

    async def run(self):
        """Main trading loop."""
        self._running = True

        logger.info("=" * 60)
        logger.info("Weather Dip Trading System Starting")
        logger.info("=" * 60)

        # Show balance
        try:
            balance = self.api.get_balance()
            logger.info(f"Account balance: ${balance:.2f}")
        except Exception as e:
            logger.error(f"Failed to get balance: {e}")

        # 1. Discover markets
        city_markets = self.discover_markets()
        if not city_markets:
            logger.error("No markets found. Exiting.")
            return

        # 2. Analyze historical prices (full refresh at startup)
        self.analyze_historical_prices(city_markets, full_refresh=True)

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

        # Subscribe to qualified tickers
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
                    self.analyze_historical_prices(city_markets, full_refresh=False)

                    # Update subscriptions if new contracts qualified
                    await self.ob_manager.sync_subscriptions(
                        self.strategy.tickers_to_monitor
                    )

                # Log status
                pos_count = len(self.strategy.positions)
                qualified_count = len(self.strategy.tickers_to_monitor)
                if pos_count > 0 or qualified_count > 0:
                    logger.info(f"Positions: {pos_count} | Qualified: {qualified_count}")
                    for ticker in self.strategy.tickers_to_monitor:
                        book = self.ob_manager.get_book(ticker)
                        yes_ask = book.get_best_yes_ask() if book else None
                        ask_str = f"{yes_ask[0]}c" if yes_ask else "N/A"
                        logger.info(f"  {ticker}: ask={ask_str}")

                await asyncio.sleep(5)

        except asyncio.CancelledError:
            logger.info("Shutdown requested")
        finally:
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
